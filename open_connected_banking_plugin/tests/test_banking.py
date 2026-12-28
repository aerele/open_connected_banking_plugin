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


EMPTY_IMPORT = {"imported": 0, "skipped": 0, "failed": 0, "errors": [], "rows": []}


def _import_then_fail(request, account, response):
	statements.import_lines(account, response.lines)
	raise RuntimeError("Lost connection")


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

	def fetch(self, from_date=None, to_date=None) -> dict:
		"""Fetch Statement, then run the background job it queued."""
		result = statements.fetch_statement(self.account, from_date or today(), to_date or today())
		self.assertTrue(result["queued"])
		kwargs = self.enqueued.call_args.kwargs
		return {"results": statements.run_windows(kwargs["open_bank_account"], kwargs["parts"])}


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
		other.flags.from_sync = True
		with self.assertRaises(frappe.ValidationError):
			other.insert()

	# ---- review 2.8: only the sync sets what Open reports

	def test_user_cannot_change_what_open_reports(self):
		frappe.get_doc("User", fixtures.ACCOUNTANT).add_roles("Accounts Manager")
		self.addCleanup(lambda: frappe.get_doc("User", fixtures.ACCOUNTANT).remove_roles("Accounts Manager"))
		stored = frappe.db.get_value(
			"Open Bank Account", self.account, ["status", "partner_bank_id", "balance"], as_dict=True
		)
		with self.set_user(fixtures.ACCOUNTANT):
			doc = frappe.get_doc("Open Bank Account", self.account)
			doc.status, doc.partner_bank_id, doc.balance = "forged", 99, 1_000_000
			doc.save()
		doc.reload()
		self.assertEqual((doc.status, doc.partner_bank_id, doc.balance), tuple(stored.values()))
		with self.set_user(fixtures.ACCOUNTANT), self.assertRaisesRegex(frappe.ValidationError, "Sync"):
			frappe.get_doc(
				{"doctype": "Open Bank Account", "open_bank_account_id": "acc-forged", "status": "active"}
			).insert()


