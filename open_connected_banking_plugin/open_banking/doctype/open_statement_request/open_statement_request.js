// Copyright (c) 2026, Aerele and contributors
// For license information, please see license.txt
/* global open_banking */

frappe.ui.form.on("Open Statement Request", {
	refresh(frm) {
		if (frm.is_new()) return;
		// Lines come from the bank: they can be selected for Remove Match, never added or deleted.
		frm.set_df_property("statement_lines", "cannot_add_rows", 1);
		frm.set_df_property("statement_lines", "cannot_delete_rows", 1);

		if (frm.doc.status === "Pending" && frm.doc.mode === "Async") {
			frm.add_custom_button(__("Check Status"), () =>
				frm
					.call({ method: "check_status", doc: frm.doc, freeze: true })
					.then(() => frm.reload_doc())
			);
		}

		if (frm.doc.erp_bank_account) {
			frm.add_custom_button(__("View Bank Transactions"), () => {
				frappe.route_options = {
					bank_account: frm.doc.erp_bank_account,
					date: ["Between", [frm.doc.from_date, frm.doc.to_date]],
				};
				frappe.set_route("List", "Bank Transaction");
			});
		}
		frm.add_custom_button(__("Fetch Again"), () =>
			frappe.require("/assets/open_connected_banking_plugin/js/fetch_statement.js", () =>
				open_banking.fetch_statement({
					open_bank_account: frm.doc.open_bank_account,
					from_date: frm.doc.from_date,
					to_date: frm.doc.to_date,
					done: () => frm.reload_doc(),
				})
			)
		);

		if (frm.doc.status !== "Completed") return;
		const rows = frm.doc.statement_lines || [];
		const matched = rows.filter((row) => row.match_status === "Matched").length;
		frm.dashboard.set_headline(
			__("{0} unmatched, {1} matched of {2} lines", [
				rows.length - matched,
				matched,
				rows.length,
			])
		);

		const run = (method, args) =>
			frm.call({ method, doc: frm.doc, args, freeze: true }).then((r) => {
				const result = r.message || {};
				let message = __("Matched: {0}, Unmatched: {1}", [
					result.matched || 0,
					result.unmatched || 0,
				]);
				if (result.matched_now !== undefined) {
					message = __("Matched now: {0}", [result.matched_now]) + "<br>" + message;
				}
				if (result.removed !== undefined) {
					message = __("Matches removed: {0}", [result.removed]) + "<br>" + message;
				}
				const errors = result.errors || [];
				if (errors.length) {
					message +=
						"<br><br>" +
						errors.map((e) => frappe.utils.escape_html(String(e))).join("<br>");
				}
				frappe.msgprint({
					title: __("Matching"),
					message,
					indicator: errors.length ? "orange" : "green",
				});
				frm.reload_doc();
			});
		const group = __("Matching");
		frm.add_custom_button(__("Match by UTR"), () => run("match_by_utr"), group);
		frm.add_custom_button(
			__("Match Manually"),
			async () => {
				const { message } = await frappe.db.get_value(
					"Bank Account",
					frm.doc.erp_bank_account,
					"company"
				);
				// Company first: the tool only accepts a bank account of its selected company.
				open_reconciliation_tool({
					company: message && message.company,
					bank_account: frm.doc.erp_bank_account,
					bank_statement_from_date: frm.doc.from_date,
					bank_statement_to_date: frm.doc.to_date,
				});
			},
			group
		);
		frm.add_custom_button(
			__("Remove Match"),
			() => {
				const selected = frm.fields_dict.statement_lines.grid.get_selected_children();
				if (!selected.length) {
					frappe.msgprint(__("Select the lines whose match you want to remove."));
					return;
				}
				frappe.confirm(
					__("Remove the match on {0} selected line(s)?", [selected.length]),
					() => run("remove_match", { line_nos: selected.map((row) => row.line_no) })
				);
			},
			group
		);
		frm.add_custom_button(__("Refresh Statement"), () => run("refresh_match_status"), group);
	},
});

// The Bank Reconciliation Tool is a Single that resets its dates in onload and ignores
// route_options, so the statement's company, account and dates are applied on its refresh.
let reconciliation_tool_values = null;

frappe.ui.form.on("Bank Reconciliation Tool", {
	refresh(frm) {
		if (!reconciliation_tool_values) return;
		const values = reconciliation_tool_values;
		reconciliation_tool_values = null;
		frm.set_value(values);
	},
});

function open_reconciliation_tool(values) {
	reconciliation_tool_values = values;
	frappe.set_route("Form", "Bank Reconciliation Tool");
}
