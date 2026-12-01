from itertools import pairwise
from unittest.mock import patch

import frappe
from frappe.desk.query_report import run
from frappe.tests import IntegrationTestCase
from frappe.utils import add_days, getdate, today

from open_connected_banking_plugin.open_banking.providers import (
	BankingProviderError,
	ProviderAccount,
	StatementLine,
	StatementNotReady,
	StatementResponse,
)
from open_connected_banking_plugin.open_banking.services import accounts, matching, payouts, statements
from open_connected_banking_plugin.tests import fixtures
from open_connected_banking_plugin.tests.fake_provider import FakeProvider


def line(transaction_id: str, amount: float, direction: str = "Debit", reference: str = "") -> StatementLine:
	return StatementLine(
		transaction_id=transaction_id,
		transaction_date=getdate(),
		direction=direction,
		amount=amount,
		running_balance=10_000,
		remarks=f"Line {transaction_id}",
		bank_reference=reference,
	)


class BankingTestCase(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.providers = patch(
			"open_connected_banking_plugin.open_banking.providers.get_provider_path",
			return_value=fixtures.FAKE_PROVIDER_PATH,
		)
		cls.providers.start()
		cls.addClassCleanup(cls.providers.stop)
		fixtures.ensure_users()
		cls.account = fixtures.ensure_connected_account()

	def setUp(self):
		super().setUp()
		FakeProvider.reset()
		enqueue = patch("frappe.enqueue")
		self.enqueued = enqueue.start()
		self.addCleanup(enqueue.stop)


class TestAccounts(BankingTestCase):
	def test_sync_upserts_and_flags_missing_accounts(self):
		FakeProvider.accounts = [
			ProviderAccount("acc-1", account_name="Renamed", status="active", balance=10),
			ProviderAccount("acc-new", account_name="New", status="active"),
		]
		result = accounts.sync_accounts()
		self.assertEqual((result["created"], result["updated"]), (1, 1))
		self.assertEqual(frappe.db.get_value("Open Bank Account", self.account, "account_name"), "Renamed")
		# The linked ERPNext Bank Account survives a sync.
		self.assertTrue(frappe.db.get_value("Open Bank Account", self.account, "erp_bank_account"))

		# Every account Open stops returning is flagged, including any already on the site.
		FakeProvider.accounts = [ProviderAccount("acc-new", account_name="New", status="active")]
		expected_missing = frappe.db.count("Open Bank Account") - 1
		result = accounts.sync_accounts()
		self.assertEqual(result["no_longer_in_open"], expected_missing)
		self.assertTrue(frappe.db.exists("Open Bank Account", self.account))
		self.assertEqual(frappe.db.get_value("Open Bank Account", self.account, "is_active_in_open"), 0)

	def test_refresh_balances_counts_unknown_accounts(self):
		FakeProvider.balances = [("acc-1", 2500.5), ("acc-unknown", 1)]
		result = accounts.refresh_balances()
		self.assertEqual(result, {"updated": 1, "not_synced": 1})
		self.assertEqual(frappe.db.get_value("Open Bank Account", self.account, "balance"), 2500.5)
		self.assertTrue(frappe.db.get_value("Open Bank Account", self.account, "balance_refreshed_at"))

	def test_bank_account_links_to_one_connected_account(self):
		bank_account = frappe.db.get_value("Open Bank Account", self.account, "erp_bank_account")
		other = frappe.get_doc(
			{
				"doctype": "Open Bank Account",
				"open_bank_account_id": "acc-dup",
				"status": "active",
				"erp_bank_account": bank_account,
			}
		)
		with self.assertRaises(frappe.ValidationError):
			other.insert()


class TestStatements(BankingTestCase):
	def test_windows_split_long_ranges(self):
		parts = list(statements.windows(getdate("2026-01-01"), getdate("2026-03-15"), 29))
		self.assertEqual(parts[0], (getdate("2026-01-01"), getdate("2026-01-30")))
		self.assertEqual(parts[-1][1], getdate("2026-03-15"))
		for (_, end), (start, _) in pairwise(parts):
			self.assertEqual(add_days(end, 1), start)

	def test_long_range_runs_in_background(self):
		result = statements.fetch_statement(self.account, add_days(today(), -60), today())
		self.assertTrue(result["queued"])
		self.assertEqual(result["windows"], 3)
		self.assertTrue(self.enqueued.call_args.kwargs["enqueue_after_commit"])
		self.assertEqual(FakeProvider.calls, [])

	def test_future_and_reversed_dates_are_rejected(self):
		with self.assertRaises(frappe.ValidationError):
			statements.fetch_statement(self.account, today(), add_days(today(), 1))
		with self.assertRaises(frappe.ValidationError):
			statements.fetch_statement(self.account, today(), add_days(today(), -1))

	def test_inline_import_skips_duplicates(self):
		FakeProvider.statement = StatementResponse(
			"Inline", lines=[line("S1", 100), line("S2", 250, "Credit")], errors=["bad row"]
		)
		first = statements.fetch_statement(self.account, today(), today())["results"][0]
		self.assertEqual(first["status"], "Completed")
		self.assertEqual((first["lines_imported"], first["lines_skipped"], first["lines_failed"]), (2, 0, 1))
		bank_account = frappe.db.get_value("Open Bank Account", self.account, "erp_bank_account")
		credit = frappe.db.get_value(
			"Bank Transaction",
			{"bank_account": bank_account, "transaction_id": "S2"},
			["deposit", "docstatus"],
		)
		self.assertEqual(tuple(credit), (250, 1))

		FakeProvider.statement = StatementResponse("Inline", lines=[line("S1", 100), line("S3", 5)])
		second = statements.fetch_statement(self.account, today(), today())["results"][0]
		self.assertEqual((second["lines_imported"], second["lines_skipped"]), (1, 1))
		self.assertEqual(
			frappe.db.count("Bank Transaction", {"bank_account": bank_account, "transaction_id": "S1"}), 1
		)

	def test_provider_error_fails_the_request(self):
		FakeProvider.statement = BankingProviderError("Down", code="E9")
		result = statements.fetch_statement(self.account, today(), today())["results"][0]
		self.assertEqual(result["status"], "Failed")
		self.assertEqual(result["error_message"], "E9 Down")

	def test_async_request_is_polled_until_ready(self):
		FakeProvider.statement = StatementResponse("Async", request_id="REQ-1")
		result = statements.fetch_statement(self.account, today(), today())["results"][0]
		self.assertEqual((result["status"], result["mode"]), ("Pending", "Async"))

		FakeProvider.async_statement = StatementNotReady("wait")
		statements.poll_pending_requests()
		self.assertEqual(frappe.db.get_value("Open Statement Request", result["name"], "status"), "Pending")

		FakeProvider.async_statement = StatementResponse("Async", request_id="REQ-1", lines=[line("A1", 42)])
		statements.poll_pending_requests()
		request = frappe.get_doc("Open Statement Request", result["name"])
		self.assertEqual(request.status, "Completed")
		self.assertEqual(request.lines_imported, 1)
		self.assertEqual(request.retry_count, 2)

	def test_stale_async_request_times_out(self):
		FakeProvider.statement = StatementResponse("Async", request_id="REQ-2")
		name = statements.fetch_statement(self.account, today(), today())["results"][0]["name"]
		frappe.db.set_value("Open Statement Request", name, "requested_at", add_days(today(), -2))
		FakeProvider.async_statement = StatementNotReady("wait")
		self.assertEqual(statements.poll_request(name), "Failed")


class TestMatching(BankingTestCase):
	def test_match_by_utr_reconciles_the_payout_payment_entry(self):
		_supplier, supplier_bank_account = fixtures.ensure_supplier()
		invoice = fixtures.make_invoice(750)
		amount = frappe.utils.flt(frappe.db.get_value("Purchase Invoice", invoice, "outstanding_amount"))
		with self.set_user(fixtures.MAKER):
			payout = frappe.get_doc(
				{
					"doctype": "Open Payout",
					"open_bank_account": self.account,
					"transaction_type": "IMPS",
					"payout_lines": [
						{
							"source_doctype": "Purchase Invoice",
							"source_name": invoice,
							"beneficiary_bank_account": supplier_bank_account,
							"amount": amount,
						}
					],
				}
			).insert()
			payout.initiate()
			payouts.run_initiate(payout.name)
		FakeProvider.submit_utr = "UTRMATCH1"
		with self.set_user(fixtures.APPROVER):
			frappe.get_doc("Open Payout", payout.name).submit_otp("123456")
			payouts.run_submit(payout.name)
		payment_entry = frappe.db.get_value("Open Payout Line", {"parent": payout.name}, "payment_entry")
		self.assertTrue(payment_entry)

		FakeProvider.statement = StatementResponse(
			"Inline", lines=[line("M1", amount, reference="UTRMATCH1"), line("M2", 1)]
		)
		name = statements.fetch_statement(self.account, today(), today())["results"][0]["name"]
		request = frappe.get_doc("Open Statement Request", name)
		result = matching.match_by_utr(request)
		self.assertEqual((result["matched_now"], result["matched"], result["unmatched"]), (1, 1, 1))
		self.assertEqual(
			frappe.db.get_value("Bank Transaction", request.statement_lines[0].bank_transaction, "status"),
			"Reconciled",
		)

		request.reload()
		result = matching.remove_match(request, [1])
		self.assertEqual((result["removed"], result["matched"]), (1, 0))


class TestReportPermissions(BankingTestCase):
	def test_report_only_shows_permitted_payouts(self):
		with self.set_user(fixtures.ACCOUNTANT), self.assertRaises(frappe.PermissionError):
			run("Open Payout Reconciliation", filters={})
		with self.set_user(fixtures.VIEWER):
			result = run("Open Payout Reconciliation", filters={})
		self.assertIn("result", result)
