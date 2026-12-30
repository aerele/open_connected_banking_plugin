# Copyright (c) 2026, Aerele and contributors
# For license information, please see license.txt

"""Webhooks from Open.

Open posts `fund_transfer` events for a batch (the sandbox sends one as soon as the batch is
initiated, and the docs say one when payouts reach a final state), and `statement` when an HDFC
statement is ready. Each request is signed: `X-Webhook-Signature` is the HMAC-SHA256 hex digest of
the raw body, with the signing secret Open shows next to the webhook URL in its dashboard.

The payload is only a signal. A valid webhook queues the same status check the scheduler runs, which
reads the batch or the statement from Open's API, so every rule of that check (Payment Entries,
returned payments, Needs Review) applies, and a forged or replayed body can do no more than make the
app ask Open again. The scheduler keeps polling, so a webhook that never arrives changes nothing.
"""

import base64
import binascii
import hashlib
import hmac
import json
import uuid

import frappe
from frappe import _
from frappe.deferred_insert import deferred_insert
from frappe.rate_limiter import rate_limit
from frappe.utils import cint, now_datetime

from open_connected_banking_plugin.open_banking.services import payouts, statements
from open_connected_banking_plugin.open_banking.utils import redact

WEBHOOK_METHOD = "open_connected_banking_plugin.open_banking.webhooks.receive"
SIGNATURE_HEADER = "X-Webhook-Signature"
# Open sends one request for each payout that reaches a final state, so a large batch comes as a burst.
WEBHOOK_RATE_LIMIT = 600
# Set by before_request: None when the request had no Basic header, else whether it matched.
BASIC_RESULT = "open_webhook_basic_ok"
# Anyone can post to the URL. A refused request is logged at most once a minute for each reason, so
# it cannot fill Open API Log or delay the deferred insert of real API calls (review of #9).
REFUSED_LOG_SECONDS = 60


def is_webhook_request() -> bool:
	request = getattr(frappe.local, "request", None)
	if request is None:
		return False
	path = request.path.removesuffix("/")
	return path.startswith("/api/") and path.rpartition("/")[2] == WEBHOOK_METHOD


def before_request() -> None:
	"""Open sends `Authorization: Basic base64(ACCESS_KEY:SECRET_KEY)` with each webhook. Frappe reads a
	Basic header as its own API-key login and answers 401, because no user has Open's keys, before
	the webhook reaches `receive`. On the webhook URL only, this checks the header against Open
	Settings and removes it, so Frappe treats the request as a guest; `receive` then refuses a header
	that did not match, and checks the signature. Every other request is left as it is."""
	if not is_webhook_request():
		return
	environ = frappe.local.request.environ
	header = environ.pop("HTTP_AUTHORIZATION", None)
	if header is None:
		frappe.local.flags[BASIC_RESULT] = None
		return
	try:
		frappe.local.flags[BASIC_RESULT] = _basic_matches(header)
	except Exception:
		# This runs before every request on this URL; it must never break the request itself.
		frappe.local.flags[BASIC_RESULT] = False


def _basic_matches(header: str) -> bool:
	scheme, _sep, token = header.partition(" ")
	if scheme.lower() != "basic" or not token:
		return False
	try:
		sent = base64.b64decode(token.strip(), validate=True)
	except (binascii.Error, ValueError):
		return False
	settings = frappe.get_single("Open Settings")
	access_key = (settings.get_password("access_key", raise_exception=False) or "").strip()
	secret_key = (settings.get_password("secret_key", raise_exception=False) or "").strip()
	if not (access_key and secret_key):
		return False
	return hmac.compare_digest(sent, f"{access_key}:{secret_key}".encode())


