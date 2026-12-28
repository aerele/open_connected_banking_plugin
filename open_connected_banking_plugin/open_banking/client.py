"""HTTP client for Open Connected Banking.

- Authorization: Bearer <ACCESS_KEY>:<SECRET_KEY> (colon-joined, not base64).
- sub_merchant_id is sent on every call.
- GET is retried on timeout, connection errors, 429 and 5xx.
- POST is never retried: after a timeout the request may still have been
  processed, so the caller must check the status with a GET instead.
- Every call is written to Open API Log. The calls that move money (initiate and
  submit, sent with a batch id) are inserted directly, in the job's transaction,
  so the row is saved with the payout's new state and does not wait in Redis. If
  the job fails after the bank call, the row is rolled back with that state; the
  payout's batch id, saved before the call, is what the status check recovers
  from. Other calls use a deferred insert, so their row survives a rollback of
  the caller's transaction.
- Calls go out over IPv4 only. Open whitelists the server's IPv4 address, and on a
  dual-stack host requests would otherwise prefer IPv6 and be rejected.
"""

import json
import time
import uuid
from collections.abc import Iterator

import frappe
import requests
from frappe import _
from frappe.deferred_insert import deferred_insert
from frappe.utils import cint, now_datetime
from requests.adapters import HTTPAdapter

from open_connected_banking_plugin.open_banking.providers import BankingProviderError
from open_connected_banking_plugin.open_banking.utils import redact

GET_BACKOFF_SECONDS = (0.5, 2)
MAX_RETRY_AFTER_SECONDS = 5
GET_TIMEOUT = (5, 30)
POST_TIMEOUT = (5, 60)
MAX_PAGES = 200


class IPv4Adapter(HTTPAdapter):
	"""Binding the source to 0.0.0.0 makes every connection IPv4; IPv6 addresses are skipped."""

	def init_poolmanager(self, *args, **kwargs):
		kwargs["source_address"] = ("0.0.0.0", 0)
		super().init_poolmanager(*args, **kwargs)


def ipv4_session() -> requests.Session:
	session = requests.Session()
	session.mount("https://", IPv4Adapter())
	session.mount("http://", IPv4Adapter())
	return session


SESSION = ipv4_session()


def extract_list(data, key: str) -> list:
	"""Open's `data` is sometimes a bare list and sometimes an object wrapping a named list."""
	if isinstance(data, list):
		return data
	if isinstance(data, dict) and isinstance(data.get(key), list):
		return data[key]
	return []


