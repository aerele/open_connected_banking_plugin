"""Payouts: initiate -> OTP submit -> status polling -> Payment Entry.

Money-movement rules:
- The request only validates and moves the payout to Initiating / Submitting. That state is committed
  with the request; the provider call runs afterwards in a background job.
- A provider call is sent at most once: the job first claims a one-shot token from the cache. A
  duplicate or late job finds no token and does nothing.
- A POST is never retried. A definitive rejection (4xx) returns the payout to its prior state. A
  timeout, 5xx or crash leaves the outcome unknown: the payout goes to Needs Review and the status is
  read back from the provider by batch id.
- The source documents (Purchase Invoice, Expense Claim, Journal Entry) are locked while a payout is
  initiated, so two payouts cannot both commit the same outstanding amount.
- The provider's normalised status decides Paid or Failed. A Payment Entry is created only for Paid
  lines with a bank reference, unless an approver explicitly accepts a missing one.
"""

import hashlib
import hmac
import re

import frappe
from erpnext.accounts.doctype.payment_entry.payment_entry import get_outstanding_on_journal_entry
from erpnext.accounts.party import get_party_account
from frappe import _
from frappe.utils import add_to_date, cint, flt, fmt_money, formatdate, getdate, now_datetime, strip_html
from frappe.utils.password import get_encryption_key

from open_connected_banking_plugin.open_banking.providers import (
	BankingProviderError,
	TransferLine,
	TransferResult,
	get_provider,
)
from open_connected_banking_plugin.open_banking.services.accounts import connected_account
from open_connected_banking_plugin.open_banking.utils import (
	ACTION_NEEDED,
	AMOUNT_TOLERANCE,
	CANCELLED,
	FAILED,
	IN_PROGRESS,
	PAID,
	REVIEW,
	derive_status,
	mask_account_number,
	rollback_after,
	rollback_to,
	sandbox_enabled,
	transaction_lost,
)

DOCTYPE = "Open Payout"
MAKER = "Open Payout Maker"
APPROVER = "Open Payout Approver"
VIEWER = "Open Payout Viewer"
TERMINAL = ("Draft", "Cancelled", "Completed", "Failed", "Partially Completed", "Closed")
IN_FLIGHT = ("Initiating", "Submitting")
SETTLED_STATES = ("Submitted", "Completed", "Partially Completed", "Needs Review", "Closed")
SOURCE_DOCTYPES = ("Purchase Invoice", "Expense Claim", "Journal Entry")
PARTY_TYPES = ("Supplier", "Employee")
CALL_TOKEN_TTL_SECONDS = 600
STALE_CALL_MINUTES = 15
# A payout whose status has not changed for this long goes to Needs Review, so an approver sees it.
# The scheduler keeps checking it for this long again; Refresh Status always works.
POLL_FOR_DAYS = 3
# Wrong OTPs the bank may refuse before the payout must be cancelled and initiated again. Banks lock
# the approval after a few wrong tries; stopping here keeps the approver from reaching that lock.
MAX_OTP_REJECTIONS = 3
# A bank can return a payment after reporting it paid, so settled payouts are checked again for
# this long after the OTP was submitted.
RETURN_WATCH_DAYS = 7
# Open documents no rate limit (review of #5 and #6). The check runs each hour for the first day after
# the OTP, then once a day: about 30 calls to Open per payout instead of 168. A Refresh Status by a
# user counts as the day's check. 23 hours, not 24, so the hourly job's drift does not skip a day.
HOURLY_RECHECK_HOURS = 24
DAILY_RECHECK_HOURS = 23
RECHECKED_STATES = ("Completed", "Partially Completed")
REMARKS_RE = re.compile(r"[^A-Za-z0-9 /-]")


# --------------------------------------------------------------------------- roles


def assert_role(*roles: str) -> None:
	if not set(roles) & set(frappe.get_roles()):
		frappe.throw(
			_("You need one of these roles: {0}").format(", ".join(_(r) for r in roles)),
			frappe.PermissionError,
		)


# ------------------------------------------------------------------ source documents


def hrms_installed() -> bool:
	return "hrms" in frappe.get_installed_apps()


def source_info(doctype: str, name: str) -> dict:
	"""Party and outstanding amount of a payout source document."""
	if doctype not in SOURCE_DOCTYPES:
		frappe.throw(_("{0} cannot be paid through a payout.").format(doctype))
	if doctype == "Expense Claim" and not hrms_installed():
		frappe.throw(_("Expense Claims need the HRMS app, which is not installed on this site."))
	if doctype == "Purchase Invoice":
		doc = frappe.db.get_value(
			doctype,
			name,
			["docstatus", "supplier", "supplier_name", "outstanding_amount", "currency", "company"],
			as_dict=True,
		)
		_must_be_submitted(doctype, name, doc)
		return {
			"party_type": "Supplier",
			"party": doc.supplier,
			"party_name": doc.supplier_name,
			"outstanding": flt(doc.outstanding_amount),
			"currency": doc.currency,
			"company": doc.company,
		}
	if doctype == "Expense Claim":
		doc = frappe.db.get_value(
			doctype,
			name,
			[
				"docstatus",
				"employee",
				"employee_name",
				"approval_status",
				"grand_total",
				"total_amount_reimbursed",
				"company",
			],
			as_dict=True,
		)
		_must_be_submitted(doctype, name, doc)
		if doc.approval_status != "Approved":
			frappe.throw(_("Expense Claim {0} is not approved.").format(name))
		return {
			"party_type": "Employee",
			"party": doc.employee,
			"party_name": doc.employee_name,
			"outstanding": flt(doc.grand_total) - flt(doc.total_amount_reimbursed),
			"currency": None,
			"company": doc.company,
		}
	doc = frappe.db.get_value(doctype, name, ["docstatus", "company"], as_dict=True)
	_must_be_submitted(doctype, name, doc)
	# get_all: the caller checked read access on the Journal Entry; these are its own rows, and only
	# the party is read.
	rows = frappe.get_all(
		"Journal Entry Account",
		filters={
			"parent": name,
			"parenttype": "Journal Entry",
			"party": ["is", "set"],
			"credit_in_account_currency": [">", 0],
		},
		fields=["party_type", "party"],
	)
	parties = {(row.party_type, row.party) for row in rows}
	if len(parties) != 1:
		frappe.throw(_("Journal Entry {0} must credit exactly one Supplier or Employee.").format(name))
	party_type, party = parties.pop()
	if party_type not in PARTY_TYPES:
		frappe.throw(_("Journal Entry {0}: party type {1} cannot be paid out.").format(name, party_type))
	return {
		"party_type": party_type,
		"party": party,
		"party_name": _party_name(party_type, party),
		"outstanding": journal_entry_unpaid(name, party_type, party),
		"currency": None,
		"company": doc.company,
	}


def journal_entry_unpaid(name: str, party_type: str, party: str) -> float:
	"""What the Journal Entry still owes the party: ERPNext's Payment Ledger nets its credit against
	every payment and adjustment booked against it. On a payable account a credit is positive."""
	outstanding = get_outstanding_on_journal_entry(name, party_type, party)[0]
	return max(flt(outstanding), 0.0)


def _must_be_submitted(doctype: str, name: str, doc) -> None:
	if not doc:
		frappe.throw(_("{0} {1} was not found.").format(doctype, name))
	if doc.docstatus != 1:
		frappe.throw(_("{0} {1} must be submitted.").format(doctype, name))


def _party_name(party_type: str, party: str) -> str:
	field = "supplier_name" if party_type == "Supplier" else "employee_name"
	return frappe.db.get_value(party_type, party, field) or party


