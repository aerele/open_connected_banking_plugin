import frappe

BANK_TRANSACTION_KEY = ["bank_account", "transaction_id"]


def add_indexes() -> None:
	"""Runs after install and after every migrate, so new and existing sites get the index; add_index
	skips an index that exists.

	A statement import reads Bank Transaction by (bank_account, transaction_id) with a locking read
	(statements._existing_transactions). ERPNext indexes neither column, so without this index the read
	locks every row of the table: a user who reconciles a line of another account waits for the import
	(error 1205), and on MariaDB 11.6+ any change to any Bank Transaction stops the import (error 1020).
	Bank Transaction belongs to ERPNext, so search_index on our side cannot add it."""
	frappe.db.add_index("Bank Transaction", BANK_TRANSACTION_KEY)
