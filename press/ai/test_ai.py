"""The hosted AI proxy (Aretenic ADR 065b). Anthropic and the caller's request are mocked.

What a school and Press rely on: a token that works only from its own site's server; only priced
models and known fields forwarded, so the free help token or a school token can't buy anything
else; output capped; a school that chose to stop refused once its credits are spent; every call
priced from the table and spent in credits; and the cost handed back for the school's log.
"""

import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import nowdate

from press import ai, credits
from press.ai import proxy
from press.ai.tokens import hash_token
from press.credits.test_credits import _enable as enable_credits

SITE = "zz-ai.example.test"
SERVER = "zz-ai-server.example.test"
TOKEN = "zz-ai-token"
SERVER_IP = "203.0.113.7"
MODEL = "claude-sonnet-5-5"


def _reply(usage, status=200):
	response = MagicMock()
	response.status_code = status
	response.json.return_value = {
		"type": "message",
		"content": [{"type": "text", "text": "{}"}],
		"usage": usage,
	}
	response.content = json.dumps(response.json.return_value).encode()
	response.headers = {"request-id": "req_zz"}
	return response


class TestAIProxy(FrappeTestCase):
	def setUp(self):
		if not frappe.db.exists("Server", SERVER):
			server = frappe.new_doc("Server")
			server.update({"name": SERVER, "ip": SERVER_IP})
			server.db_insert()
		if not frappe.db.exists("Site", SITE):
			site = frappe.new_doc("Site")
			site.update(
				{
					"name": SITE,
					"subdomain": "zz-ai",
					"domain": "example.test",
					"status": "Active",
					"server": SERVER,
				}
			)
			site.db_insert()
		s = frappe.get_single(ai.SETTINGS)
		s.update(
			{
				"enabled": 1,
				"base_url": "https://ai.example.test/ai",
				"anthropic_api_key": "sk-press",  # pragma: allowlist secret
				"max_output_tokens": 4000,
			}
		)
		s.save(ignore_permissions=True)
		frappe.clear_document_cache(ai.SETTINGS, ai.SETTINGS)
		ai.seed_prices()
		frappe.get_doc({"doctype": ai.TOKEN, "site": SITE, "token_hash": hash_token(TOKEN)}).insert(
			ignore_permissions=True
		)
		enable_credits()
		credits.ensure_account(SITE)

	def tearDown(self):
		frappe.db.rollback()

	def call(self, body, ip=SERVER_IP, token=TOKEN, overuse="", path="ai/v1/messages", method="POST"):
		data = json.dumps(body).encode()
		request = SimpleNamespace(
			method=method,
			path=f"/{path}",
			headers={"x-api-key": token, "x-aretenic-overuse": overuse},
			content_length=len(data),
			get_data=lambda: data,
		)
		with (
			patch.object(frappe, "request", request, create=True),
			patch.object(frappe.local, "request_ip", ip, create=True),
		):
			return proxy.AIProxyRenderer(path).render()

	def body(self, **extra):
		return {"model": MODEL, "max_tokens": 1000, "messages": [{"role": "user", "content": "Hi"}], **extra}

	def test_a_call_is_forwarded_with_our_key_priced_and_spent_in_credits(self):
		usage = {
			"input_tokens": 1_000_000,
			"output_tokens": 100_000,
			"server_tool_use": {"web_search_requests": 2},
		}
		with patch.object(proxy.requests, "post", return_value=_reply(usage)) as post:
			response = self.call(self.body(max_tokens=50_000))
		self.assertEqual(response.status_code, 200)
		sent = post.call_args.kwargs
		self.assertEqual(sent["headers"]["x-api-key"], "sk-press")
		self.assertEqual(sent["json"]["max_tokens"], 4000)  # capped
		# $2 input + $1 output + 2 searches at $10/1000 = $3.02; at $0.01 a credit, 302 credits.
		self.assertEqual(response.headers["x-aretenic-cost-usd"], "3.020000")
		self.assertEqual(float(response.headers["x-aretenic-credits"]), 302)
		self.assertEqual(credits.balance(SITE), 5000 - 302)
		row = frappe.get_doc(ai.USAGE, f"{SITE}|{nowdate()}|Task|{MODEL}")
		self.assertEqual((row.calls, row.input_tokens, row.web_searches), (1, 1_000_000, 2))

	def test_cache_reads_and_writes_are_priced_apart(self):
		price = ai.price_of(MODEL)
		usage = {
			"cache_read_input_tokens": 1_000_000,
			"cache_creation_input_tokens": 1_000_000,
			"cache_creation": {"ephemeral_1h_input_tokens": 400_000},
		}
		# reads $0.10; 600k 5-minute writes at $2.50 = $1.50; 400k 1-hour writes at $4 = $1.60
		self.assertAlmostEqual(ai.cost(price, usage), 0.10 + 1.50 + 1.60)

	def test_the_token_works_only_from_its_own_server(self):
		with patch.object(proxy.requests, "post") as post:
			self.assertEqual(self.call(self.body(), ip="198.51.100.9").status_code, 403)
			self.assertEqual(self.call(self.body(), token="stolen").status_code, 401)
		post.assert_not_called()

	def test_only_priced_models_and_known_fields_go_through(self):
		with patch.object(proxy.requests, "post") as post:
			self.assertEqual(self.call(self.body(model="claude-opus-4-1")).status_code, 400)
			self.assertEqual(self.call(self.body(betas=["x"])).status_code, 400)
			self.assertEqual(self.call(self.body(stream=True)).status_code, 400)
			bash = {"type": "bash_20250124", "name": "bash"}
			self.assertEqual(self.call(self.body(tools=[bash])).status_code, 400)
			self.assertEqual(self.call(self.body(), path="ai/v1/files", method="GET").status_code, 404)
		post.assert_not_called()

	def test_spent_credits_stop_a_school_that_chose_to_stop(self):
		frappe.db.set_value(credits.GRANT, {"site": SITE}, "remaining", 0)
		with patch.object(proxy.requests, "post", return_value=_reply({"input_tokens": 10})) as post:
			refused = self.call(self.body())
			self.assertEqual(refused.status_code, 402)
			self.assertEqual(json.loads(refused.get_data())["error"]["type"], "credits_exhausted")
			post.assert_not_called()
			self.assertEqual(self.call(self.body(), overuse="keep").status_code, 200)

	def test_provider_errors_come_back_as_they_are_and_cost_nothing(self):
		with patch.object(proxy.requests, "post", return_value=_reply({}, status=529)):
			response = self.call(self.body())
		self.assertEqual(response.status_code, 529)
		self.assertNotIn("x-aretenic-cost-usd", response.headers)
		self.assertEqual(credits.balance(SITE), 5000)

	def test_the_site_lists_only_the_allowed_models(self):
		frappe.db.set_value(ai.PRICE, "claude-fable-5-2", "enabled", 0)
		listed = json.loads(self.call({}, path="ai/v1/models", method="GET").get_data())
		ids = [m["id"] for m in listed["data"]]
		self.assertIn(MODEL, ids)
		self.assertNotIn("claude-fable-5-2", ids)
		self.assertFalse(listed["has_more"])
		self.assertEqual(self.call({}, path="ai/v1/models", method="GET", token="stolen").status_code, 401)