def party_bank_account(party_type: str, party: str) -> dict:
	"""The party's default ERPNext Bank Account, for prefilling a payout line."""
	if party_type not in PARTY_TYPES:
		frappe.throw(_("Party type must be Supplier or Employee."))
	# get_all: the caller checked read access on the party. A payout maker need not read Bank
	# Account, and only the masked number and the IFSC leave this function.
	rows = frappe.get_all(
		"Bank Account",
		filters={"party_type": party_type, "party": party, "disabled": 0},
		fields=["name", "account_name", "bank_account_no", "branch_code"],
		order_by="is_default desc, modified desc",
		limit=1,
	)
	party_name = _party_name(party_type, party)
	if not rows:
		return {"beneficiary_bank_account": None, "vendor_name": party_name}
	row = rows[0]
	return {
		"beneficiary_bank_account": row.name,
		"vendor_name": row.account_name or party_name,
		"account_number_masked": mask_account_number(row.bank_account_no),
		"ifsc": (row.branch_code or "").upper(),
	}


# ------------------------------------------------------------------------ validation


def validate_draft(doc) -> None:
	"""Checks on every save of a Draft payout."""
	accounts = _set_beneficiary_details(doc)
	invoices = _purchase_invoices(
		{
			line.source_name
			for line in doc.payout_lines
			if line.source_doctype == "Purchase Invoice" and line.source_name and not line.is_bill_payment
		}
	)
	seen, total = set(), 0.0
	bill_groups = set()
	provider = get_provider()
	for line in doc.payout_lines:
		line.vendor_name = (line.vendor_name or "").strip()
		line.open_beneficiary_id = (line.open_beneficiary_id or "").strip()
		line.remarks = (line.remarks or "").strip()
		if line.is_bill_payment:
			if line.bill_group in bill_groups:
				# Each line pays the full total of its group, so a shared group would pay it twice.
				frappe.throw(_("Row {0}: another line already pays this group of bills.").format(line.idx))
			_validate_bill_line(doc, line)
			bill_groups.add(line.bill_group)
		else:
			if not line.source_doctype or not line.source_name:
				frappe.throw(_("Row {0}: choose the source document.").format(line.idx))
			key = (line.source_doctype, line.source_name)
			if key in seen:
				frappe.throw(_("Row {0}: {1} {2} appears twice.").format(line.idx, *key))
			seen.add(key)
			info = source_info(line.source_doctype, line.source_name)
			if line.source_doctype == "Purchase Invoice":
				check_invoice(doc, line, invoices.get(line.source_name))
			if doc.company and info["company"] != doc.company:
				frappe.throw(
					_("Row {0}: {1} {2} belongs to company {3}, not {4}.").format(
						line.idx, line.source_doctype, line.source_name, info["company"], doc.company
					)
				)
			line.party_type, line.party = info["party_type"], info["party"]
		if flt(line.amount) <= 0:
			frappe.throw(_("Row {0}: the amount must be greater than zero.").format(line.idx))
		provider.validate_line_amount(doc.transaction_type, line.idx, flt(line.amount))
		_validate_beneficiary_account(line, accounts.get(line.beneficiary_bank_account))
		total += flt(line.amount)
	doc.set("bills", [bill for bill in doc.get("bills") or [] if bill.bill_group in bill_groups])
	doc.total_amount = total


def _set_beneficiary_details(doc) -> dict:
	names = {line.beneficiary_bank_account for line in doc.payout_lines if line.beneficiary_bank_account}
	accounts = _bank_accounts(names)
	for line in doc.payout_lines:
		account = accounts.get(line.beneficiary_bank_account)
		line.account_number_masked = mask_account_number(account.bank_account_no) if account else ""
		line.ifsc = (account.branch_code or "").upper() if account else ""
		if account and not line.vendor_name:
			line.vendor_name = account.account_name
	return accounts


def _bank_accounts(names) -> dict:
	"""For validation: every account on the lines must be found, whatever the user can read. Each is
	checked to belong to the line's party, and only the masked number is stored."""
	if not names:
		return {}
	rows = frappe.get_all(
		"Bank Account",
		filters={"name": ["in", list(names)]},
		fields=["name", "account_name", "bank_account_no", "branch_code", "party_type", "party", "disabled"],
	)
	return {row.name: row for row in rows}


def _validate_beneficiary_account(line, account) -> None:
	if not line.beneficiary_bank_account:
		return
	if not account or account.disabled:
		frappe.throw(_("Row {0}: the beneficiary Bank Account is missing or disabled.").format(line.idx))
	if (account.party_type, account.party) != (line.party_type, line.party):
		frappe.throw(
			_("Row {0}: Bank Account {1} does not belong to {2} {3}.").format(
				line.idx, line.beneficiary_bank_account, line.party_type, line.party
			)
		)


def _validate_bill_line(doc, line) -> None:
	bills = [
		bill for bill in doc.get("bills") or [] if bill.bill_group and bill.bill_group == line.bill_group
	]
	if not bills:
		frappe.throw(_("Row {0}: select at least one bill with Pay Bills.").format(line.idx))
	all_bills = [bill.reference_name for bill in doc.get("bills") or []]
	direct = {
		other.source_name
		for other in doc.payout_lines
		if other.source_doctype == "Purchase Invoice" and not other.is_bill_payment
	}
	invoices = _purchase_invoices([bill.reference_name for bill in bills])
	suppliers, total = set(), 0.0
	for bill in bills:
		if all_bills.count(bill.reference_name) > 1:
			frappe.throw(_("Row {0}: bill {1} appears more than once.").format(line.idx, bill.reference_name))
		if bill.reference_name in direct:
			frappe.throw(
				_("Row {0}: bill {1} is also on another line.").format(line.idx, bill.reference_name)
			)
		invoice = invoices.get(bill.reference_name)
		check_invoice(doc, line, invoice, bill.reference_name)
		bill.reference_doctype = "Purchase Invoice"
		bill.bill_no, bill.due_date = invoice.bill_no, invoice.due_date
		bill.outstanding = flt(invoice.outstanding_amount)
		allocated = flt(bill.allocated_amount)
		if allocated <= 0:
			frappe.throw(
				_("Row {0}: the amount for {1} must be greater than zero.").format(
					line.idx, bill.reference_name
				)
			)
		if allocated > bill.outstanding + AMOUNT_TOLERANCE:
			frappe.throw(
				_("Row {0}: the amount for {1} ({2}) is more than its outstanding ({3}).").format(
					line.idx, bill.reference_name, fmt_money(allocated), fmt_money(bill.outstanding)
				)
			)
		suppliers.add(invoice.supplier)
		total += allocated
	if len(suppliers) != 1:
		frappe.throw(_("Row {0}: all bills on one line must belong to the same supplier.").format(line.idx))
	line.party_type, line.party = "Supplier", suppliers.pop()
	line.source_doctype, line.source_name = "Purchase Invoice", None
	line.amount = total
	labels = [bill.bill_no or bill.reference_name for bill in bills]
	line.bill_summary = _("{0} bill(s): {1}").format(len(bills), ", ".join(labels))[:140]
	if not line.remarks:
		line.remarks = REMARKS_RE.sub("", "Bills " + " ".join(labels))[:40]


def check_invoice(doc, line, invoice, name: str | None = None) -> None:
	"""Checks for every Purchase Invoice on a payout, on a direct line or as a bill. ERPNext rejects a
	Payment Entry for an invoice on hold, so once the bank paid it the books could not record it."""
	name = name or line.source_name
	if not invoice:
		frappe.throw(_("Row {0}: Purchase Invoice {1} was not found.").format(line.idx, name))
	if invoice.docstatus != 1:
		frappe.throw(_("Row {0}: Purchase Invoice {1} must be submitted.").format(line.idx, name))
	if doc.company and invoice.company != doc.company:
		frappe.throw(_("Row {0}: Purchase Invoice {1} belongs to another company.").format(line.idx, name))
	if doc.currency and invoice.currency != doc.currency:
		frappe.throw(
			_("Row {0}: Purchase Invoice {1} is in {2}; this payout pays in {3}.").format(
				line.idx, name, invoice.currency, doc.currency
			)
		)
	if cint(invoice.on_hold):
		frappe.throw(_("Row {0}: Purchase Invoice {1} is on hold.").format(line.idx, name))


