from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import frappe
import requests
from frappe.deferred_insert import insert_record
from frappe.tests import IntegrationTestCase
from frappe.utils import add_days, now_datetime

from open_connected_banking_plugin.open_banking import client, open_provider
from open_connected_banking_plugin.open_banking.client import OpenClient
from open_connected_banking_plugin.open_banking.jobs import purge_old_api_logs
from open_connected_banking_plugin.open_banking.open_provider import OpenProvider
from open_connected_banking_plugin.open_banking.providers import (
	BankingProviderError,
	StatementNotReady,
	StatementRequestUnknown,
	TransferLine,
)
from open_connected_banking_plugin.open_banking.utils import (
	ACTION_NEEDED,
	FAILED,
	IN_PROGRESS,
	PAID,
	REVIEW,
)

ACCESS_KEY = "live_access_key"
SECRET_KEY = "live_secret_key"


def response(status_code=200, body=None, headers=None):
	res = MagicMock()
	res.status_code = status_code
	res.headers = headers or {}
	if isinstance(body, Exception):
		res.json.side_effect = body
	else:
		res.json.return_value = body if body is not None else {"status": "success", "data": {}}
	return res


def configure(log_bodies: int = 0, access_key: str = ACCESS_KEY, environment: str | None = None):
	settings = frappe.get_single("Open Settings")
	settings.update(
		{
			"environment": environment or ("Sandbox" if access_key.startswith("sb_") else "Production"),
			"base_url": "https://banking-api.open.money",
			"sub_merchant_id": "SM1",
			"access_key": access_key,
			"secret_key": SECRET_KEY,
			"log_request_bodies": log_bodies,
			"log_response_bodies": log_bodies,
		}
	)
	settings.save()


def insert_now(doctype: str, records: list[dict]) -> None:
	for record in records:
		insert_record(record, doctype)


class OpenTestCase(IntegrationTestCase):
	"""API logs are inserted in the test's transaction instead of the Redis queue, which a
	rollback would not clear."""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		log = patch(
			"open_connected_banking_plugin.open_banking.client.deferred_insert", side_effect=insert_now
		)
		log.start()
		cls.addClassCleanup(log.stop)


