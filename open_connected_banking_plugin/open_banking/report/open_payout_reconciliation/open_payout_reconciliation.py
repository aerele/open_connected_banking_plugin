# Copyright (c) 2026, Aerele and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.utils import add_days, date_diff, flt, getdate

from open_connected_banking_plugin.open_banking.utils import AMOUNT_TOLERANCE, PAID

AMOUNT_MATCH_DAYS = 7
# The report matches every payout line in the range against the bank lines, so the range is bounded.
MAX_RANGE_DAYS = 366


def execute(filters=None):
	filters = frappe._dict(filters or {})
	validate_filters(filters)
	return get_columns(), get_data(filters)


def validate_filters(filters) -> None:
	if not filters.get("from_date") or not filters.get("to_date"):
		frappe.throw(_("Choose a From Date and a To Date."))
	if getdate(filters.to_date) < getdate(filters.from_date):
		frappe.throw(_("To Date cannot be before From Date."))
	if date_diff(filters.to_date, filters.from_date) > MAX_RANGE_DAYS:
		frappe.throw(_("Choose a range of at most {0} days.").format(MAX_RANGE_DAYS))


def get_columns():
	return [
		{
			"fieldname": "payout",
			"label": _("Payout"),
			"fieldtype": "Link",
			"options": "Open Payout",
			"width": 130,
		},
		{"fieldname": "payout_date", "label": _("Payout Date"), "fieldtype": "Date", "width": 100},
		{"fieldname": "source_doctype", "label": _("Source Type"), "fieldtype": "Data", "width": 120},
		{
			"fieldname": "source_name",
			"label": _("Source"),
			"fieldtype": "Dynamic Link",
			"options": "source_doctype",
			"width": 150,
		},
		{"fieldname": "party", "label": _("Party"), "fieldtype": "Data", "width": 140},
		{"fieldname": "amount", "label": _("Amount"), "fieldtype": "Currency", "width": 110},
		{"fieldname": "status_class", "label": _("Payout Status"), "fieldtype": "Data", "width": 110},
		{"fieldname": "utr", "label": _("Bank Reference (UTR)"), "fieldtype": "Data", "width": 160},
		{
			"fieldname": "payment_entry",
			"label": _("Payment Entry"),
			"fieldtype": "Link",
			"options": "Payment Entry",
			"width": 150,
		},
		{
			"fieldname": "bank_transaction",
			"label": _("Bank Transaction"),
			"fieldtype": "Link",
			"options": "Bank Transaction",
			"width": 150,
		},
		{"fieldname": "bank_date", "label": _("Bank Date"), "fieldtype": "Date", "width": 100},
		{"fieldname": "bank_amount", "label": _("Bank Debit"), "fieldtype": "Currency", "width": 110},
		{"fieldname": "bank_status", "label": _("Bank Txn Status"), "fieldtype": "Data", "width": 110},
		{"fieldname": "match", "label": _("Match Result"), "fieldtype": "Data", "width": 190},
	]


def _payouts(filters) -> dict:
	"""Payouts the user may read, through the permission-checked list API."""
	conditions = {"docstatus": ["<", 2]}
	if filters.get("open_bank_account"):
		conditions["open_bank_account"] = filters.open_bank_account
	if filters.get("company"):
		conditions["company"] = filters.company
	conditions["creation"] = ["between", [filters.from_date, filters.to_date]]
	rows = frappe.get_list(
		"Open Payout",
		filters=conditions,
		fields=["name", "creation", "initiated_at", "open_bank_account"],
		order_by="creation desc",
		limit=0,
	)
	return {row.name: row for row in rows}


def _lines(payout_names: list[str], status_class: str | None) -> list:
	if not payout_names:
		return []
	line = frappe.qb.DocType("Open Payout Line")
	query = (
		frappe.qb.from_(line)
		.select(
			line.parent,
			line.source_doctype,
			line.source_name,
			line.party,
			line.vendor_name,
			line.amount,
			line.status_class,
			line.bank_txn_ref_id,
			line.payment_entry,
		)
		.where((line.parenttype == "Open Payout") & line.parent.isin(payout_names))
		.orderby(line.parent)
		.orderby(line.idx)
	)
	if status_class:
		query = query.where(line.status_class == status_class)
	return query.run(as_dict=True)