INVOICE_FIELDS = (
	"name",
	"docstatus",
	"supplier",
	"outstanding_amount",
	"bill_no",
	"due_date",
	"currency",
	"company",
	"on_hold",
)


def _purchase_invoices(names) -> dict:
	"""For validation, after check_source_access: hold, currency and company must be read even if a
	user permission hides a field."""
	if not names:
		return {}
	rows = frappe.get_all(
		"Purchase Invoice", filters={"name": ["in", list(names)]}, fields=list(INVOICE_FIELDS)
	)
	return {row.name: row for row in rows}


# ----------------------------------------------------------------- reservations


def _live_lines(source_names: list[str], exclude_payout: str | None, lock: bool = False) -> list:
	"""Lines of other payouts that still hold these source documents."""
	if not source_names:
		return []
	payout = frappe.qb.DocType(DOCTYPE)
	line = frappe.qb.DocType("Open Payout Line")
	query = (
		frappe.qb.from_(line)
		.join(payout)
		.on(payout.name == line.parent)
		.select(
			line.parent,
			line.source_doctype,
			line.source_name,
			line.amount,
			line.status_class,
			line.payment_entry,
		)
		.where(
			(line.parenttype == DOCTYPE)
			& line.source_name.isin(source_names)
			& (line.parent != (exclude_payout or ""))
			& payout.status.notin(["Draft", "Cancelled"])
		)
	)
	return [row for row in _run_reservation_query(query, lock) if _holds_source(row)]


def _live_bills(bill_names: list[str], exclude_payout: str | None, lock: bool = False) -> list:
	"""Bill allocations in other payouts that still hold these invoices."""
	if not bill_names:
		return []
	payout = frappe.qb.DocType(DOCTYPE)
	line = frappe.qb.DocType("Open Payout Line")
	bill = frappe.qb.DocType("Open Payout Bill")
	query = (
		frappe.qb.from_(bill)
		.join(payout)
		.on(payout.name == bill.parent)
		.join(line)
		.on((line.parent == bill.parent) & (line.bill_group == bill.bill_group))
		.select(
			bill.parent, bill.reference_name, bill.allocated_amount, line.status_class, line.payment_entry
		)
		.where(
			(bill.parenttype == DOCTYPE)
			& bill.reference_name.isin(bill_names)
			& (bill.parent != (exclude_payout or ""))
			& payout.status.notin(["Draft", "Cancelled"])
		)
	)
	return [row for row in _run_reservation_query(query, lock) if _holds_source(row)]


def _run_reservation_query(query, lock: bool) -> list:
	"""With `lock`, a locking read. A plain SELECT returns the snapshot taken at the start of the
	transaction, so a payout that another request initiated and committed while this one waited for
	the source locks would be invisible, and both could pay the same document."""
	return (query.for_update() if lock else query).run(as_dict=True)


def _holds_source(row) -> bool:
	status_class = row.status_class or ""
	if status_class in (FAILED, CANCELLED):
		return False
	return not (status_class == PAID and row.payment_entry)


def reserved_amounts(
	invoice_names: list[str], exclude_payout: str | None = None, lock: bool = False
) -> dict[str, float]:
	"""Amount of each Purchase Invoice already committed to other live payouts."""
	reserved = dict.fromkeys(invoice_names, 0.0)
	for row in _live_bills(invoice_names, exclude_payout, lock):
		reserved[row.reference_name] += flt(row.allocated_amount)
	for row in _live_lines(invoice_names, exclude_payout, lock):
		if row.source_doctype == "Purchase Invoice":
			reserved[row.source_name] += flt(row.amount)
	return reserved


LOCKED_FIELDS = {
	"Purchase Invoice": INVOICE_FIELDS,
	"Expense Claim": ("name", "docstatus", "approval_status", "grand_total", "total_amount_reimbursed"),
	"Journal Entry": ("name", "docstatus"),
}


def _lock_sources(doc) -> dict[tuple[str, str], dict]:
	"""Row locks on every source document, taken in name order to avoid deadlocks. Returns the rows as
	the locking read saw them: the latest committed values, not the transaction's snapshot."""
	by_doctype: dict[str, set] = {}
	for line in doc.payout_lines:
		if line.is_bill_payment:
			continue
		by_doctype.setdefault(line.source_doctype, set()).add(line.source_name)
	for bill in doc.get("bills") or []:
		by_doctype.setdefault("Purchase Invoice", set()).add(bill.reference_name)
	locked = {}
	for doctype in sorted(by_doctype):
		table = frappe.qb.DocType(doctype)
		names = sorted(by_doctype[doctype])
		rows = (
			frappe.qb.from_(table)
			.select(*(table[field] for field in LOCKED_FIELDS[doctype]))
			.where(table.name.isin(names))
			.orderby(table.name)
			.for_update()
			.run(as_dict=True)
		)
		locked.update({(doctype, row.name): row for row in rows})
	return locked


def check_source_access(doc, action: str) -> None:
	"""ERPNext and HRMS check that the poster can read each referenced document when a Payment
	Entry is posted. Check it before the bank moves the money, not after."""
	sources = {
		(line.source_doctype, line.source_name) for line in doc.payout_lines if not line.is_bill_payment
	}
	sources |= {("Purchase Invoice", bill.reference_name) for bill in doc.get("bills") or []}
	for doctype, name in sorted(s for s in sources if all(s)):
		if not frappe.has_permission(doctype, "read", name):
			frappe.throw(
				_(
					"You need read access to {0} {1} to {2} this payout. The Payment Entry for it is posted as you."
				).format(_(doctype), name, action),
				frappe.PermissionError,
			)


def _check_available(doc, locked: dict) -> None:
	"""Initiate-time checks on the locked source rows. The Draft was checked when it was saved, but
	an invoice can be put on hold or paid elsewhere after that."""
	invoices = {line.source_name for line in doc.payout_lines if line.source_doctype == "Purchase Invoice"}
	invoices |= {bill.reference_name for bill in doc.get("bills") or []}
	invoices.discard(None)
	reserved = reserved_amounts(sorted(invoices), doc.name, lock=True)
	outstanding = {
		name: flt(row.outstanding_amount)
		for (doctype, name), row in locked.items()
		if doctype == "Purchase Invoice"
	}

	others = {
		(row.source_doctype, row.source_name): row.parent
		for row in _live_lines(
			[line.source_name for line in doc.payout_lines if line.source_name and not line.is_bill_payment],
			doc.name,
			lock=True,
		)
		if row.source_doctype != "Purchase Invoice"
	}
	for line in doc.payout_lines:
		row_label = _("Row {0}").format(line.idx)
		if line.is_bill_payment:
			for bill in doc.get("bills") or []:
				if bill.bill_group != line.bill_group:
					continue
				check_invoice(
					doc, line, locked.get(("Purchase Invoice", bill.reference_name)), bill.reference_name
				)
				available = outstanding.get(bill.reference_name, 0.0) - reserved.get(bill.reference_name, 0.0)
				if flt(bill.allocated_amount) > available + AMOUNT_TOLERANCE:
					frappe.throw(
						_(
							"{0}: bill {1} has only {2} available ({3} outstanding, {4} in other payouts)."
						).format(
							row_label,
							bill.reference_name,
							fmt_money(max(available, 0)),
							fmt_money(outstanding.get(bill.reference_name, 0.0)),
							fmt_money(reserved.get(bill.reference_name, 0.0)),
						)
					)
			continue
		source = locked.get((line.source_doctype, line.source_name))
		if line.source_doctype == "Purchase Invoice":
			check_invoice(doc, line, source)
			available = outstanding.get(line.source_name, 0.0) - reserved.get(line.source_name, 0.0)
		else:
			other = others.get((line.source_doctype, line.source_name))
			if other:
				frappe.throw(
					_("{0}: {1} {2} is already in payout {3}.").format(
						row_label, line.source_doctype, line.source_name, other
					)
				)
			available = _source_unpaid(line, source)
		if available is not None and flt(line.amount) > available + AMOUNT_TOLERANCE:
			frappe.throw(
				_("{0}: the amount {1} is more than the {2} available for {3} {4}.").format(
					row_label,
					fmt_money(line.amount),
					fmt_money(max(available, 0)),
					line.source_doctype,
					line.source_name,
				)
			)


