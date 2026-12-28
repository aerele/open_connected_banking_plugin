"""Open (open.money) Connected Banking provider.

API reference: https://docs.enterprise-connected-banking.open.money/
Sandbox and production share one base URL; sandbox keys start with "sb_".
"""

import hashlib
import re
from datetime import date
from zoneinfo import ZoneInfo

import frappe
from frappe import _
from frappe.utils import flt, fmt_money, get_datetime, get_system_timezone, get_url, getdate

from open_connected_banking_plugin.open_banking.client import OpenClient, extract_list
from open_connected_banking_plugin.open_banking.providers import (
	BankingProvider,
	BankingProviderError,
	OtpRequirements,
	ProviderAccount,
	StatementLine,
	StatementNotReady,
	StatementRequestUnknown,
	StatementResponse,
	TransferLine,
	TransferResult,
)
from open_connected_banking_plugin.open_banking.utils import (
	ACTION_NEEDED,
	FAILED,
	IN_PROGRESS,
	PAID,
	REVIEW,
	sandbox_enabled,
	to_amount,
)

BANK_ACCOUNTS_PATH = "/v1/connected_banking/bank_accounts"
BALANCE_PATH = "/v1/connected_banking/balance"
STATEMENTS_PATH = "/v1/connected_banking/statements"
LEDGER_PATH = "/v1/connected_banking/ledger"
LINKING_PATH = "/v1/connected_banking/linking/initiate"
INITIATE_PATH = "/v1/connected_banking/transfer/initiate"
SUBMIT_PATH = "/v1/connected_banking/transfer/submit"
STATUS_PATH = "/v1/connected_banking/transfer"

STATEMENT_PENDING_CODE = "OPN_CB_ST_006"
# The answer to a wrong OTP, seen in the sandbox: HTTP 422, {"code": "OPN_CB_FT_017", "message": "Invalid OTP"}.
INVALID_OTP_CODE = "OPN_CB_FT_017"
STATEMENT_UNKNOWN_REQUEST_CODE = "OPN_CB_ST_005"

# Open's Transaction Types sheet.
TXN_TYPE_IDS = {"NEFT": 2, "RTGS": 3, "IMPS": 4, "ICICI To ICICI": 12, "ICICI Own Account": 23}
ICICI_ONLY_TYPES = frozenset({"ICICI To ICICI", "ICICI Own Account"})
ICICI = 1
BULK_BANKS = frozenset({1, 3, 12})  # ICICI, YES, Axis CIB
BENEFICIARY_REQUIRED_BANKS = frozenset({103})  # Axis RIB
LEI_THRESHOLD = 500_000_000  # INR 50 crore, applied to the batch total
# RBI limits per transfer, in INR: RTGS is for 2 lakh and more, IMPS for up to 5 lakh. NEFT has none.
# Open Settings can change them; these apply when the setting is empty.
RTGS_MINIMUM = 200_000
IMPS_MAXIMUM = 500_000

# Only the ids Open's spec and its API sample agree on; other banks are named from the IFSC prefix.
PARTNER_BANKS = {1: "ICICI", 3: "YES", 12: "AXIS"}
IFSC_BANKS = {
	"HDFC": "HDFC",
	"ICIC": "ICICI",
	"SBIN": "SBI",
	"UTIB": "AXIS",
	"YESB": "YES",
	"IDFB": "IDFC FIRST",
	"HSBC": "HSBC",
	"SIMB": "Standard Chartered",
	"KKBK": "Kotak",
}

IFSC_RE = re.compile(r"^[A-Z]{4}0[A-Z0-9]{6}$")
ACCOUNT_RE = re.compile(r"^[A-Za-z0-9]{9,20}$")
LEI_RE = re.compile(r"^[A-Z0-9]{20}$")
PAYOUT_FIELD_ERROR_RE = re.compile(r"payout_data\[(\d+)\]:?\s*(\w+)\s*(.*)")