def _bank_transactions(bank_accounts: set, refs: set, start, end) -> tuple[dict, list]:
	"""Bank Transactions keyed by reference, and withdrawals in the date range for amount matching."""
	if not bank_accounts:
		return {}, []
	fields = ["name", "date", "withdrawal", "status", "bank_account", "reference_number", "transaction_id"]
	by_ref = {}
	if refs:
		for ref_field in ("reference_number", "transaction_id"):
			for row in frappe.get_list(
				"Bank Transaction",
				filters={
					"docstatus": 1,
					"bank_account": ["in", list(bank_accounts)],
					ref_field: ["in", list(refs)],
				},
				fields=fields,
				limit=0,
			):
				by_ref.setdefault((row.bank_account, row.get(ref_field)), row)
	by_date = frappe.get_list(
		"Bank Transaction",
		filters={
			"docstatus": 1,
			"bank_account": ["in", list(bank_accounts)],
			"withdrawal": [">", 0],
			"date": ["between", [start, add_days(end, AMOUNT_MATCH_DAYS)]],
		},
		fields=fields,
		order_by="date asc",
		limit=0,
	)
	return by_ref, by_date


def get_data(filters) -> list[dict]:
	payouts = _payouts(filters)
	lines = _lines(list(payouts), filters.get("status_class"))
	if not lines:
		return []
	accounts = {payout.open_bank_account for payout in payouts.values()}
	bank_account_of = {
		row.name: row.erp_bank_account
		for row in frappe.get_list(
			"Open Bank Account",
			filters={"name": ["in", list(accounts)]},
			fields=["name", "erp_bank_account"],
			limit=0,
		)
	}
	dates = [getdate(p.initiated_at or p.creation) for p in payouts.values()]
	refs = {line.bank_txn_ref_id for line in lines if line.bank_txn_ref_id}
	can_read_transactions = frappe.has_permission("Bank Transaction", "read")
	by_ref, by_date = (
		_bank_transactions({ba for ba in bank_account_of.values() if ba}, refs, min(dates), max(dates))
		if can_read_transactions
		else ({}, [])
	)

	used, out = set(), []
	for line in lines:
		payout = payouts[line.parent]
		payout_date = getdate(payout.initiated_at or payout.creation)
		row = {
			"payout": line.parent,
			"payout_date": payout_date,
			"source_doctype": line.source_doctype,
			"source_name": line.source_name,
			"party": line.vendor_name or line.party,
			"amount": line.amount,
			"status_class": line.status_class,
			"utr": line.bank_txn_ref_id,
			"payment_entry": line.payment_entry,
		}
		bank_account = bank_account_of.get(payout.open_bank_account)
		transaction = None
		if line.status_class != PAID:
			row["match"], row["match_key"] = _("n/a (not paid)"), "Unpaid"
		elif not bank_account:
			row["match"], row["match_key"] = _("Link an ERPNext Bank Account first"), "Unlinked"
		elif not can_read_transactions:
			row["match"], row["match_key"] = _("No access to Bank Transactions"), "No Access"
		else:
			transaction = by_ref.get((bank_account, line.bank_txn_ref_id)) if line.bank_txn_ref_id else None
			if transaction:
				row["match"], row["match_key"] = _("Matched by UTR"), "Matched"
			else:
				candidates = [
					bt
					for bt in by_date
					if bt.bank_account == bank_account
					and bt.name not in used
					and abs(flt(bt.withdrawal) - flt(line.amount)) < AMOUNT_TOLERANCE
					and payout_date <= getdate(bt.date) <= add_days(payout_date, AMOUNT_MATCH_DAYS)
				]
				if candidates:
					transaction = candidates[0]
					row["match_key"] = "Possible"
					row["match"] = _("Possible match (amount and date)")
					if len(candidates) > 1:
						row["match"] += " - " + _("{0} candidates").format(len(candidates))
				else:
					row["match"], row["match_key"] = _("Not in bank statement yet"), "Not found"
		if transaction:
			used.add(transaction.name)
			row.update(
				{
					"bank_transaction": transaction.name,
					"bank_date": transaction.date,
					"bank_amount": transaction.withdrawal,
					"bank_status": transaction.status,
				}
			)
		out.append(row)

	wanted = filters.get("match_result")
	if wanted in ("Matched", "Possible", "Not found"):
		out = [row for row in out if row["match_key"] == wanted]
	return out
