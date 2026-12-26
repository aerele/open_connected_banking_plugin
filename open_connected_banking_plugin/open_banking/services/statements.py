"""Statement fetch and import into ERPNext Bank Transaction.

- Providers cap the days per call, so longer ranges are split into windows. A fetch always runs in a
  background job.
- Some banks answer asynchronously (Open: HDFC). The request stays Pending and is polled.
- A line is skipped when a non-cancelled Bank Transaction with the same (bank_account, transaction_id)
  exists, so overlapping ranges are safe. Imports for one account are serialised with a row lock on
  the Open Bank Account, so a background import and a manual fetch cannot both insert a line.
"""

from datetime import date

import frappe
from frappe import _
from frappe.utils import add_days, date_diff, flt, get_datetime, getdate, now_datetime

from open_connected_banking_plugin.open_banking.providers import (
	BankingProviderError,
	StatementLine,
	StatementNotReady,
	StatementRequestUnknown,
	StatementResponse,
	get_provider,
)

REQUEST_DOCTYPE = "Open Statement Request"
PENDING_TIMEOUT_HOURS = 24
MAX_ERRORS_SHOWN = 5


class StatementImportConflict(frappe.ValidationError):
	pass


def windows(start: date, end: date, size_days: int):
	current = start
	while current <= end:
		stop = min(add_days(current, size_days), end)
		yield current, stop
		current = add_days(stop, 1)


def fetch_statement(open_bank_account: str, from_date, to_date) -> dict:
	start, end = getdate(from_date), getdate(to_date)
	if end < start:
		frappe.throw(_("To Date cannot be before From Date."))
	if end > getdate():
		frappe.throw(_("To Date cannot be in the future."))
	account = frappe.get_doc("Open Bank Account", open_bank_account)
	provider = get_provider()
	if date_diff(end, start) > provider.max_statement_range_days:
		frappe.throw(_("The range can be at most {0} days.").format(provider.max_statement_range_days))
	if not account.erp_bank_account:
		frappe.throw(
			_("Link {0} to an ERPNext Bank Account before fetching its statement.").format(account.name),
			title=_("Bank Account Not Linked"),
		)
	parts = [(str(a), str(b)) for a, b in windows(start, end, provider.max_statement_window_days)]
	# Always in the background: even one window can return thousands of lines, each a submitted
	# Bank Transaction, which a web request would not finish.
	frappe.enqueue(
		run_windows,
		queue="long",
		timeout=3600,
		open_bank_account=open_bank_account,
		parts=parts,
		enqueue_after_commit=True,
	)
	return {"queued": True, "windows": len(parts)}


def run_windows(open_bank_account: str, parts: list[tuple[str, str]]) -> list[dict]:
	account = frappe.get_doc("Open Bank Account", open_bank_account)
	provider = get_provider()
	results = [_summary(_fetch_window(provider, account, getdate(a), getdate(b))) for a, b in parts]
	frappe.publish_realtime(
		"open_statement_fetched",
		{"open_bank_account": open_bank_account, "results": results},
		user=frappe.session.user,
		after_commit=True,
	)
	return results


def _fetch_window(provider, account, start: date, end: date):
	request = frappe.get_doc(
		{
			"doctype": REQUEST_DOCTYPE,
			"open_bank_account": account.name,
			"from_date": start,
			"to_date": end,
			"status": "Pending",
			"requested_at": now_datetime(),
			"requested_by": frappe.session.user,
		}
	)
	request.flags.from_service = True
	request.insert()
	try:
		response = provider.request_statement(account.open_bank_account_id, start, end)
	except BankingProviderError as exc:
		request.status = "Failed"
		request.error_message = _error_text(exc)
		request.save()
		return request
	request.request_id = response.request_id
	request.mode = response.mode
	if response.mode == "Inline":
		_finish(request, account, response)
	request.save()
	return request


def poll_request(name: str) -> str:
	"""Check one asynchronous request. Safe to call repeatedly."""
	request = frappe.get_doc(REQUEST_DOCTYPE, name, for_update=True)
	request.flags.from_service = True
	if request.status != "Pending" or request.mode != "Async" or not request.request_id:
		return request.status
	account = frappe.get_doc("Open Bank Account", request.open_bank_account)
	provider = get_provider()
	request.retry_count = (request.retry_count or 0) + 1
	try:
		response = provider.get_async_statement(request.request_id)
	except StatementNotReady:
		pass
	except StatementRequestUnknown as exc:
		request.status = "Failed"
		request.error_message = _error_text(exc)
	except BankingProviderError as exc:
		request.error_message = _error_text(exc)
	else:
		_finish(request, account, response)

	age_hours = (now_datetime() - get_datetime(request.requested_at)).total_seconds() / 3600
	if request.status == "Pending" and age_hours > PENDING_TIMEOUT_HOURS:
		request.status = "Failed"
		messages = [request.error_message, _("Timed out after {0} hours.").format(PENDING_TIMEOUT_HOURS)]
		request.error_message = "\n".join(message for message in messages if message)
	request.save()
	return request.status


