import base64
import hashlib
import hmac
import json
from unittest.mock import patch

import frappe
from frappe.auth import validate_auth
from frappe.tests import IntegrationTestCase
from werkzeug.test import EnvironBuilder
from werkzeug.wrappers import Request

from open_connected_banking_plugin.open_banking import webhooks
from open_connected_banking_plugin.open_banking.services import payouts, statements
from open_connected_banking_plugin.tests import fixtures
from open_connected_banking_plugin.tests.fake_provider import FakeProvider
from open_connected_banking_plugin.tests.test_open_provider import ACCESS_KEY, SECRET_KEY, configure

SIGNING_SECRET = "whsec_test_signing_secret"
WEBHOOK_PATH = f"/api/method/{webhooks.WEBHOOK_METHOD}"


def basic(access_key: str = ACCESS_KEY, secret_key: str = SECRET_KEY) -> str:
	return "Basic " + base64.b64encode(f"{access_key}:{secret_key}".encode()).decode()


def sign(body: bytes, secret: str = SIGNING_SECRET) -> str:
	return hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


class TestWebhooks(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.providers = patch(
			"open_connected_banking_plugin.open_banking.providers.get_provider_path",
			return_value=fixtures.FAKE_PROVIDER_PATH,
		)
		cls.providers.start()
		cls.addClassCleanup(cls.providers.stop)
		fixtures.ensure_users()
		cls.supplier, cls.supplier_bank_account = fixtures.ensure_supplier()
		cls.account = fixtures.ensure_connected_account()

	def setUp(self):
		super().setUp()
		FakeProvider.reset()
		configure()
		self.set_signing_secret(SIGNING_SECRET)
		enqueue = patch("frappe.enqueue")
		self.enqueued = enqueue.start()
		self.addCleanup(enqueue.stop)
		for reason in ("basic", "signature"):
			frappe.cache.delete_value(f"open_webhook_refused_logged:{reason}")
		log = patch("open_connected_banking_plugin.open_banking.webhooks.deferred_insert")
		self.log = log.start()
		self.addCleanup(log.stop)
		self.addCleanup(setattr, frappe.local, "request", getattr(frappe.local, "request", None))
		self.addCleanup(setattr, frappe.local, "request_ip", getattr(frappe.local, "request_ip", None))
		self.addCleanup(frappe.set_user, frappe.session.user)

	def set_signing_secret(self, secret: str) -> None:
		settings = frappe.get_single("Open Settings")
		settings.webhook_signing_secret = secret
		settings.save()

	def request(self, body: bytes, headers: dict, path: str = WEBHOOK_PATH) -> None:
		"""What Frappe does with a request before the endpoint runs: before_request hooks, then its
		own auth check, as a guest."""
		environ = EnvironBuilder(
			method="POST", path=path, data=body, headers=headers, content_type="application/json"
		).get_environ()
		frappe.local.request = Request(environ)
		frappe.local.request_ip = "127.0.0.1"
		frappe.local.flags.pop(webhooks.BASIC_RESULT, None)
		frappe.set_user("Guest")
		webhooks.before_request()
		validate_auth()

	def deliver(self, payload: dict, signature: str | None = None, authorization: str | None = None) -> dict:
		body = json.dumps(payload).encode()
		self.request(
			body,
			{
				webhooks.SIGNATURE_HEADER: signature if signature is not None else sign(body),
				"Authorization": authorization or basic(),
			},
		)
		return webhooks.receive()

	def logged(self) -> dict:
		return self.log.call_args.args[1][0]

	def queued(self, function) -> list[str]:
		return [c.kwargs["name"] for c in self.enqueued.call_args_list if c.args and c.args[0] is function]

	def make_payout(self) -> str:
		"""A payout Open has a batch for."""
		with self.set_user(fixtures.MAKER):
			payout = frappe.get_doc(
				{
					"doctype": "Open Payout",
					"open_bank_account": self.account,
					"transaction_type": "IMPS",
					"payout_lines": [
						{
							"source_doctype": "Purchase Invoice",
							"source_name": (invoice := fixtures.make_invoice(500)),
							"beneficiary_bank_account": self.supplier_bank_account,
							"amount": frappe.db.get_value("Purchase Invoice", invoice, "outstanding_amount"),
						}
					],
				}
			).insert()
			payout.initiate()
			payouts.run_initiate(payout.name)
		return payout.name

	def fund_transfer(self, batch_id: str, **extra) -> dict:
		return {
			"event": "fund_transfer",
			"sub_merchant_id": "SM1",
			"bank_account_id": "acc",
			"merchant_transfer_batch_id": batch_id,
			"payouts": [{"merchant_txn_ref_id": "txn_1", "status": "success", "bank_account_number": "1234"}],
			**extra,
		}

	# ---- getting past Frappe's own auth

	def test_frappe_refuses_opens_basic_header_without_the_hook(self):
		"""Why before_request exists: Frappe reads Open's Basic header as an API-key login."""
		environ = EnvironBuilder(
			method="POST", path=WEBHOOK_PATH, headers={"Authorization": basic()}
		).get_environ()
		frappe.local.request = Request(environ)
		frappe.set_user("Guest")
		with self.assertRaises(frappe.AuthenticationError):
			validate_auth()

	def test_hook_leaves_other_requests_alone(self):
		"""On any other URL the header stays, and Frappe still checks it."""
		with self.assertRaises(frappe.AuthenticationError):
			self.request(b"{}", {"Authorization": basic()}, path="/api/method/frappe.ping")
		self.assertEqual(frappe.get_request_header("Authorization"), basic())
		self.assertNotIn(webhooks.BASIC_RESULT, frappe.local.flags)

	def test_wrong_basic_credentials_are_refused(self):
		name = self.make_payout()
		batch_id = frappe.db.get_value("Open Payout", name, "merchant_transfer_batch_id")
		self.enqueued.reset_mock()
		with self.assertRaises(frappe.AuthenticationError):
			self.deliver(self.fund_transfer(batch_id), authorization=basic(secret_key="wrong"))
		self.assertEqual(self.queued(payouts.refresh_job), [])

	# ---- the signature

	def test_fund_transfer_queues_the_status_check_of_its_payout(self):
		name = self.make_payout()
		batch_id = frappe.db.get_value("Open Payout", name, "merchant_transfer_batch_id")
		self.enqueued.reset_mock()
		queued_as = []
		self.enqueued.side_effect = lambda *args, **kwargs: queued_as.append(frappe.session.user)
		self.assertEqual(self.deliver(self.fund_transfer(batch_id)), {"status": "queued"})
		self.assertEqual(self.queued(payouts.refresh_job), [name])
		# Review of #9: the job runs as Administrator, but the request ends as Guest, so Frappe does
		# not write the webhook's time and IP into Administrator's session record.
		self.assertEqual(queued_as, ["Administrator"])
		self.assertEqual(frappe.session.user, "Guest")
		row = self.logged()
		self.assertEqual(
			(row["method"], row["endpoint"], row["http_status"]), ("WEBHOOK", "webhook fund_transfer", 200)
		)
		self.assertIn(batch_id, row["error_message"])
		self.assertIsNone(row["request_body"])
		# The check reads Completed payouts too: a webhook can be a returned payment.
		call = next(c for c in self.enqueued.call_args_list if c.args[0] is payouts.refresh_job)
		self.assertTrue(call.kwargs["settled"])

	def test_sandbox_event_with_its_category_is_handled(self):
		"""The body the Open sandbox sent on 2026-12-30 (ids and numbers replaced): the step is in `event`, the
		type in `event_category`."""
		name = self.make_payout()
		batch_id = frappe.db.get_value("Open Payout", name, "merchant_transfer_batch_id")
		self.enqueued.reset_mock()
		payload = {
			"bank_account_id": "00000000-0000-4000-8000-000000000001",
			"event": "fund_transfer_batch_request_initiated",
			"event_category": "fund_transfer",
			"merchant_transfer_batch_id": batch_id,
			"payouts": [
				{
					"amount": "1500.00",
					"bank_account_number": "000000001234",
					"bank_status_code": "",
					"bank_txn_ref_id": "",
					"error": None,
					"ifsc": "ICIC0000001",
					"merchant_txn_ref_id": "SUCC_REF-1",
					"message": None,
					"open_beneficiary_id": "00000000-0000-4000-8000-000000000002",
					"open_txn_id": "testtxn0000001",
					"remarks": "",
					"status": "success",
					"vendor_name": "Open Sandbox Employee",
				}
			],
			"sub_merchant_id": "SM1",
		}
		self.assertEqual(self.deliver(payload), {"status": "queued"})
		self.assertEqual(self.queued(payouts.refresh_job), [name])
		self.assertEqual(self.logged()["endpoint"], "webhook fund_transfer_batch_request_initiated")

	def test_bad_signature_is_refused(self):
		name = self.make_payout()
		batch_id = frappe.db.get_value("Open Payout", name, "merchant_transfer_batch_id")
		self.enqueued.reset_mock()
		for signature in ("", "0" * 64, sign(b"another body")):
			with self.subTest(signature=signature), self.assertRaises(frappe.AuthenticationError):
				self.deliver(self.fund_transfer(batch_id), signature=signature)
		self.assertEqual(self.queued(payouts.refresh_job), [])
		# Review of #9: refused requests are logged once a minute for each reason, not each time.
		self.assertEqual(self.log.call_count, 1)
		self.assertEqual(self.logged()["http_status"], 401)
		with self.assertRaises(frappe.AuthenticationError):
			self.deliver(self.fund_transfer(batch_id), authorization=basic(secret_key="wrong"))
		self.assertEqual(self.log.call_count, 2)

	def test_logged_body_hides_account_numbers(self):
		configure(log_bodies=1)
		self.set_signing_secret(SIGNING_SECRET)
		self.deliver(self.fund_transfer("batch_not_ours"))
		body = json.loads(self.logged()["request_body"])
		self.assertEqual(body["payouts"][0]["bank_account_number"], "***")

	def test_signature_covers_the_raw_body(self):
		"""Open signs the bytes it sent; the same JSON with other spacing has another signature."""
		body = b'{"event": "fund_transfer", "sub_merchant_id": "SM1", "merchant_transfer_batch_id": "none"}'
		self.request(body, {webhooks.SIGNATURE_HEADER: sign(body).upper(), "Authorization": basic()})
		self.assertEqual(webhooks.receive(), {"status": "ignored: unknown batch"})
		compact = json.dumps(json.loads(body), separators=(",", ":")).encode()
		self.request(compact, {webhooks.SIGNATURE_HEADER: sign(body), "Authorization": basic()})
		with self.assertRaises(frappe.AuthenticationError):
			webhooks.receive()

	def test_without_a_signing_secret_webhooks_are_refused(self):
		self.set_signing_secret("")
		with self.assertRaises(frappe.PermissionError):
			self.deliver(self.fund_transfer("any"))
		# Review of #9: a site that does not use webhooks writes no row for them.
		self.log.assert_not_called()

	# ---- what is ignored

	def test_unknown_batch_other_merchant_and_event_are_ignored(self):
		name = self.make_payout()
		batch_id = frappe.db.get_value("Open Payout", name, "merchant_transfer_batch_id")
		self.enqueued.reset_mock()
		cases = {
			"ignored: unknown batch": self.fund_transfer("batch_not_ours"),
			"ignored: another sub-merchant": self.fund_transfer(batch_id, sub_merchant_id="SM2"),
			"ignored: unknown event": {"event": "beneficiary_addition", "sub_merchant_id": "SM1"},
			"ignored: no batch id": self.fund_transfer(None),
		}
		for outcome, payload in cases.items():
			with self.subTest(outcome):
				self.assertEqual(self.deliver(payload), {"status": outcome})
		self.assertEqual(self.queued(payouts.refresh_job), [])

	def test_body_that_is_not_an_object_is_refused(self):
		body = b"[1, 2]"
		self.request(body, {webhooks.SIGNATURE_HEADER: sign(body), "Authorization": basic()})
		with self.assertRaises(frappe.ValidationError):
			webhooks.receive()

	# ---- statement

	def test_statement_ready_queues_the_poll_of_its_request(self):
		request = frappe.get_doc(
			{
				"doctype": statements.REQUEST_DOCTYPE,
				"open_bank_account": self.account,
				"from_date": frappe.utils.today(),
				"to_date": frappe.utils.today(),
				"mode": "Async",
				"status": "Pending",
				"request_id": "REQ-WEBHOOK-1",
			}
		)
		request.flags.from_service = True
		request.insert(ignore_permissions=True)
		payload = {
			"event": "statement",
			"sub_merchant_id": "SM1",
			"request_id": "REQ-WEBHOOK-1",
			"status": "ready",
		}
		self.assertEqual(self.deliver(payload), {"status": "queued"})
		self.assertEqual(self.queued(statements.poll_job), [request.name])
		payload["request_id"] = "REQ-NOT-OURS"
		self.assertEqual(self.deliver(payload), {"status": "ignored: no pending request"})