class TestOpenClient(OpenTestCase):
	def setUp(self):
		super().setUp()
		configure()
		sleep = patch("open_connected_banking_plugin.open_banking.client.time.sleep")
		sleep.start()
		self.addCleanup(sleep.stop)

	@patch("open_connected_banking_plugin.open_banking.client.SESSION.get")
	def test_get_sends_auth_and_sub_merchant(self, get):
		get.return_value = response()
		OpenClient().get("/v1/x", {"limit": 1})
		kwargs = get.call_args.kwargs
		self.assertEqual(kwargs["headers"]["Authorization"], f"Bearer {ACCESS_KEY}:{SECRET_KEY}")
		self.assertEqual(kwargs["params"], {"limit": 1, "sub_merchant_id": "SM1"})
		self.assertTrue(kwargs["timeout"])

	@patch("open_connected_banking_plugin.open_banking.client.SESSION.get")
	def test_get_retries_server_errors(self, get):
		get.side_effect = [response(503), requests.Timeout(), response(200)]
		self.assertEqual(OpenClient().get("/v1/x").status_code, 200)
		self.assertEqual(get.call_count, 3)

	@patch("open_connected_banking_plugin.open_banking.client.SESSION.get")
	def test_get_gives_up_after_retries(self, get):
		get.return_value = response(500)
		with self.assertRaises(BankingProviderError):
			OpenClient().get("/v1/x")
		self.assertEqual(get.call_count, 3)

	@patch("open_connected_banking_plugin.open_banking.client.SESSION.post")
	def test_post_is_never_retried(self, post):
		post.side_effect = requests.Timeout()
		with self.assertRaises(BankingProviderError) as ctx:
			OpenClient().post("/v1/y", {"a": 1})
		self.assertEqual(post.call_count, 1)
		self.assertFalse(ctx.exception.definitive)

	def test_ambiguous_4xx_is_not_definitive(self):
		for status in (None, 408, 409, 410, 423, 425, 429, 500, 503):
			self.assertFalse(BankingProviderError("x", http_status=status).definitive, status)
		for status in (400, 401, 403, 404, 422):
			self.assertTrue(BankingProviderError("x", http_status=status).definitive, status)

	@patch("open_connected_banking_plugin.open_banking.client.SESSION.get")
	@patch("open_connected_banking_plugin.open_banking.client.SESSION.post")
	def test_money_moving_calls_are_logged_without_redis(self, post, get):
		post.return_value = get.return_value = response()
		with patch("open_connected_banking_plugin.open_banking.client.deferred_insert") as deferred:
			OpenClient().post("/v1/transfer/initiate", {"a": 1}, batch_id="BATCH-DIRECT")
			deferred.assert_not_called()
			self.assertTrue(frappe.db.exists("Open API Log", {"batch_id": "BATCH-DIRECT"}))
			OpenClient().get("/v1/balance")
			deferred.assert_called_once()

	def test_parse_error_envelope(self):
		with self.assertRaises(BankingProviderError) as ctx:
			OpenClient.parse(
				response(400, {"status": "failure", "error": {"code": "OPN_1", "message": "Bad"}})
			)
		self.assertEqual(ctx.exception.code, "OPN_1")
		self.assertTrue(ctx.exception.definitive)
		with self.assertRaises(BankingProviderError):
			OpenClient.parse(response(200, ValueError("not json")))

	@patch("open_connected_banking_plugin.open_banking.client.SESSION.get")
	def test_pages_follow_the_cursor(self, get):
		get.side_effect = [
			response(
				body={"data": [{"id": 1}], "meta": {"pagination": {"has_more": True, "next_cursor": "c2"}}}
			),
			response(body={"data": {"items": [{"id": 2}]}, "meta": {"pagination": {"has_more": False}}}),
		]
		self.assertEqual([row["id"] for row in OpenClient().pages("/v1/x", "items")], [1, 2])
		self.assertEqual(get.call_args.kwargs["params"]["cursor"], "c2")

	@patch("open_connected_banking_plugin.open_banking.client.SESSION.post")
	def test_api_log_masks_secrets(self, post):
		configure(log_bodies=1)
		post.return_value = response(body={"status": "success", "data": {"otp": "999999"}})
		OpenClient().post(
			"/v1/transfer/submit",
			{"otp": "123456", "bank_account_number": "123456789012", "vendor_name": "Acme"},
			batch_id="BATCH-LOG",
		)
		log = frappe.get_last_doc("Open API Log", filters={"batch_id": "BATCH-LOG"})
		self.assertNotIn("123456", log.request_body)
		self.assertNotIn("123456789012", log.request_body)
		self.assertIn("Acme", log.request_body)
		self.assertNotIn("999999", log.response_body)


