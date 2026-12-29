from unittest import skipUnless
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import add_days, add_to_date, flt, formatdate, getdate, today

from open_connected_banking_plugin.open_banking.api import refresh_payouts
from open_connected_banking_plugin.open_banking.open_provider import OpenProvider
from open_connected_banking_plugin.open_banking.providers import BankingProviderError, TransferResult
from open_connected_banking_plugin.open_banking.services import payouts
from open_connected_banking_plugin.open_banking.utils import ACTION_NEEDED, IN_PROGRESS, PAID, REVIEW
from open_connected_banking_plugin.tests import fixtures
from open_connected_banking_plugin.tests.fake_provider import FakeProvider


def outstanding(invoice: str) -> float:
	"""ERPNext's _Test Company applies a default purchase tax, so read the real outstanding."""
	return flt(frappe.db.get_value("Purchase Invoice", invoice, "outstanding_amount"))


def deadlock(*args, **kwargs):
	"""What MariaDB does to a deadlock victim: it rolls back the whole transaction, then the query fails
	with error 1213, which Frappe raises as QueryDeadlockError."""
	frappe.db.rollback()
	cause = Exception(1213, "Deadlock found when trying to get lock")
	raise frappe.QueryDeadlockError(cause) from cause


class TestPayouts(IntegrationTestCase):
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
		cls.supplier, cls.supplier_bank_account = fixtures.ensure_supplier()
		cls.other_supplier, cls.other_bank_account = fixtures.ensure_supplier(
			fixtures.OTHER_SUPPLIER, "999988887777"
		)
		cls.account = fixtures.ensure_connected_account()

	def setUp(self):
		super().setUp()
		FakeProvider.reset()
		enqueue = patch("frappe.enqueue")
		self.enqueued = enqueue.start()
		self.addCleanup(enqueue.stop)

	def make_payout(self, invoice: str, amount: float | None = None, **line) -> "frappe.Document":
		with self.set_user(fixtures.MAKER):
			return frappe.get_doc(
				{
					"doctype": "Open Payout",
					"open_bank_account": self.account,
					"transaction_type": "IMPS",
					"payout_lines": [
						{
							"source_doctype": "Purchase Invoice",
							"source_name": invoice,
							"beneficiary_bank_account": self.supplier_bank_account,
							"amount": amount
							if amount is not None
							else frappe.db.get_value("Purchase Invoice", invoice, "outstanding_amount"),
							**line,
						}
					],
				}
			).insert()

	def run_refresh_jobs(self) -> list[str]:
		"""Run the per-payout status jobs that were queued, as the worker would."""
		calls = [c for c in self.enqueued.call_args_list if c.args and c.args[0] is payouts.refresh_job]
		self.enqueued.reset_mock()
		for call in calls:
			payouts.refresh_job(call.kwargs["name"], settled=call.kwargs["settled"], user=call.kwargs["user"])
		return [call.kwargs["name"] for call in calls]

	def poll(self) -> list[str]:
		payouts.poll_in_flight()
		return self.run_refresh_jobs()

	def initiate(self, payout) -> "frappe.Document":
		with self.set_user(fixtures.MAKER):
			payout.initiate()
			payouts.run_initiate(payout.name)
		return frappe.get_doc("Open Payout", payout.name)

	def submit(self, payout, otp="123456") -> "frappe.Document":
		with self.set_user(fixtures.APPROVER):
			payout.submit_otp(otp)
			payouts.run_submit(payout.name)
		return frappe.get_doc("Open Payout", payout.name)

	def test_draft_sets_party_and_beneficiary_from_source(self):
		invoice = fixtures.make_invoice(1000)
		payout = self.make_payout(invoice)
		line = payout.payout_lines[0]
		self.assertEqual(payout.status, "Draft")
		self.assertEqual((line.party_type, line.party), ("Supplier", self.supplier))
		self.assertEqual(line.account_number_masked, "********9012")
		self.assertEqual(line.ifsc, "ICIC0000001")
		self.assertEqual(flt(payout.total_amount), outstanding(invoice))
		self.assertEqual(payout.company, fixtures.COMPANY)
		# Only the masked number is stored; the bank gets the full number from the Bank Account.
		transfer = payouts.build_transfer_lines(payout)[0]
		self.assertEqual((transfer.account_number, transfer.ifsc), ("123456789012", "ICIC0000001"))

	def test_full_flow_pays_and_posts_payment_entry(self):
		invoice = fixtures.make_invoice(1000)
		payout = self.initiate(self.make_payout(invoice))
		self.assertEqual(payout.status, "Awaiting OTP")
		self.assertTrue(payout.merchant_transfer_batch_id)
		self.assertEqual(payout.payout_lines[0].status_class, IN_PROGRESS)

		payout = self.submit(payout)
		line = payout.payout_lines[0]
		self.assertEqual(payout.status, "Completed")
		self.assertEqual(line.status_class, PAID)
		self.assertEqual(line.bank_txn_ref_id, "UTR0001")
		self.assertTrue(line.payment_entry)
		entry = frappe.get_doc("Payment Entry", line.payment_entry)
		self.assertEqual(entry.docstatus, 1)
		self.assertEqual(entry.reference_no, "UTR0001")
		self.assertEqual(entry.paid_from, fixtures.BANK_GL)
		self.assertEqual(flt(frappe.db.get_value("Purchase Invoice", invoice, "outstanding_amount")), 0)

	def test_initiate_and_submit_run_as_background_jobs(self):
		payout = self.make_payout(fixtures.make_invoice(500))
		with self.set_user(fixtures.MAKER):
			payout.initiate()
		self.assertEqual(frappe.db.get_value("Open Payout", payout.name, "status"), "Initiating")
		self.assertEqual(FakeProvider.calls, [])
		kwargs = self.enqueued.call_args.kwargs
		self.assertTrue(kwargs["enqueue_after_commit"])
		self.assertEqual(kwargs["name"], payout.name)

	def test_provider_call_is_sent_once(self):
		payout = self.initiate(self.make_payout(fixtures.make_invoice(500)))
		with self.set_user(fixtures.MAKER):
			payouts.run_initiate(payout.name)
		self.assertEqual(len([c for c in FakeProvider.calls if c[0] == "initiate_transfer"]), 1)

		payout = self.submit(payout)
		with self.set_user(fixtures.APPROVER):
			payouts.run_submit(payout.name)
		self.assertEqual(len([c for c in FakeProvider.calls if c[0] == "submit_transfer"]), 1)

	def test_otp_is_not_stored_on_the_payout(self):
		payout = self.initiate(self.make_payout(fixtures.make_invoice(500)))
		with self.set_user(fixtures.APPROVER):
			payout.submit_otp("987654")
		self.assertNotIn("987654", frappe.as_json(frappe.get_doc("Open Payout", payout.name).as_dict()))
		with self.set_user(fixtures.APPROVER):
			payouts.run_submit(payout.name)
		self.assertIsNone(frappe.cache.get_value(f"open_payout_call::submit::{payout.name}"))

	def test_initiator_cannot_approve(self):
		frappe.get_doc("User", fixtures.MAKER).add_roles("Open Payout Approver")
		self.addCleanup(lambda: frappe.get_doc("User", fixtures.MAKER).remove_roles("Open Payout Approver"))
		payout = self.initiate(self.make_payout(fixtures.make_invoice(500)))
		with self.set_user(fixtures.MAKER), self.assertRaises(frappe.PermissionError):
			payout.submit_otp("123456")

	def test_viewer_and_approver_cannot_initiate(self):
		payout = self.make_payout(fixtures.make_invoice(500))
		for user in (fixtures.VIEWER, fixtures.APPROVER):
			with self.set_user(user), self.assertRaises(frappe.PermissionError):
				payout.initiate()

	def test_rejected_initiate_returns_to_draft(self):
		FakeProvider.initiate_error = BankingProviderError("Invalid IFSC", code="OPN_X", http_status=400)
		payout = self.initiate(self.make_payout(fixtures.make_invoice(500)))
		self.assertEqual(payout.status, "Draft")
		self.assertFalse(payout.merchant_transfer_batch_id)
		self.assertFalse(payout.payout_lines[0].merchant_txn_ref_id)
		self.assertIn("Invalid IFSC", payout.error_message)

	def test_unconfirmed_initiate_needs_review(self):
		FakeProvider.initiate_error = BankingProviderError("No response")
		payout = self.initiate(self.make_payout(fixtures.make_invoice(500)))
		self.assertEqual(payout.status, "Needs Review")
		self.assertTrue(payout.merchant_transfer_batch_id)

	def test_rejected_submit_returns_to_awaiting_otp(self):
		payout = self.initiate(self.make_payout(fixtures.make_invoice(500)))
		FakeProvider.submit_error = BankingProviderError("Invalid OTP", http_status=422)
		payout = self.submit(payout)
		self.assertEqual(payout.status, "Awaiting OTP")
		self.assertFalse(payout.submitted_by)

	def test_second_payout_cannot_overpay_an_invoice(self):
		invoice = fixtures.make_invoice(1000)
		total = outstanding(invoice)
		self.initiate(self.make_payout(invoice, total * 0.6))
		second = self.make_payout(invoice, total * 0.5)
		with self.set_user(fixtures.MAKER), self.assertRaisesRegex(frappe.ValidationError, "available"):
			second.initiate()
		third = self.make_payout(invoice, total * 0.4)
		self.assertEqual(self.initiate(third).status, "Awaiting OTP")

	def test_failed_payout_releases_the_invoice(self):
		invoice = fixtures.make_invoice(1000)
		first = self.initiate(self.make_payout(invoice))
		FakeProvider.submit_status = ("failed", "Failed")
		self.assertEqual(self.submit(first).status, "Failed")
		FakeProvider.reset()
		self.assertEqual(self.initiate(self.make_payout(invoice)).status, "Awaiting OTP")

	def test_bills_share_an_invoice_up_to_its_outstanding(self):
		invoice = fixtures.make_invoice(1000)

		def bill_payout(amount):
			with self.set_user(fixtures.MAKER):
				return frappe.get_doc(
					{
						"doctype": "Open Payout",
						"open_bank_account": self.account,
						"transaction_type": "IMPS",
						"payout_lines": [
							{
								"is_bill_payment": 1,
								"bill_group": "g1",
								"source_doctype": "Purchase Invoice",
								"beneficiary_bank_account": self.supplier_bank_account,
								"amount": amount,
							}
						],
						"bills": [
							{"bill_group": "g1", "reference_name": invoice, "allocated_amount": amount}
						],
					}
				).insert()

		total = outstanding(invoice)
		first = bill_payout(total * 0.7)
		self.assertIn("1 bill(s)", first.payout_lines[0].bill_summary)
		self.initiate(first)
		with self.set_user(fixtures.MAKER), self.assertRaises(frappe.ValidationError):
			bill_payout(total * 0.4).initiate()
		self.assertEqual(self.initiate(bill_payout(total * 0.3)).status, "Awaiting OTP")

	def test_user_cannot_set_flow_fields(self):
		payout = self.make_payout(fixtures.make_invoice(500))
		with self.set_user(fixtures.MAKER):
			payout.status = "Completed"
			payout.merchant_transfer_batch_id = "forged"
			payout.payout_lines[0].status_class = PAID
			payout.payout_lines[0].bank_txn_ref_id = "FORGED-UTR"
			payout.save()
		payout.reload()
		self.assertEqual(payout.status, "Draft")
		self.assertFalse(payout.merchant_transfer_batch_id)
		self.assertFalse(payout.payout_lines[0].status_class)
		self.assertFalse(payout.payout_lines[0].bank_txn_ref_id)

	def test_initiated_payout_cannot_be_edited(self):
		payout = self.initiate(self.make_payout(fixtures.make_invoice(500)))
		with self.set_user(fixtures.MAKER), self.assertRaisesRegex(frappe.ValidationError, "Only Draft"):
			payout.payout_lines[0].amount = 1
			payout.save()

	def test_bank_account_must_belong_to_the_party(self):
		with self.assertRaisesRegex(frappe.ValidationError, "does not belong"):
			self.make_payout(fixtures.make_invoice(500), beneficiary_bank_account=self.other_bank_account)

	def test_paid_line_without_reference_needs_explicit_approval(self):
		FakeProvider.submit_utr = None
		payout = self.submit(self.initiate(self.make_payout(fixtures.make_invoice(500))))
		line = payout.payout_lines[0]
		self.assertEqual(line.status_class, PAID)
		self.assertFalse(line.payment_entry)
		self.assertIn("no reference", line.error_message)

		with self.set_user(fixtures.APPROVER):
			result = payout.create_payment_entries(allow_missing_reference=True)
		self.assertEqual(result["created"], 1)
		self.assertTrue(frappe.db.get_value("Open Payout Line", line.name, "payment_entry"))

	def test_status_poll_settles_a_submitted_payout(self):
		FakeProvider.submit_status = ("pending_from_bank", IN_PROGRESS)
		payout = self.submit(self.initiate(self.make_payout(fixtures.make_invoice(500))))
		self.assertEqual(payout.status, "Submitted")

		ref = payout.payout_lines[0].merchant_txn_ref_id
		FakeProvider.transfers = [TransferResult(ref, "success", PAID, utr="UTR0042")]
		self.poll()
		payout.reload()
		self.assertEqual(payout.status, "Completed")
		self.assertTrue(payout.payout_lines[0].payment_entry)

	def test_refresh_waits_for_the_running_submit(self):
		payout = self.initiate(self.make_payout(fixtures.make_invoice(500)))
		with self.set_user(fixtures.APPROVER):
			payout.submit_otp("123456")
		ref = payout.payout_lines[0].merchant_txn_ref_id
		FakeProvider.transfers = [TransferResult(ref, "otp_initiated", IN_PROGRESS)]
		with self.set_user(fixtures.MAKER):
			frappe.get_doc("Open Payout", payout.name).refresh_status()
		self.assertEqual(frappe.db.get_value("Open Payout", payout.name, "status"), "Submitting")
		self.assertNotIn(("get_transfers", payout.merchant_transfer_batch_id), FakeProvider.calls)
		payouts.run_submit(payout.name)
		self.assertEqual(frappe.db.get_value("Open Payout", payout.name, "status"), "Completed")

	def test_unconfirmed_initiate_can_be_cancelled_before_any_otp(self):
		FakeProvider.initiate_error = BankingProviderError("No response")
		payout = self.initiate(self.make_payout(fixtures.make_invoice(500)))
		self.assertEqual(payout.status, "Needs Review")
		ref = payout.payout_lines[0].merchant_txn_ref_id
		FakeProvider.transfers = [TransferResult(ref, "otp_initiated", IN_PROGRESS)]
		with self.set_user(fixtures.MAKER):
			payout.refresh_status()
		self.assertEqual(frappe.db.get_value("Open Payout", payout.name, "status"), "Awaiting OTP")

		FakeProvider.initiate_error = BankingProviderError("No response")
		stuck = self.initiate(self.make_payout(fixtures.make_invoice(400)))
		with self.set_user(fixtures.MAKER):
			stuck.cancel_payout()
		self.assertEqual(frappe.db.get_value("Open Payout", stuck.name, "status"), "Cancelled")

	def test_submitted_payout_in_review_cannot_be_cancelled(self):
		FakeProvider.submit_error = BankingProviderError("No response")
		payout = self.submit(self.initiate(self.make_payout(fixtures.make_invoice(500))))
		self.assertEqual(payout.status, "Needs Review")
		with self.set_user(fixtures.MAKER), self.assertRaisesRegex(frappe.ValidationError, "never submitted"):
			payout.cancel_payout()

	def test_payment_entry_uses_the_invoice_payable_account(self):
		payable = fixtures.ensure_payable_account()
		payout = self.submit(self.initiate(self.make_payout(fixtures.make_invoice(500, credit_to=payable))))
		self.assertEqual(payout.status, "Completed")
		entry = payout.payout_lines[0].payment_entry
		self.assertEqual(frappe.db.get_value("Payment Entry", entry, "paid_to"), payable)

	def test_unchanged_poll_adds_no_version(self):
		FakeProvider.submit_status = ("pending_from_bank", IN_PROGRESS)
		payout = self.submit(self.initiate(self.make_payout(fixtures.make_invoice(500))))
		ref = payout.payout_lines[0].merchant_txn_ref_id
		FakeProvider.transfers = [TransferResult(ref, "pending_from_bank", IN_PROGRESS)]
		versions = frappe.db.count("Version", {"ref_doctype": "Open Payout", "docname": payout.name})
		self.poll()
		self.poll()
		self.assertEqual(
			frappe.db.count("Version", {"ref_doctype": "Open Payout", "docname": payout.name}), versions
		)
		self.assertTrue(frappe.db.get_value("Open Payout", payout.name, "last_checked_at"))

	def test_line_missing_from_provider_response_needs_review(self):
		FakeProvider.submit_status = ("pending_from_bank", IN_PROGRESS)
		payout = self.submit(self.initiate(self.make_payout(fixtures.make_invoice(500))))
		FakeProvider.transfers = []
		self.poll()
		payout.reload()
		self.assertEqual(payout.status, "Needs Review")

	def test_cancel_only_before_submission(self):
		payout = self.initiate(self.make_payout(fixtures.make_invoice(500)))
		with self.set_user(fixtures.MAKER):
			payout.cancel_payout()
		self.assertEqual(frappe.db.get_value("Open Payout", payout.name, "status"), "Cancelled")

		submitted = self.submit(self.initiate(self.make_payout(fixtures.make_invoice(500))))
		with self.set_user(fixtures.MAKER), self.assertRaises(frappe.ValidationError):
			submitted.cancel_payout()

	def test_environment_change_blocks_initiate(self):
		payout = self.make_payout(fixtures.make_invoice(500))
		FakeProvider.environment = "Sandbox"
		with (
			self.set_user(fixtures.MAKER),
			self.assertRaisesRegex(frappe.ValidationError, "Create a new payout"),
		):
			payout.initiate()

	# ---- review 1.2: a Journal Entry line is limited to what the entry still owes

	def make_journal_payout(self, entry: str, amount: float) -> "frappe.Document":
		with self.set_user(fixtures.MAKER):
			return frappe.get_doc(
				{
					"doctype": "Open Payout",
					"open_bank_account": self.account,
					"transaction_type": "IMPS",
					"payout_lines": [
						{
							"source_doctype": "Journal Entry",
							"source_name": entry,
							"beneficiary_bank_account": self.supplier_bank_account,
							"amount": amount,
						}
					],
				}
			).insert()

	def test_journal_entry_line_cannot_exceed_what_the_entry_owes(self):
		entry = fixtures.make_journal_entry(700)
		self.assertEqual(payouts.source_info("Journal Entry", entry)["outstanding"], 700)
		with self.set_user(fixtures.MAKER), self.assertRaisesRegex(frappe.ValidationError, "available"):
			self.make_journal_payout(entry, 800).initiate()
		self.assertEqual(self.submit(self.initiate(self.make_journal_payout(entry, 700))).status, "Completed")

	def test_paid_journal_entry_cannot_be_paid_again(self):
		entry = fixtures.make_journal_entry(600)
		first = self.submit(self.initiate(self.make_journal_payout(entry, 600)))
		self.assertTrue(first.payout_lines[0].payment_entry)
		self.assertEqual(payouts.source_info("Journal Entry", entry)["outstanding"], 0)
		with self.set_user(fixtures.MAKER), self.assertRaisesRegex(frappe.ValidationError, "available"):
			self.make_journal_payout(entry, 100).initiate()

	# ---- review 1.3: the bank gets the account the approver sees

	def change_supplier_account(self, number: str) -> None:
		original = frappe.db.get_value("Bank Account", self.supplier_bank_account, "bank_account_no")
		frappe.db.set_value("Bank Account", self.supplier_bank_account, "bank_account_no", number)
		self.addCleanup(
			frappe.db.set_value, "Bank Account", self.supplier_bank_account, "bank_account_no", original
		)

	def test_initiate_shows_the_account_as_it_is_now(self):
		payout = self.make_payout(fixtures.make_invoice(500))
		self.change_supplier_account("555500001111")
		payout = self.initiate(payout)
		self.assertEqual(payout.payout_lines[0].account_number_masked, "********1111")
		self.assertEqual(FakeProvider.calls[0][0], "initiate_transfer")

	def test_account_changed_after_initiate_is_not_sent(self):
		payout = self.make_payout(fixtures.make_invoice(500))
		with self.set_user(fixtures.MAKER):
			payout.initiate()
		self.change_supplier_account("555500002222")
		with self.set_user(fixtures.MAKER):
			payouts.run_initiate(payout.name)
		payout.reload()
		self.assertEqual(payout.status, "Draft")
		self.assertIn("changed after the payout was initiated", payout.error_message)
		self.assertFalse(payout.merchant_transfer_batch_id)
		self.assertEqual(FakeProvider.calls, [])
		self.assertNotIn("555500002222", frappe.as_json(payout.as_dict()))

	# ---- review 1.4: an OTP the bank turns down does not strand the payout

	def test_rejected_otp_goes_back_to_awaiting_otp(self):
		payout = self.initiate(self.make_payout(fixtures.make_invoice(500)))
		FakeProvider.submit_status = ("invalid_otp", ACTION_NEEDED)
		payout = self.submit(payout, otp="000008")
		self.assertEqual(payout.status, "Awaiting OTP")
		self.assertFalse(payout.submitted_by)
		self.assertIn("did not accept the OTP (invalid_otp)", payout.error_message)

		FakeProvider.submit_status = ("success", PAID)
		self.assertEqual(self.submit(payout).status, "Completed")

	def stuck_payout(self, invoice: str) -> "frappe.Document":
		"""Submitted, then Open stopped returning the line: Needs Review with nothing in progress."""
		FakeProvider.submit_error = BankingProviderError("No response")
		payout = self.submit(self.initiate(self.make_payout(invoice)))
		FakeProvider.reset()
		with self.set_user(fixtures.APPROVER):
			payout.refresh_status()
		payout.reload()
		self.assertEqual(payout.status, "Needs Review")
		return payout

	def test_approver_closes_a_stuck_payout_and_frees_the_invoice(self):
		invoice = fixtures.make_invoice(500)
		payout = self.stuck_payout(invoice)
		with self.set_user(fixtures.MAKER), self.assertRaises(frappe.PermissionError):
			payout.close_payout("bank confirmed not paid")
		with self.set_user(fixtures.APPROVER), self.assertRaisesRegex(frappe.ValidationError, "reason"):
			payout.close_payout(" ")
		with self.set_user(fixtures.APPROVER):
			payout.close_payout("Bank confirmed by email that the batch was not paid")
		payout.reload()
		self.assertEqual(payout.status, "Closed")
		self.assertEqual(payout.closed_by, fixtures.APPROVER)
		self.assertEqual(payout.payout_lines[0].status_class, "Cancelled")
		self.assertEqual(self.initiate(self.make_payout(invoice)).status, "Awaiting OTP")

	def test_payout_still_processing_at_the_bank_cannot_be_closed(self):
		FakeProvider.submit_error = BankingProviderError("No response")
		payout = self.submit(self.initiate(self.make_payout(fixtures.make_invoice(500))))
		self.assertEqual(payout.status, "Needs Review")
		self.assertEqual(payout.payout_lines[0].status_class, IN_PROGRESS)
		with self.set_user(fixtures.APPROVER), self.assertRaisesRegex(frappe.ValidationError, "processing"):
			payout.close_payout("not paid")

	def test_payout_with_a_bank_reference_cannot_be_closed(self):
		FakeProvider.submit_status = ("unknown_status", REVIEW)
		FakeProvider.submit_utr = "UTR0009"
		payout = self.submit(self.initiate(self.make_payout(fixtures.make_invoice(500))))
		self.assertEqual(payout.status, "Needs Review")
		with self.set_user(fixtures.APPROVER), self.assertRaisesRegex(frappe.ValidationError, "UTR"):
			payout.close_payout("bank says not paid")
		self.assertEqual(frappe.db.get_value("Open Payout", payout.name, "status"), "Needs Review")

	def test_payout_with_no_bank_change_for_days_goes_to_needs_review(self):
		FakeProvider.submit_status = ("pending_from_bank", IN_PROGRESS)
		payout = self.submit(self.initiate(self.make_payout(fixtures.make_invoice(500))))
		self.assertEqual(payout.status, "Submitted")
		ref = payout.payout_lines[0].merchant_txn_ref_id
		FakeProvider.transfers = [TransferResult(ref, "pending_from_bank", IN_PROGRESS)]
		old = frappe.utils.add_days(frappe.utils.now_datetime(), -(payouts.POLL_FOR_DAYS + 1))
		frappe.db.set_value("Open Payout", payout.name, "modified", old, update_modified=False)
		self.poll()
		payout.reload()
		self.assertEqual(payout.status, "Needs Review")
		self.assertIn(f"has not changed for {payouts.POLL_FOR_DAYS} days", payout.error_message)

		# The bank pays on day 4: the scheduler still reads it and posts the Payment Entry.
		FakeProvider.transfers = [TransferResult(ref, "success", PAID, utr="UTR0004")]
		self.poll()
		payout.reload()
		self.assertEqual(payout.status, "Completed")
		self.assertTrue(payout.payout_lines[0].payment_entry)

	def test_payout_that_cannot_return_to_draft_needs_review(self):
		invoice = fixtures.make_invoice(500)
		payout = self.make_payout(invoice)
		with self.set_user(fixtures.MAKER):
			payout.initiate()
		self.change_supplier_account("555500003333")
		frappe.db.set_value("Purchase Invoice", invoice, "on_hold", 1)
		with self.set_user(fixtures.MAKER):
			payouts.run_initiate(payout.name)
		payout.reload()
		self.assertEqual(payout.status, "Needs Review")
		self.assertIn("changed after the payout was initiated", payout.error_message)
		self.assertIn("on hold", payout.error_message)
		self.assertEqual(FakeProvider.calls, [])
		self.assertTrue(payouts.can_cancel(payout))

	# ---- review 1.5: a cancelled Payment Entry does not free a paid invoice

	def test_cancelled_payment_entry_keeps_the_invoice_held(self):
		invoice = fixtures.make_invoice(500)
		payout = self.submit(self.initiate(self.make_payout(invoice)))
		line = payout.payout_lines[0]
		entry = line.payment_entry
		frappe.get_doc("Payment Entry", entry).cancel()
		line.reload()
		self.assertFalse(line.payment_entry)
		self.assertEqual(line.cancelled_payment_entry, entry)
		self.assertIn("was cancelled", line.error_message)
		self.assertEqual(outstanding(invoice), flt(line.amount))

		with self.set_user(fixtures.MAKER), self.assertRaisesRegex(frappe.ValidationError, "available"):
			self.make_payout(invoice).initiate()

		with self.set_user(fixtures.APPROVER):
			self.assertEqual(payout.create_payment_entries()["created"], 1)
		self.assertEqual(outstanding(invoice), 0)
		line.reload()
		self.assertFalse(line.cancelled_payment_entry)

	def test_amended_payment_entry_replaces_the_cancelled_one(self):
		payout = self.submit(self.initiate(self.make_payout(fixtures.make_invoice(500))))
		line = payout.payout_lines[0]
		original = frappe.get_doc("Payment Entry", line.payment_entry)
		original.cancel()
		amended = frappe.copy_doc(original)
		amended.amended_from, amended.docstatus = original.name, 0
		amended.insert()
		amended.submit()
		line.reload()
		self.assertEqual(line.payment_entry, amended.name)
		self.assertFalse(line.cancelled_payment_entry)
		self.assertFalse(line.error_message)

	def test_amended_payment_entry_with_another_amount_is_not_linked(self):
		invoice = fixtures.make_invoice(500)
		payout = self.submit(self.initiate(self.make_payout(invoice)))
		line = payout.payout_lines[0]
		original = frappe.get_doc("Payment Entry", line.payment_entry)
		original.cancel()
		amended = frappe.copy_doc(original)
		amended.amended_from, amended.docstatus = original.name, 0
		amended.paid_amount = amended.received_amount = 100
		amended.references[0].allocated_amount = 100
		amended.insert()
		amended.submit()
		line.reload()
		self.assertFalse(line.payment_entry)
		self.assertEqual(line.cancelled_payment_entry, original.name)
		self.assertIn("does not pay", line.error_message)
		with self.set_user(fixtures.MAKER), self.assertRaisesRegex(frappe.ValidationError, "available"):
			self.make_payout(invoice, amount=400).initiate()

	# ---- review 1.6: a direct invoice line gets the same checks as a bill

	def test_invoice_on_hold_cannot_be_paid(self):
		invoice = fixtures.make_invoice(500)
		frappe.db.set_value("Purchase Invoice", invoice, "on_hold", 1)
		with self.assertRaisesRegex(frappe.ValidationError, "on hold"):
			self.make_payout(invoice)

	def test_invoice_put_on_hold_after_the_draft_is_not_initiated(self):
		invoice = fixtures.make_invoice(500)
		payout = self.make_payout(invoice)
		frappe.db.set_value("Purchase Invoice", invoice, "on_hold", 1)
		with self.set_user(fixtures.MAKER), self.assertRaisesRegex(frappe.ValidationError, "on hold"):
			payout.initiate()
		self.assertEqual(FakeProvider.calls, [])

	def test_invoice_in_another_currency_cannot_be_paid(self):
		invoice = fixtures.make_invoice(500)
		frappe.db.set_value("Purchase Invoice", invoice, "currency", "USD")
		with self.assertRaisesRegex(frappe.ValidationError, "is in USD"):
			self.make_payout(invoice)

	# ---- review 2.1: a payout stuck in Initiating is settled by the stale check

	def stuck_initiating(self) -> "frappe.Document":
		payout = self.make_payout(fixtures.make_invoice(500))
		with self.set_user(fixtures.MAKER):
			payout.initiate()
		# The job claimed its one-shot token, then the worker died before it saved a result.
		self.assertIsNotNone(payouts._claim_call_token(payout.name, "initiate"))
		self.assertEqual(FakeProvider.calls, [])
		old = frappe.utils.add_to_date(frappe.utils.now_datetime(), minutes=-(payouts.STALE_CALL_MINUTES + 1))
		frappe.db.set_value("Open Payout", payout.name, "modified", old, update_modified=False)
		return payout

	def test_batch_the_bank_never_got_goes_to_review_and_can_be_cancelled(self):
		payout = self.stuck_initiating()
		FakeProvider.transfers = []
		self.assertIn(payout.name, self.poll())
		payout.reload()
		self.assertEqual(payout.status, "Needs Review")
		with self.set_user(fixtures.MAKER):
			payout.cancel_payout()
		self.assertEqual(frappe.db.get_value("Open Payout", payout.name, "status"), "Cancelled")

	def test_stuck_payout_open_cannot_confirm_goes_to_review(self):
		payout = self.stuck_initiating()
		FakeProvider.transfers_error = BankingProviderError("Batch not found", http_status=404)
		self.poll()
		payout.reload()
		self.assertEqual(payout.status, "Needs Review")
		self.assertIn("could not confirm", payout.error_message)

	def test_expired_send_request_goes_to_review_at_once(self):
		payout = self.make_payout(fixtures.make_invoice(500))
		with self.set_user(fixtures.MAKER):
			payout.initiate()
		frappe.cache.delete_value(f"open_payout_call::initiate::{payout.name}")
		payouts.run_initiate(payout.name)
		payout.reload()
		self.assertEqual(payout.status, "Needs Review")
		self.assertIn("expired before it ran", payout.error_message)
		self.assertEqual(FakeProvider.calls, [])
		with self.set_user(fixtures.MAKER):
			payout.cancel_payout()
		self.assertEqual(frappe.db.get_value("Open Payout", payout.name, "status"), "Cancelled")

	def test_expired_otp_request_returns_to_awaiting_otp(self):
		"""The OTP was never sent, so the payout must not keep submitted_at: with it, a batch that waits
		for the OTP at Open could be neither cancelled, closed nor approved."""
		payout = self.initiate(self.make_payout(fixtures.make_invoice(500)))
		with self.set_user(fixtures.APPROVER):
			payout.submit_otp("123456")
		frappe.cache.delete_value(f"open_payout_call::submit::{payout.name}")
		payouts.run_submit(payout.name)
		payout.reload()
		self.assertEqual(payout.status, "Awaiting OTP")
		self.assertEqual((payout.submitted_by, payout.submitted_at), (None, None))
		self.assertIn("the OTP was not sent", payout.error_message)
		self.assertNotIn("submit_transfer", [call[0] for call in FakeProvider.calls])
		self.assertTrue(payouts.can_cancel(payout))
		payout = self.submit(payout)
		self.assertIn("submit_transfer", [call[0] for call in FakeProvider.calls])

	def test_second_run_of_a_finished_job_changes_nothing(self):
		payout = self.initiate(self.make_payout(fixtures.make_invoice(500)))
		self.assertEqual(payout.status, "Awaiting OTP")
		payouts.run_initiate(payout.name)
		self.assertEqual(frappe.db.get_value("Open Payout", payout.name, "status"), "Awaiting OTP")

	# ---- review 2.2: a 4xx that does not prove the bank did nothing

	def test_rate_limited_otp_submit_is_not_treated_as_rejected(self):
		payout = self.initiate(self.make_payout(fixtures.make_invoice(500)))
		FakeProvider.submit_error = BankingProviderError("Too many requests", http_status=429)
		payout = self.submit(payout)
		self.assertEqual(payout.status, "Needs Review")
		self.assertTrue(payout.submitted_at)
		with self.set_user(fixtures.MAKER), self.assertRaisesRegex(frappe.ValidationError, "never submitted"):
			payout.cancel_payout()

	# ---- review 2.3 and 2.4: status checks run one payout per background job

	def test_status_checks_run_one_payout_per_job(self):
		FakeProvider.submit_status = ("pending_from_bank", IN_PROGRESS)
		first = self.submit(self.initiate(self.make_payout(fixtures.make_invoice(500))))
		second = self.submit(self.initiate(self.make_payout(fixtures.make_invoice(400))))
		self.enqueued.reset_mock()
		payouts.poll_in_flight()
		job_ids = {c.kwargs["job_id"] for c in self.enqueued.call_args_list}
		self.assertTrue(
			{f"open_payout_refresh::{first.name}", f"open_payout_refresh::{second.name}"} <= job_ids
		)
		self.assertNotIn(("get_transfers", first.merchant_transfer_batch_id), FakeProvider.calls)

	def test_list_refresh_queues_jobs_instead_of_calling_open(self):
		FakeProvider.submit_status = ("pending_from_bank", IN_PROGRESS)
		payout = self.submit(self.initiate(self.make_payout(fixtures.make_invoice(500))))
		FakeProvider.calls = []
		self.enqueued.reset_mock()
		with self.set_user(fixtures.MAKER):
			result = refresh_payouts([payout.name])
		self.assertEqual(result, {"queued": 1, "errors": []})
		self.assertEqual(FakeProvider.calls, [])
		with self.set_user(fixtures.VIEWER), self.assertRaises(frappe.PermissionError):
			refresh_payouts([payout.name])

	def test_failed_list_refresh_tells_the_user(self):
		"""Review: the list's Refresh Status runs in the background, so a check that fails must send the
		error to the user who asked. The scheduler's checks tell no one."""
		FakeProvider.submit_status = ("pending_from_bank", IN_PROGRESS)
		payout = self.submit(self.initiate(self.make_payout(fixtures.make_invoice(500))))
		FakeProvider.transfers_error = BankingProviderError("Open is down", http_status=503)
		self.enqueued.reset_mock()
		with self.set_user(fixtures.MAKER):
			refresh_payouts([payout.name])
		with patch("frappe.publish_realtime") as publish:
			self.run_refresh_jobs()
		failed = [c for c in publish.call_args_list if c.args[0] == "open_payout_refresh_failed"]
		self.assertEqual(len(failed), 1)
		self.assertEqual(failed[0].kwargs["user"], fixtures.MAKER)
		self.assertEqual(failed[0].args[1]["name"], payout.name)
		self.assertIn("Open is down", failed[0].args[1]["error"])

		with patch.object(payouts, "refresh_status", side_effect=RuntimeError("Worker lost")):
			with patch("frappe.publish_realtime") as publish:
				payouts.refresh_job(payout.name, user=fixtures.MAKER)
		self.assertIn("Worker lost", publish.call_args.args[1]["error"])

		self.enqueued.reset_mock()
		payouts.enqueue_refresh(payout.name)
		with patch("frappe.publish_realtime") as publish:
			self.run_refresh_jobs()
		self.assertFalse([c for c in publish.call_args_list if c.args[0] == "open_payout_refresh_failed"])

	# ---- review section 4: small problems

	def test_draft_save_needs_read_access_to_the_source(self):
		"""A Draft save reads the invoice's party, amount and hold status, so the check cannot wait for
		Initiate."""
		invoice = fixtures.make_invoice(500)
		has_permission = frappe.has_permission

		def no_invoice_access(doctype=None, ptype="read", doc=None, *args, **kwargs):
			if doctype == "Purchase Invoice" and doc == invoice:
				return False
			return has_permission(doctype, ptype, doc, *args, **kwargs)

		with (
			patch("frappe.has_permission", side_effect=no_invoice_access),
			self.assertRaisesRegex(frappe.PermissionError, "read access to Purchase Invoice"),
		):
			self.make_payout(invoice)

	def test_draft_save_checks_the_amount_limits(self):
		"""The maker learns on save, not at Initiate, that RTGS needs 2 lakh or more."""
		payout = self.make_payout(fixtures.make_invoice(500))
		payout.transaction_type = "RTGS"
		with (
			patch.object(FakeProvider, "validate_line_amount", OpenProvider.validate_line_amount),
			self.set_user(fixtures.MAKER),
			self.assertRaisesRegex(frappe.ValidationError, "RTGS is for"),
		):
			payout.save()

	def test_wrong_otps_are_limited(self):
		payout = self.initiate(self.make_payout(fixtures.make_invoice(500)))
		FakeProvider.submit_status = ("invalid_otp", ACTION_NEEDED)
		for tries in range(1, payouts.MAX_OTP_REJECTIONS + 1):
			payout = self.submit(payout)
			self.assertEqual((payout.status, payout.otp_rejections), ("Awaiting OTP", tries))
		# A status check reads the same refusal again; it is not another try.
		ref = payout.payout_lines[0].merchant_txn_ref_id
		FakeProvider.transfers = [TransferResult(ref, "invalid_otp", ACTION_NEEDED)]
		payouts.refresh_status(payout)
		self.assertEqual(frappe.db.get_value("Open Payout", payout.name, "otp_rejections"), tries)
		with (
			self.set_user(fixtures.APPROVER),
			self.assertRaisesRegex(frappe.ValidationError, "Cancel this payout"),
		):
			frappe.get_doc("Open Payout", payout.name).submit_otp("123456")
		with self.set_user(fixtures.MAKER):
			payout.cancel_payout()

	def test_otp_refused_with_an_http_error_is_counted(self):
		"""Review of #6: the sandbox refuses a wrong OTP with HTTP 422 and code OPN_CB_FT_017, not with
		an invalid_otp line status."""
		payout = self.initiate(self.make_payout(fixtures.make_invoice(500)))
		FakeProvider.submit_error = BankingProviderError("Invalid OTP", code="OPN_CB_FT_017", http_status=422)
		with patch.object(FakeProvider, "is_otp_refusal", OpenProvider.is_otp_refusal):
			payout = self.submit(payout)
		self.assertEqual((payout.status, payout.otp_rejections), ("Awaiting OTP", 1))
		# A definitive error that is not about the OTP is not a try.
		FakeProvider.submit_error = BankingProviderError("Unauthorized", http_status=401)
		with patch.object(FakeProvider, "is_otp_refusal", OpenProvider.is_otp_refusal):
			payout = self.submit(payout)
		self.assertEqual((payout.status, payout.otp_rejections), ("Awaiting OTP", 1))

	def test_payment_entry_in_a_closed_period_is_posted_today(self):
		"""Review of #6: the OTP day can be in a closed accounting period by the time the Payment Entry
		is made. ERPNext refuses it, so the entry is posted today with the transfer date in the remarks."""
		FakeProvider.submit_status = ("pending_from_bank", IN_PROGRESS)
		payout = self.submit(self.initiate(self.make_payout(fixtures.make_invoice(500))))
		submitted = getdate(add_days(today(), -40))
		frappe.db.set_value("Open Payout", payout.name, "submitted_at", f"{submitted} 10:00:00")
		frappe.get_doc(
			{
				"doctype": "Accounting Period",
				"period_name": f"_Test CB Closed {payout.name}",
				"company": fixtures.COMPANY,
				"start_date": add_days(submitted, -1),
				"end_date": add_days(submitted, 1),
				"closed_documents": [{"document_type": "Payment Entry", "closed": 1}],
			}
		).insert(ignore_permissions=True)
		ref = payout.payout_lines[0].merchant_txn_ref_id
		FakeProvider.transfers = [TransferResult(ref, "success", PAID, utr="UTR0078")]
		payouts.refresh_status(frappe.get_doc("Open Payout", payout.name))
		entry = frappe.db.get_value("Open Payout Line", {"parent": payout.name}, "payment_entry")
		self.assertTrue(entry)
		posting_date, remarks = frappe.db.get_value("Payment Entry", entry, ["posting_date", "remarks"])
		self.assertEqual(getdate(posting_date), getdate())
		self.assertIn(formatdate(submitted), remarks)

	def test_payout_sent_to_the_bank_cannot_be_deleted(self):
		never_sent = self.make_payout(fixtures.make_invoice(500))
		with self.set_user(fixtures.MAKER):
			never_sent.cancel_payout()
		frappe.delete_doc("Open Payout", never_sent.name)

		payout = self.initiate(self.make_payout(fixtures.make_invoice(500)))
		with self.set_user(fixtures.MAKER):
			payout.cancel_payout()
		self.assertEqual(frappe.db.get_value("Open Payout", payout.name, "status"), "Cancelled")
		with self.assertRaisesRegex(frappe.ValidationError, "never sent to the bank"):
			frappe.delete_doc("Open Payout", payout.name)

	def test_payment_entry_is_dated_when_the_otp_was_submitted(self):
		FakeProvider.submit_status = ("pending_from_bank", IN_PROGRESS)
		payout = self.submit(self.initiate(self.make_payout(fixtures.make_invoice(500))))
		submitted = add_days(today(), -2)
		frappe.db.set_value("Open Payout", payout.name, "submitted_at", f"{submitted} 10:00:00")
		ref = payout.payout_lines[0].merchant_txn_ref_id
		FakeProvider.transfers = [TransferResult(ref, "success", PAID, utr="UTR0077")]
		payouts.refresh_status(frappe.get_doc("Open Payout", payout.name))
		entry = frappe.db.get_value("Open Payout Line", {"parent": payout.name}, "payment_entry")
		self.assertTrue(entry)
		dates = frappe.db.get_value("Payment Entry", entry, ["posting_date", "reference_date"])
		self.assertEqual(tuple(dates), (getdate(submitted), getdate(submitted)))

	# ---- review 2.5: a payment the bank returns after it was paid

	def test_payment_returned_after_completion_is_flagged(self):
		invoice = fixtures.make_invoice(500)
		payout = self.submit(self.initiate(self.make_payout(invoice)))
		line = payout.payout_lines[0]
		self.assertEqual(payout.status, "Completed")
		FakeProvider.transfers = [TransferResult(line.merchant_txn_ref_id, "returned", "Failed")]
		payouts.recheck_settled()
		self.assertIn(payout.name, self.run_refresh_jobs())
		payout.reload()
		self.assertEqual(payout.status, "Needs Review")
		self.assertIn("returned", payout.payout_lines[0].error_message)

		# Once the accountant cancels the Payment Entry, the invoice is free to pay again.
		frappe.get_doc("Payment Entry", line.payment_entry).cancel()
		line.reload()
		self.assertFalse(line.payment_entry)
		self.assertFalse(line.cancelled_payment_entry)
		self.assertEqual(self.initiate(self.make_payout(invoice)).status, "Awaiting OTP")

	def test_old_settled_payouts_are_not_rechecked(self):
		payout = self.submit(self.initiate(self.make_payout(fixtures.make_invoice(500))))
		old = frappe.utils.add_days(frappe.utils.now_datetime(), -(payouts.RETURN_WATCH_DAYS + 1))
		frappe.db.set_value("Open Payout", payout.name, "submitted_at", old, update_modified=False)
		payouts.recheck_settled()
		self.assertNotIn(payout.name, self.run_refresh_jobs())

	def test_settled_payouts_are_rechecked_daily_after_the_first_day(self):
		"""Review of #5: one call per settled payout each hour for 7 days may be above Open's limit."""
		payout = self.submit(self.initiate(self.make_payout(fixtures.make_invoice(500))))
		self.assertIn(payout.status, payouts.RECHECKED_STATES)
		now = frappe.utils.now_datetime()

		def rechecked(submitted_hours_ago, checked_hours_ago):
			checked = add_to_date(now, hours=-checked_hours_ago) if checked_hours_ago is not None else None
			frappe.db.set_value(
				"Open Payout",
				payout.name,
				{"submitted_at": add_to_date(now, hours=-submitted_hours_ago), "last_checked_at": checked},
				update_modified=False,
			)
			self.enqueued.reset_mock()
			payouts.recheck_settled()
			# Only which payouts are queued matters here; the jobs themselves are not run.
			return any(c.kwargs.get("name") == payout.name for c in self.enqueued.call_args_list)

		self.assertTrue(rechecked(5, 1), "first day: every hour")
		self.assertFalse(rechecked(48, 1), "after the first day: not again within the day")
		self.assertTrue(rechecked(48, 23), "after the first day: once a day")
		self.assertTrue(rechecked(48, None), "never checked")

	# ---- review 2.7: one line per group of bills

	def test_two_lines_cannot_pay_the_same_bills(self):
		invoice = fixtures.make_invoice(1000)
		amount = outstanding(invoice)
		line = {
			"is_bill_payment": 1,
			"bill_group": "g1",
			"source_doctype": "Purchase Invoice",
			"beneficiary_bank_account": self.supplier_bank_account,
			"amount": amount,
		}
		with self.set_user(fixtures.MAKER), self.assertRaisesRegex(frappe.ValidationError, "already pays"):
			frappe.get_doc(
				{
					"doctype": "Open Payout",
					"open_bank_account": self.account,
					"transaction_type": "IMPS",
					"payout_lines": [line, dict(line)],
					"bills": [{"bill_group": "g1", "reference_name": invoice, "allocated_amount": amount}],
				}
			).insert()

	# ---- review 2.9: the Payment Entry posts through the account the payout started with

	def test_relinking_the_debit_account_does_not_move_the_payment_entry(self):
		payout = self.initiate(self.make_payout(fixtures.make_invoice(500)))
		original = frappe.db.get_value("Open Bank Account", self.account, "erp_bank_account")
		self.assertEqual(payout.erp_bank_account, original)
		other = fixtures.ensure_company_bank_account(
			"_Test CB Current 2", "000999888777", fixtures.ensure_bank_gl("_Test CB Bank 2")
		)
		frappe.db.set_value("Open Bank Account", self.account, "erp_bank_account", other)
		self.addCleanup(frappe.db.set_value, "Open Bank Account", self.account, "erp_bank_account", original)
		payout = self.submit(payout)
		entry = payout.payout_lines[0].payment_entry
		self.assertEqual(frappe.db.get_value("Payment Entry", entry, "bank_account"), original)


