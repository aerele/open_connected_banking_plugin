"""Test data built on ERPNext's bootstrapped test records (_Test Company, INR)."""

# Importing ERPNext's test utilities bootstraps its standard test records.
import erpnext.tests.utils
import frappe

COMPANY = "_Test Company"
BANK = "_Test Connected Bank"
BANK_GL = "_Test Bank - _TC"
SUPPLIER = "_Test CB Supplier"
OTHER_SUPPLIER = "_Test CB Other Supplier"
ITEM = "_Test CB Service"
EXPENSE_ACCOUNT = "_Test Account Cost for Goods Sold - _TC"
COST_CENTER = "_Test Cost Center - _TC"
PAYABLE_ACCOUNT = "Creditors - _TC"
FAKE_PROVIDER_PATH = "open_connected_banking_plugin.tests.fake_provider.FakeProvider"

MAKER = "cb-maker@example.com"
APPROVER = "cb-approver@example.com"
VIEWER = "cb-viewer@example.com"
ACCOUNTANT = "cb-accountant@example.com"
APPROVER_WITHOUT_HR = "cb-approver-nohr@example.com"


def ensure_user(email: str, roles: list[str]) -> str:
	if not frappe.db.exists("User", email):
		frappe.get_doc(
			{"doctype": "User", "email": email, "first_name": email.split("@")[0], "send_welcome_email": 0}
		).insert(ignore_permissions=True)
	user = frappe.get_doc("User", email)
	user.add_roles(*roles)
	return email


def ensure_users() -> None:
	ensure_user(MAKER, ["Open Payout Maker", "Accounts User"])
	ensure_user(APPROVER, ["Open Payout Approver", "Accounts User"])
	ensure_user(VIEWER, ["Open Payout Viewer"])
	ensure_user(ACCOUNTANT, ["Accounts User"])
	ensure_user(APPROVER_WITHOUT_HR, ["Open Payout Approver", "Accounts User"])


def ensure_bank() -> str:
	if not frappe.db.exists("Bank", BANK):
		frappe.get_doc({"doctype": "Bank", "bank_name": BANK}).insert()
	return BANK


def ensure_bank_gl(account_name: str) -> str:
	"""A bank GL account of _Test Company. ERPNext lets each one back only one Bank Account."""
	name = frappe.db.get_value("Account", {"account_name": account_name, "company": COMPANY})
	if name:
		return name
	return (
		frappe.get_doc(
			{
				"doctype": "Account",
				"account_name": account_name,
				"company": COMPANY,
				"parent_account": frappe.db.get_value("Account", BANK_GL, "parent_account"),
				"account_type": "Bank",
			}
		)
		.insert()
		.name
	)


def ensure_company_bank_account(
	account_name: str = "_Test CB Current", number: str = "000111222333", gl_account: str = BANK_GL
) -> str:
	ensure_bank()
	name = frappe.db.get_value("Bank Account", {"account_name": account_name, "bank": BANK})
	if name:
		return name
	return (
		frappe.get_doc(
			{
				"doctype": "Bank Account",
				"account_name": account_name,
				"bank": BANK,
				"is_company_account": 1,
				"company": COMPANY,
				"account": gl_account,
				"bank_account_no": number,
			}
		)
		.insert()
		.name
	)


def ensure_supplier(name: str = SUPPLIER, account_no: str = "123456789012") -> tuple[str, str]:
	"""The supplier and its ERPNext Bank Account."""
	ensure_bank()
	if not frappe.db.exists("Supplier", name):
		frappe.get_doc(
			{
				"doctype": "Supplier",
				"supplier_name": name,
				"supplier_group": frappe.db.get_value("Supplier Group", {"is_group": 0})
				or "All Supplier Groups",
			}
		).insert()
	bank_account = frappe.db.get_value("Bank Account", {"party_type": "Supplier", "party": name})
	if not bank_account:
		bank_account = (
			frappe.get_doc(
				{
					"doctype": "Bank Account",
					"account_name": name,
					"bank": BANK,
					"party_type": "Supplier",
					"party": name,
					"bank_account_no": account_no,
					"branch_code": "ICIC0000001",
					"is_default": 1,
				}
			)
			.insert()
			.name
		)
	return name, bank_account


def ensure_item() -> str:
	if not frappe.db.exists("Item", ITEM):
		frappe.get_doc(
			{
				"doctype": "Item",
				"item_code": ITEM,
				"item_name": ITEM,
				"item_group": frappe.db.get_value("Item Group", {"is_group": 0}) or "All Item Groups",
				"is_stock_item": 0,
				"stock_uom": "_Test UOM",
			}
		).insert()
	return ITEM


