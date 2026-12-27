"""An in-memory banking provider for tests. Behaviour is set on the class and reset in setUp."""

from typing import ClassVar

from open_connected_banking_plugin.open_banking.providers import (
	BankingProvider,
	StatementResponse,
	TransferResult,
)
from open_connected_banking_plugin.open_banking.utils import IN_PROGRESS, PAID


class FakeProvider(BankingProvider):
	name = "Fake"
	supported_currencies = frozenset({"INR"})
	max_statement_window_days = 29
	max_statement_range_days = 366

	environment = "Production"
	configured = True
	accounts: ClassVar[list] = []
	balances: ClassVar[list] = []
	statement: StatementResponse | Exception | None = None
	async_statement: StatementResponse | Exception | None = None
	initiate_error: Exception | None = None
	submit_error: Exception | None = None
	submit_status = ("success", PAID)
	submit_utr: str | None = "UTR0001"
	transfers: ClassVar[list] = []
	transfers_error: Exception | None = None
	calls: ClassVar[list] = []

	@classmethod
	def reset(cls):
		cls.environment = "Production"
		cls.configured = True
		cls.accounts = []
		cls.balances = []
		cls.statement = None
		cls.async_statement = None
		cls.initiate_error = None
		cls.submit_error = None
		cls.submit_status = ("success", PAID)
		cls.submit_utr = "UTR0001"
		cls.transfers = []
		cls.transfers_error = None
		cls.calls = []
		cls._refs = []

	def is_configured(self) -> bool:
		return self.configured

	def get_environment(self) -> str:
		return self.environment

	def test_connection(self) -> None:
		self.calls.append(("test_connection",))

	def list_accounts(self):
		self.calls.append(("list_accounts",))
		yield from self.accounts

	def list_balances(self, open_bank_account_id=None):
		self.calls.append(("list_balances", open_bank_account_id))
		for account_id, balance in self.balances:
			if open_bank_account_id in (None, account_id):
				yield account_id, balance

	def request_statement(self, open_bank_account_id, from_date, to_date):
		self.calls.append(("request_statement", open_bank_account_id, str(from_date), str(to_date)))
		if isinstance(self.statement, Exception):
			raise self.statement
		return self.statement

	def get_async_statement(self, request_id):
		self.calls.append(("get_async_statement", request_id))
		if isinstance(self.async_statement, Exception):
			raise self.async_statement
		return self.async_statement

	def initiate_transfer(self, account, payout, batch_id, lines):
		self.calls.append(("initiate_transfer", batch_id, [line.merchant_txn_ref_id for line in lines]))
		if self.initiate_error:
			raise self.initiate_error
		type(self)._refs = [line.merchant_txn_ref_id for line in lines]
		return [TransferResult(ref, "otp_initiated", IN_PROGRESS) for ref in self._refs]

	def submit_transfer(self, account, payout, otp, transaction_token=None, beneficiary_lei=None):
		self.calls.append(("submit_transfer", payout.merchant_transfer_batch_id, otp))
		if self.submit_error:
			raise self.submit_error
		status, status_class = self.submit_status
		return [
			TransferResult(
				line.merchant_txn_ref_id, status, status_class, open_txn_id="T1", utr=self.submit_utr
			)
			for line in payout.payout_lines
		]

	def get_transfers(self, batch_id):
		self.calls.append(("get_transfers", batch_id))
		if self.transfers_error:
			raise self.transfers_error
		return list(self.transfers)


FakeProvider.reset()