def _source_unpaid(line, source) -> float:
	"""Unpaid amount of an Expense Claim or Journal Entry line, from its locked row."""
	_must_be_submitted(line.source_doctype, line.source_name, source)
	if line.source_doctype == "Expense Claim":
		if source.approval_status != "Approved":
			frappe.throw(_("Expense Claim {0} is not approved.").format(line.source_name))
		return flt(source.grand_total) - flt(source.total_amount_reimbursed)
	return journal_entry_unpaid(line.source_name, line.party_type, line.party)


# --------------------------------------------------------------------- initiate


def _connected_account(doc):
	return connected_account(doc.open_bank_account)


def beneficiary_fingerprint(account_number: str, ifsc: str, beneficiary_id: str) -> str:
	"""Keyed hash of where a line's money goes. A plain hash of an account number is easy to reverse,
	so it is keyed with the site's encryption key."""
	message = "|".join((account_number, ifsc, beneficiary_id)).encode()
	return hmac.new(get_encryption_key().encode(), message, hashlib.sha256).hexdigest()


def _fingerprint(transfer: TransferLine) -> str:
	return beneficiary_fingerprint(transfer.account_number, transfer.ifsc, transfer.open_beneficiary_id)


def pin_beneficiaries(doc, transfers: list[TransferLine]) -> None:
	"""At Initiate, show the approver the account as it is now and remember it, so the send can
	check that the bank gets the same account."""
	accounts = _set_beneficiary_details(doc)
	for line, transfer in zip(doc.payout_lines, transfers, strict=True):
		_validate_beneficiary_account(line, accounts.get(line.beneficiary_bank_account))
		line.beneficiary_fingerprint = _fingerprint(transfer)


def changed_beneficiaries(doc, transfers: list[TransferLine]) -> list[int]:
	"""Rows whose beneficiary account changed after Initiate."""
	return [
		line.idx
		for line, transfer in zip(doc.payout_lines, transfers, strict=True)
		if not hmac.compare_digest(line.beneficiary_fingerprint or "", _fingerprint(transfer))
	]


def build_transfer_lines(doc) -> list[TransferLine]:
	accounts = _bank_accounts(
		{line.beneficiary_bank_account for line in doc.payout_lines if line.beneficiary_bank_account}
	)
	lines = []
	for line in doc.payout_lines:
		account = accounts.get(line.beneficiary_bank_account)
		lines.append(
			TransferLine(
				merchant_txn_ref_id=line.merchant_txn_ref_id or "",
				amount=flt(line.amount),
				beneficiary_name=line.vendor_name or "",
				account_number=((account.bank_account_no if account else "") or "").strip(),
				ifsc=((account.branch_code if account else "") or "").strip().upper(),
				open_beneficiary_id=line.open_beneficiary_id or "",
				remarks=line.remarks or "",
			)
		)
	return lines


def _validate_for_initiate(doc, account, provider) -> list[TransferLine]:
	if not doc.payout_lines:
		frappe.throw(_("Add at least one payout line."))
	environment = provider.get_environment()
	if doc.environment and doc.environment != environment:
		frappe.throw(
			_("This payout was created for {0}, but {1} is now set to {2}. Create a new payout.").format(
				doc.environment, provider.name, environment
			)
		)
	if (account.status or "").strip().lower() != "active" or not account.is_active_in_open:
		frappe.throw(_("The debit account is not active at {0}.").format(provider.name))
	if not account.erp_bank_account:
		frappe.throw(
			_(
				"Link the debit account to an ERPNext Bank Account first. The Payment Entry is posted through it."
			),
			title=_("Bank Account Not Linked"),
		)
	for line in doc.payout_lines:
		if not line.beneficiary_bank_account and not line.open_beneficiary_id:
			frappe.throw(_("Row {0}: choose the beneficiary's Bank Account.").format(line.idx))
	transfers = build_transfer_lines(doc)
	provider.validate_payout(doc, account, transfers)
	return transfers


def initiate(doc) -> dict:
	assert_role(MAKER)
	doc.check_permission("write")
	if doc.status != "Draft":
		frappe.throw(_("Only a Draft payout can be initiated."))
	account = _connected_account(doc)
	provider = get_provider()
	transfers = _validate_for_initiate(doc, account, provider)
	check_source_access(doc, _("initiate"))
	try:
		_check_available(doc, _lock_sources(doc))
	except frappe.QueryDeadlockError:
		# Another request changed a payout or source document for these documents after this one
		# started. MariaDB 11.6+ (innodb_snapshot_isolation) reports that from the locking read
		# instead of returning the newer row. Nothing was sent; a retry sees the committed state.
		frappe.throw(
			_(
				"Another payout for the same documents was saved at the same moment. Reload this payout and initiate it again."
			),
			title=_("Try Again"),
		)
	pin_beneficiaries(doc, transfers)

	prefix_allowed = sandbox_enabled() and provider.get_environment() == "Sandbox"
	doc.merchant_transfer_batch_id = f"{doc.name}-{frappe.generate_hash(length=8)}"
	for idx, line in enumerate(doc.payout_lines, start=1):
		prefix = (line.test_prefix or "") if prefix_allowed else ""
		line.merchant_txn_ref_id = f"{prefix}{doc.name}-{idx}-{frappe.generate_hash(length=6)}"
		_clear_line_result(line)
	doc.status = "Initiating"
	# The Payment Entry posts through this account even if the Open Bank Account is relinked later.
	doc.erp_bank_account = account.erp_bank_account
	doc.initiated_by, doc.initiated_at = frappe.session.user, now_datetime()
	doc.request_sent_at = None
	doc.error_message = None
	save_internal(doc)
	_set_call_token(doc.name, "initiate", {})
	frappe.enqueue(
		run_initiate,
		queue="short",
		job_id=f"open_payout_initiate::{doc.name}",
		deduplicate=True,
		enqueue_after_commit=True,
		name=doc.name,
	)
	return {"status": doc.status, "message": _("Sending the payout to {0}.").format(provider.name)}


def run_initiate(name: str) -> None:
	if _claim_call_token(name, "initiate") is None:
		_token_missing(name, "Initiating")
		return
	doc = frappe.get_doc(DOCTYPE, name, for_update=True)
	if doc.status != "Initiating":
		return
	account = _connected_account(doc)
	provider = get_provider()
	transfers = build_transfer_lines(doc)
	if changed := changed_beneficiaries(doc, transfers):
		_return_to_draft(
			doc,
			_(
				"The beneficiary account of row(s) {0} changed after the payout was initiated. Nothing was sent to the bank. Check the rows and initiate again."
			).format(", ".join(str(idx) for idx in changed)),
		)
		return
	doc.request_sent_at = now_datetime()
	try:
		results = provider.initiate_transfer(account, doc, doc.merchant_transfer_batch_id, transfers)
	except Exception as exc:
		_after_failed_call(doc, provider, exc, back_to="Draft")
		return
	apply_results(doc, results)
	doc.status = derive_status([line.status_class for line in doc.payout_lines], "initiated")
	doc.last_checked_at = now_datetime()
	save_internal(doc)
	_notify(
		doc, _("Sent to the bank. Enter the OTP to approve it.") if doc.status == "Awaiting OTP" else None
	)


