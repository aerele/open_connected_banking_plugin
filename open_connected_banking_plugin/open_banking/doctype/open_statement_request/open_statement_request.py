# Copyright (c) 2026, Aerele and contributors
# For license information, please see license.txt

import frappe
from frappe.model.document import Document

from open_connected_banking_plugin.open_banking.services import matching, statements


class OpenStatementRequest(Document):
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
