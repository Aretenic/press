"""The hosted AI proxy Aretenic sites call instead of Anthropic (Aretenic ADR 065b §2-§5).

Served as a page renderer under `<base>/ai/`, like the geocoding and messaging proxies. A site's
Anthropic SDK points its base URL here and sends its token as the API key, so the site's code is
the same as with its own key. One call is relayed: POST `ai/v1/messages`. Press checks the token
and the caller's address, allows only priced models and known request fields, caps the output,
refuses when the school chose to stop and its credits are spent, forwards with Press's key, and
spends credits for what the reply cost. The reply comes back as Anthropic sent it, with
`x-aretenic-cost-usd`, `x-aretenic-credits` and `x-aretenic-balance` added (065b §5).

Nothing of the prompt or the reply is stored or logged, here or in an error (065b §3).
"""

from __future__ import annotations

import json

import frappe
import requests
from werkzeug.wrappers import Response

from press import ai, credits
from press.ai.tokens import site_for_token
from press.geocoding.proxy import ip_matches

PREFIX = "ai/"
MESSAGES = "ai/v1/messages"
MODELS = "ai/v1/models"
HELP_CALLS = {
	("GET", "ai/v1/help/manuals"),
	("POST", "ai/v1/help/manuals"),
	("POST", "ai/v1/help/ask"),
	("POST", "ai/v1/help/escalate"),
}
# Security signals (Aretenic ADR 104 §7): only the token and address are checked, never hosted AI.
SECURITY_SIGNAL = ("POST", "ai/v1/security/signal")
ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"
ANTHROPIC_VERSION = "2023-06-01"
MAX_BODY = 8 * 1024 * 1024  # images are base64 in the body (aretenic 072a)
TIMEOUT = 600
# What a site may send. Anything else is refused: the proxy is not a general relay.
FIELDS = {
	"model",
	"max_tokens",
	"system",
	"messages",
	"tools",
	"tool_choice",
	"temperature",
	"thinking",
	"output_config",
	"metadata",
	"stop_sequences",
}
SERVER_TOOLS = ("web_search_",)
KEEP_GOING = "keep"


class Refused(Exception):
	def __init__(self, status: int, kind: str, message: str):
		super().__init__(message)
		self.status, self.kind, self.message = status, kind, message


def is_proxy_path(path: str) -> bool:
	return path.strip("/").startswith(PREFIX)


def before_request():
	"""As geocoding's: a bearer header on these paths is not a Frappe login."""
	if frappe.request and is_proxy_path(frappe.request.path):
		frappe.local.ai_authorization = frappe.request.environ.pop("HTTP_AUTHORIZATION", "")


def error(refusal: Refused) -> Response:
	"""In Anthropic's error shape, so the site's SDK raises its usual typed error."""
	return Response(
		json.dumps({"type": "error", "error": {"type": refusal.kind, "message": refusal.message}}),
		status=refusal.status,
		content_type="application/json",
		headers={"Cache-Control": "no-store"},
	)


def authenticate() -> str:
	headers = frappe.request.headers
	token = headers.get("x-api-key") or ""
	if not token:
		scheme, _, bearer = (getattr(frappe.local, "ai_authorization", "") or "").partition(" ")
		token = bearer if scheme.lower() == "bearer" else ""
	site = site_for_token(token.strip())
	if not site:
		raise Refused(401, "authentication_error", "Invalid token")
	server = frappe.db.get_value("Site", site, "server")
	ip, ipv6 = frappe.db.get_value("Server", server, ["ip", "ipv6"]) or (None, None)
	if not ip_matches(frappe.local.request_ip, ip, ipv6):
		raise Refused(403, "permission_error", "This token is not valid from this address")
	return site


def check_tools(body: dict) -> None:
	if body.get("stream"):
		raise Refused(400, "invalid_request_error", "Streaming is not offered")
	for tool in body.get("tools") or []:
		if not str((tool or {}).get("type") or "").startswith(SERVER_TOOLS):
			raise Refused(400, "invalid_request_error", "Only web search is allowed as a tool")


def checked_body() -> dict:
	if (frappe.request.content_length or 0) > MAX_BODY:
		raise Refused(413, "request_too_large", "Request too large")
	try:
		body = json.loads(frappe.request.get_data() or b"{}")
	except ValueError:
		raise Refused(400, "invalid_request_error", "The body is not JSON") from None
	if not isinstance(body, dict):
		raise Refused(400, "invalid_request_error", "The body is not a JSON object")
	unknown = set(body) - FIELDS
	if unknown:
		raise Refused(
			400, "invalid_request_error", f"Not allowed through the proxy: {', '.join(sorted(unknown))}"
		)
	check_tools(body)
	cap = int(ai.settings().max_output_tokens or 16000)
	if int(body.get("max_tokens") or 0) > cap:
		body["max_tokens"] = cap
	return body