# ----------------------------------------------------------------------- submit


def submit_otp(
	doc, otp: str, transaction_token: str | None = None, beneficiary_lei: str | None = None
) -> dict:
	assert_role(APPROVER)
	doc.check_permission("write")
	otp = (otp or "").strip()
	transaction_token = (transaction_token or "").strip() or None
	beneficiary_lei = (beneficiary_lei or "").strip().upper() or None
	if not otp:
		frappe.throw(_("Enter the OTP."))
	if doc.status != "Awaiting OTP":
		frappe.throw(_("This payout is not waiting for an OTP."))
	if frappe.session.user == doc.initiated_by:
		frappe.throw(_("The person who initiated a payout cannot approve it."), frappe.PermissionError)
	if cint(doc.otp_rejections) >= MAX_OTP_REJECTIONS:
		frappe.throw(
			_("The bank refused the OTP {0} times. Cancel this payout and initiate it again.").format(
				doc.otp_rejections
			),
			title=_("Too Many Tries"),
		)
	check_source_access(doc, _("approve"))
	provider = get_provider()
	provider.validate_otp_inputs(doc, transaction_token, beneficiary_lei)

	doc.status = "Submitting"
	doc.submitted_by, doc.submitted_at = frappe.session.user, now_datetime()
	doc.error_message = None
	save_internal(doc)
	_set_call_token(
		doc.name,
		"submit",
		{"otp": otp, "transaction_token": transaction_token, "beneficiary_lei": beneficiary_lei},
	)
	frappe.enqueue(
		run_submit,
		queue="short",
		job_id=f"open_payout_submit::{doc.name}",
		deduplicate=True,
		enqueue_after_commit=True,
		name=doc.name,
	)
	return {"status": doc.status, "message": _("Submitting the approval to the bank.")}


def run_submit(name: str) -> None:
	secrets = _claim_call_token(name, "submit")
	if secrets is None:
		_token_missing(name, "Submitting")
		return
	doc = frappe.get_doc(DOCTYPE, name, for_update=True)
	if doc.status != "Submitting":
		return
	account = _connected_account(doc)
	provider = get_provider()
	try:
		results = provider.submit_transfer(
			account,
			doc,
			secrets["otp"],
			transaction_token=secrets.get("transaction_token"),
			beneficiary_lei=secrets.get("beneficiary_lei"),
		)
	except Exception as exc:
		_after_failed_call(doc, provider, exc, back_to="Awaiting OTP")
		return
	apply_results(doc, results)
	set_status(doc, "submitted")
	if doc.status == "Awaiting OTP":
		# The bank refused this OTP in the line statuses. Counted here, not in set_status, which every
		# refresh calls. A refusal sent as an HTTP error is counted in _after_failed_call.
		doc.otp_rejections = cint(doc.otp_rejections) + 1
	doc.last_checked_at = now_datetime()
	save_internal(doc)
	if doc.status == "Awaiting OTP":
		_notify(doc, doc.error_message, failed=True)
		return
	created = process_paid_lines(doc)
	_notify(doc, None, payment_entries=created)


# ------------------------------------------------------------------- status poll


def _can_refresh(doc, settled: bool) -> bool:
	if not doc.merchant_transfer_batch_id:
		return False
	return doc.status not in TERMINAL or (settled and doc.status in RECHECKED_STATES)


def refresh_status(doc, settled: bool = False) -> dict:
	"""Read the batch from the bank. With `settled`, a Completed or Partially Completed payout is
	read too, to catch a payment the bank returned after reporting it paid."""
	if not _can_refresh(doc, settled):
		return {"status": doc.status, "created": 0}
	stale = doc.status in IN_FLIGHT
	if stale and doc.name not in stale_payouts():
		# The background call owns the payout until it finishes; reading the batch now would
		# move it to Needs Review and make that call skip.
		return {"status": doc.status, "created": 0, "message": _("The request to Open is still running.")}
	provider = get_provider()
	try:
		results = provider.get_transfers(doc.merchant_transfer_batch_id)
	except BankingProviderError as exc:
		error = provider.friendly_error(exc)
		if stale:
			_mark_unconfirmed(doc.name, error)
		return {"status": doc.status, "created": 0, "error": error}
	doc = frappe.get_doc(DOCTYPE, doc.name, for_update=True)
	if not _can_refresh(doc, settled):
		return {"status": doc.status, "created": 0}
	if doc.status == "Awaiting OTP" or not doc.submitted_at:
		phase = "initiated"
	else:
		phase = "submitted" if doc.status in ("Submitted", *RECHECKED_STATES) else "unknown"
	before = _result_snapshot(doc)
	apply_results(doc, results)
	set_status(doc, phase)
	_flag_returned_payments(doc)
	if _result_snapshot(doc) == before:
		# Nothing changed: skip the save, so polling adds no Version rows.
		doc.db_set("last_checked_at", now_datetime(), update_modified=False)
		return {"status": doc.status, "created": process_paid_lines(doc)}
	doc.last_checked_at = now_datetime()
	save_internal(doc)
	return {"status": doc.status, "created": process_paid_lines(doc)}


def _mark_unconfirmed(name: str, error: str) -> None:
	"""A stuck Initiating or Submitting payout that Open cannot confirm goes to Needs Review, where it
	can be checked again, cancelled if no OTP was sent, or closed by an approver."""
	doc = frappe.get_doc(DOCTYPE, name, for_update=True)
	if doc.status not in IN_FLIGHT:
		return
	doc.status = "Needs Review"
	doc.error_message = _("Open could not confirm this payout: {0}").format(error)[:500]
	save_internal(doc)


def _flag_returned_payments(doc) -> None:
	"""A line that failed after its Payment Entry was posted was returned by the bank. The books
	still show it paid, so the payout needs review until someone cancels that Payment Entry."""
	returned = [line for line in doc.payout_lines if line.payment_entry and line.status_class == FAILED]
	if not returned:
		return
	for line in returned:
		line.error_message = _(
			"The bank returned this payment ({0}) after it was paid. Payment Entry {1} still records it: cancel it if the money came back."
		).format(line.status, line.payment_entry)[:500]
	doc.status = "Needs Review"
	doc.error_message = _("The bank returned row(s) {0} after paying them.").format(
		", ".join(str(line.idx) for line in returned)
	)


def set_status(doc, phase: str) -> None:
	"""Payout status from its lines. If the bank turned down the OTP on every line (invalid_otp,
	token_expired), nothing was approved: the payout goes back to Awaiting OTP, so the approver can
	enter it again or cancel the payout."""
	live = [line for line in doc.payout_lines if line.status_class != CANCELLED]
	if phase != "initiated" and live and all(line.status_class == ACTION_NEEDED for line in live):
		doc.status = "Awaiting OTP"
		doc.submitted_by, doc.submitted_at = None, None
		statuses = ", ".join(sorted({line.status or "" for line in live} - {""}))
		doc.error_message = _(
			"The bank did not accept the OTP ({0}). Enter the OTP again, or cancel the payout."
		).format(statuses)
		return
	doc.status = derive_status([line.status_class for line in doc.payout_lines], phase)


def _result_snapshot(doc) -> tuple:
	return (
		doc.status,
		tuple(
			(
				line.status,
				line.status_class,
				line.bank_status_code,
				line.bank_txn_ref_id,
				line.open_txn_id,
				line.error_message,
			)
			for line in doc.payout_lines
		),
	)


