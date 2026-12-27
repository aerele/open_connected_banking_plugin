"""Scheduler entry points. The scheduler does not enqueue a job while its previous run is still
queued or running, so these never overlap with themselves."""

import frappe
from frappe import _
from frappe.utils import add_days, cint, now_datetime

from open_connected_banking_plugin.open_banking.providers import get_provider
from open_connected_banking_plugin.open_banking.services import accounts, payouts, statements


def _scheduled_sync_enabled() -> bool:
	provider = get_provider()
	return provider.is_configured() and provider.scheduled_sync_enabled()


def sync_accounts() -> None:
	if not _scheduled_sync_enabled():
		return
	try:
		frappe.db.savepoint("scheduled_account_sync")
		accounts.sync_accounts()
	except Exception:
		frappe.db.rollback(save_point="scheduled_account_sync")
		frappe.log_error(title=_("Scheduled Open bank account sync failed"))


def refresh_balances() -> None:
	if not _scheduled_sync_enabled():
		return
	try:
		frappe.db.savepoint("scheduled_balance_refresh")
		accounts.refresh_balances()
	except Exception:
		frappe.db.rollback(save_point="scheduled_balance_refresh")
		frappe.log_error(title=_("Scheduled Open balance refresh failed"))


def poll_pending_statements() -> None:
	statements.poll_pending_requests()


def poll_payouts() -> None:
	payouts.poll_in_flight()


def recheck_settled_payouts() -> None:
	payouts.recheck_settled()


def purge_old_api_logs() -> None:
	"""Delete Open API Log rows older than the retention set in Open Settings (0 keeps them). Rows of
	payout calls are kept: they are the record of money moved."""
	days = cint(frappe.db.get_single_value("Open Settings", "log_retention_days"))
	if days <= 0:
		return
	log = frappe.qb.DocType("Open API Log")
	frappe.qb.from_(log).delete().where(
		(log.creation < add_days(now_datetime(), -days)) & (log.batch_id.isnull() | (log.batch_id == ""))
	).run()
