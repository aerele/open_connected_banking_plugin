import frappe
from frappe import _
from frappe.utils import now_datetime

from open_connected_banking_plugin.open_banking.providers import ProviderAccount, get_provider

DOCTYPE = "Open Bank Account"
# What payouts, statements and the provider read from an account.
ACCOUNT_FIELDS = (
	"name",
	"open_bank_account_id",
	"partner_bank_id",
	"status",
	"is_active_in_open",
	"erp_bank_account",
	"company",
	"currency",
)


def connected_account(name: str, for_update: bool = False) -> frappe._dict:
	"""The account's fields, read without loading the document."""
	account = frappe.db.get_value(DOCTYPE, name, ACCOUNT_FIELDS, as_dict=True, for_update=for_update)
	if not account:
		frappe.throw(_("Open Bank Account {0} was not found.").format(name), frappe.DoesNotExistError)
	return account


def _values(account: ProviderAccount) -> dict:
	return {
		"account_name": account.account_name,
		"account_number_masked": account.account_number_masked,
		"ifsc": account.ifsc,
		"bank_label": account.bank_label,
		"partner_bank_id": account.partner_bank_id,
		"identifier": account.identifier,
		"status": account.status,
		"is_sandbox": 1 if account.is_sandbox else 0,
		"redirect_url": account.redirect_url,
		"balance": account.balance,
		"balance_refreshed_at": account.balance_refreshed_at,
		"is_active_in_open": 1,
	}


def sync_accounts() -> dict:
	"""Upsert every account Open returns. Accounts Open no longer returns are only flagged, never
	deleted, and only after every page was fetched."""
	result = {"total": 0, "created": 0, "updated": 0, "no_longer_in_open": 0}
	now = now_datetime()
	# get_all: the sync must see every account, or one the user cannot read would be inserted again.
	# The callers check permission first (api.sync_accounts) or are the scheduler.
	existing = set(frappe.get_all(DOCTYPE, pluck="name"))
	seen = set()
	for account in get_provider().list_accounts():
		name = account.open_bank_account_id
		seen.add(name)
		values = {**_values(account), "last_synced_at": now}
		if name in existing:
			doc = frappe.get_doc(DOCTYPE, name)
			doc.update(values)
			doc.flags.from_sync = True
			doc.save()
			result["updated"] += 1
		else:
			doc = frappe.get_doc({"doctype": DOCTYPE, "open_bank_account_id": name, **values})
			doc.flags.from_sync = True
			doc.insert()
			result["created"] += 1
	missing = sorted(existing - seen)
	if missing:
		table = frappe.qb.DocType(DOCTYPE)
		(
			frappe.qb.update(table)
			.set(table.is_active_in_open, 0)
			.where(table.name.isin(missing) & (table.is_active_in_open == 1))
			.run()
		)
	result["total"] = len(seen)
	result["no_longer_in_open"] = len(missing)
	return result


def refresh_balances(open_bank_account: str | None = None) -> dict:
	"""Store the latest balances. The fetch time is stored, because Open often sends none."""
	if open_bank_account and not frappe.db.exists(DOCTYPE, open_bank_account):
		frappe.throw(_("Open Bank Account {0} was not found.").format(open_bank_account))
	result = {"updated": 0, "not_synced": 0}
	now = now_datetime()
	# get_all for the same reason as in sync_accounts: balances are stored for every known account.
	known = set(frappe.get_all(DOCTYPE, pluck="name"))
	for account_id, balance in get_provider().list_balances(open_bank_account):
		if account_id not in known:
			result["not_synced"] += 1
			continue
		frappe.db.set_value(DOCTYPE, account_id, {"balance": balance, "balance_refreshed_at": now})
		result["updated"] += 1
	return result
