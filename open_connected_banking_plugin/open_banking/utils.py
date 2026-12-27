import re

import frappe
from frappe.utils import flt

AMOUNT_TOLERANCE = 0.005

# Matched against the key with everything but letters and digits removed, so
# "account_number", "accountNumber" and "Account-Number" hit the same entry.
SENSITIVE_KEYS = frozenset(
	{
		"authorization",
		"accesskey",
		"secretkey",
		"secret",
		"otp",
		"transactiontoken",
		"token",
		"accountnumber",
		"bankaccountnumber",
		"beneficiaryaccountnumber",
		"accountno",
		"bankaccountno",
		"password",
		"apikey",
		"key",
	}
)
SENSITIVE_FRAGMENTS = ("accountnumber", "accountno", "secret", "password", "otp", "token")

PAID = "Paid"
FAILED = "Failed"
ACTION_NEEDED = "Action Needed"
IN_PROGRESS = "In Progress"
REVIEW = "Review"
CANCELLED = "Cancelled"


def is_sensitive(key) -> bool:
	k = re.sub(r"[^a-z0-9]", "", str(key).lower())
	return k in SENSITIVE_KEYS or any(fragment in k for fragment in SENSITIVE_FRAGMENTS)


def redact(value):
	"""Copy of a request or response body that is safe to store."""
	if isinstance(value, dict):
		return {k: ("***" if is_sensitive(k) else redact(v)) for k, v in value.items()}
	if isinstance(value, list):
		return [redact(v) for v in value]
	return value


def mask_account_number(number: str | None) -> str:
	digits = (number or "").strip()
	if not digits:
		return ""
	return "*" * max(len(digits) - 4, 0) + digits[-4:]


def to_amount(value) -> float | None:
	"""Provider amounts arrive as strings, sometimes with thousands separators."""
	if value in (None, ""):
		return None
	text = str(value).replace(",", "").strip()
	try:
		float(text)
	except ValueError:
		return None
	return flt(text)


def amounts_equal(a, b) -> bool:
	return abs(flt(a) - flt(b)) < AMOUNT_TOLERANCE


def derive_status(classes: list[str | None], phase: str) -> str:
	"""Batch status from line classes.

	phase is "initiated" (OTP not yet submitted), "submitted", or "unknown"
	(the outcome of the last call to the provider is not confirmed).
	"""
	classes = [c or REVIEW for c in classes]
	live = [c for c in classes if c != CANCELLED]
	if not live:
		return "Cancelled"
	if all(c == FAILED for c in live):
		return "Failed"
	if phase == "initiated":
		# A line the bank did not confirm may not be in the batch the OTP would approve.
		return "Needs Review" if REVIEW in live else "Awaiting OTP"
	if REVIEW in live or ACTION_NEEDED in live:
		return "Needs Review"
	if all(c in (PAID, FAILED) for c in live):
		return "Completed" if all(c == PAID for c in live) else "Partially Completed"
	return "Needs Review" if phase == "unknown" else "Submitted"


def sandbox_enabled() -> bool:
	"""True only on sites that opt in with `bench --site <site> set-config open_sandbox_enabled 1`."""
	return bool(frappe.conf.get("open_sandbox_enabled"))