def relay(site: str, body: dict, purpose: str) -> Response:
	model = str(body.get("model") or "")
	price = ai.price_of(model)
	if not price:
		ai.count(site, purpose, model or "?", None, 0, refused=True)
		raise Refused(400, "invalid_request_error", f"The model {model!r} is not offered")
	key = ai.api_key(purpose)
	if not key:
		raise Refused(503, "api_error", "Hosted AI is not configured")
	try:
		upstream = requests.post(
			ANTHROPIC_URL,
			json=body,
			headers={
				"x-api-key": key,
				"anthropic-version": ANTHROPIC_VERSION,
				"content-type": "application/json",
			},
			timeout=TIMEOUT,
		)
	except requests.RequestException as exc:
		frappe.log_error(title="AI proxy: Anthropic unreachable", message=type(exc).__name__)
		raise Refused(529, "overloaded_error", "The provider could not be reached") from None
	headers = {"Cache-Control": "no-store"}
	if upstream.status_code == 200:
		usage = (upstream.json() or {}).get("usage") or {}
		usd = ai.cost(price, usage)
		ai.count(site, purpose, model, usage, usd)
		if purpose == ai.TASK and credits.enabled() and frappe.db.exists(credits.ACCOUNT, site):
			spent = credits.spend(site, "AI", f"ai:{model}", 1, usd)
			headers.update(
				{"x-aretenic-credits": str(spent["credits"]), "x-aretenic-balance": str(spent["balance"])}
			)
		headers["x-aretenic-cost-usd"] = f"{usd:.6f}"
	for name in ("request-id", "retry-after"):
		if upstream.headers.get(name):
			headers[name] = upstream.headers[name]
	return Response(
		upstream.content, status=upstream.status_code, content_type="application/json", headers=headers
	)


def help_call(site: str, call: tuple) -> Response:
	"""The help's own calls (ADR 102): fixed fields in, Press's prompt out. Never billed to the school."""
	from press.ai import help

	if not help.enabled():
		raise Refused(503, "api_error", "Help is not offered")
	try:
		if call == ("GET", "ai/v1/help/manuals"):
			result = {"hashes": help.manual_hashes(site)}
		else:
			if (frappe.request.content_length or 0) > MAX_BODY:
				raise Refused(413, "request_too_large", "Request too large")
			try:
				body = json.loads(frappe.request.get_data() or b"{}")
			except ValueError:
				raise Refused(400, "invalid_request_error", "The body is not JSON") from None
			action = call[1].rsplit("/", 1)[-1]
			if action == "manuals":
				result = help.upload_manuals(site, body.get("chapters"))
			elif action == "ask":
				result = help.ask(site, body)
			else:
				result = help.escalate(site, body)
	except help.HelpRefused as e:
		raise Refused(e.status, "api_error", e.message) from None
	return Response(
		json.dumps(result, default=str),
		status=200,
		content_type="application/json",
		headers={"Cache-Control": "no-store"},
	)


def security_call(site: str) -> Response:
	"""A security signal to aretenic.com (ADR 104 §7). Never billed, and on whether or not AI is on."""
	from press.ai import security

	if (frappe.request.content_length or 0) > security.MAX_BODY:
		raise Refused(413, "request_too_large", "Request too large")
	try:
		body = json.loads(frappe.request.get_data() or b"{}")
	except ValueError:
		raise Refused(400, "invalid_request_error", "The body is not JSON") from None
	try:
		result = security.relay(site, body)
	except security.SignalRefused as e:
		kind = {400: "invalid_request_error", 413: "request_too_large", 429: "rate_limit_error"}.get(
			e.status, "api_error"
		)
		raise Refused(e.status, kind, e.message) from None
	return Response(
		json.dumps(result, default=str),
		status=200,
		content_type="application/json",
		headers={"Cache-Control": "no-store"},
	)


def models() -> Response:
	"""The allowed models, in the shape of Anthropic's list, for the site's model picker and its
	connection test (aretenic decisions/090 §7)."""
	rows = frappe.get_all(ai.PRICE, filters={"enabled": 1}, fields=["model", "creation"], order_by="model")
	data = [
		{
			"type": "model",
			"id": r.model,
			"display_name": r.model,
			"created_at": r.creation.strftime("%Y-%m-%dT%H:%M:%SZ"),
		}
		for r in rows
	]
	body = {
		"data": data,
		"has_more": False,
		"first_id": data[0]["id"] if data else None,
		"last_id": data[-1]["id"] if data else None,
	}
	return Response(
		json.dumps(body), status=200, content_type="application/json", headers={"Cache-Control": "no-store"}
	)


class AIProxyRenderer:
	def __init__(self, path, status_code=None):
		self.path = path.strip("/")

	def can_render(self):
		return is_proxy_path(self.path)

	def render(self):
		try:
			call = (frappe.request.method, self.path)
			if call == SECURITY_SIGNAL:  # before the AI switch: signals flow with hosted AI off
				return security_call(authenticate())
			if not ai.enabled():
				raise Refused(503, "api_error", "Hosted AI is not configured")
			if call not in (("POST", MESSAGES), ("GET", MODELS), *HELP_CALLS):
				raise Refused(404, "not_found_error", "Not found")
			site = authenticate()
			if call == ("GET", MODELS):
				return models()
			if call in HELP_CALLS:
				return help_call(site, call)
			body = checked_body()
			# The school's choice when its credits are spent (065b §4): stop, unless it keeps going.
			overuse = frappe.request.headers.get("x-aretenic-overuse") or ""
			if (
				credits.enabled()
				and overuse != KEEP_GOING
				and frappe.db.exists(credits.ACCOUNT, site)
				and credits.balance(site) <= 0
			):
				ai.count(site, ai.TASK, str(body.get("model") or "?"), None, 0, refused=True)
				raise Refused(402, "credits_exhausted", "The school's credits are used up")
			return relay(site, body, ai.TASK)
		except Refused as refusal:
			return error(refusal)