def poll_pending_requests() -> dict:
	names = frappe.get_all(REQUEST_DOCTYPE, filters={"status": "Pending", "mode": "Async"}, pluck="name")
	errors = []
	for name in names:
		try:
			frappe.db.savepoint("statement_poll")
			poll_request(name)
		except Exception as exc:
			frappe.db.rollback(save_point="statement_poll")
			errors.append(f"{name}: {exc!s}"[:200])
			frappe.log_error(title=_("Statement request poll failed: {0}").format(name))
	return {"checked": len(names), "errors": errors}


def _finish(request, account, response: StatementResponse) -> None:
	lines = response.lines or []
	result = import_lines(account, lines)
	errors = (response.errors + result["errors"])[:MAX_ERRORS_SHOWN]
	request.update(
		{
			"status": "Completed",
			"completed_at": now_datetime(),
			"lines_fetched": len(lines) + len(response.errors),
			"lines_imported": result["imported"],
			"lines_skipped": result["skipped"],
			"lines_failed": result["failed"] + len(response.errors),
			"error_message": "\n".join(errors) or None,
		}
	)
	request.set("statement_lines", [])
	for idx, row in enumerate(result["rows"], start=1):
		request.append("statement_lines", {"line_no": idx, **row})
	request.statement_net_amount = flt(
		sum(flt(row["amount"]) * (1 if row["direction"] == "Credit" else -1) for row in result["rows"])
	)
	request.closing_balance = result["rows"][-1]["running_balance"] if result["rows"] else 0


def _existing_transactions(bank_account: str, keys: list[str]) -> dict:
	"""A locking read, taken after the account lock. A plain SELECT would return the transaction's
	snapshot and miss lines another import committed while this one waited for the lock, and
	ERPNext does not keep transaction_id unique."""
	if not keys:
		return {}
	table = frappe.qb.DocType("Bank Transaction")
	rows = (
		frappe.qb.from_(table)
		.select(table.name, table.status, table.transaction_id)
		.where((table.bank_account == bank_account) & table.transaction_id.isin(keys) & (table.docstatus < 2))
		.for_update()
		.run(as_dict=True)
	)
	return {row.transaction_id: row for row in rows}


def _row(line: StatementLine, bank_transaction: str | None = None, status: str | None = None) -> dict:
	return {
		"transaction_date": line.transaction_date,
		"direction": line.direction,
		"amount": line.amount,
		"running_balance": line.running_balance,
		"remarks": line.remarks,
		"bank_reference": line.bank_reference,
		"transaction_id": line.transaction_id,
		"bank_transaction": bank_transaction,
		"match_status": "Matched" if status == "Reconciled" else "Unmatched",
	}


def import_lines(account, lines: list[StatementLine]) -> dict:
	result = {"imported": 0, "skipped": 0, "failed": 0, "errors": [], "rows": []}
	if not lines:
		return result
	frappe.get_doc("Open Bank Account", account.name, for_update=True)
	bank_account = frappe.get_cached_doc("Bank Account", account.erp_bank_account)
	currency = account.currency or frappe.get_cached_value(
		"Company", bank_account.company, "default_currency"
	)
	try:
		existing = _existing_transactions(bank_account.name, [line.transaction_id for line in lines])
	except frappe.QueryDeadlockError:
		# Another import for this account saved some of these lines after this one started. MariaDB
		# 11.6+ (innodb_snapshot_isolation) refuses the locking read instead of returning the new
		# rows. Nothing was imported here; a new run sees the committed lines and skips them. The
		# scheduled poll retries a Pending request by itself.
		frappe.throw(
			_(
				"Another import for this account saved the same lines at the same moment. Fetch the statement again: lines already imported are skipped."
			),
			StatementImportConflict,
			title=_("Try Again"),
		)

	for line in lines:
		found = existing.get(line.transaction_id)
		if found:
			result["skipped"] += 1
			result["rows"].append(_row(line, found.name, found.status))
			continue
		try:
			frappe.db.savepoint("statement_line")
			transaction = frappe.get_doc(
				{
					"doctype": "Bank Transaction",
					"date": line.transaction_date,
					"bank_account": bank_account.name,
					"company": bank_account.company,
					"currency": currency,
					"deposit": line.amount if line.direction == "Credit" else 0,
					"withdrawal": line.amount if line.direction == "Debit" else 0,
					"description": line.remarks,
					"reference_number": line.bank_reference,
					"transaction_id": line.transaction_id,
				}
			)
			transaction.insert()
			transaction.submit()
		except Exception as exc:
			frappe.db.rollback(save_point="statement_line")
			result["failed"] += 1
			result["rows"].append(_row(line))
			result["errors"].append(f"{line.transaction_id}: {exc!s}")
			continue
		existing[line.transaction_id] = frappe._dict(name=transaction.name, status=transaction.status)
		result["imported"] += 1
		result["rows"].append(_row(line, transaction.name, transaction.status))
	return result


def _summary(request) -> dict:
	fields = (
		"name",
		"from_date",
		"to_date",
		"mode",
		"status",
		"request_id",
		"lines_fetched",
		"lines_imported",
		"lines_skipped",
		"lines_failed",
		"error_message",
	)
	return {field: request.get(field) for field in fields}


def _error_text(exc: BankingProviderError) -> str:
	prefix = exc.code or exc.http_status or ""
	return f"{prefix} {exc!s}".strip()