@skipUnless("hrms" in frappe.get_installed_apps(), "Expense Claims need the HRMS app")
class TestExpenseClaimPayouts(IntegrationTestCase):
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
		# Posting a Payment Entry against an Expense Claim needs read access to the claim.
		for user in (fixtures.MAKER, fixtures.APPROVER):
			frappe.get_doc("User", user).add_roles("HR User")
		cls.account = fixtures.ensure_connected_account()
		cls.employee, cls.employee_bank_account = fixtures.ensure_employee()
		cls.payable = fixtures.ensure_payable_account("_Test CB Claims Payable")

	def setUp(self):
		super().setUp()
		FakeProvider.reset()
		enqueue = patch("frappe.enqueue")
		enqueue.start()
		self.addCleanup(enqueue.stop)

	def make_payout(self, claim: str, amount: float) -> "frappe.Document":
		with self.set_user(fixtures.MAKER):
			return frappe.get_doc(
				{
					"doctype": "Open Payout",
					"open_bank_account": self.account,
					"transaction_type": "IMPS",
					"payout_lines": [
						{
							"source_doctype": "Expense Claim",
							"source_name": claim,
							"beneficiary_bank_account": self.employee_bank_account,
							"amount": amount,
						}
					],
				}
			).insert()

	def pay(self, payout) -> "frappe.Document":
		with self.set_user(fixtures.MAKER):
			payout.initiate()
			payouts.run_initiate(payout.name)
		with self.set_user(fixtures.APPROVER):
			frappe.get_doc("Open Payout", payout.name).submit_otp("123456")
			payouts.run_submit(payout.name)
		return frappe.get_doc("Open Payout", payout.name)

	def test_expense_claim_payout_reimburses_the_claim(self):
		claim = fixtures.make_expense_claim(self.employee, 1500, self.payable)
		payout = self.make_payout(claim, 1000)
		line = payout.payout_lines[0]
		self.assertEqual((line.party_type, line.party), ("Employee", self.employee))

		payout = self.pay(payout)
		self.assertEqual(payout.status, "Completed")
		self.assertIsNone(payout.payout_lines[0].error_message)
		entry = frappe.get_doc("Payment Entry", payout.payout_lines[0].payment_entry)
		self.assertEqual((entry.party_type, entry.party), ("Employee", self.employee))
		self.assertEqual(entry.paid_to, self.payable)
		self.assertEqual(
			[(ref.reference_doctype, ref.reference_name, ref.allocated_amount) for ref in entry.references],
			[("Expense Claim", claim, 1000)],
		)
		self.assertEqual(
			frappe.db.get_value("Expense Claim", claim, ["status", "total_amount_reimbursed"]),
			("Partially Paid", 1000),
		)

	def test_amount_above_the_unpaid_claim_is_rejected(self):
		claim = fixtures.make_expense_claim(self.employee, 400, self.payable)
		payout = self.make_payout(claim, 500)
		with self.set_user(fixtures.MAKER), self.assertRaisesRegex(frappe.ValidationError, "available"):
			payout.initiate()

	def test_claim_in_a_live_payout_cannot_be_paid_again(self):
		claim = fixtures.make_expense_claim(self.employee, 800, self.payable)
		first = self.make_payout(claim, 300)
		with self.set_user(fixtures.MAKER):
			first.initiate()
		second = self.make_payout(claim, 300)
		with (
			self.set_user(fixtures.MAKER),
			self.assertRaisesRegex(frappe.ValidationError, "already in payout"),
		):
			second.initiate()

	def test_unapproved_claim_cannot_be_paid(self):
		claim = fixtures.make_expense_claim(self.employee, 200, self.payable, approval_status="Rejected")
		with self.assertRaisesRegex(frappe.ValidationError, "not approved"):
			self.make_payout(claim, 200)

	def test_approver_without_access_to_the_claim_is_stopped_before_the_bank(self):
		claim = fixtures.make_expense_claim(self.employee, 300, self.payable)
		payout = self.make_payout(claim, 300)
		with self.set_user(fixtures.MAKER):
			payout.initiate()
			payouts.run_initiate(payout.name)
		with (
			self.set_user(fixtures.APPROVER_WITHOUT_HR),
			self.assertRaisesRegex(frappe.PermissionError, "read access to Expense Claim"),
		):
			frappe.get_doc("Open Payout", payout.name).submit_otp("123456")
		self.assertEqual(frappe.db.get_value("Open Payout", payout.name, "status"), "Awaiting OTP")
		self.assertFalse([call for call in FakeProvider.calls if call[0] == "submit_transfer"])