# Guest: Open has no Frappe login. The request is trusted only after the HMAC signature check below.
@frappe.whitelist(allow_guest=True, methods=["POST"])  # nosemgrep: rules.security.guest-whitelisted-method
@rate_limit(limit=WEBHOOK_RATE_LIMIT, seconds=60)
def receive() -> dict:
	"""The URL to enter in Open's dashboard, under Webhook Configuration."""
	settings = frappe.get_single("Open Settings")
	secret = settings.get_password("webhook_signing_secret", raise_exception=False)
	if not secret:
		# No row: a site that does not use webhooks has nothing to learn from these requests.
		frappe.throw(_("Open webhooks are not set up on this site."), frappe.PermissionError)
	if frappe.local.flags.get(BASIC_RESULT) is False:
		_log_refused("basic", 401, _("The Basic credentials do not match the keys in Open Settings."))
		raise frappe.AuthenticationError
	body = frappe.request.get_data()
	if not signature_matches(body, frappe.get_request_header(SIGNATURE_HEADER), secret):
		_log_refused("signature", 401, _("The signature does not match the Webhook Signing Secret."))
		raise frappe.AuthenticationError

	try:
		payload = json.loads(body)
	except ValueError:
		payload = None
	if not isinstance(payload, dict):
		_log(None, 400, _("The body is not a JSON object."))
		frappe.throw(_("The webhook body is not a JSON object."))

	# The request is from Open: its signature matched. The checks it queues run as the scheduler's do;
	# frappe.enqueue takes the user at the time of the call.
	frappe.set_user("Administrator")  # nosemgrep: rules.security.frappe-setuser
	try:
		event = str(payload.get("event") or "")
		# Open's docs give the event as `fund_transfer`. The sandbox sends the step in `event`
		# ("fund_transfer_batch_request_initiated") and the type in `event_category`
		# ("fund_transfer"), seen on 2026-12-30. Either form is read.
		category = str(payload.get("event_category") or event)
		if str(payload.get("sub_merchant_id") or "").strip() != (settings.sub_merchant_id or "").strip():
			outcome = "ignored: another sub-merchant"
		else:
			handler = HANDLERS.get(category)
			outcome = handler(payload) if handler else "ignored: unknown event"
		_log(payload, 200, outcome, event=event, log_body=cint(settings.log_request_bodies))
	finally:
		# At the end of the request Frappe writes last_active and last_ip of the session user
		# (Session.update skips only Guest), so Administrator's record would show Open's call
		# (review of #9).
		frappe.set_user("Guest")  # nosemgrep: rules.security.frappe-setuser
	return {"status": outcome}


def signature_matches(body: bytes, signature: str | None, secret: str) -> bool:
	if not signature:
		return False
	expected = hmac.new(secret.strip().encode(), body, hashlib.sha256).hexdigest()
	return hmac.compare_digest(expected, signature.strip().lower())


def _fund_transfer(payload: dict) -> str:
	batch_id = payload.get("merchant_transfer_batch_id")
	if not isinstance(batch_id, str) or not batch_id:
		return "ignored: no batch id"
	name = frappe.db.get_value(payouts.DOCTYPE, {"merchant_transfer_batch_id": batch_id}, "name")
	if not name:
		return "ignored: unknown batch"
	# settled: a webhook for a Completed payout can be a payment the bank returned.
	payouts.enqueue_refresh(name, settled=True)
	return "queued"


def _statement(payload: dict) -> str:
	request_id = payload.get("request_id")
	if not isinstance(request_id, str) or not request_id:
		return "ignored: no request id"
	name = frappe.db.get_value(
		statements.REQUEST_DOCTYPE, {"request_id": request_id, "status": "Pending", "mode": "Async"}, "name"
	)
	if not name:
		return "ignored: no pending request"
	statements.enqueue_poll(name)
	return "queued"


HANDLERS = {"fund_transfer": _fund_transfer, "statement": _statement}


def _log_refused(reason: str, http_status: int, message: str) -> None:
	key = f"open_webhook_refused_logged:{reason}"
	if frappe.cache.get_value(key, expires=True):
		return
	frappe.cache.set_value(key, 1, expires_in_sec=REFUSED_LOG_SECONDS)
	_log(None, http_status, message)


def _log(payload, http_status: int, outcome: str, event: str = "", log_body: int = 0) -> None:
	"""Through the deferred insert, so a refused webhook is logged even though its request rolls back."""
	reference = ""
	if isinstance(payload, dict):
		reference = str(payload.get("merchant_transfer_batch_id") or payload.get("request_id") or "")
	deferred_insert(
		"Open API Log",
		[
			{
				"request_time": str(now_datetime()),
				"method": "WEBHOOK",
				"endpoint": f"webhook {event}".strip(),
				"http_status": http_status,
				"envelope_status": "success" if http_status == 200 else "failed",
				"error_message": f"{outcome} {reference}".strip()[:500],
				"duration_ms": 0,
				"attempt": 1,
				"user": frappe.session.user,
				"correlation_id": str(uuid.uuid4()),
				"request_body": json.dumps(redact(payload), default=str) if log_body else None,
			}
		],
	)