class TestOpenProvider(OpenTestCase):
	def setUp(self):
		super().setUp()
		configure()

	def test_status_classification(self):
		cases = {
			"SUCCESS": PAID,
			"failed": FAILED,
			"returned": FAILED,
			"invalid_otp": ACTION_NEEDED,
			"Pending From Bank": IN_PROGRESS,
			"something_new": REVIEW,
			None: REVIEW,
		}
		for raw, expected in cases.items():
			self.assertEqual(open_provider.classify_status(raw), expected, raw)

	def test_display_name_and_bank_label(self):
		self.assertEqual(open_provider.display_name({"account_name": "  Ops  "}), "Ops")
		self.assertEqual(
			open_provider.display_name({"account_number": "XX1234", "ifsc": "HDFC0001234"}), "HDFC ****1234"
		)
		self.assertEqual(open_provider.bank_label({"partner_bank_id": 12}), "AXIS")
		self.assertEqual(open_provider.bank_label({"partner_bank_id": 77}), "Partner 77")

	def test_statement_line_key_falls_back_to_a_hash(self):
		line = {"transacted_date": "2026-11-01", "transaction_amount": "10", "transaction_type": "debit"}
		self.assertEqual(open_provider.statement_line_key({**line, "transaction_id": "T1"}), "T1")
		self.assertEqual(len(open_provider.statement_line_key(line)), 40)
		self.assertEqual(open_provider.statement_line_key(line), open_provider.statement_line_key(dict(line)))

	def payout(self, transaction_type="IMPS", partner_bank_id=1, total=1000, currency="INR"):
		return SimpleNamespace(
			transaction_type=transaction_type,
			partner_bank_id=partner_bank_id,
			total_amount=total,
			currency=currency,
			batch_id="B1",
		)

	def line(self, **kw):
		values = {
			"merchant_txn_ref_id": "R1",
			"amount": 100,
			"beneficiary_name": "Acme",
			"account_number": "123456789012",
			"ifsc": "ICIC0000001",
		}
		values.update(kw)
		return TransferLine(**values)

	def test_payout_rules(self):
		provider = OpenProvider()
		account = SimpleNamespace(partner_bank_id=1)
		provider.validate_payout(self.payout(), account, [self.line(), self.line()])

		with self.assertRaisesRegex(frappe.ValidationError, "one payout line"):
			provider.validate_payout(
				self.payout(), SimpleNamespace(partner_bank_id=5), [self.line(), self.line()]
			)
		with self.assertRaisesRegex(frappe.ValidationError, "ICICI"):
			provider.validate_payout(
				self.payout("ICICI To ICICI"), SimpleNamespace(partner_bank_id=12), [self.line()]
			)
		with self.assertRaisesRegex(frappe.ValidationError, "IFSC"):
			provider.validate_payout(self.payout(), account, [self.line(ifsc="BAD")])
		with self.assertRaisesRegex(frappe.ValidationError, "account number"):
			provider.validate_payout(self.payout(), account, [self.line(account_number="1234")])
		with self.assertRaisesRegex(frappe.ValidationError, "INR"):
			provider.validate_payout(self.payout(currency="USD"), account, [self.line()])
		with self.assertRaisesRegex(frappe.ValidationError, "Beneficiary ID"):
			provider.validate_payout(self.payout(), SimpleNamespace(partner_bank_id=103), [self.line()])

	def test_rtgs_and_imps_amount_limits(self):
		"""Review section 4: the bank rejects an RTGS under 2 lakh and an IMPS over 5 lakh."""
		provider = OpenProvider()
		account = SimpleNamespace(partner_bank_id=1)
		provider.validate_payout(self.payout("RTGS"), account, [self.line(amount=open_provider.RTGS_MINIMUM)])
		with self.assertRaisesRegex(frappe.ValidationError, "RTGS is for"):
			provider.validate_payout(self.payout("RTGS"), account, [self.line(amount=199_999)])
		provider.validate_payout(self.payout("IMPS"), account, [self.line(amount=open_provider.IMPS_MAXIMUM)])
		with self.assertRaisesRegex(frappe.ValidationError, "IMPS is for up to"):
			provider.validate_payout(self.payout("IMPS"), account, [self.line(amount=500_001)])
		provider.validate_payout(self.payout("NEFT"), account, [self.line(amount=10_000_000)])

	def test_amount_limits_come_from_open_settings(self):
		provider = OpenProvider()
		frappe.db.set_single_value("Open Settings", {"rtgs_minimum": 300_000, "imps_maximum": 100_000})
		frappe.clear_document_cache("Open Settings", "Open Settings")
		self.addCleanup(frappe.clear_document_cache, "Open Settings", "Open Settings")
		with self.assertRaisesRegex(frappe.ValidationError, "RTGS is for"):
			provider.validate_line_amount("RTGS", 1, 250_000)
		with self.assertRaisesRegex(frappe.ValidationError, "IMPS is for up to"):
			provider.validate_line_amount("IMPS", 1, 150_000)
		# Empty settings fall back to the RBI limits.
		frappe.db.set_single_value("Open Settings", {"rtgs_minimum": 0, "imps_maximum": 0})
		frappe.clear_document_cache("Open Settings", "Open Settings")
		provider.validate_line_amount("RTGS", 1, open_provider.RTGS_MINIMUM)
		provider.validate_line_amount("IMPS", 1, open_provider.IMPS_MAXIMUM)

	def test_icici_otp_inputs(self):
		provider = OpenProvider()
		with self.assertRaisesRegex(frappe.ValidationError, "transaction token"):
			provider.validate_otp_inputs(self.payout(), None, None)
		provider.validate_otp_inputs(self.payout(), "tok", None)
		big = self.payout(total=open_provider.LEI_THRESHOLD)
		with self.assertRaisesRegex(frappe.ValidationError, "LEI"):
			provider.validate_otp_inputs(big, "tok", "short")
		provider.validate_otp_inputs(big, "tok", "A" * 20)
		provider.validate_otp_inputs(self.payout(partner_bank_id=3), None, None)

	@patch("open_connected_banking_plugin.open_banking.client.SESSION.post")
	def test_initiate_payload(self, post):
		post.return_value = response(
			body={
				"status": "success",
				"data": {
					"payouts": [{"merchant_txn_ref_id": "R1", "status": "otp_initiated", "open_txn_id": "O1"}]
				},
			}
		)
		results = OpenProvider().initiate_transfer(
			SimpleNamespace(open_bank_account_id="ba_1", partner_bank_id=1),
			self.payout(),
			"B1",
			[self.line()],
		)
		payload = post.call_args.kwargs["json"]
		self.assertEqual(payload["transaction_type_id"], 4)
		self.assertEqual(payload["bank_account_id"], "ba_1")
		self.assertEqual(payload["payout_data"][0]["amount"], "100.00")
		self.assertEqual(payload["payout_data"][0]["ifsc"], "ICIC0000001")
		self.assertEqual(results[0].status_class, IN_PROGRESS)
		self.assertEqual(results[0].open_txn_id, "O1")

	@patch("open_connected_banking_plugin.open_banking.client.SESSION.post")
	def test_sandbox_linking_sends_redirect_url(self, post):
		post.return_value = response(
			body={"status": "success", "data": {"redirect_url": "https://open.money/link?session_id=S1"}}
		)
		url = OpenProvider().start_sandbox_linking(1)
		payload = post.call_args.kwargs["json"]
		self.assertEqual(
			post.call_args.args[0], "https://banking-api.open.money/v1/connected_banking/linking/initiate"
		)
		self.assertEqual(payload["partner_bank_id"], 1)
		self.assertEqual(payload["sub_merchant_id"], "SM1")
		self.assertEqual(payload["merchant_redirect_url"], frappe.utils.get_url("/app/open-bank-account"))
		self.assertEqual(url, "https://open.money/link?session_id=S1")

	@patch("open_connected_banking_plugin.open_banking.client.SESSION.get")
	def test_async_statement_errors(self, get):
		get.return_value = response(
			400, {"status": "failure", "error": {"code": "OPN_CB_ST_006", "message": "wait"}}
		)
		with self.assertRaises(StatementNotReady):
			OpenProvider().get_async_statement("R1")
		get.return_value = response(
			400, {"status": "failure", "error": {"code": "OPN_CB_ST_005", "message": "?"}}
		)
		with self.assertRaises(StatementRequestUnknown):
			OpenProvider().get_async_statement("R1")

	@patch("open_connected_banking_plugin.open_banking.client.SESSION.get")
	def test_inline_statement_keeps_good_lines(self, get):
		get.return_value = response(
			body={
				"status": "success",
				"data": {
					"statements": [
						{
							"transaction_id": "T1",
							"transaction_amount": "1,250.50",
							"transaction_type": "credit",
							"transacted_date": "2026-11-02",
						},
						{"transaction_id": "T2", "transaction_amount": "abc", "transaction_type": "debit"},
					]
				},
			}
		)
		result = OpenProvider().request_statement(
			"ba_1", frappe.utils.getdate("2026-11-01"), frappe.utils.getdate("2026-11-05")
		)
		self.assertEqual(result.mode, "Inline")
		self.assertEqual(len(result.lines), 1)
		self.assertEqual(result.lines[0].amount, 1250.5)
		self.assertEqual(result.lines[0].direction, "Credit")
		self.assertEqual(len(result.errors), 1)

	def test_friendly_errors(self):
		provider = OpenProvider()
		message = provider.friendly_error(
			BankingProviderError("payout_data[1]: ifsc invalid format", code="OPN_X")
		)
		self.assertIn("Line 2", message)
		self.assertIn("IFSC", message)
		self.assertIn(
			"Sync Accounts", provider.friendly_error(BankingProviderError("x", code="OPN_CB_FT_002"))
		)
		self.assertEqual(provider.friendly_error(BankingProviderError("Boom", code="E1")), "Boom (Ref: E1)")