def stale_payouts(changed_since=None) -> list[str]:
	"""In-flight payouts whose provider call should have finished long ago."""
	cutoff = add_to_date(now_datetime(), minutes=-STALE_CALL_MINUTES)
	modified = ["between", [changed_since, cutoff]] if changed_since else ["<", cutoff]
	# get_all: the scheduler and the status check need every stuck payout, not those a user can read.
	return frappe.get_all(
		DOCTYPE,
		filters={"status": ["in", list(IN_FLIGHT)], "modified": modified},
		pluck="name",
	)


def poll_in_flight() -> None:
	"""Check open payouts with the bank. A payout whose status has not changed for POLL_FOR_DAYS goes
	to Needs Review first: polling it every five minutes for ever would not settle it, and stopping
	without a sign would leave a later bank result unread."""
	since = add_to_date(now_datetime(), days=-POLL_FOR_DAYS)
	_flag_quiet_payouts(since)
	# get_all here and below: scheduler jobs, which run for every payout.
	names = frappe.get_all(
		DOCTYPE,
		filters={
			"status": ["in", ["Submitted", "Needs Review"]],
			"merchant_transfer_batch_id": ["is", "set"],
			"modified": [">=", since],
		},
		pluck="name",
	)
	for name in [*names, *stale_payouts(since)]:
		enqueue_refresh(name)


def recheck_settled() -> None:
	"""Check recently settled payouts again, for payments the bank returned: each hour in the first
	day after the OTP, then once a day until RETURN_WATCH_DAYS."""
	now = now_datetime()
	# get_all: the scheduler runs as Administrator; each payout is read by its own job.
	names = frappe.get_all(
		DOCTYPE,
		filters={
			"status": ["in", list(RECHECKED_STATES)],
			"merchant_transfer_batch_id": ["is", "set"],
			"submitted_at": [">=", add_to_date(now, days=-RETURN_WATCH_DAYS)],
		},
		or_filters=[
			["submitted_at", ">=", add_to_date(now, hours=-HOURLY_RECHECK_HOURS)],
			["last_checked_at", "is", "not set"],
			["last_checked_at", "<=", add_to_date(now, hours=-DAILY_RECHECK_HOURS)],
		],
		pluck="name",
	)
	for name in names:
		enqueue_refresh(name, settled=True)


def enqueue_refresh(name: str, settled: bool = False, user: str | None = None) -> None:
	"""One job per payout: each one commits on its own and holds only its own payout's locks, so a
	slow bank call or a timeout does not undo the Payment Entries of other payouts. `user` is told if
	the check fails (the list's Refresh Status); the scheduler passes none."""
	frappe.enqueue(
		refresh_job,
		queue="short",
		job_id=f"open_payout_refresh::{name}",
		deduplicate=True,
		name=name,
		settled=settled,
		user=user,
	)


def refresh_job(name: str, settled: bool = False, user: str | None = None) -> None:
	try:
		frappe.db.savepoint("payout_refresh")
		error = refresh_status(frappe.get_doc(DOCTYPE, name), settled=settled).get("error")
	except Exception as exc:
		# After a deadlock the database has already undone the job; the next check tries again.
		rollback_after(exc, "payout_refresh")
		frappe.log_error(title=_("Payout status check failed: {0}").format(name))
		error = strip_html(str(exc))[:500] or type(exc).__name__
	if error and user:
		frappe.publish_realtime(
			"open_payout_refresh_failed",
			{"name": name, "error": _("Could not check {0} with Open: {1}").format(name, error)},
			user=user,
		)


def _flag_quiet_payouts(since) -> None:
	"""Submitted or in-flight payouts with no change since `since` go to Needs Review. The save sets
	`modified`, so the poll below checks them again, now and for another POLL_FOR_DAYS."""
	names = frappe.get_all(
		DOCTYPE,
		filters={
			"status": ["in", ["Submitted", *IN_FLIGHT]],
			"merchant_transfer_batch_id": ["is", "set"],
			"modified": ["<", since],
		},
		pluck="name",
	)
	message = _(
		"The bank status has not changed for {0} days. Refresh the status. If it does not settle, confirm the result with the bank and close the payout."
	).format(POLL_FOR_DAYS)
	for name in names:
		try:
			frappe.db.savepoint("payout_quiet")
			doc = frappe.get_doc(DOCTYPE, name, for_update=True)
			if doc.status not in ("Submitted", *IN_FLIGHT):
				continue
			doc.status = "Needs Review"
			doc.error_message = message
			save_internal(doc)
			_notify(doc, message, failed=True)
		except Exception as exc:
			rollback_to(exc, "payout_quiet")
			frappe.log_error(title=_("Payout status poll failed: {0}").format(name))


# --------------------------------------------------------------------- results


def _clear_line_result(line) -> None:
	for field in (
		"status",
		"bank_status_code",
		"status_class",
		"bank_txn_ref_id",
		"open_txn_id",
		"error_message",
	):
		line.set(field, None)


def apply_results(doc, results: list[TransferResult]) -> None:
	by_ref = {line.merchant_txn_ref_id: line for line in doc.payout_lines if line.merchant_txn_ref_id}
	seen = set()
	for result in results:
		line = by_ref.get(result.merchant_txn_ref_id)
		if not line:
			continue
		seen.add(line.name)
		line.status = result.provider_status
		line.status_class = result.status_class
		line.bank_status_code = result.bank_status_code
		if result.open_txn_id:
			line.open_txn_id = result.open_txn_id
		if result.utr:
			line.bank_txn_ref_id = result.utr
		line.error_message = result.error
	for line in doc.payout_lines:
		if line.merchant_txn_ref_id and line.name not in seen and line.status_class != CANCELLED:
			line.status_class = REVIEW
			line.error_message = _("Open did not return this payout line.")


def _after_failed_call(doc, provider, exc: Exception, back_to: str) -> None:
	definitive = isinstance(exc, BankingProviderError) and exc.definitive
	if not isinstance(exc, BankingProviderError):
		frappe.log_error(title=_("Payout {0}: the call to Open failed").format(doc.name))
	doc.error_message = (
		provider.friendly_error(exc) if isinstance(exc, BankingProviderError) else str(exc)[:500]
	)
	if definitive:
		doc.status = back_to
		if back_to == "Draft":
			_reset_to_draft(doc)
		else:
			doc.submitted_by, doc.submitted_at = None, None
			if provider.is_otp_refusal(exc):
				# Open refuses a wrong OTP with an HTTP error (422, OPN_CB_FT_017), not a line status.
				doc.otp_rejections = cint(doc.otp_rejections) + 1
	else:
		doc.status = "Needs Review"
	save_internal(doc)
	_notify(doc, doc.error_message, failed=True)


def _reset_to_draft(doc) -> None:
	doc.status = "Draft"
	doc.merchant_transfer_batch_id = None
	doc.erp_bank_account = None
	doc.request_sent_at = None
	doc.otp_rejections = 0
	for line in doc.payout_lines:
		line.merchant_txn_ref_id = None
		line.beneficiary_fingerprint = None
		_clear_line_result(line)


def _return_to_draft(doc, message: str) -> None:
	"""Nothing was sent to the bank. The save to Draft runs the Draft checks; if one of them fails
	too (say the invoice was also put on hold), the payout goes to Needs Review with both reasons,
	so it is not left in Initiating. It still holds its documents until it is cancelled or closed."""
	_reset_to_draft(doc)
	doc.error_message = message
	try:
		frappe.db.savepoint("payout_to_draft")
		save_internal(doc)
	except frappe.ValidationError as exc:
		frappe.db.rollback(save_point="payout_to_draft")
		frappe.clear_last_message()
		message = f"{message}\n{strip_html(str(exc))}"
		doc.reload()  # the failed save already moved `modified` on the document
		_reset_to_draft(doc)
		doc.status = "Needs Review"
		doc.error_message = message
		save_internal(doc)
	_notify(doc, message, failed=True)