class TestStatements(BankingTestCase):
	def test_windows_split_long_ranges(self):
		parts = list(statements.windows(getdate("2026-01-01"), getdate("2026-03-15"), 29))
		self.assertEqual(parts[0], (getdate("2026-01-01"), getdate("2026-01-30")))
		self.assertEqual(parts[-1][1], getdate("2026-03-15"))
		for (_, end), (start, _) in pairwise(parts):
			self.assertEqual(add_days(end, 1), start)

	def test_even_a_short_range_runs_in_background(self):
		FakeProvider.statement = StatementResponse("Inline", lines=[line("B1", 10)])
		result = statements.fetch_statement(self.account, today(), today())
		self.assertEqual((result["queued"], result["windows"]), (True, 1))
		self.assertEqual(FakeProvider.calls, [])

	def test_user_cannot_edit_imported_lines(self):
		FakeProvider.statement = StatementResponse("Inline", lines=[line("E1", 100), line("E2", 5)])
		name = self.fetch()["results"][0]["name"]
		request = frappe.get_doc("Open Statement Request", name)
		request.status = "Pending"
		request.statement_lines[0].amount = 1
		request.statement_lines[0].bank_transaction = None
		request.statement_lines.pop()
		request.save()
		request.reload()
		self.assertEqual(request.status, "Completed")
		self.assertEqual(len(request.statement_lines), 2)
		self.assertEqual(request.statement_lines[0].amount, 100)
		self.assertTrue(request.statement_lines[0].bank_transaction)
		with self.assertRaisesRegex(frappe.ValidationError, "Fetch Statement"):
			frappe.get_doc(
				{
					"doctype": "Open Statement Request",
					"open_bank_account": self.account,
					"status": "Completed",
				}
			).insert()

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
		first = self.fetch()["results"][0]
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
		second = self.fetch()["results"][0]
		self.assertEqual((second["lines_imported"], second["lines_skipped"]), (1, 1))
		self.assertEqual(
			frappe.db.count("Bank Transaction", {"bank_account": bank_account, "transaction_id": "S1"}), 1
		)

	def test_provider_error_fails_the_request(self):
		FakeProvider.statement = BankingProviderError("Down", code="E9")
		result = self.fetch()["results"][0]
		self.assertEqual(result["status"], "Failed")
		self.assertEqual(result["error_message"], "E9 Down")

	def test_failed_import_fails_the_window_and_tells_the_user(self):
		"""Review: an error in the job must not discard the request or leave the dialog waiting."""
		FakeProvider.statement = StatementResponse("Inline", lines=[line("F1", 10)])
		conflict = statements.StatementImportConflict("Saved by another import")
		with (
			patch.object(statements, "import_lines", side_effect=[conflict, {**EMPTY_IMPORT}]),
			patch("frappe.publish_realtime") as publish,
		):
			results = self.fetch(add_days(today(), -40), today())["results"]
		self.assertEqual([r["status"] for r in results], ["Failed", "Completed"])
		self.assertEqual(results[0]["error_message"], "Saved by another import")
		self.assertEqual(
			frappe.db.get_value("Open Statement Request", results[0]["name"], "status"), "Failed"
		)
		message = publish.call_args.args[1]
		self.assertEqual(message["results"], results)
		self.assertNotIn("error", message)

	def test_unexpected_error_fails_the_window_without_its_lines(self):
		FakeProvider.statement = StatementResponse("Inline", lines=[line("F2", 10)])
		bank_account = frappe.db.get_value("Open Bank Account", self.account, "erp_bank_account")
		with patch.object(statements, "_finish", side_effect=_import_then_fail):
			result = self.fetch()["results"][0]
		self.assertEqual(result["status"], "Failed")
		self.assertIn("Lost connection", result["error_message"])
		self.assertFalse(
			frappe.db.exists("Bank Transaction", {"bank_account": bank_account, "transaction_id": "F2"})
		)

	def test_job_that_cannot_start_tells_the_user(self):
		with patch("frappe.publish_realtime") as publish:
			results = statements.run_windows("No Such Account", [(today(), today())])
		self.assertEqual(results, [])
		message = publish.call_args.args[1]
		self.assertEqual(message["results"], [])
		self.assertIn("No Such Account", message["error"])

	def test_async_request_is_polled_until_ready(self):
		FakeProvider.statement = StatementResponse("Async", request_id="REQ-1")
		result = self.fetch()["results"][0]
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
		name = self.fetch()["results"][0]["name"]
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
		name = self.fetch()["results"][0]["name"]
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


