// Copyright (c) 2026, Aerele and contributors
// For license information, please see license.txt

frappe.query_reports["Open Payout Reconciliation"] = {
	filters: [
		{
			fieldname: "company",
			label: __("Company"),
			fieldtype: "Link",
			options: "Company",
			default: frappe.defaults.get_user_default("Company"),
		},
		{
			fieldname: "open_bank_account",
			label: __("Debit Account"),
			fieldtype: "Link",
			options: "Open Bank Account",
		},
		{
			fieldname: "from_date",
			label: __("From Date"),
			fieldtype: "Date",
			default: frappe.datetime.add_months(frappe.datetime.get_today(), -1),
			reqd: 1,
		},
		{
			fieldname: "to_date",
			label: __("To Date"),
			fieldtype: "Date",
			default: frappe.datetime.get_today(),
			reqd: 1,
		},
		{
			fieldname: "status_class",
			label: __("Payout Status"),
			fieldtype: "Select",
			options: ["", "Paid", "Failed", "In Progress", "Action Needed", "Review", "Cancelled"],
		},
		{
			fieldname: "match_result",
			label: __("Match Result"),
			fieldtype: "Select",
			options: ["", "Matched", "Possible", "Not found"],
		},
	],
};
