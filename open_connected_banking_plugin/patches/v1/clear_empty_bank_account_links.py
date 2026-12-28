import frappe


def execute():
	"""Open Bank Account.erp_bank_account becomes unique. An unlinked account must hold NULL, which a
	unique index allows many times, not an empty string, which it allows once."""
	if not frappe.db.table_exists("Open Bank Account"):
		return
	account = frappe.qb.DocType("Open Bank Account")
	frappe.qb.update(account).set(account.erp_bank_account, None).where(account.erp_bank_account == "").run()
