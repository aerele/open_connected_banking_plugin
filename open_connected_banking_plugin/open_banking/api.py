"""Whitelisted endpoints for list views and dialogs. Document actions live on the controllers."""

import frappe
from frappe import _
from frappe.utils import flt

from open_connected_banking_plugin.open_banking.providers import get_provider
from open_connected_banking_plugin.open_banking.services import accounts, payouts, statements
from open_connected_banking_plugin.open_banking.utils import sandbox_enabled

MAX_BATCH = 200


@frappe.whitelist()
def sync_accounts() -> dict:
	frappe.has_permission("Open Bank Account", "create", throw=True)
	return accounts.sync_accounts()


@frappe.whitelist()
def refresh_balances(open_bank_account: str | None = None) -> dict:
	if open_bank_account:
		frappe.has_permission("Open Bank Account", "write", open_bank_account, throw=True)
	else:
		frappe.has_permission("Open Bank Account", "write", throw=True)
	return accounts.refresh_balances(open_bank_account)


@frappe.whitelist()
def start_sandbox_linking(partner_bank_id: int) -> dict:
	frappe.has_permission("Open Bank Account", "create", throw=True)
	if not sandbox_enabled():
		frappe.throw(_("Sandbox account linking is not available on this site."))
	banking_provider = get_provider()
	if banking_provider.get_environment() != "Sandbox":
		frappe.throw(_("Account linking from here is for sandbox keys only."))
	return {"redirect_url": banking_provider.start_sandbox_linking(int(partner_bank_id))}


@frappe.whitelist()
def fetch_statement(open_bank_account: str, from_date: str, to_date: str) -> dict:
	frappe.has_permission("Open Statement Request", "create", throw=True)
	frappe.has_permission("Open Bank Account", "read", open_bank_account, throw=True)
	return statements.fetch_statement(open_bank_account, from_date, to_date)


@frappe.whitelist()
def retry_pending_statements() -> dict:
	frappe.has_permission("Open Statement Request", "write", throw=True)
	return statements.poll_pending_requests(as_user=True)


@frappe.whitelist()
def get_source_info(doctype: str, name: str) -> dict:
	frappe.has_permission("Open Payout", "create", throw=True)
	if doctype not in payouts.SOURCE_DOCTYPES:
		frappe.throw(_("{0} cannot be paid through a payout.").format(doctype))
	frappe.has_permission(doctype, "read", name, throw=True)
	info = payouts.source_info(doctype, name)
	return {
		"party_type": info["party_type"],
		"party": info["party"],
		"outstanding": info["outstanding"],
		**payouts.party_bank_account(info["party_type"], info["party"]),
	}


@frappe.whitelist()
def get_party_bank_account(party_type: str, party: str) -> dict:
	frappe.has_permission("Open Payout", "create", throw=True)
	if party_type not in payouts.PARTY_TYPES:
		frappe.throw(_("Party type must be Supplier or Employee."))
	frappe.has_permission(party_type, "read", party, throw=True)
	return payouts.party_bank_account(party_type, party)


@frappe.whitelist()
def get_outstanding_bills(supplier: str, company: str, currency: str, payout: str | None = None) -> dict:
	frappe.has_permission("Open Payout", "create", throw=True)
	frappe.has_permission("Supplier", "read", supplier, throw=True)
	invoices = frappe.get_list(
		"Purchase Invoice",
		filters={
			"docstatus": 1,
			"supplier": supplier,
			"company": company,
			"currency": currency,
			"outstanding_amount": [">", 0],
			"on_hold": 0,
		},
		fields=["name", "bill_no", "posting_date", "due_date", "outstanding_amount"],
		order_by="due_date asc, posting_date asc",
		limit=500,
	)
	reserved = payouts.reserved_amounts([row.name for row in invoices], payout)
	bills = []
	for row in invoices:
		available = flt(row.outstanding_amount) - flt(reserved.get(row.name))
		if available > 0.005:
			bills.append(
				{
					"name": row.name,
					"bill_no": row.bill_no,
					"posting_date": row.posting_date,
					"due_date": row.due_date,
					"outstanding": row.outstanding_amount,
					"available": available,
				}
			)
	return {"bills": bills, "unallocated_advance": _unallocated_advance(supplier, company)}


def _unallocated_advance(supplier: str, company: str) -> float:
	"""Advances paid to the supplier and not yet allocated, from the Payment Entries this user may read
	(get_list). A user who cannot read Payment Entries sees none. Only entries with an unallocated
	amount are read, so the list stays short."""
	if not frappe.has_permission("Payment Entry", "read"):
		return 0
	advances = frappe.get_list(
		"Payment Entry",
		filters={
			"docstatus": 1,
			"payment_type": "Pay",
			"party_type": "Supplier",
			"party": supplier,
			"company": company,
			"unallocated_amount": [">", 0],
		},
		pluck="unallocated_amount",
		limit=0,
	)
	return flt(sum(flt(amount) for amount in advances))


@frappe.whitelist()
def refresh_payouts(names: list[str]) -> dict:
	payouts.assert_role(payouts.MAKER, payouts.APPROVER)
	if len(names) > MAX_BATCH:
		frappe.throw(_("Refresh at most {0} payouts at a time.").format(MAX_BATCH))
	queued, errors = 0, []
	for name in names:
		if not frappe.has_permission("Open Payout", "write", name):
			errors.append(_("{0}: no permission").format(name))
			continue
		# Each payout is checked in its own background job: a bank call can take a minute, which a
		# web request for many payouts would not survive.
		payouts.enqueue_refresh(name, user=frappe.session.user)
		queued += 1
	return {"queued": queued, "errors": errors}


@frappe.whitelist()
def get_boot_flags() -> dict:
	flags = {"sandbox": sandbox_enabled(), "hrms": payouts.hrms_installed()}
	if frappe.has_permission("Open Payout", "create"):
		flags["default_transaction_type"] = frappe.db.get_single_value(
			"Open Settings", "default_transaction_type"
		)
	return flags