# ---------------------------------------------------------------- payment entries


def process_paid_lines(doc, allow_missing_reference: bool = False) -> int:
	"""Create Payment Entries for Paid lines. A failure is stored on its line and never blocks the others."""
	if not doc.submitted_at or doc.status not in SETTLED_STATES:
		return 0
	account = _connected_account(doc)
	created = 0
	before = [(line.payment_entry, line.error_message) for line in doc.payout_lines]
	for line in doc.payout_lines:
		if line.status_class != PAID or line.payment_entry:
			continue
		reference = (line.bank_txn_ref_id or "").strip()
		if not reference and not allow_missing_reference:
			line.error_message = _(
				"Paid, but the bank sent no reference. Review it, then create the Payment Entry."
			)
			continue
		try:
			frappe.db.savepoint("payout_payment_entry")
			line.payment_entry = _make_payment_entry(
				doc, account, line, reference or line.open_txn_id or line.merchant_txn_ref_id
			)
			line.cancelled_payment_entry = None
			line.error_message = None
			created += 1
		except Exception as exc:
			rollback_to(exc, "payout_payment_entry")
			reason = str(exc).strip()
			if not reason:
				# Some errors, such as a bare PermissionError, carry no text.
				frappe.log_error(title=_("Payout {0}: Payment Entry failed").format(doc.name))
				reason = _("{0}. Details are in the Error Log.").format(type(exc).__name__)
			line.error_message = _("Payment Entry failed: {0}").format(reason)[:500]
	if before != [(line.payment_entry, line.error_message) for line in doc.payout_lines]:
		save_internal(doc)
	return created


def transfer_date(doc):
	"""The date the money left the account, for the Payment Entry. Open's transfer status has no date,
	so it is the day the OTP was submitted: the bank pays from then, and NEFT, RTGS and IMPS settle the
	same working day. A Payment Entry made days later (a re-check, or Create Payment Entries) must not
	carry the later date. If ERPNext refuses this date, _make_payment_entry posts today instead."""
	return getdate(doc.submitted_at) if doc.submitted_at else getdate()


def _make_payment_entry(doc, account, line, reference_no: str) -> str:
	transferred = transfer_date(doc)
	entry = _new_payment_entry(doc, account, line, reference_no, transferred)
	if transferred == getdate():
		_post(entry)
		return entry.name
	frappe.db.savepoint("payment_entry_date")
	try:
		_post(entry)
	except frappe.ValidationError as exc:
		if transaction_lost(exc):
			raise
		# ERPNext refused the transfer date: it is in a closed accounting period, before the frozen
		# date, or the like. Post it today and keep the transfer date in the remarks; if today is
		# refused too, that error is a real one and goes to the line.
		frappe.db.rollback(save_point="payment_entry_date")
		frappe.clear_last_message()
		entry = _new_payment_entry(doc, account, line, reference_no, getdate())
		entry.custom_remarks = 1
		entry.remarks = _(
			"Paid by the bank on {0} (reference {1}). Posted on {2}, because ERPNext refused {0}: {3}"
		).format(formatdate(transferred), reference_no, formatdate(getdate()), strip_html(str(exc)))[:1000]
		_post(entry)
	return entry.name


def _post(entry) -> None:
	# The bank has already moved the money. The approver's payout role governs this posting, not
	# their Payment Entry rights, so the voucher is posted without a permission check.
	entry.flags.ignore_permissions = True
	entry.insert()
	entry.submit()


def _new_payment_entry(doc, account, line, reference_no: str, posting_date):
	bank_account = frappe.get_cached_doc("Bank Account", doc.erp_bank_account or account.erp_bank_account)
	if not bank_account.account:
		frappe.throw(_("ERPNext Bank Account {0} has no GL account.").format(bank_account.name))
	amount = flt(line.amount)
	entry = frappe.new_doc("Payment Entry")
	entry.payment_type = "Pay"
	entry.company = bank_account.company
	entry.posting_date = posting_date
	entry.party_type, entry.party = line.party_type, line.party
	entry.bank_account = bank_account.name
	entry.paid_from = bank_account.account
	entry.paid_to = _party_account(doc, line, bank_account.company)
	entry.paid_amount = entry.received_amount = amount
	entry.reference_no = reference_no
	entry.reference_date = entry.posting_date
	if line.is_bill_payment:
		bills = [bill for bill in doc.bills if bill.bill_group == line.bill_group]
		outstanding = {
			name: flt(row.outstanding_amount)
			for name, row in _purchase_invoices([b.reference_name for b in bills]).items()
		}
		for bill in bills:
			if flt(bill.allocated_amount) > outstanding.get(bill.reference_name, 0.0) + AMOUNT_TOLERANCE:
				frappe.throw(
					_(
						"Bill {0} now has only {1} outstanding, but {2} was paid at the bank for it. Adjust it or record the payment manually."
					).format(
						bill.reference_name,
						fmt_money(outstanding.get(bill.reference_name, 0.0)),
						fmt_money(bill.allocated_amount),
					)
				)
			entry.append(
				"references",
				{
					"reference_doctype": "Purchase Invoice",
					"reference_name": bill.reference_name,
					"allocated_amount": flt(bill.allocated_amount),
				},
			)
	else:
		entry.append(
			"references",
			{
				"reference_doctype": line.source_doctype,
				"reference_name": line.source_name,
				"allocated_amount": amount,
			},
		)
	return entry


def _party_account(doc, line, company: str) -> str:
	"""The payable account the source documents were booked to. ERPNext rejects a Payment Entry
	whose party account differs from its references', so the party default is only a fallback."""
	if line.is_bill_payment:
		names = [bill.reference_name for bill in doc.bills if bill.bill_group == line.bill_group]
		# get_all here and below: the poster's read access was checked (check_source_access).
		accounts = set(frappe.get_all("Purchase Invoice", filters={"name": ["in", names]}, pluck="credit_to"))
	elif line.source_doctype == "Purchase Invoice":
		accounts = {frappe.db.get_value("Purchase Invoice", line.source_name, "credit_to")}
	elif line.source_doctype == "Expense Claim":
		accounts = {frappe.db.get_value("Expense Claim", line.source_name, "payable_account")}
	else:
		accounts = set(
			frappe.get_all(
				"Journal Entry Account",
				filters={
					"parent": line.source_name,
					"parenttype": "Journal Entry",
					"party_type": line.party_type,
					"party": line.party,
					"credit_in_account_currency": [">", 0],
				},
				pluck="account",
			)
		)
	accounts.discard(None)
	if len(accounts) > 1:
		frappe.throw(
			_(
				"Row {0}: the bills are booked to different payable accounts ({1}). Pay them in separate lines."
			).format(line.idx, ", ".join(sorted(accounts)))
		)
	return accounts.pop() if accounts else get_party_account(line.party_type, line.party, company)


# -------------------------------------------------------------------- cancel


def cancel(doc) -> dict:
	assert_role(MAKER, APPROVER)
	doc.check_permission("write")
	if not can_cancel(doc):
		frappe.throw(_("Only a payout whose OTP was never submitted can be cancelled."))
	for line in doc.payout_lines:
		if line.merchant_txn_ref_id:
			line.status_class = CANCELLED
	doc.status = "Cancelled"
	save_internal(doc)
	return {"status": doc.status, "message": _("Cancelled. The bank OTP for this batch will lapse.")}


def can_cancel(doc) -> bool:
	"""Without a submitted OTP the bank cannot move the money, so the batch can be dropped."""
	if doc.status in ("Draft", "Awaiting OTP"):
		return True
	return doc.status == "Needs Review" and not doc.submitted_at


