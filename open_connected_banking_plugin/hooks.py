app_name = "open_connected_banking_plugin"
app_title = "Open Connected Banking"
app_publisher = "Aerele"
app_description = "Open Connected Banking for ERPNext: balances, statements, payouts and reconciliation"
app_email = "hello@aerele.in"
app_license = "mit"

required_apps = ["erpnext"]

# Send non-GET requests for this app's endpoints as native `application/json` bodies.
use_json_request_body = True
export_python_type_annotations = True
require_type_annotated_api_methods = True

# Open's webhooks carry a Basic header that Frappe would read as its own login; see webhooks.py.
before_request = ["open_connected_banking_plugin.open_banking.webhooks.before_request"]

after_install = "open_connected_banking_plugin.install.add_indexes"
after_migrate = "open_connected_banking_plugin.install.add_indexes"

doc_events = {
	"Payment Entry": {
		"on_submit": "open_connected_banking_plugin.open_banking.services.payouts.on_payment_entry_submit",
		"on_cancel": "open_connected_banking_plugin.open_banking.services.payouts.on_payment_entry_cancel",
	}
}

scheduler_events = {
	"hourly": [
		"open_connected_banking_plugin.open_banking.jobs.refresh_balances",
		"open_connected_banking_plugin.open_banking.jobs.recheck_settled_payouts",
	],
	"daily": [
		"open_connected_banking_plugin.open_banking.jobs.sync_accounts",
		"open_connected_banking_plugin.open_banking.jobs.purge_old_api_logs",
	],
	"cron": {
		"*/10 * * * *": ["open_connected_banking_plugin.open_banking.jobs.poll_pending_statements"],
		"*/5 * * * *": ["open_connected_banking_plugin.open_banking.jobs.poll_payouts"],
	},
}