def make_invoice(amount: float, supplier: str = SUPPLIER, credit_to: str | None = None) -> str:
	ensure_item()
	invoice = frappe.get_doc(
		{
			"doctype": "Purchase Invoice",
			"company": COMPANY,
			"supplier": supplier,
			"currency": "INR",
			"conversion_rate": 1,
			"credit_to": credit_to,
			"items": [
				{
					"item_code": ITEM,
					"qty": 1,
					"rate": amount,
					"expense_account": EXPENSE_ACCOUNT,
					"cost_center": COST_CENTER,
				}
			],
		}
	)
	invoice.insert()
	invoice.submit()
	return invoice.name


def make_journal_entry(amount: float, supplier: str = SUPPLIER) -> str:
	"""A submitted Journal Entry that books `amount` as owed to the supplier."""
	entry = frappe.get_doc(
		{
			"doctype": "Journal Entry",
			"company": COMPANY,
			"posting_date": frappe.utils.today(),
			"accounts": [
				{
					"account": EXPENSE_ACCOUNT,
					"cost_center": COST_CENTER,
					"debit_in_account_currency": amount,
				},
				{
					"account": PAYABLE_ACCOUNT,
					"party_type": "Supplier",
					"party": supplier,
					"credit_in_account_currency": amount,
				},
			],
		}
	)
	entry.insert()
	entry.submit()
	return entry.name


def ensure_connected_account(
	open_bank_account_id: str = "acc-1", partner_bank_id: int = 1, linked: bool = True
) -> str:
	"""An Open Bank Account. Only one can be linked to the ERPNext Bank Account, so others pass
	linked=False."""
	if frappe.db.exists("Open Bank Account", open_bank_account_id):
		return open_bank_account_id
	account = frappe.get_doc(
		{
			"doctype": "Open Bank Account",
			"open_bank_account_id": open_bank_account_id,
			"account_name": "Current",
			"account_number_masked": "********2333",
			"status": "active",
			"partner_bank_id": partner_bank_id,
			"is_active_in_open": 1,
			"erp_bank_account": ensure_company_bank_account() if linked else None,
		}
	)
	account.flags.from_sync = True  # as Sync Accounts creates it
	return account.insert().name


def ensure_payable_account(account_name: str = "_Test CB Payable") -> str:
	"""A second INR payable account, for invoices booked away from the supplier's default."""
	name = frappe.db.get_value("Account", {"account_name": account_name, "company": COMPANY})
	if name:
		return name
	parent = frappe.db.get_value("Account", {"name": "Creditors - _TC"}, "parent_account")
	return (
		frappe.get_doc(
			{
				"doctype": "Account",
				"account_name": account_name,
				"parent_account": parent,
				"company": COMPANY,
				"account_type": "Payable",
				"account_currency": "INR",
			}
		)
		.insert()
		.name
	)


def ensure_employee(first_name: str = "_Test CB Employee") -> tuple[str, str]:
	"""An employee and their ERPNext Bank Account. Needs HRMS."""
	ensure_bank()
	employee = frappe.db.get_value("Employee", {"first_name": first_name, "company": COMPANY})
	if not employee:
		employee = (
			frappe.get_doc(
				{
					"doctype": "Employee",
					"first_name": first_name,
					"gender": frappe.db.get_value("Gender", {}) or "Male",
					"date_of_birth": "1990-01-01",
					"date_of_joining": "2024-01-01",
					"company": COMPANY,
					"status": "Active",
				}
			)
			.insert()
			.name
		)
	bank_account = frappe.db.get_value("Bank Account", {"party_type": "Employee", "party": employee})
	if not bank_account:
		bank_account = (
			frappe.get_doc(
				{
					"doctype": "Bank Account",
					"account_name": first_name,
					"bank": BANK,
					"party_type": "Employee",
					"party": employee,
					"bank_account_no": "555566667777",
					"branch_code": "ICIC0000002",
					"is_default": 1,
				}
			)
			.insert()
			.name
		)
	return employee, bank_account


def make_expense_claim(
	employee: str, amount: float, payable_account: str, approval_status: str = "Approved"
) -> str:
	"""A submitted Expense Claim booked to payable_account. Needs HRMS."""
	claim_type = "_Test CB Travel"
	if not frappe.db.exists("Expense Claim Type", claim_type):
		frappe.get_doc(
			{
				"doctype": "Expense Claim Type",
				"expense_type": claim_type,
				"accounts": [{"company": COMPANY, "default_account": EXPENSE_ACCOUNT}],
			}
		).insert()
	claim = frappe.get_doc(
		{
			"doctype": "Expense Claim",
			"employee": employee,
			"company": COMPANY,
			"expense_approver": "Administrator",
			"approval_status": approval_status,
			"payable_account": payable_account,
			"cost_center": COST_CENTER,
			"expenses": [
				{
					"expense_date": frappe.utils.today(),
					"expense_type": claim_type,
					"amount": amount,
					"sanctioned_amount": amount,
					"cost_center": COST_CENTER,
				}
			],
		}
	).insert()
	if approval_status != "Draft":
		claim.submit()
	return claim.name
