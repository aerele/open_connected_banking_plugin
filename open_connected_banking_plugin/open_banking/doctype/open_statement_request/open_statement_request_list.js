// Copyright (c) 2026, Aerele and contributors
// For license information, please see license.txt
/* global open_banking */

frappe.listview_settings["Open Statement Request"] = {
	add_fields: ["status"],
	get_indicator(doc) {
		const colors = { Pending: "orange", Completed: "green", Failed: "red" };
		return [__(doc.status), colors[doc.status] || "gray", "status,=," + doc.status];
	},
	onload(listview) {
		listview.page.add_inner_button(__("Fetch Statement"), () =>
			frappe.require("/assets/open_connected_banking_plugin/js/fetch_statement.js", () =>
				open_banking.fetch_statement({ done: () => listview.refresh() })
			)
		);
		listview.page.add_inner_button(__("Retry Pending"), () =>
			frappe.call({
				method: "open_connected_banking_plugin.open_banking.api.retry_pending_statements",
				freeze: true,
				callback(r) {
					const result = r.message || {};
					frappe.show_alert({
						message: __("Checked {0} pending request(s)", [result.checked || 0]),
						indicator: (result.errors || []).length ? "orange" : "green",
					});
					listview.refresh();
				},
			})
		);
	},
};
