"""The lecture video proxy Aretenic sites call (Aretenic ADR 101a §2).

Served as a page renderer under `<base>/video/`, like the geocoding, messaging and AI proxies.
A site sends its video token as `x-api-key` from its own server's address. Calls:

- POST `video/v1/play`: a signed stream for one viewer, or why to play the site's own file.
- POST `video/v1/download`: a download link valid for minutes, or "preparing".
- POST `video/v1/forget`: the master was deleted; remove the Mux copy.
- POST `video/v1/mux`: Mux's webhook, checked by its signature, not a token.
"""

from __future__ import annotations

import json

import frappe
from werkzeug.wrappers import Response

from press import video
from press.geocoding.proxy import ip_matches
from press.video import assets
from press.video.tokens import site_for_token

PREFIX = "video/"
WEBHOOK = "video/v1/mux"
CALLS = {"video/v1/play": assets.play, "video/v1/download": assets.download, "video/v1/forget": assets.forget}
MAX_BODY = 256 * 1024


def is_proxy_path(path: str) -> bool:
	return path.strip("/").startswith(PREFIX)


def reply(body: dict, status: int = 200) -> Response:
	return Response(
		json.dumps(body, default=str),
		status=status,
		content_type="application/json",
		headers={"Cache-Control": "no-store"},
	)


def authenticate() -> str:
	site = site_for_token((frappe.request.headers.get("x-api-key") or "").strip())
	if not site:
		raise assets.VideoRefused(401, "Invalid token")
	server = frappe.db.get_value("Site", site, "server")
	ip, ipv6 = frappe.db.get_value("Server", server, ["ip", "ipv6"]) or (None, None)
	if not ip_matches(frappe.local.request_ip, ip, ipv6):
		raise assets.VideoRefused(403, "This token is not valid from this address")
	return site


def body() -> dict:
	if (frappe.request.content_length or 0) > MAX_BODY:
		raise assets.VideoRefused(413, "Request too large")
	try:
		data = json.loads(frappe.request.get_data() or b"{}")
	except ValueError:
		raise assets.VideoRefused(400, "The body is not JSON") from None
	if not isinstance(data, dict):
		raise assets.VideoRefused(400, "The body is not a JSON object")
	return data


def webhook() -> Response:
	raw = frappe.request.get_data() or b""
	if not assets.verify_signature(frappe.request.headers.get("Mux-Signature") or "", raw):
		return reply({"error": "Bad signature"}, 401)
	try:
		event = json.loads(raw)
	except ValueError:
		return reply({"error": "The body is not JSON"}, 400)
	try:
		assets.on_event(event)
	except Exception:
		frappe.log_error(title="Video: Mux event not handled", message=str(event.get("type")))
		return reply({"error": "Not handled"}, 500)  # Mux retries for a day
	return reply({"ok": True})


class VideoProxyRenderer:
	def __init__(self, path, status_code=None):
		self.path = path.strip("/")

	def can_render(self):
		return is_proxy_path(self.path)

	def render(self):
		try:
			if frappe.request.method != "POST":
				raise assets.VideoRefused(405, "POST only")
			if not video.enabled():
				raise assets.VideoRefused(503, "Video is not configured")
			if self.path == WEBHOOK:
				return webhook()
			call = CALLS.get(self.path)
			if not call:
				raise assets.VideoRefused(404, "Not found")
			site = authenticate()
			return reply(call(site, body()))
		except assets.VideoRefused as refusal:
			return reply({"error": refusal.message}, refusal.status)
