// Copyright (c) 2026, Aerele and contributors
// For license information, please see license.txt

const OPEN_PAYOUT_API = "open_connected_banking_plugin.open_banking.api.";
const OPEN_PAYOUT_TERMINAL = [
	"Draft",
	"Cancelled",
	"Completed",
	"Failed",
	"Partially Completed",
	"Closed",
];
const BANK_RESULT_STATUSES = [
	"Submitted",
	"Completed",
	"Partially Completed",
	"Failed",
	"Needs Review",
];
const OPEN_PAYOUT_SETTLED = [
	"Submitted",
	"Completed",
	"Partially Completed",
	"Needs Review",
	"Closed",
];
const OPEN_PAYOUT_COLORS = {
	Draft: "gray",
	Initiating: "orange",
	"Awaiting OTP": "orange",
	Submitting: "orange",
	Submitted: "blue",
	Completed: "green",
	"Partially Completed": "yellow",
	Failed: "red",
	"Needs Review": "red",
	Cancelled: "gray",
	Closed: "gray",
};

frappe.ui.form.on("Open Payout", {
	setup(frm) {
		frm.set_query("open_bank_account", () => ({
			filters: { status: "active", is_active_in_open: 1, erp_bank_account: ["is", "set"] },
		}));
		frm.set_query("beneficiary_bank_account", "payout_lines", (doc, cdt, cdn) => {
			const row = locals[cdt][cdn];
			return { filters: { party_type: row.party_type, party: row.party, disabled: 0 } };
		});
	},

	onload(frm) {
		if (frm.is_new() && !frm.doc.transaction_type) {
			frappe.call({ method: OPEN_PAYOUT_API + "get_boot_flags" }).then((r) => {
				const default_type = (r.message || {}).default_transaction_type;
				if (default_type && !frm.doc.transaction_type) {
					frm.set_value("transaction_type", default_type);
				}
			});
		}
		frappe.realtime.off("open_payout_update");
		frappe.realtime.on("open_payout_update", (data) => {
			if (!data || data.name !== frm.doc.name) return;
			if (data.message) {
				frappe.show_alert(
					{
						message: frappe.utils.escape_html(data.message),
						indicator: data.failed ? "red" : "green",
					},
					8
				);
			}
			frm.reload_doc().then(() => {
				if (data.show_result) open_payout.show_result(frm, data.payment_entries);
			});
		});
	},

	refresh(frm) {
		const onload = frm.doc.__onload || {};
		const grid = frm.fields_dict.payout_lines.grid;
		grid.update_docfield_property("test_prefix", "hidden", onload.sandbox ? 0 : 1);
		if (!onload.hrms) {
			grid.update_docfield_property(
				"source_doctype",
				"options",
				"Purchase Invoice\nJournal Entry"
			);
		}
		frm.toggle_display("environment", !!onload.sandbox);

		if (frm.is_new()) {
			frm.add_custom_button(__("Pay Bills"), () => open_payout.pay_bills(frm));
			return;
		}
		const status = frm.doc.status;
		frm.page.set_indicator(__(status), OPEN_PAYOUT_COLORS[status] || "gray");
		frm.set_df_property("payout_lines", "read_only", status === "Draft" ? 0 : 1);

		if (status === "Draft") {
			frm.add_custom_button(__("Pay Bills"), () => open_payout.pay_bills(frm));
			if (!frm.is_dirty()) {
				frm.add_custom_button(__("Initiate with Open"), () =>
					open_payout.initiate(frm)
				).addClass("btn-primary");
			}
		}
		if (status === "Awaiting OTP") {
			frm.add_custom_button(__("Enter OTP & Submit"), () =>
				open_payout.submit_otp(frm)
			).addClass("btn-primary");
		}
		const never_submitted = status === "Needs Review" && !frm.doc.submitted_at;
		if (["Draft", "Awaiting OTP"].includes(status) || never_submitted) {
			frm.add_custom_button(
				__("Cancel Payout"),
				() =>
					frappe.confirm(
						__(
							"Cancel this payout? Open has no cancel call, so an initiated batch's OTP simply lapses."
						),
						() => open_payout.call(frm, "cancel_payout")
					),
				__("Actions")
			);
		}
		if (status === "Needs Review" && frappe.user.has_role("Open Payout Approver")) {
			frm.add_custom_button(__("Close Payout"), () => open_payout.close(frm), __("Actions"));
		}
		// In flight too: the server answers "still running" until the call is stale, then reads the batch.
		if (!OPEN_PAYOUT_TERMINAL.includes(status)) {
			frm.add_custom_button(__("Refresh Status"), () =>
				open_payout.call(frm, "refresh_status").then(() => {
					if (BANK_RESULT_STATUSES.includes(frm.doc.status))
						open_payout.show_result(frm);
				})
			);
		}

		const unposted = (frm.doc.payout_lines || []).filter(
			(line) => line.status_class === "Paid" && !line.payment_entry
		);
		if (unposted.length && OPEN_PAYOUT_SETTLED.includes(status)) {
			frm.add_custom_button(
				__("Create Payment Entries"),
				() => open_payout.call(frm, "create_payment_entries"),
				__("Actions")
			);
			const without_reference = unposted.filter((line) => !line.bank_txn_ref_id).length;
			if (without_reference) {
				frm.add_custom_button(
					__("Create Payment Entries (no bank reference)"),
					() =>
						frappe.confirm(
							__(
								"The bank sent no reference for {0} line(s). Create the Payment Entries anyway?",
								[without_reference]
							),
							() =>
								open_payout.call(frm, "create_payment_entries", {
									allow_missing_reference: 1,
								})
						),
					__("Actions")
				);
			}
		}
	},
});