class OpenClient:
	def __init__(self):
		settings = frappe.get_single("Open Settings")
		access_key = settings.get_password("access_key", raise_exception=False)
		secret_key = settings.get_password("secret_key", raise_exception=False)
		if not (settings.base_url and settings.sub_merchant_id and access_key and secret_key):
			frappe.throw(
				_(
					"Open is not configured. Fill in the Base URL, Sub-Merchant ID, Access Key and Secret Key in Open Settings."
				),
				title=_("Not Configured"),
			)
		self.base = settings.base_url.rstrip("/")
		self.sub_merchant_id = settings.sub_merchant_id.strip()
		self.log_request = cint(settings.log_request_bodies)
		self.log_response = cint(settings.log_response_bodies)
		self._headers = {
			"Authorization": f"Bearer {access_key.strip()}:{secret_key.strip()}",
			"Content-Type": "application/json",
			"Accept": "application/json",
		}

	def get(self, path: str, params: dict | None = None, batch_id: str | None = None) -> requests.Response:
		params = {**(params or {}), "sub_merchant_id": self.sub_merchant_id}
		last_error = None
		waits = (0, *GET_BACKOFF_SECONDS)
		for attempt, wait in enumerate(waits, start=1):
			if wait:
				time.sleep(wait)
			started = time.monotonic()
			try:
				response = SESSION.get(
					self.base + path, headers=self._headers, params=params, timeout=GET_TIMEOUT
				)
			except (requests.Timeout, requests.ConnectionError) as exc:
				last_error = str(exc)
				self._log("GET", path, None, attempt, started, params, batch_id, last_error)
				continue
			self._log("GET", path, response, attempt, started, params, batch_id)
			if response.status_code == 429 or response.status_code >= 500:
				last_error = f"HTTP {response.status_code}"
				if attempt < len(waits):
					time.sleep(min(cint(response.headers.get("Retry-After")), MAX_RETRY_AFTER_SECONDS))
				continue
			return response
		raise BankingProviderError(_("Open could not be reached after retries: {0}").format(last_error))

	def post(self, path: str, payload: dict, batch_id: str | None = None) -> requests.Response:
		payload = {**payload, "sub_merchant_id": self.sub_merchant_id}
		started = time.monotonic()
		try:
			response = SESSION.post(
				self.base + path, headers=self._headers, json=payload, timeout=POST_TIMEOUT
			)
		except (requests.Timeout, requests.ConnectionError) as exc:
			self._log("POST", path, None, 1, started, payload, batch_id, str(exc))
			raise BankingProviderError(
				_(
					"No response from Open. The request may still have been processed; check the status before trying again."
				)
			) from exc
		self._log("POST", path, response, 1, started, payload, batch_id)
		return response

	@staticmethod
	def parse(response: requests.Response) -> dict:
		"""The response envelope, or a BankingProviderError for an error response."""
		try:
			body = response.json()
		except ValueError:
			raise BankingProviderError(
				_("Open returned a response that is not JSON (HTTP {0}).").format(response.status_code),
				http_status=response.status_code,
			)
		if not isinstance(body, dict):
			raise BankingProviderError(
				_("Open returned an unexpected response (HTTP {0}).").format(response.status_code),
				http_status=response.status_code,
			)
		if response.status_code >= 400 or body.get("status") not in ("success", None):
			error = body.get("error") or {}
			raise BankingProviderError(
				error.get("message") or _("Open API error (HTTP {0}).").format(response.status_code),
				code=error.get("code"),
				http_status=response.status_code,
			)
		return body

	def pages(
		self, path: str, list_key: str, params: dict | None = None, first_body: dict | None = None
	) -> Iterator:
		"""Every item of a cursor-paginated list. `first_body` is an already parsed first page."""
		params = {"limit": 100, **(params or {})}
		body = first_body if first_body is not None else self.parse(self.get(path, params))
		for _page in range(MAX_PAGES):
			yield from extract_list(body.get("data"), list_key)
			pagination = (body.get("meta") or {}).get("pagination") or {}
			cursor = pagination.get("next_cursor")
			if not (pagination.get("has_more") and cursor):
				return
			body = self.parse(self.get(path, {**params, "cursor": cursor}))
		raise BankingProviderError(_("Open pagination did not finish within {0} pages.").format(MAX_PAGES))

	def _log(self, method, path, response, attempt, started, sent, batch_id, error=None):
		envelope, code, message = None, None, error
		if response is not None:
			try:
				envelope = response.json()
			except ValueError:
				envelope = None
			if isinstance(envelope, dict):
				err = envelope.get("error") or {}
				code = err.get("code")
				message = err.get("message") or message
		envelope_status = envelope.get("status") if isinstance(envelope, dict) else None
		row = {
			"request_time": str(now_datetime()),
			"method": method,
			"endpoint": path,
			"http_status": response.status_code if response is not None else 0,
			"envelope_status": envelope_status,
			"error_code": code,
			"error_message": (message or "")[:500],
			"duration_ms": int((time.monotonic() - started) * 1000),
			"attempt": attempt,
			"batch_id": batch_id,
			"user": frappe.session.user,
			"correlation_id": str(uuid.uuid4()),
			"request_body": json.dumps(redact(sent), default=str) if self.log_request else None,
			"response_body": json.dumps(redact(envelope), default=str)
			if self.log_response and envelope is not None
			else None,
		}
		if batch_id:
			# The log is an audit record written by the system for whoever moved the money; that
			# user has no rights on Open API Log, which only System Manager can read.
			frappe.get_doc({"doctype": "Open API Log", **row}).insert(ignore_permissions=True)
		else:
			deferred_insert("Open API Log", [row])
