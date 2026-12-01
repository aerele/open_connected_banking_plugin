// Copyright (c) 2026, Aerele and contributors
// For license information, please see license.txt

frappe.listview_settings["Open Bank Account"] = {
	onload(listview) {
		const api = "open_connected_banking_plugin.open_banking.api.";

		listview.page.add_inner_button(__("Sync Accounts"), () =>
			frappe.call({
				method: api + "sync_accounts",
				freeze: true,
				freeze_message: __("Syncing accounts..."),
				callback(r) {
					const result = r.message || {};
					let message = __("{0} account(s) checked: {1} added, {2} updated.", [
						cint(result.total),
						cint(result.created),
						cint(result.updated),
					]);
					if (cint(result.no_longer_in_open)) {
						message +=
							"<br><br>" +
							__(
								"{0} account(s) are no longer returned by Open. Their records are kept and marked as not present in Open.",
								[cint(result.no_longer_in_open)]
							);
					}
					frappe.msgprint({
						title: __("Accounts Synced"),
						message,
						indicator: cint(result.no_longer_in_open) ? "orange" : "green",
					});
					listview.refresh();
				},
			})
		);

		listview.page.add_inner_button(__("Refresh Balances"), () =>
			frappe.call({
				method: api + "refresh_balances",
				freeze: true,
				freeze_message: __("Fetching the latest balances..."),
				callback(r) {
					const result = r.message || {};
					frappe.show_alert(
						{
							message: __("Balances refreshed for {0} account(s).", [
								cint(result.updated),
							]),
							indicator: "green",
						},
						6
					);
					if (cint(result.not_synced)) {
						frappe.msgprint({
							title: __("Please Check"),
							indicator: "orange",
							message: __(
								"{0} account(s) returned by Open are not in ERPNext yet. Click Sync Accounts, then refresh the balances again.",
								[cint(result.not_synced)]
							),
						});
					}
					listview.refresh();
				},
			})
		);

		frappe.call({ method: api + "get_boot_flags" }).then((r) => {
			if (!(r.message || {}).sandbox) return;
			listview.page.add_inner_button(__("Link Sandbox Account"), () =>
				frappe.prompt(
					[
						{
							fieldname: "partner_bank_id",
							fieldtype: "Int",
							label: __("Partner Bank ID"),
							reqd: 1,
							default: 1,
						},
					],
					(values) =>
						frappe.call({
							method: api + "start_sandbox_linking",
							args: values,
							freeze: true,
							callback(res) {
								const url = (res.message || {}).redirect_url;
								if (!url) return;
								window.open(url, "_blank", "noopener");
								frappe.msgprint({
									title: __("Complete the Linking"),
									indicator: "blue",
									message: __(
										"A new tab was opened to link the sandbox account. Finish the steps there, then click Sync Accounts."
									),
								});
							},
						}),
					__("Link Sandbox Account")
				)
			);
		});
	},
};
