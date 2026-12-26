# Copyright (c) 2026, Aerele and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document

from open_connected_banking_plugin.open_banking.services import matching, statements


class OpenStatementRequest(Document):
	def validate(self):
		if not self.flags.from_service:
			self.pin_imported_data()

	def pin_imported_data(self):
		"""A request and its lines record what the bank sent; only the statement service writes
		them. Read-only is not enforced by the REST API, so a user save restores the stored data."""
		if self.is_new():
			frappe.throw(_("Statement requests are created by Fetch Statement."))
		before = self.get_doc_before_save()
		for df in self.meta.fields:
			if df.read_only:
				self.set(df.fieldname, before.get(df.fieldname))
		self.statement_lines = before.statement_lines

	def stored(self, ptype: str) -> "OpenStatementRequest":
		"""The request as stored. Actions never act on the copy the browser sent."""
		doc = frappe.get_doc(self.doctype, self.name)
		doc.check_permission(ptype)
		return doc

	@frappe.whitelist()
	def check_status(self) -> dict:
		self.stored("write")
		return {"status": statements.poll_request(self.name)}

	@frappe.whitelist()
	def refresh_match_status(self) -> dict:
		return matching.sync_match_status(self.stored("write"))

	@frappe.whitelist()
	def match_by_utr(self) -> dict:
		return matching.match_by_utr(self.stored("write"))

	@frappe.whitelist()
	def remove_match(self, line_nos: list[int]) -> dict:
		return matching.remove_match(self.stored("write"), line_nos)