frappe.ui.form.on("Open Payout Line", {
	source_name(frm, cdt, cdn) {
		const row = locals[cdt][cdn];
		if (!row.source_doctype || !row.source_name) return;
		frappe.call({
			method: OPEN_PAYOUT_API + "get_source_info",
			args: { doctype: row.source_doctype, name: row.source_name },
			callback(r) {
				const info = r.message || {};
				const values = {
					party_type: info.party_type,
					party: info.party,
					beneficiary_bank_account: info.beneficiary_bank_account,
					vendor_name: info.vendor_name,
				};
				if (info.outstanding !== null && info.outstanding !== undefined) {
					values.amount = info.outstanding;
				}
				frappe.model.set_value(cdt, cdn, values);
			},
		});
	},
});

const open_payout = {};

open_payout.call = function (frm, method, args) {
	// Always send an object: Frappe passes a missing `args` to the method as a positional None.
	return frm.call({ method, doc: frm.doc, args: args || {}, freeze: true }).then(async (r) => {
		const result = r.message || {};
		if (result.error) {
			frappe.msgprint({
				title: __("Not Completed"),
				message: frappe.utils.escape_html(result.error),
				indicator: "red",
			});
		} else if (result.message) {
			frappe.show_alert({
				message: frappe.utils.escape_html(result.message),
				indicator: "green",
			});
		}
		await frm.reload_doc();
	});
};

open_payout.close = function (frm) {
	const dialog = new frappe.ui.Dialog({
		title: __("Close Payout"),
		fields: [
			{
				fieldtype: "HTML",
				options: `<p>${__(
					"Close the payout only after the bank confirms which lines were not paid. Those lines release their invoices and claims, so another payout can pay them. Refresh the status first."
				)}</p>`,
			},
			{ fieldname: "reason", fieldtype: "Small Text", label: __("Reason"), reqd: 1 },
		],
		primary_action_label: __("Close Payout"),
		primary_action(values) {
			dialog.hide();
			open_payout.call(frm, "close_payout", { reason: values.reason });
		},
	});
	dialog.show();
};

open_payout.show_result = function (frm, payment_entries) {
	const labels = { Paid: __("Paid"), Failed: __("Failed") };
	const dialog = new frappe.ui.Dialog({
		title: __("Transfer Result"),
		size: "large",
		fields: [
			{
				fieldname: "lines",
				fieldtype: "Table",
				read_only: 1,
				cannot_add_rows: 1,
				cannot_delete_rows: 1,
				data: (frm.doc.payout_lines || []).map((line) => ({
					vendor_name: line.vendor_name || line.party,
					amount: line.amount,
					result: labels[line.status_class] || __("In Progress"),
					bank_txn_ref_id: line.bank_txn_ref_id,
				})),
				fields: [
					{
						fieldname: "vendor_name",
						fieldtype: "Data",
						label: __("Beneficiary"),
						in_list_view: 1,
						read_only: 1,
					},
					{
						fieldname: "amount",
						fieldtype: "Currency",
						label: __("Amount"),
						in_list_view: 1,
						read_only: 1,
					},
					{
						fieldname: "result",
						fieldtype: "Data",
						label: __("Result"),
						in_list_view: 1,
						read_only: 1,
					},
					{
						fieldname: "bank_txn_ref_id",
						fieldtype: "Data",
						label: __("Bank Reference (UTR)"),
						in_list_view: 1,
						read_only: 1,
					},
				],
			},
			{
				fieldname: "payment_entries",
				fieldtype: "Int",
				label: __("Payment Entries Created"),
				read_only: 1,
				hidden: payment_entries ? 0 : 1,
				default: payment_entries || 0,
			},
		],
		primary_action_label: __("Close"),
		primary_action() {
			dialog.hide();
		},
	});
	dialog.show();
};