_PAID = frozenset({"success"})
_FAILED = frozenset({"failed", "returned", "cancelled", "canceled", "reversed"})
_ACTION = frozenset({"invalid_otp", "token_expired"})
_IN_FLIGHT = frozenset(
	{
		"initiated",
		"request_initiated",
		"pending",
		"pending_from_bank",
		"pending_from_bank_otp_initiated",
		"otp_initiated",
		"sent_to_beneficiary",
		"in_process",
		"in_progress",
		"pending_for_approval",
		"scheduled",
	}
)


def norm_status(value) -> str:
	return re.sub(r"[^a-z0-9]+", "_", str(value or "").strip().lower()).strip("_")


def classify_status(value) -> str:
	"""Line class from Open's normalised status. A status Open has not published is Review, never Paid."""
	status = norm_status(value)
	if status in _PAID:
		return PAID
	if status in _FAILED:
		return FAILED
	if status in _ACTION:
		return ACTION_NEEDED
	if status in _IN_FLIGHT:
		return IN_PROGRESS
	return REVIEW


def bank_label(account: dict) -> str:
	ifsc = (account.get("ifsc") or "").strip().upper()
	if ifsc[:4] in IFSC_BANKS:
		return IFSC_BANKS[ifsc[:4]]
	partner_bank_id = account.get("partner_bank_id")
	if partner_bank_id in PARTNER_BANKS:
		return PARTNER_BANKS[partner_bank_id]
	return f"Partner {partner_bank_id}" if partner_bank_id else "Unknown"


def display_name(account: dict) -> str:
	"""account_name, else identifier, else "<BANK> ****1234". Open often sends blank or padded names."""
	name = (account.get("account_name") or "").strip()
	if name:
		return name
	identifier = (account.get("identifier") or "").strip()
	if identifier:
		return identifier
	digits = "".join(ch for ch in str(account.get("account_number") or "") if ch.isdigit())
	label = bank_label(account)
	return f"{label} ****{digits[-4:]}" if digits else f"{label} (pending link)"


def statement_line_key(line: dict) -> str:
	transaction_id = (line.get("transaction_id") or "").strip()
	if transaction_id:
		return transaction_id
	parts = (
		"transacted_date",
		"transaction_amount",
		"transaction_type",
		"closing_balance",
		"reference_number",
		"remarks",
	)
	raw = "|".join(str(line.get(k) or "") for k in parts)
	return hashlib.sha1(raw.encode()).hexdigest()


def _naive_system_datetime(value):
	if not value:
		return None
	try:
		dt = get_datetime(value)
	except Exception:
		return None
	if dt.tzinfo is not None:
		dt = dt.astimezone(ZoneInfo(get_system_timezone())).replace(tzinfo=None)
	return dt


def _to_statement_line(line: dict) -> StatementLine:
	amount = to_amount(line.get("transaction_amount"))
	kind = (line.get("transaction_type") or "").strip().lower()
	if amount is None or kind not in ("debit", "credit"):
		raise ValueError(
			_("Unusable amount or type on statement line {0}").format(line.get("transaction_id"))
		)
	when = line.get("posted_date") or line.get("transacted_date") or line.get("value_date")
	return StatementLine(
		transaction_id=statement_line_key(line),
		transaction_date=getdate(when) if when else None,
		direction="Credit" if kind == "credit" else "Debit",
		amount=amount,
		running_balance=to_amount(line.get("closing_balance")) or 0.0,
		remarks=line.get("remarks") or "",
		bank_reference=(line.get("reference_number") or "").strip(),
	)


def _statement_response(mode: str, request_id: str | None, raw_lines: list[dict]) -> StatementResponse:
	lines, errors = [], []
	for raw in raw_lines:
		try:
			lines.append(_to_statement_line(raw))
		except ValueError as exc:
			errors.append(str(exc))
	return StatementResponse(mode=mode, request_id=request_id, lines=lines, errors=errors)