class TestOpenSettings(OpenTestCase):
	def test_sandbox_keys_need_a_sandbox_site(self):
		with (
			patch.dict(frappe.local.conf, {"open_sandbox_enabled": 0}),
			self.assertRaisesRegex(frappe.ValidationError, "Sandbox"),
		):
			configure(access_key="sb_test_key")
		with patch.dict(frappe.local.conf, {"open_sandbox_enabled": 1}):
			configure(access_key="sb_test_key")
		self.assertEqual(frappe.db.get_single_value("Open Settings", "environment"), "Sandbox")
		configure()
		self.assertEqual(frappe.db.get_single_value("Open Settings", "environment"), "Production")

	def test_environment_must_match_the_key(self):
		with patch.dict(frappe.local.conf, {"open_sandbox_enabled": 1}):
			with self.assertRaisesRegex(frappe.ValidationError, "Set Environment to Sandbox"):
				configure(access_key="sb_test_key", environment="Production")
			with self.assertRaisesRegex(frappe.ValidationError, "Set Environment to Production"):
				configure(environment="Sandbox")

	def test_old_api_logs_are_purged_after_the_retention_days(self):
		configure()
		frappe.db.set_single_value("Open Settings", "log_retention_days", 30)
		old = frappe.get_doc({"doctype": "Open API Log", "endpoint": "/old"}).insert(ignore_permissions=True)
		new = frappe.get_doc({"doctype": "Open API Log", "endpoint": "/new"}).insert(ignore_permissions=True)
		old.db_set("creation", add_days(now_datetime(), -31), update_modified=False)
		purge_old_api_logs()
		self.assertFalse(frappe.db.exists("Open API Log", old.name))
		self.assertTrue(frappe.db.exists("Open API Log", new.name))

		payout_log = frappe.get_doc(
			{"doctype": "Open API Log", "endpoint": "/transfer", "batch_id": "B-KEEP"}
		).insert(ignore_permissions=True)
		payout_log.db_set("creation", add_days(now_datetime(), -400), update_modified=False)
		purge_old_api_logs()
		self.assertTrue(frappe.db.exists("Open API Log", payout_log.name))

		frappe.db.set_single_value("Open Settings", "log_retention_days", 0)
		new.db_set("creation", add_days(now_datetime(), -400), update_modified=False)
		purge_old_api_logs()
		self.assertTrue(frappe.db.exists("Open API Log", new.name))

	def test_base_url_must_be_https(self):
		settings = frappe.get_single("Open Settings")
		settings.update(
			{"base_url": "http://example.com", "sub_merchant_id": "S", "access_key": "a", "secret_key": "b"}
		)
		with self.assertRaisesRegex(frappe.ValidationError, "https"):
			settings.save()


class TestOpenClientNetwork(OpenTestCase):
	def test_calls_to_open_go_out_over_ipv4(self):
		for scheme in ("https://", "http://"):
			adapter = client.SESSION.get_adapter(scheme + "banking-api.open.money")
			self.assertIsInstance(adapter, client.IPv4Adapter)
			self.assertEqual(adapter.poolmanager.connection_pool_kw["source_address"], ("0.0.0.0", 0))