open_payout.initiate = function (frm) {
	const live = frm.doc.environment === "Production";
	frappe.confirm(
		__("Send {0} payout line(s) totalling {1} to Open? An OTP is then sent for approval.", [
			frm.doc.payout_lines.length,
			format_currency(frm.doc.total_amount, frm.doc.currency),
		]) + (live ? "<br><br><b>" + __("This moves real money.") + "</b>" : ""),
		() => open_payout.call(frm, "initiate")
	);
};

open_payout.submit_otp = async function (frm) {
	if (frappe.session.user === frm.doc.initiated_by) {
		frappe.msgprint({
			title: __("Not Allowed"),
			indicator: "red",
			message: __(
				"The person who initiated a payout cannot approve it. Ask another approver."
			),
		});
		return;
	}
	const needs = (await frm.call("get_otp_requirements")).message || {};
	const dialog = new frappe.ui.Dialog({
		title: __("Approve and Submit"),
		size: "large",
		fields: [
			{
				fieldname: "lines",
				fieldtype: "Table",
				label: __("Payout Lines"),
				read_only: 1,
				cannot_add_rows: 1,
				cannot_delete_rows: 1,
				data: (frm.doc.payout_lines || []).map((line) => ({
					vendor_name: line.vendor_name,
					account_number_masked: line.account_number_masked,
					ifsc: line.ifsc,
					amount: line.amount,
				})),
				fields: [
					{
						fieldname: "vendor_name",
						fieldtype: "Data",
						label: __("Beneficiary"),
						in_list_view: 1,
						read_only: 1,
					},
					{
						fieldname: "account_number_masked",
						fieldtype: "Data",
						label: __("Account No."),
						in_list_view: 1,
						read_only: 1,
					},
					{
						fieldname: "ifsc",
						fieldtype: "Data",
						label: __("IFSC"),
						in_list_view: 1,
						read_only: 1,
					},
					{
						fieldname: "amount",
						fieldtype: "Currency",
						label: __("Amount"),
						in_list_view: 1,
						read_only: 1,
					},
				],
			},
			{
				fieldname: "total",
				fieldtype: "Currency",
				label: __("Total"),
				read_only: 1,
				default: frm.doc.total_amount,
			},
			// Password: the OTP is not shown on screen.
			{ fieldname: "otp", fieldtype: "Password", label: __("OTP"), reqd: 1 },
			{
				fieldname: "transaction_token",
				fieldtype: "Data",
				label: __("Transaction Token"),
				reqd: needs.transaction_token ? 1 : 0,
				hidden: needs.transaction_token ? 0 : 1,
			},
			{
				fieldname: "beneficiary_lei",
				fieldtype: "Data",
				label: __("Beneficiary LEI (20 characters)"),
				reqd: needs.beneficiary_lei ? 1 : 0,
				hidden: needs.beneficiary_lei ? 0 : 1,
			},
		],
		primary_action_label: __("Submit"),
		primary_action(values) {
			dialog.hide();
			open_payout.call(frm, "submit_otp", {
				otp: values.otp,
				transaction_token: values.transaction_token,
				beneficiary_lei: values.beneficiary_lei,
			});
		},
	});
	dialog.show();
};

