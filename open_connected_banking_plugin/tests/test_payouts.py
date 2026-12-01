from unittest import skipUnless
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import flt

from open_connected_banking_plugin.open_banking.providers import BankingProviderError, TransferResult
from open_connected_banking_plugin.open_banking.services import payouts
from open_connected_banking_plugin.open_banking.utils import IN_PROGRESS, PAID
from open_connected_banking_plugin.tests import fixtures
from open_connected_banking_plugin.tests.fake_provider import FakeProvider


def outstanding(invoice: str) -> float:
	"""ERPNext's _Test Company applies a default purchase tax, so read the real outstanding."""
	return flt(frappe.db.get_value("Purchase Invoice", invoice, "outstanding_amount"))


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
		payouts.poll_in_flight()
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
		payouts.poll_in_flight()
		payouts.poll_in_flight()
		self.assertEqual(
			frappe.db.count("Version", {"ref_doctype": "Open Payout", "docname": payout.name}), versions
		)
		self.assertTrue(frappe.db.get_value("Open Payout", payout.name, "last_checked_at"))

	def test_line_missing_from_provider_response_needs_review(self):
		FakeProvider.submit_status = ("pending_from_bank", IN_PROGRESS)
		payout = self.submit(self.initiate(self.make_payout(fixtures.make_invoice(500))))
		FakeProvider.transfers = []
		payouts.poll_in_flight()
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
