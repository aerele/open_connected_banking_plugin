"""Match imported statement lines to Payment Entries by the bank reference (UTR)."""

import frappe
from erpnext.accounts.doctype.bank_reconciliation_tool.bank_reconciliation_tool import reconcile_vouchers
from erpnext.accounts.doctype.bank_transaction.bank_transaction import unreconcile_transaction
from frappe import _
from frappe.utils import flt

from open_connected_banking_plugin.open_banking.utils import amounts_equal, rollback_to

MATCHED = "Matched"
UNMATCHED = "Unmatched"


def _transaction_statuses(request) -> dict[str, str]:
	names = [row.bank_transaction for row in request.statement_lines if row.bank_transaction]
	if not names:
		return {}
	# get_all: only the status of the Bank Transactions this request created is read. With get_list a
	# user who cannot read one would see it as open: sync_match_status would store a reconciled line
	# as Unmatched for everyone, and match_by_utr would try to match it again.
	rows = frappe.get_all("Bank Transaction", filters={"name": ["in", names]}, fields=["name", "status"])
	return {row.name: row.status for row in rows}


def sync_match_status(request) -> dict:
	statuses = _transaction_statuses(request)
	counts = {"matched": 0, "unmatched": 0}
	for row in request.statement_lines:
		status = MATCHED if statuses.get(row.bank_transaction) == "Reconciled" else UNMATCHED
		if row.match_status != status:
			row.db_set("match_status", status, update_modified=False)
		counts["matched" if status == MATCHED else "unmatched"] += 1
	return counts


def _gl_account(request) -> str | None:
	if not request.erp_bank_account:
		return None
	return frappe.db.get_value("Bank Account", request.erp_bank_account, "account")


def _candidate_payment_entries(gl_account: str, refs: list[str]) -> list:
	if not refs:
		return []
	entry = frappe.qb.DocType("Payment Entry")
	return (
		frappe.qb.from_(entry)
		.select(
			entry.name,
			entry.payment_type,
			entry.paid_from,
			entry.paid_to,
			entry.paid_amount,
			entry.received_amount,
			entry.reference_no,
		)
		.where(
			(entry.docstatus == 1)
			& entry.reference_no.isin(refs)
			& entry.clearance_date.isnull()
			& ((entry.paid_from == gl_account) | (entry.paid_to == gl_account))
		)
		.run(as_dict=True)
	)


def _find(candidates: list, gl_account: str, row, used: set) -> tuple[str, float] | None:
	refs = {r for r in (row.bank_reference, row.transaction_id) if r}
	debit = row.direction == "Debit"
	for entry in candidates:
		if entry.name in used or entry.reference_no not in refs:
			continue
		if debit and (entry.payment_type != "Pay" or entry.paid_from != gl_account):
			continue
		if not debit and (entry.payment_type != "Receive" or entry.paid_to != gl_account):
			continue
		amount = entry.paid_amount if debit else entry.received_amount
		if amounts_equal(amount, row.amount):
			return entry.name, flt(amount)
	return None


def _check_reconcile_access() -> None:
	"""ERPNext's reconcile and unreconcile functions do not check permissions themselves; the Bank
	Reconciliation Tool asks for write access on Bank Transaction, and so does this. The candidate
	Payment Entries are read with the query builder, so read access on Payment Entry is checked too."""
	frappe.has_permission("Bank Transaction", "write", throw=True)
	frappe.has_permission("Payment Entry", "read", throw=True)


def match_by_utr(request) -> dict:
	_check_reconcile_access()
	gl_account = _gl_account(request)
	statuses = _transaction_statuses(request)
	open_rows = [
		row
		for row in request.statement_lines
		if row.bank_transaction and statuses.get(row.bank_transaction) != "Reconciled"
	]
	refs = sorted({r for row in open_rows for r in (row.bank_reference, row.transaction_id) if r})
	candidates = _candidate_payment_entries(gl_account, refs) if gl_account else []

	matched_now, errors, used = 0, [], set()
	for row in open_rows:
		found = _find(candidates, gl_account, row, used)
		if not found:
			continue
		payment_entry, amount = found
		try:
			frappe.db.savepoint("match_line")
			reconcile_vouchers(
				row.bank_transaction,
				frappe.as_json(
					[{"payment_doctype": "Payment Entry", "payment_name": payment_entry, "amount": amount}]
				),
			)
		except Exception as exc:
			rollback_to(exc, "match_line")
			errors.append(_("Line {0}: {1}").format(row.line_no, str(exc))[:200])
			continue
		used.add(payment_entry)
		matched_now += 1
	return {"matched_now": matched_now, "errors": errors, **sync_match_status(request)}


def remove_match(request, line_nos: list[int]) -> dict:
	_check_reconcile_access()
	wanted = {int(n) for n in line_nos}
	statuses = _transaction_statuses(request)
	removed, errors = 0, []
	for row in request.statement_lines:
		if row.line_no not in wanted or statuses.get(row.bank_transaction) != "Reconciled":
			continue
		try:
			frappe.db.savepoint("unmatch_line")
			unreconcile_transaction(row.bank_transaction)
		except Exception as exc:
			rollback_to(exc, "unmatch_line")
			errors.append(_("Line {0}: {1}").format(row.line_no, str(exc))[:200])
			continue
		removed += 1
	return {"removed": removed, "errors": errors, **sync_match_status(request)}