open_payout.pay_bills = function (frm) {
	if (!frm.doc.open_bank_account) {
		frappe.msgprint(__("Choose the debit account first."));
		return;
	}
	const used = new Set((frm.doc.bills || []).map((bill) => bill.reference_name));
	(frm.doc.payout_lines || []).forEach((line) => {
		if (line.source_doctype === "Purchase Invoice" && line.source_name)
			used.add(line.source_name);
	});

	const selected = () => dialog.fields_dict.bills.grid.get_selected_children();
	const update_total = () => {
		const rows = selected();
		dialog.set_value(
			"total",
			rows.reduce((sum, row) => sum + flt(row.allocate), 0)
		);
		dialog.set_value("selected_count", rows.length);
	};
	const load = () => {
		const supplier = dialog.get_value("supplier");
		if (!supplier) return;
		frappe.call({
			method: OPEN_PAYOUT_API + "get_outstanding_bills",
			args: {
				supplier,
				company: frm.doc.company,
				currency: frm.doc.currency,
				payout: frm.is_new() ? null : frm.doc.name,
			},
			callback(r) {
				const result = r.message || {};
				const rows = (result.bills || [])
					.filter((bill) => !used.has(bill.name))
					.map((bill) => ({
						reference_name: bill.name,
						bill_no: bill.bill_no,
						due_date: bill.due_date,
						outstanding: bill.outstanding,
						available: bill.available,
						allocate: bill.available,
					}));
				dialog.fields_dict.bills.df.data = rows;
				dialog.fields_dict.bills.grid.refresh();
				dialog.set_value("unallocated_advance", result.unallocated_advance || 0);
				dialog.set_df_property(
					"unallocated_advance",
					"hidden",
					flt(result.unallocated_advance) > 0 ? 0 : 1
				);
				update_total();
			},
		});
	};

	const dialog = new frappe.ui.Dialog({
		title: __("Pay Bills"),
		size: "extra-large",
		fields: [
			{
				fieldname: "supplier",
				fieldtype: "Link",
				options: "Supplier",
				label: __("Supplier"),
				reqd: 1,
				onchange: load,
			},
			{
				fieldname: "unallocated_advance",
				fieldtype: "Currency",
				label: __("Unallocated Advances"),
				description: __("Consider settling advances before paying more."),
				read_only: 1,
				hidden: 1,
			},
			{
				fieldname: "bills",
				fieldtype: "Table",
				label: __("Outstanding Bills"),
				cannot_add_rows: 1,
				cannot_delete_rows: 1,
				in_place_edit: 1,
				data: [],
				fields: [
					{
						fieldname: "reference_name",
						fieldtype: "Data",
						label: __("Bill"),
						read_only: 1,
						in_list_view: 1,
						columns: 2,
					},
					{
						fieldname: "bill_no",
						fieldtype: "Data",
						label: __("Supplier Invoice No"),
						read_only: 1,
						in_list_view: 1,
						columns: 2,
					},
					{
						fieldname: "due_date",
						fieldtype: "Date",
						label: __("Due Date"),
						read_only: 1,
						in_list_view: 1,
						columns: 2,
					},
					{
						fieldname: "outstanding",
						fieldtype: "Currency",
						label: __("Outstanding"),
						read_only: 1,
					},
					{
						fieldname: "available",
						fieldtype: "Currency",
						label: __("Outstanding"),
						read_only: 1,
						in_list_view: 1,
						columns: 2,
					},
					{
						fieldname: "allocate",
						fieldtype: "Currency",
						label: __("Pay Now"),
						in_list_view: 1,
						columns: 2,
						onchange: () => update_total(),
					},
				],
			},
			{
				fieldname: "selected_count",
				fieldtype: "Int",
				label: __("Bills Selected"),
				read_only: 1,
			},
			{ fieldname: "total", fieldtype: "Currency", label: __("Total to Pay"), read_only: 1 },
		],
		primary_action_label: __("Add to Payout"),
		primary_action() {
			const rows = selected();
			if (!rows.length) {
				frappe.msgprint(__("Tick at least one bill."));
				return;
			}
			for (const row of rows) {
				if (flt(row.allocate) <= 0) {
					frappe.msgprint(__("Enter an amount for {0}.", [row.reference_name]));
					return;
				}
				if (flt(row.allocate) > flt(row.available) + 0.005) {
					frappe.msgprint(
						__("{0}: the amount is more than the {1} available.", [
							row.reference_name,
							format_currency(row.available, frm.doc.currency),
						])
					);
					return;
				}
			}
			const supplier = dialog.get_value("supplier");
			frappe.call({
				method: OPEN_PAYOUT_API + "get_party_bank_account",
				args: { party_type: "Supplier", party: supplier },
				callback(r) {
					const bank = r.message || {};
					const group = frappe.utils.get_random(10);
					(frm.doc.payout_lines || [])
						.filter(
							(line) =>
								!line.source_name && !line.is_bill_payment && !flt(line.amount)
						)
						.forEach((line) => frappe.model.clear_doc(line.doctype, line.name));
					frm.add_child("payout_lines", {
						source_doctype: "Purchase Invoice",
						is_bill_payment: 1,
						bill_group: group,
						party_type: "Supplier",
						party: supplier,
						beneficiary_bank_account: bank.beneficiary_bank_account,
						vendor_name: bank.vendor_name,
						amount: rows.reduce((sum, row) => sum + flt(row.allocate), 0),
					});
					rows.forEach((row) =>
						frm.add_child("bills", {
							bill_group: group,
							reference_doctype: "Purchase Invoice",
							reference_name: row.reference_name,
							bill_no: row.bill_no,
							due_date: row.due_date,
							outstanding: row.outstanding,
							allocated_amount: flt(row.allocate),
						})
					);
					frm.refresh_field("payout_lines");
					frm.refresh_field("bills");
					frm.dirty();
					dialog.hide();
					if (!bank.beneficiary_bank_account) {
						frappe.msgprint({
							indicator: "orange",
							title: __("Bank Account Missing"),
							message: __(
								"This supplier has no ERPNext Bank Account. Add one with the account number and IFSC, then choose it on the payout line."
							),
						});
					}
				},
			});
		},
	});
	dialog.fields_dict.bills.grid.wrapper.on("change", ".grid-row-check", () =>
		setTimeout(update_total, 50)
	);
	dialog.show();
};