class TestConcurrentInitiate(IntegrationTestCase):
	"""Review 1.1: two requests initiate two payouts for one invoice at the same time. This test
	commits, because the second connection only sees committed rows; it removes its data after."""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.providers = patch(
			"open_connected_banking_plugin.open_banking.providers.get_provider_path",
			return_value=fixtures.FAKE_PROVIDER_PATH,
		)
		cls.providers.start()
		cls.addClassCleanup(cls.providers.stop)

	def setUp(self):
		super().setUp()
		FakeProvider.reset()
		enqueue = patch("frappe.enqueue")
		enqueue.start()
		self.addCleanup(enqueue.stop)
		fixtures.ensure_users()
		_supplier, self.bank_account = fixtures.ensure_supplier()
		self.account = fixtures.ensure_connected_account()

	def draft(self, invoice: str) -> str:
		with self.set_user(fixtures.MAKER):
			return (
				frappe.get_doc(
					{
						"doctype": "Open Payout",
						"open_bank_account": self.account,
						"transaction_type": "IMPS",
						"payout_lines": [
							{
								"source_doctype": "Purchase Invoice",
								"source_name": invoice,
								"beneficiary_bank_account": self.bank_account,
								"amount": frappe.db.get_value(
									"Purchase Invoice", invoice, "outstanding_amount"
								),
							}
						],
					}
				)
				.insert()
				.name
			)

	def remove(self, invoice: str, names: list[str]) -> None:
		frappe.db.rollback()
		for name in names:
			# Test data only: a payout with a batch id is kept as an audit record.
			frappe.db.set_value(
				"Open Payout", name, {"status": "Cancelled", "merchant_transfer_batch_id": None}
			)
			frappe.delete_doc("Open Payout", name, force=True)
			frappe.cache.delete_value(f"open_payout_call::initiate::{name}")
		frappe.get_doc("Purchase Invoice", invoice).cancel()
		frappe.db.commit()  # nosemgrep: Dont-commit, frappe-manual-commit -- the second connection only sees committed rows

	def race(self, snapshot_isolation: str) -> None:
		invoice = fixtures.make_invoice(1000)
		first, second = self.draft(invoice), self.draft(invoice)
		frappe.db.commit()  # nosemgrep: Dont-commit, frappe-manual-commit -- the second connection only sees committed rows
		self.addCleanup(self.remove, invoice, [first, second])

		with self.primary_connection():
			original = frappe.db.sql("SELECT @@SESSION.innodb_snapshot_isolation")[0][0]
			self.addCleanup(frappe.db.sql, f"SET SESSION innodb_snapshot_isolation = {int(original)}")
			frappe.db.sql(f"SET SESSION innodb_snapshot_isolation = {snapshot_isolation}")
			# The second request has started and read data: its snapshot is fixed from here on.
			payout = frappe.get_doc("Open Payout", second)
		with self.secondary_connection(), self.set_user(fixtures.MAKER):
			frappe.get_doc("Open Payout", first).initiate()
			frappe.db.commit()  # nosemgrep: Dont-commit, frappe-manual-commit -- the second connection only sees committed rows
		with self.primary_connection(), self.set_user(fixtures.MAKER):
			self.assertEqual(frappe.db.get_value("Open Payout", first, "status"), "Draft")  # stale snapshot
			# Without snapshot isolation the locking read sees the first payout; with it (the
			# MariaDB 11.6+ default) the read is refused. Either way the second payout is stopped.
			message = "available" if snapshot_isolation == "OFF" else "saved at the same moment"
			with self.assertRaisesRegex(frappe.ValidationError, message):
				payout.initiate()
			self.assertEqual(frappe.db.get_value("Open Payout", second, "status"), "Draft")

	def test_second_request_sees_the_payout_the_first_one_committed(self):
		self.race("OFF")

	def test_second_request_is_refused_under_snapshot_isolation(self):
		self.race("ON")

	def test_initiate_does_not_wait_for_an_unrelated_payout(self):
		"""The locking read must lock only the payouts that hold these documents. Without the indexes
		on source_name and reference_name it locks every row it scans, so a job that holds one payout
		blocks Initiate for all others."""
		busy_invoice, invoice = fixtures.make_invoice(1000), fixtures.make_invoice(1000)
		busy, payout = self.draft(busy_invoice), self.draft(invoice)
		frappe.db.commit()  # nosemgrep: Dont-commit, frappe-manual-commit -- the second connection only sees committed rows
		self.addCleanup(self.remove, busy_invoice, [busy])
		self.addCleanup(self.remove, invoice, [payout])
		with self.set_user(fixtures.MAKER):
			frappe.get_doc("Open Payout", busy).initiate()
		frappe.db.commit()  # nosemgrep: Dont-commit, frappe-manual-commit -- the second connection only sees committed rows

		with self.secondary_connection():
			# A background job holds the busy payout while it waits for the bank.
			job = frappe.get_doc("Open Payout", busy, for_update=True)
			job.request_sent_at = frappe.utils.now_datetime()
			payouts.save_internal(job)
		self.addCleanup(self.release_secondary)
		with self.primary_connection(), self.set_user(fixtures.MAKER):
			original = frappe.db.sql("SELECT @@SESSION.innodb_lock_wait_timeout")[0][0]
			self.addCleanup(frappe.db.sql, f"SET SESSION innodb_lock_wait_timeout = {int(original)}")
			frappe.db.sql("SET SESSION innodb_lock_wait_timeout = 2")
			frappe.get_doc("Open Payout", payout).initiate()
			self.assertEqual(frappe.db.get_value("Open Payout", payout, "status"), "Initiating")

	def release_secondary(self) -> None:
		with self.secondary_connection():
			frappe.db.rollback()

	def test_status_check_after_a_deadlock_tells_the_user(self):
		"""Review of PR 5: a deadlock rolls back the whole job, savepoint included. The job must still
		end cleanly and tell the user. Commits, because the deadlock rolls back the test's data too."""
		invoice = fixtures.make_invoice(1000)
		payout = self.draft(invoice)
		frappe.db.commit()  # nosemgrep: Dont-commit, frappe-manual-commit -- the simulated deadlock rolls back the whole transaction
		self.addCleanup(self.remove, invoice, [payout])
		with (
			patch.object(payouts, "refresh_status", side_effect=deadlock),
			patch("frappe.publish_realtime") as publish,
		):
			payouts.refresh_job(payout, user=fixtures.MAKER)
		self.assertIn("Deadlock", publish.call_args.args[1]["error"])
		self.assertEqual(publish.call_args.kwargs["user"], fixtures.MAKER)
		self.assertTrue(frappe.db.exists("Open Payout", payout))
