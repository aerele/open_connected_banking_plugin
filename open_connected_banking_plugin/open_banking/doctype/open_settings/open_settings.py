# Copyright (c) 2026, Aerele and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint, get_url, now_datetime

from open_connected_banking_plugin.open_banking.open_provider import OpenProvider
from open_connected_banking_plugin.open_banking.providers import BankingProviderError
from open_connected_banking_plugin.open_banking.utils import sandbox_enabled
from open_connected_banking_plugin.open_banking.webhooks import WEBHOOK_METHOD

SANDBOX_KEY_PREFIX = "sb_"


class OpenSettings(Document):
	@property
	def webhook_url(self) -> str:
		return get_url(f"/api/method/{WEBHOOK_METHOD}")

	def onload(self):
		self.set_onload("sandbox", sandbox_enabled())

	def validate(self):
		self.base_url = (self.base_url or "").strip().rstrip("/")
		if not self.base_url.startswith("https://"):
			frappe.throw(_("The Base URL must start with https://."))
		self.sub_merchant_id = (self.sub_merchant_id or "").strip()
		if cint(self.log_retention_days) < 0:
			frappe.throw(_("API Log Retention (days) cannot be negative."))
		self.validate_environment()

	def validate_environment(self):
		"""The key pair decides the environment, so the two must agree. Sandbox is only offered on
		sites that opt in, so a production site can never be pointed at sandbox keys."""
		is_sandbox_key = self.raw_access_key().startswith(SANDBOX_KEY_PREFIX)
		if not sandbox_enabled():
			if self.environment == "Sandbox":
				frappe.throw(_("Sandbox mode is not available on this site. Set Environment to Production."))
			if is_sandbox_key:
				frappe.throw(
					_("Sandbox keys (sb_...) are not allowed on this site. Enter your Production keys.")
				)
		if is_sandbox_key != (self.environment == "Sandbox"):
			frappe.throw(
				_("Sandbox keys start with sb_. Set Environment to {0} to match the Access Key.").format(
					_("Sandbox") if is_sandbox_key else _("Production")
				)
			)

	def raw_access_key(self) -> str:
		value = (self.access_key or "").strip()
		if value and set(value) == {"*"}:
			value = self.get_password("access_key", raise_exception=False) or ""
		return value

	@frappe.whitelist()
	def test_connection(self) -> dict:
		self.check_permission("write")
		try:
			OpenProvider().test_connection()
			ok, result = True, _("Success")
		except BankingProviderError as exc:
			ok = False
			result = _("Failed: {0}").format(f"{exc.code or exc.http_status or ''} {exc!s}".strip())
		self.db_set({"last_connection_status": result[:140], "last_connection_test": now_datetime()})
		return {"ok": ok, "message": result}
