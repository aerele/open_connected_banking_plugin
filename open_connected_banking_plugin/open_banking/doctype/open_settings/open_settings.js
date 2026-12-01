// Copyright (c) 2026, Aerele and contributors
// For license information, please see license.txt

frappe.ui.form.on("Open Settings", {
	refresh(frm) {
		frm.toggle_display("environment", !!(frm.doc.__onload || {}).sandbox);
		frm.add_custom_button(__("Test Connection"), () => {
			if (frm.is_dirty()) {
				frappe.msgprint(__("Save the settings first."));
				return;
			}
			frm.call({
				method: "test_connection",
				doc: frm.doc,
				freeze: true,
				freeze_message: __("Calling Open..."),
			}).then((r) => {
				const result = r.message || {};
				frappe.msgprint({
					title: result.ok ? __("Connected") : __("Connection Failed"),
					message: frappe.utils.escape_html(result.message || ""),
					indicator: result.ok ? "green" : "red",
				});
				frm.reload_doc();
			});
		});
		frm.add_custom_button(__("View API Audit Log"), () =>
			frappe.set_route("List", "Open API Log")
		);
	},
});
