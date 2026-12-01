// Copyright (c) 2026, Aerele and contributors
// For license information, please see license.txt
/* global open_banking */

const OPEN_BANKING_API = "open_connected_banking_plugin.open_banking.api.";

frappe.ui.form.on("Open Bank Account", {
	setup(frm) {
		frm.set_query("erp_bank_account", () => ({ filters: { is_company_account: 1 } }));
	},

	refresh(frm) {
		frm.toggle_display("is_sandbox", !!(frm.doc.__onload || {}).sandbox);
		if (frm.is_new()) return;

		if (frm.doc.redirect_url && frm.doc.status === "initiated") {
			frm.add_custom_button(__("Complete Account Linking"), () => {
				if (!/^https:\/\/([a-z0-9-]+\.)*open\.money\//.test(frm.doc.redirect_url)) {
					frappe.throw(__("Unexpected linking URL. Not opening it."));
				}
				window.open(frm.doc.redirect_url, "_blank", "noopener");
			});
		}

		frm.add_custom_button(
			__("Refresh Balance"),
			() =>
				frappe.call({
					method: OPEN_BANKING_API + "refresh_balances",
					args: { open_bank_account: frm.doc.name },
					freeze: true,
					freeze_message: __("Fetching the balance..."),
					callback: () => frm.reload_doc(),
				}),
			__("Actions")
		);

		frm.add_custom_button(
			__("Fetch Statement"),
			() =>
				frappe.require("/assets/open_connected_banking_plugin/js/fetch_statement.js", () =>
					open_banking.fetch_statement({ open_bank_account: frm.doc.name })
				),
			__("Actions")
		);
	},
});