def _to_transfer_results(payouts) -> list[TransferResult]:
	results = []
	for payout in payouts or []:
		error = payout.get("error")
		results.append(
			TransferResult(
				merchant_txn_ref_id=payout.get("merchant_txn_ref_id") or "",
				provider_status=payout.get("status") or "",
				status_class=classify_status(payout.get("status")),
				bank_status_code=payout.get("bank_status_code") or None,
				open_txn_id=payout.get("open_txn_id") or None,
				utr=payout.get("bank_txn_ref_id") or None,
				error=frappe.as_json(error)[:500] if error else None,
			)
		)
	return results


class OpenProvider(BankingProvider):
	name = "Open"
	supported_currencies = frozenset({"INR"})
	max_statement_window_days = 29
	max_statement_range_days = 366

	def is_configured(self) -> bool:
		settings = frappe.get_cached_doc("Open Settings")
		return bool(settings.sub_merchant_id and settings.access_key and settings.secret_key)

	def scheduled_sync_enabled(self) -> bool:
		return bool(frappe.db.get_single_value("Open Settings", "auto_sync_enabled"))

	def get_environment(self) -> str:
		return frappe.db.get_single_value("Open Settings", "environment") or "Production"

	def test_connection(self) -> None:
		client = OpenClient()
		client.parse(client.get(BANK_ACCOUNTS_PATH, {"limit": 1}))

	def list_accounts(self):
		for account in OpenClient().pages(BANK_ACCOUNTS_PATH, "bank_accounts"):
			if not account.get("bank_account_id"):
				continue
			yield ProviderAccount(
				open_bank_account_id=account["bank_account_id"],
				account_name=display_name(account),
				account_number_masked=(account.get("account_number") or "").strip(),
				ifsc=(account.get("ifsc") or "").strip().upper(),
				bank_label=bank_label(account),
				partner_bank_id=account.get("partner_bank_id"),
				identifier=(account.get("identifier") or "").strip(),
				status=account.get("status") or "",
				is_sandbox=bool(account.get("is_sandbox")),
				redirect_url=account.get("redirect_url") or "",
				balance=to_amount(account.get("balance")),
				balance_refreshed_at=_naive_system_datetime(account.get("balance_refreshed_at")),
			)

	def list_balances(self, open_bank_account_id: str | None = None):
		params = {"bank_account_id": open_bank_account_id} if open_bank_account_id else None
		for row in OpenClient().pages(BALANCE_PATH, "balances", params):
			if row.get("bank_account_id"):
				yield row["bank_account_id"], to_amount(row.get("balance"))

	def request_statement(
		self, open_bank_account_id: str, from_date: date, to_date: date
	) -> StatementResponse:
		client = OpenClient()
		params = {
			"bank_account_id": open_bank_account_id,
			"from_date": str(from_date),
			"to_date": str(to_date),
		}
		response = client.get(STATEMENTS_PATH, {**params, "limit": 100})
		body = client.parse(response)
		data = body.get("data") or {}
		request_id = data.get("request_id") if isinstance(data, dict) else None
		if response.status_code == 202 or (isinstance(data, dict) and data.get("statements") is None):
			return StatementResponse(mode="Async", request_id=request_id)
		raw_lines = list(client.pages(STATEMENTS_PATH, "statements", params, first_body=body))
		return _statement_response("Inline", request_id, raw_lines)

	def get_async_statement(self, request_id: str) -> StatementResponse:
		client = OpenClient()
		try:
			raw_lines = list(client.pages(LEDGER_PATH, "statements", {"request_id": request_id}))
		except BankingProviderError as exc:
			if exc.code == STATEMENT_PENDING_CODE:
				raise StatementNotReady(str(exc), code=exc.code, http_status=exc.http_status)
			if exc.code == STATEMENT_UNKNOWN_REQUEST_CODE:
				raise StatementRequestUnknown(str(exc), code=exc.code, http_status=exc.http_status)
			raise
		return _statement_response("Async", request_id, raw_lines)

	def validate_payout(self, payout, account, lines: list[TransferLine]) -> None:
		bank_id = account.partner_bank_id
		if payout.currency and payout.currency not in self.supported_currencies:
			frappe.throw(
				_("Open pays out only in INR. This debit account is in {0}.").format(payout.currency)
			)
		if len(lines) > 1 and bank_id not in BULK_BANKS:
			frappe.throw(
				_(
					"This bank accepts one payout line per batch. Only ICICI, YES and Axis CIB support bulk payouts."
				)
			)
		if payout.transaction_type not in TXN_TYPE_IDS:
			frappe.throw(_("Choose a transaction type."))
		if payout.transaction_type in ICICI_ONLY_TYPES and bank_id != ICICI:
			frappe.throw(
				_("{0} is only available from an ICICI debit account.").format(payout.transaction_type)
			)
		for idx, line in enumerate(lines, start=1):
			self.validate_line_amount(payout.transaction_type, idx, flt(line.amount))
			if bank_id in BENEFICIARY_REQUIRED_BANKS:
				if not line.open_beneficiary_id:
					frappe.throw(
						_("Row {0}: this debit account (Axis RIB) needs an Open Beneficiary ID.").format(idx)
					)
				continue
			if not line.beneficiary_name:
				frappe.throw(_("Row {0}: the beneficiary name is required.").format(idx))
			if not ACCOUNT_RE.match(line.account_number or ""):
				frappe.throw(
					_(
						"Row {0}: the beneficiary account number must be 9 to 20 letters or digits. Correct it on the party's Bank Account."
					).format(idx)
				)
			if not IFSC_RE.match(line.ifsc or ""):
				frappe.throw(
					_(
						"Row {0}: the IFSC looks invalid (for example ICIC0000000). Correct it on the party's Bank Account."
					).format(idx)
				)

	def is_otp_refusal(self, exc: BankingProviderError) -> bool:
		return exc.code == INVALID_OTP_CODE

	def validate_line_amount(self, transaction_type: str, idx: int, amount: float) -> None:
		"""The bank rejects a transfer outside these limits; refuse it on save and before it is sent."""
		settings = frappe.get_cached_doc("Open Settings")
		if transaction_type == "RTGS":
			minimum = flt(settings.rtgs_minimum) or RTGS_MINIMUM
			if amount < minimum:
				frappe.throw(
					_("Row {0}: RTGS is for {1} or more. Use NEFT or IMPS for this amount.").format(
						idx, fmt_money(minimum, currency="INR")
					)
				)
		if transaction_type == "IMPS":
			maximum = flt(settings.imps_maximum) or IMPS_MAXIMUM
			if amount > maximum:
				frappe.throw(
					_("Row {0}: IMPS is for up to {1}. Use NEFT or RTGS for this amount.").format(
						idx, fmt_money(maximum, currency="INR")
					)
				)

	def otp_requirements(self, payout) -> OtpRequirements:
		icici = payout.partner_bank_id == ICICI
		return OtpRequirements(
			transaction_token=icici,
			beneficiary_lei=icici and flt(payout.total_amount) >= LEI_THRESHOLD,
		)

	def initiate_transfer(
		self, account, payout, batch_id: str, lines: list[TransferLine]
	) -> list[TransferResult]:
		items = []
		for line in lines:
			item = {"merchant_txn_ref_id": line.merchant_txn_ref_id, "amount": f"{flt(line.amount):.2f}"}
			if account.partner_bank_id in BENEFICIARY_REQUIRED_BANKS:
				item["open_beneficiary_id"] = line.open_beneficiary_id
			else:
				item.update(
					{
						"vendor_name": line.beneficiary_name,
						"bank_account_number": line.account_number,
						"ifsc": line.ifsc,
					}
				)
			if line.remarks:
				item["remarks"] = line.remarks
			items.append(item)
		payload = {
			"bank_account_id": account.open_bank_account_id,
			"merchant_transfer_batch_id": batch_id,
			"transaction_type_id": TXN_TYPE_IDS[payout.transaction_type],
			"payout_data": items,
		}
		client = OpenClient()
		body = client.parse(client.post(INITIATE_PATH, payload, batch_id=batch_id))
		return _to_transfer_results((body.get("data") or {}).get("payouts"))

	def submit_transfer(
		self,
		account,
		payout,
		otp: str,
		transaction_token: str | None = None,
		beneficiary_lei: str | None = None,
	) -> list[TransferResult]:
		payload = {"merchant_transfer_batch_id": payout.merchant_transfer_batch_id, "otp": otp}
		requirements = self.otp_requirements(payout)
		if requirements.transaction_token:
			payload["transaction_token"] = transaction_token
		if requirements.beneficiary_lei:
			payload["bene_lei"] = beneficiary_lei
		client = OpenClient()
		body = client.parse(client.post(SUBMIT_PATH, payload, batch_id=payout.merchant_transfer_batch_id))
		return _to_transfer_results((body.get("data") or {}).get("payouts"))

	def validate_otp_inputs(self, payout, transaction_token: str | None, beneficiary_lei: str | None) -> None:
		requirements = self.otp_requirements(payout)
		if requirements.transaction_token and not transaction_token:
			frappe.throw(_("ICICI needs the transaction token that arrives with the OTP."))
		if requirements.beneficiary_lei and not LEI_RE.match(beneficiary_lei or ""):
			frappe.throw(
				_("Batches of {0} or more need the 20-character beneficiary LEI.").format(
					fmt_money(LEI_THRESHOLD, currency="INR")
				)
			)

	def get_transfers(self, batch_id: str) -> list[TransferResult]:
		client = OpenClient()
		return _to_transfer_results(
			list(client.pages(STATUS_PATH, "payouts", {"merchant_transfer_batch_id": batch_id}))
		)

	def friendly_error(self, exc: Exception) -> str:
		code = (getattr(exc, "code", None) or "").strip()
		text = str(exc or "").strip()
		if code and text.startswith(code):
			text = text[len(code) :].strip()
		match = PAYOUT_FIELD_ERROR_RE.search(text)
		if match:
			field = _field_label(match.group(2))
			detail = match.group(3).strip().rstrip(".")
			extra = f" ({detail})" if detail else ""
			return _(
				"Line {0}: the beneficiary's {1} is missing or not valid{2}. Correct it on the party's Bank Account or the payout line and try again."
			).format(int(match.group(1)) + 1, field, extra)
		friendly = _friendly_errors().get(code)
		if friendly:
			return friendly
		message = text or _("Open could not process this request.")
		return f"{message} (Ref: {code})" if code else message

	def start_sandbox_linking(self, partner_bank_id: int) -> str:
		client = OpenClient()
		payload = {
			"partner_bank_id": int(partner_bank_id),
			"merchant_redirect_url": get_url("/app/open-bank-account"),
		}
		body = client.parse(client.post(LINKING_PATH, payload))
		return (body.get("data") or {}).get("redirect_url") or ""

	def health_warnings(self) -> list[str]:
		warnings = []
		settings = frappe.get_cached_doc("Open Settings")
		if not self.is_configured():
			warnings.append(_("Open Settings are incomplete."))
		elif settings.environment == "Sandbox" and not sandbox_enabled():
			warnings.append(_("Sandbox keys are set on a site that is not enabled for sandbox use."))
		if (settings.last_connection_status or "").startswith("Failed"):
			warnings.append(_("The last connection test to Open failed."))
		return warnings


def _field_label(fieldname: str) -> str:
	labels = {
		"bank_account_number": _("bank account number"),
		"ifsc": _("IFSC code"),
		"vendor_name": _("beneficiary name"),
		"amount": _("amount"),
		"remarks": _("remarks"),
		"merchant_txn_ref_id": _("payment reference"),
	}
	return labels.get(fieldname, fieldname.replace("_", " "))


def _friendly_errors() -> dict[str, str]:
	return {
		"OPN_CB_FT_002": _(
			"The selected debit account is not recognised by Open. Run Sync Accounts and choose an active account."
		),
		"OPN_CB_AL_005": _(
			"Open could not identify your account. Check the keys in Open Settings and run Test Connection."
		),
		"OPN_CB_FT_003": _(
			"The bank did not confirm this payout straight away. Use Refresh Status to see the latest status."
		),
	}
