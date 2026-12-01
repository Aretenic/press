"""Security signals from Aretenic sites, relayed to aretenic.com as Helpdesk tickets (Aretenic ADR
104 §7, agora 015 §2).

Aretenic on a site notices an export spike, a privileged role granted, an API key issued, two-factor
turned off, or failed sign-ins or denials above a threshold, and sends it here with the site's
hosted-AI token, as the help sends its tickets. Press vouches for the site and forwards the signal
to agora, which opens a Security ticket or comments on the open one. Nothing here depends on hosted
AI, credits or the help being on: only the token and the caller's address. Nothing is stored.
"""

from __future__ import annotations

import json

import frappe
import requests
from frappe.utils import now_datetime

AGORA_SECURITY_METHOD = "agora.support.open_security_ticket"
KINDS = {"bulk_export", "privileged_role", "api_key", "two_factor_off", "failed_logins", "denials"}
MAX_SUMMARY = 500
MAX_DETAILS = 20 * 1024  # bytes of the details as JSON
MAX_BODY = 64 * 1024
HOURLY_LIMIT = 60
TIMEOUT = 30


class SignalRefused(Exception):
	def __init__(self, status: int, message: str):
		super().__init__(message)
		self.status, self.message = status, message


def _limit_key(site: str) -> str:
	return f"ai-security-signal:{site}:{now_datetime().strftime('%Y%m%d%H')}"


def count_signal(site: str) -> None:
	"""At most HOURLY_LIMIT signals per site in each clock hour, counted in Redis."""
	cache = frappe.cache()
	key = cache.make_key(_limit_key(site))
	count = cache.incr(key)
	if count == 1:
		cache.expire(key, 3600)
	if count > HOURLY_LIMIT:
		raise SignalRefused(429, "Too many security signals from this site; try again later")


def checked(body) -> tuple[str, str, str]:
	if not isinstance(body, dict):
		raise SignalRefused(400, "The body is not a JSON object")
	kind = body.get("kind")
	if kind not in KINDS:
		raise SignalRefused(400, f"Unknown signal kind: {str(kind)[:40]!r}")
	summary = str(body.get("summary") or "").strip()
	if not summary:
		raise SignalRefused(400, "A summary is required")
	details = json.dumps(body.get("details") or {}, default=str, sort_keys=True)
	if len(details.encode()) > MAX_DETAILS:
		raise SignalRefused(413, "The details are too large")
	return kind, summary[:MAX_SUMMARY], details


def relay(site: str, body) -> dict:
	"""Forward one signal for the authenticated `site` to agora; return its ticket and comment."""
	kind, summary, details = checked(body)
	count_signal(site)
	settings = frappe.get_single("School Provisioning Settings")
	secret = settings.get_password("agora_api_secret", raise_exception=False)
	if not (settings.agora_url and settings.agora_api_key and secret):
		raise SignalRefused(503, "Security tickets are not configured")
	try:
		response = requests.post(
			f"{settings.agora_url.rstrip('/')}/api/method/{AGORA_SECURITY_METHOD}",
			json={"site": site, "kind": kind, "summary": summary, "details": details},
			headers={"Authorization": f"token {settings.agora_api_key}:{secret}"},
			timeout=TIMEOUT,
		)
	except requests.RequestException as exc:
		frappe.log_error(title="Security signal: aretenic.com unreachable", message=type(exc).__name__)
		raise SignalRefused(502, "aretenic.com could not be reached") from None
	if response.status_code != 200:
		raise SignalRefused(502, "aretenic.com did not take the signal")
	try:
		message = response.json().get("message") or {}
	except ValueError:
		message = {}
	if not isinstance(message, dict):
		message = {}
	return {"ticket": message.get("ticket"), "comment": message.get("comment")}
