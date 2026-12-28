# Copyright (c) 2026, Aerele and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint

from open_connected_banking_plugin.open_banking.providers import get_provider
from open_connected_banking_plugin.open_banking.services import payouts
from open_connected_banking_plugin.open_banking.utils import PAID, sandbox_enabled

# Fields only the payout flow may change. They are read-only in the form, but read-only is a UI hint
# that the REST API does not enforce, so they are restored on every user save.
SERVER_FIELDS = (
	"status",
	"environment",
	"merchant_transfer_batch_id",
	"erp_bank_account",
	"initiated_by",
	"initiated_at",
	"request_sent_at",
	"submitted_by",
	"submitted_at",
	"otp_rejections",
	"last_checked_at",
	"error_message",
	"closed_by",
	"closed_at",
	"close_reason",
)
LINE_SERVER_FIELDS = (
	"status",
	"bank_status_code",
	"status_class",
	"bank_txn_ref_id",
	"merchant_txn_ref_id",
	"open_txn_id",
	"payment_entry",
	"cancelled_payment_entry",
	"beneficiary_fingerprint",
	"error_message",
)
ACCOUNT_FIELDS = ("partner_bank_id", "company", "currency", "account_number_masked")


class OpenPayout(Document):
	def onload(self):
		self.set_onload("sandbox", sandbox_enabled())
		self.set_onload("hrms", payouts.hrms_installed())

	def validate(self):
		if not self.flags.payout_flow_update:
			self.validate_user_edit()
		self.set_account_details()
		if self.is_new():
			self.status = "Draft"
			self.environment = get_provider().get_environment()
		if self.status == "Draft":
			if not self.flags.payout_flow_update:
				# A Draft save reads each document's party, amount and hold status, so the user must
				# be able to read it now, not only at Initiate.
				payouts.check_source_access(self, _("save"))
			payouts.validate_draft(self)
		self.payout_count = len(self.payout_lines)
		self.successful_payouts = len([line for line in self.payout_lines if line.status_class == PAID])

	def validate_user_edit(self):
		payouts.assert_role(payouts.MAKER)
		before = None if self.is_new() else self.get_doc_before_save()
		if before and before.status != "Draft":
			frappe.throw(_("Only Draft payouts can be edited."))
		self.pin_server_fields(before)

	def pin_server_fields(self, before):
		"""Restore every flow-owned field to its stored value."""
		if self.is_new() or not before:
			for field in SERVER_FIELDS:
				self.set(field, None)
			for line in self.payout_lines:
				for field in LINE_SERVER_FIELDS:
					line.set(field, None)
			return
		for field in SERVER_FIELDS:
			self.set(field, before.get(field))
		stored = {line.name: line for line in before.payout_lines}
		for line in self.payout_lines:
			was = stored.get(line.name)
			for field in LINE_SERVER_FIELDS:
				line.set(field, was.get(field) if was else None)

	def set_account_details(self):
		values = frappe.db.get_value(
			"Open Bank Account", self.open_bank_account, ACCOUNT_FIELDS, as_dict=True
		)
		if not values:
			frappe.throw(_("Open Bank Account {0} was not found.").format(self.open_bank_account))
		self.update(values)

	def on_trash(self):
		# A payout cancelled after Initiate has a batch at the bank (only the OTP was never sent), so it
		# stays as the record of that batch. Only a payout that never got a batch id can be deleted.
		if self.status not in ("Draft", "Cancelled") or self.merchant_transfer_batch_id:
			frappe.throw(
				_("Only a payout that was never sent to the bank can be deleted. Payouts are an audit trail.")
			)

	def stored(self) -> "OpenPayout":
		"""The payout as stored, locked. Document actions never act on the copy the browser sent."""
		return frappe.get_doc(self.doctype, self.name, for_update=True)

	@frappe.whitelist()
	def initiate(self) -> dict:
		return payouts.initiate(self.stored())

	@frappe.whitelist()
	def submit_otp(
		self, otp: str, transaction_token: str | None = None, beneficiary_lei: str | None = None
	) -> dict:
		return payouts.submit_otp(self.stored(), otp, transaction_token, beneficiary_lei)

	@frappe.whitelist()
	def refresh_status(self) -> dict:
		payouts.assert_role(payouts.MAKER, payouts.APPROVER)
		# Not locked here: refresh_status locks the row only after Open answers.
		doc = frappe.get_doc(self.doctype, self.name)
		doc.check_permission("write")
		return payouts.refresh_status(doc)

	@frappe.whitelist()
	def create_payment_entries(self, allow_missing_reference: bool = False) -> dict:
		payouts.assert_role(payouts.APPROVER)
		doc = self.stored()
		doc.check_permission("write")
		created = payouts.process_paid_lines(doc, bool(cint(allow_missing_reference)))
		return {"created": created, "message": _("Payment Entries created: {0}").format(created)}

	@frappe.whitelist()
	def cancel_payout(self) -> dict:
		return payouts.cancel(self.stored())

	@frappe.whitelist()
	def close_payout(self, reason: str) -> dict:
		return payouts.close(self.stored(), reason)

	@frappe.whitelist()
	def get_otp_requirements(self) -> dict:
		# get_doc, not self: the browser can send its own copy of the payout with the call.
		doc = frappe.get_doc(self.doctype, self.name)
		requirements = get_provider().otp_requirements(doc)
		return {
			"transaction_token": requirements.transaction_token,
			"beneficiary_lei": requirements.beneficiary_lei,
		}
