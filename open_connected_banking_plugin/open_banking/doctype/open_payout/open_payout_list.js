// Copyright (c) 2026, Aerele and contributors
// For license information, please see license.txt

frappe.listview_settings["Open Payout"] = {
	add_fields: ["status"],
	get_indicator(doc) {
		const colors = {
			Draft: "gray",
			Initiating: "orange",
			"Awaiting OTP": "yellow",
			Submitting: "orange",
			Submitted: "blue",
			Completed: "green",
			"Partially Completed": "orange",
			Failed: "red",
			"Needs Review": "red",
			Cancelled: "gray",
			Closed: "gray",
		};
		return [__(doc.status), colors[doc.status] || "gray", "status,=," + doc.status];
	},
	onload(listview) {
		// Refresh Status checks each payout in a background job; a check that fails says so here.
		frappe.realtime.off("open_payout_refresh_failed");
		frappe.realtime.on("open_payout_refresh_failed", (data) => {
			if (!data || !data.error) return;
			frappe.show_alert(
				{ message: frappe.utils.escape_html(data.error), indicator: "red" },
				10
			);
		});
		const refresh = (names) => {
			if (!names.length) {
				frappe.show_alert({ message: __("Nothing to refresh"), indicator: "orange" });
				return;
			}
			frappe.call({
				method: "open_connected_banking_plugin.open_banking.api.refresh_payouts",
				args: { names },
				freeze: true,
				callback(r) {
					const result = r.message || {};
					const errors = result.errors || [];
					frappe.show_alert({
						message: __("Checking {0} payout(s) with Open in the background", [
							result.queued || 0,
						]),
						indicator: errors.length ? "orange" : "green",
					});
					if (errors.length) {
						frappe.msgprint(
							errors.map((e) => frappe.utils.escape_html(String(e))).join("<br>")
						);
					}
					listview.refresh();
				},
			});
		};
		listview.page.add_inner_button(__("Refresh Status"), () => {
			const checked = listview.get_checked_items(true);
			if (checked.length) {
				refresh(checked);
				return;
			}
			frappe.db
				.get_list("Open Payout", {
					fields: ["name"],
					limit: 200,
					filters: { status: ["in", ["Submitted", "Needs Review"]] },
				})
				.then((rows) => refresh(rows.map((row) => row.name)));
		});
	},
};