class TestConcurrentStatementImport(BankingTestCase):
	"""Review 2.11: two imports of the same statement at the same time. This test commits, because
	the second connection only sees committed rows; it removes its data after."""

	def remove(self, bank_account: str, transaction_id: str = "RACE-1") -> None:
		frappe.db.rollback()
		for name in frappe.get_all(
			"Bank Transaction",
			filters={"bank_account": bank_account, "transaction_id": transaction_id},
			pluck="name",
		):
			transaction = frappe.get_doc("Bank Transaction", name)
			if transaction.docstatus == 1:
				transaction.cancel()
			frappe.delete_doc("Bank Transaction", name, force=True)
		frappe.db.commit()  # nosemgrep: Dont-commit, frappe-manual-commit -- the second connection only sees committed rows

	def race(self, snapshot_isolation: str):
		account = frappe.get_doc("Open Bank Account", self.account)
		bank_account = account.erp_bank_account
		frappe.db.commit()  # nosemgrep: Dont-commit, frappe-manual-commit -- the second connection only sees committed rows
		self.addCleanup(self.remove, bank_account)

		with self.primary_connection():
			original = frappe.db.sql("SELECT @@SESSION.innodb_snapshot_isolation")[0][0]
			self.addCleanup(frappe.db.sql, f"SET SESSION innodb_snapshot_isolation = {int(original)}")
			frappe.db.sql(f"SET SESSION innodb_snapshot_isolation = {snapshot_isolation}")
			# The second import has started and read data: its snapshot is fixed from here on.
			frappe.db.count("Bank Transaction", {"bank_account": bank_account})
		with self.secondary_connection():
			self.assertEqual(statements.import_lines(account, [line("RACE-1", 70)])["imported"], 1)
			frappe.db.commit()  # nosemgrep: Dont-commit, frappe-manual-commit -- the second connection only sees committed rows
		with self.primary_connection():
			return account, bank_account

	def test_second_import_sees_the_lines_the_first_one_committed(self):
		account, _bank_account = self.race("OFF")
		with self.primary_connection():
			result = statements.import_lines(account, [line("RACE-1", 70)])
			self.assertEqual((result["imported"], result["skipped"]), (0, 1))

	def test_second_import_is_refused_under_snapshot_isolation(self):
		account, bank_account = self.race("ON")
		with self.primary_connection():
			with self.assertRaisesRegex(statements.StatementImportConflict, "while this import ran"):
				statements.import_lines(account, [line("RACE-1", 70)])
		filters = {"bank_account": bank_account, "transaction_id": "RACE-1", "docstatus": 1}
		self.assertEqual(frappe.db.count("Bank Transaction", filters), 1)

	def test_bank_transaction_has_the_import_index(self):
		self.assertTrue(frappe.db.has_index("tabBank Transaction", "bank_account_transaction_id_index"))

	def other_account_transaction(self) -> str:
		"""A committed Bank Transaction of another bank account, which the import must not lock."""
		other = fixtures.ensure_company_bank_account(
			"_Test CB Other", "000444555666", fixtures.ensure_bank_gl("_Test CB Other Bank")
		)
		transaction = frappe.get_doc(
			{
				"doctype": "Bank Transaction",
				"date": today(),
				"bank_account": other,
				"company": fixtures.COMPANY,
				"withdrawal": 5,
				"transaction_id": "OTHER-1",
			}
		).insert()
		transaction.submit()
		frappe.db.commit()  # nosemgrep: Dont-commit, frappe-manual-commit -- the second connection only sees committed rows
		self.addCleanup(self.remove, other, "OTHER-1")
		return transaction.name

	def test_import_does_not_wait_for_another_account(self):
		"""Without the (bank_account, transaction_id) index the locking read locks every Bank
		Transaction, so a user reconciling a line of another account blocks the import (error 1205)."""
		other = self.other_account_transaction()
		account = frappe.get_doc("Open Bank Account", self.account)
		self.addCleanup(self.remove, account.erp_bank_account, "RACE-2")
		with self.secondary_connection():
			# A reconciliation of the other account holds its row.
			frappe.db.get_value("Bank Transaction", other, "name", for_update=True)
		self.addCleanup(self.release_secondary)
		with self.primary_connection():
			original = frappe.db.sql("SELECT @@SESSION.innodb_lock_wait_timeout")[0][0]
			self.addCleanup(frappe.db.sql, f"SET SESSION innodb_lock_wait_timeout = {int(original)}")
			frappe.db.sql("SET SESSION innodb_lock_wait_timeout = 2")
			self.assertEqual(statements.import_lines(account, [line("RACE-2", 70)])["imported"], 1)

	def test_import_is_not_stopped_by_a_change_to_another_account(self):
		"""On MariaDB 11.6+ the locking read is refused (error 1020) when a row it reads changed after the
		job's snapshot. With the index it reads only the rows of these lines."""
		other = self.other_account_transaction()
		account = frappe.get_doc("Open Bank Account", self.account)
		self.addCleanup(self.remove, account.erp_bank_account, "RACE-2")
		with self.primary_connection():
			original = frappe.db.sql("SELECT @@SESSION.innodb_snapshot_isolation")[0][0]
			self.addCleanup(frappe.db.sql, f"SET SESSION innodb_snapshot_isolation = {int(original)}")
			frappe.db.sql("SET SESSION innodb_snapshot_isolation = ON")
			# The import job has started and read data: its snapshot is fixed from here on.
			frappe.db.count("Bank Transaction")
		with self.secondary_connection():
			frappe.db.set_value("Bank Transaction", other, "description", "Reconciled meanwhile")
			frappe.db.commit()  # nosemgrep: Dont-commit, frappe-manual-commit -- the second connection only sees committed rows
		with self.primary_connection():
			self.assertEqual(statements.import_lines(account, [line("RACE-2", 70)])["imported"], 1)

	def release_secondary(self) -> None:
		with self.secondary_connection():
			frappe.db.rollback()
