// Copyright (c) 2026, Aerele and contributors
// For license information, please see license.txt
/* global open_banking */

frappe.provide("open_banking");

open_banking.fetch_statement = function (opts = {}) {
	const today = frappe.datetime.get_today();

	const describe = (result) => {
		if (result.queued) {
			return __(
				"The range is long, so the statement is fetched in {0} parts in the background. Check Open Statement Requests in a minute.",
				[result.windows]
			);
		}
		return (result.results || [])
			.map((r) => {
				const range =
					"<b>" +
					frappe.datetime.str_to_user(r.from_date) +
					" - " +
					frappe.datetime.str_to_user(r.to_date) +
					"</b>: ";
				if (r.status === "Completed") {
					let text = __("{0} new transaction(s) added, {1} already in ERPNext.", [
						r.lines_imported,
						r.lines_skipped,
					]);
					if (r.lines_failed)
						text += " " + __("{0} could not be imported.", [r.lines_failed]);
					return range + text;
				}
				if (r.status === "Pending") {
					return (
						range +
						__(
							"The bank is still preparing this statement. It is checked again automatically."
						)
					);
				}
				return (
					range +
					__("The statement could not be fetched.") +
					(r.error_message ? " " + frappe.utils.escape_html(r.error_message) : "")
				);
			})
			.join("<br>");
	};

	const dialog = new frappe.ui.Dialog({
		title: __("Fetch Statement"),
		fields: [
			{
				fieldname: "open_bank_account",
				fieldtype: "Link",
				options: "Open Bank Account",
				label: __("Bank Account"),
				reqd: 1,
				default: opts.open_bank_account || "",
				get_query: () => ({
					filters: { status: "active", erp_bank_account: ["is", "set"] },
				}),
			},
			{
				fieldname: "from_date",
				fieldtype: "Date",
				label: __("From Date"),
				reqd: 1,
				default: opts.from_date || frappe.datetime.add_days(today, -7),
			},
			{
				fieldname: "to_date",
				fieldtype: "Date",
				label: __("To Date"),
				reqd: 1,
				default: opts.to_date || today,
			},
		],
		primary_action_label: __("Fetch"),
		primary_action(values) {
			dialog.hide();
			frappe.call({
				method: "open_connected_banking_plugin.open_banking.api.fetch_statement",
				args: values,
				freeze: true,
				freeze_message: __("Fetching the statement from the bank..."),
				callback(r) {
					const result = r.message || {};
					const ok =
						result.queued ||
						(result.results || []).every((x) => x.status === "Completed");
					frappe.msgprint({
						title: __("Statement"),
						message: describe(result),
						indicator: ok ? "green" : "orange",
					});
					if (opts.done) opts.done(result);
				},
			});
		},
	});
	dialog.show();
};
