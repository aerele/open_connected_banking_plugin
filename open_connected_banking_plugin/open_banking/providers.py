"""The contract between the payout, statement and account services and the bank API.

`OpenProvider` is the only implementation. The services talk to it only through this contract
and the dataclasses below, which keeps the HTTP details out of them and lets tests use a fake.
"""

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, datetime

import frappe
from frappe import _

# Replies that show the provider refused the request, so it was certainly not processed. Any other
# reply (408 timeout, 409 conflict, 429 rate limit, 5xx, ...) does not prove that.
NOT_PROCESSED_STATUSES = frozenset({400, 401, 403, 404, 422})


class BankingProviderError(frappe.ValidationError):
	def __init__(self, message: str, code: str | None = None, http_status: int | None = None):
		super().__init__(message)
		self.code = code
		self.http_status = http_status

	@property
	def definitive(self) -> bool:
		"""True when the provider rejected the request, so it was certainly not processed."""
		return self.http_status in NOT_PROCESSED_STATUSES


class StatementNotReady(BankingProviderError):
	"""The bank is still preparing an asynchronous statement."""


class StatementRequestUnknown(BankingProviderError):
	"""The provider does not know the asynchronous statement request."""


@dataclass
class ProviderAccount:
	open_bank_account_id: str
	account_name: str = ""
	account_number_masked: str = ""
	ifsc: str = ""
	bank_label: str = ""
	partner_bank_id: int | None = None
	identifier: str = ""
	status: str = ""
	is_sandbox: bool = False
	redirect_url: str = ""
	balance: float | None = None
	balance_refreshed_at: datetime | None = None


@dataclass
class StatementLine:
	transaction_id: str
	transaction_date: date | None
	direction: str
	amount: float
	running_balance: float = 0.0
	remarks: str = ""
	bank_reference: str = ""


@dataclass
class StatementResponse:
	mode: str
	request_id: str | None = None
	lines: list[StatementLine] | None = None
	errors: list[str] = field(default_factory=list)


@dataclass
class TransferLine:
	merchant_txn_ref_id: str
	amount: float
	beneficiary_name: str = ""
	account_number: str = ""
	ifsc: str = ""
	open_beneficiary_id: str = ""
	remarks: str = ""


@dataclass
class TransferResult:
	merchant_txn_ref_id: str
	provider_status: str
	status_class: str
	bank_status_code: str | None = None
	open_txn_id: str | None = None
	utr: str | None = None
	error: str | None = None


@dataclass
class OtpRequirements:
	transaction_token: bool = False
	beneficiary_lei: bool = False
	extra: dict = field(default_factory=dict)


class BankingProvider:
	name: str = ""
	supported_currencies: frozenset[str] = frozenset()
	max_statement_window_days: int = 29
	max_statement_range_days: int = 366

	def is_configured(self) -> bool:
		raise NotImplementedError

	def scheduled_sync_enabled(self) -> bool:
		"""Whether accounts and balances are synced on a schedule."""
		return False

	def get_environment(self) -> str:
		"""Either "Sandbox" or "Production"."""
		raise NotImplementedError

	def test_connection(self) -> None:
		raise NotImplementedError

	def list_accounts(self) -> Iterable[ProviderAccount]:
		raise NotImplementedError

	def list_balances(self, open_bank_account_id: str | None = None) -> Iterable[tuple[str, float | None]]:
		raise NotImplementedError

	def request_statement(
		self, open_bank_account_id: str, from_date: date, to_date: date
	) -> StatementResponse:
		raise NotImplementedError

	def get_async_statement(self, request_id: str) -> StatementResponse:
		"""Raise StatementNotReady while the bank is still preparing it."""
		raise NotImplementedError

	def validate_payout(self, payout, account, lines: list[TransferLine]) -> None:
		"""Throw when the payout breaks a bank or rail rule of this provider."""

	def is_otp_refusal(self, exc: BankingProviderError) -> bool:
		"""True when the bank answered an OTP submit with an error that says the OTP was wrong."""
		return False

	def validate_line_amount(self, transaction_type: str, idx: int, amount: float) -> None:
		"""Throw when one line's amount is outside the limits of its transfer type. Also runs on every
		Draft save, so the maker learns before Initiate."""

	def otp_requirements(self, payout) -> OtpRequirements:
		return OtpRequirements()

	def validate_otp_inputs(self, payout, transaction_token: str | None, beneficiary_lei: str | None) -> None:
		"""Throw when an input the bank needs alongside the OTP is missing or malformed."""

	def initiate_transfer(
		self, account, payout, batch_id: str, lines: list[TransferLine]
	) -> list[TransferResult]:
		raise NotImplementedError

	def submit_transfer(
		self,
		account,
		payout,
		otp: str,
		transaction_token: str | None = None,
		beneficiary_lei: str | None = None,
	) -> list[TransferResult]:
		raise NotImplementedError

	def get_transfers(self, batch_id: str) -> list[TransferResult]:
		raise NotImplementedError

	def friendly_error(self, exc: Exception) -> str:
		return str(exc)

	def start_sandbox_linking(self, partner_bank_id: int) -> str:
		frappe.throw(_("{0} does not support sandbox account linking.").format(self.name))

	def health_warnings(self) -> list[str]:
		return []


PROVIDER_PATH = "open_connected_banking_plugin.open_banking.open_provider.OpenProvider"


def get_provider_path() -> str:
	return PROVIDER_PATH


def get_provider() -> BankingProvider:
	return frappe.get_attr(get_provider_path())()