def close(doc, reason: str) -> dict:
	"""An approver closes a payout that cannot settle by itself, after confirming with the bank which
	lines were not paid. Those lines release their source documents; Paid lines keep them."""
	assert_role(APPROVER)
	doc.check_permission("write")
	reason = (reason or "").strip()
	if not reason:
		frappe.throw(_("Give the reason for closing the payout."))
	if doc.status != "Needs Review":
		frappe.throw(_("Only a payout in Needs Review can be closed."))
	if frappe.session.user == doc.initiated_by:
		frappe.throw(_("The person who initiated a payout cannot close it."), frappe.PermissionError)
	processing = [line.idx for line in doc.payout_lines if line.status_class == IN_PROGRESS]
	if processing:
		frappe.throw(
			_("The bank is still processing row(s) {0}. Refresh the status, or wait for the result.").format(
				", ".join(str(idx) for idx in processing)
			)
		)
	# A bank reference (UTR) means the bank may have paid the line. Closing would release its
	# document, and Closed is final, so a later success would not be read.
	with_reference = [
		line.idx
		for line in doc.payout_lines
		if line.status_class not in (PAID, FAILED, CANCELLED) and line.bank_txn_ref_id
	]
	if with_reference:
		frappe.throw(
			_(
				"Row(s) {0} have a bank reference (UTR), so the bank may have paid them. Refresh the status, or confirm the result with the bank."
			).format(", ".join(str(idx) for idx in with_reference))
		)
	for line in doc.payout_lines:
		if line.status_class not in (PAID, FAILED, CANCELLED):
			line.status_class = CANCELLED
			line.error_message = _("Closed as not paid: {0}").format(reason)[:500]
	doc.status = "Closed"
	doc.closed_by, doc.closed_at, doc.close_reason = frappe.session.user, now_datetime(), reason
	save_internal(doc)
	created = process_paid_lines(doc)
	return {"status": doc.status, "created": created, "message": _("The payout is closed.")}


# ---------------------------------------------------------- Payment Entry events


def on_payment_entry_cancel(entry, method=None) -> None:
	"""The bank paid the line, so cancelling its Payment Entry must not free the source document for
	another payout. The line keeps holding it until a Payment Entry is posted for it again. A line
	the bank returned is freed: the money came back."""
	# get_all, not get_list: whoever cancels the Payment Entry may not be able to read the payout,
	# but the line must always lose the cancelled entry, or the invoice would look paid.
	rows = frappe.get_all(
		"Open Payout Line",
		filters={"parenttype": DOCTYPE, "payment_entry": entry.name},
		fields=["name", "parent", "status_class"],
	)
	if not rows:
		return
	paid_message = _(
		"Payment Entry {0} was cancelled, but the bank paid this line. Create the Payment Entry again or amend the cancelled one."
	).format(entry.name)
	returned_message = _("Payment Entry {0} was cancelled after the bank returned the payment.").format(
		entry.name
	)
	line = frappe.qb.DocType("Open Payout Line")
	for row in rows:
		paid = row.status_class == PAID
		frappe.qb.update(line).set(line.payment_entry, None).set(
			line.cancelled_payment_entry, entry.name if paid else None
		).set(line.error_message, paid_message if paid else returned_message).where(
			line.name == row.name
		).run()
	for parent in sorted({row.parent for row in rows}):
		frappe.get_doc(DOCTYPE, parent).add_comment(
			"Info", _("Payment Entry {0} was cancelled.").format(entry.name)
		)


def on_payment_entry_submit(entry, method=None) -> None:
	"""An amendment of a cancelled payout Payment Entry takes its place on the line, but only when it
	pays the same party the same amount. Otherwise the line keeps the cancelled entry and a message."""
	if not entry.amended_from:
		return
	# get_all for the same reason as in on_payment_entry_cancel.
	lines = frappe.get_all(
		"Open Payout Line",
		filters={
			"parenttype": DOCTYPE,
			"cancelled_payment_entry": entry.amended_from,
			"payment_entry": ["is", "not set"],
		},
		fields=["name", "parent", "party_type", "party", "amount"],
	)
	table = frappe.qb.DocType("Open Payout Line")
	for line in lines:
		same_party = (entry.party_type, entry.party) == (line.party_type, line.party)
		if same_party and abs(flt(entry.paid_amount) - flt(line.amount)) <= AMOUNT_TOLERANCE:
			frappe.qb.update(table).set(table.payment_entry, entry.name).set(
				table.cancelled_payment_entry, None
			).set(table.error_message, None).where(table.name == line.name).run()
			continue
		message = _(
			"Payment Entry {0} amends {1}, but it does not pay {2} {3}. It is not linked to this line. Create a Payment Entry for the line, or amend {1} again with the line's party and amount."
		).format(entry.name, entry.amended_from, line.party, fmt_money(line.amount))
		frappe.qb.update(table).set(table.error_message, message).where(table.name == line.name).run()
		frappe.get_doc(DOCTYPE, line.parent).add_comment("Info", message)


# -------------------------------------------------------------------- helpers


def save_internal(doc) -> None:
	"""Save a state change made by the payout flow, which the form does not allow users to make."""
	doc.flags.payout_flow_update = True
	doc.save()
	doc.flags.payout_flow_update = False


def _call_token_key(name: str, action: str) -> str:
	return f"open_payout_call::{action}::{name}"


def _set_call_token(name: str, action: str, payload: dict) -> None:
	frappe.cache.set_value(_call_token_key(name, action), payload, expires_in_sec=CALL_TOKEN_TTL_SECONDS)


def _claim_call_token(name: str, action: str) -> dict | None:
	"""The payload of the one-shot token, or None if another job already claimed it or it expired."""
	key = _call_token_key(name, action)
	payload = frappe.cache.get_value(key)
	if payload is None:
		return None
	if not frappe.cache.delete(frappe.cache.make_key(key)):
		return None
	frappe.cache.delete_value(key)
	return payload


def _token_missing(name: str, status: str) -> None:
	"""The job's one-shot token is gone: it expired (CALL_TOKEN_TTL_SECONDS) or Redis dropped it before
	the job ran. The payout is locked first, so if another run of the job moved it on there is nothing
	to do. Otherwise the payout leaves Initiating or Submitting now, where no user can act, instead of
	waiting there until the scheduler gives up on it.

	- Initiating goes to Needs Review: Open may have the batch from an earlier attempt, so a refresh
	  must check before the payout can be cancelled.
	- Submitting goes back to Awaiting OTP: the token held the OTP, so it was never sent. Only
	  submit_otp, from Awaiting OTP, queues this job, so no other run sent it. Needs Review would keep
	  submitted_at, and with the batch waiting for the OTP at Open (otp_initiated, in progress) the
	  payout could then be neither cancelled, closed nor approved."""
	doc = frappe.get_doc(DOCTYPE, name, for_update=True)
	if doc.status != status:
		return
	if status == "Initiating":
		doc.status = "Needs Review"
		doc.error_message = _(
			"The request to send this payout to Open expired before it ran. Refresh the status to see if Open has the batch; if not, cancel the payout and initiate it again."
		)
	else:
		doc.status = "Awaiting OTP"
		doc.submitted_by, doc.submitted_at = None, None
		doc.error_message = _(
			"The request to send the OTP to Open expired before it ran, so the OTP was not sent. Enter the OTP again, or cancel the payout."
		)
	save_internal(doc)
	_notify(doc, doc.error_message, failed=True)


def _notify(doc, message: str | None, failed: bool = False, payment_entries: int | None = None) -> None:
	"""Tell the open forms that the background call finished. `payment_entries` is set after the OTP
	submit, which makes the form show the Transfer Result dialog."""
	data = {"name": doc.name, "status": doc.status, "message": message, "failed": failed}
	if payment_entries is not None:
		data.update({"show_result": True, "payment_entries": payment_entries})
	for user in {doc.initiated_by, doc.submitted_by} - {None}:
		frappe.publish_realtime("open_payout_update", data, user=user, after_commit=True)
