# Copyright (c) 2026, Aerele and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document

from open_connected_banking_plugin.open_banking.utils import sandbox_enabled


class OpenBankAccount(Document):
	def onload(self):
		self.set_onload("sandbox", sandbox_enabled())

	def validate(self):
		if not self.flags.from_sync:
			self.pin_synced_fields()
		self.display_name = (
			" - ".join(x for x in (self.bank_label, self.account_number_masked) if x)
			or self.account_name
			or self.open_bank_account_id
		)
		self.validate_bank_account()

	def pin_synced_fields(self):
		"""Only the account sync may set what Open reports (status, partner bank, balance, ...). The
		form shows those fields read-only, but the REST API does not enforce that, so a user save
		restores them. Users only choose the linked ERPNext Bank Account."""
		if self.is_new():
			frappe.throw(_("Open Bank Accounts are created by Sync Accounts."))
		before = self.get_doc_before_save()
		for df in self.meta.fields:
			if df.read_only and df.fieldname != "erp_bank_account":
				self.set(df.fieldname, before.get(df.fieldname))

	def validate_bank_account(self):
		if not self.erp_bank_account:
			self.company = None
			self.currency = None
			return
		bank_account = frappe.db.get_value(
			"Bank Account", self.erp_bank_account, ["is_company_account", "account", "company"], as_dict=True
		)
		if not bank_account.is_company_account:
			frappe.throw(_("Bank Account {0} is not a company account.").format(self.erp_bank_account))
		if not bank_account.account:
			frappe.throw(_("Bank Account {0} has no GL account.").format(self.erp_bank_account))
		other = frappe.db.exists(
			"Open Bank Account", {"erp_bank_account": self.erp_bank_account, "name": ["!=", self.name]}
		)
		if other:
			frappe.throw(_("Bank Account {0} is already linked to {1}.").format(self.erp_bank_account, other))
		self.company = bank_account.company
		self.currency = frappe.get_cached_value("Account", bank_account.account, "account_currency")
