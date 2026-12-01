"""Security signals relayed to aretenic.com (Aretenic ADR 104 §7, agora 015 §2). Agora is mocked.

What must not regress: a signal accepted without the site's own token, or from another address; a
signal lost because hosted AI, credits or the help are off; kinds or sizes beyond the contract; a
site flooding the Security queue; and agora's failures hidden behind a 200.
"""

import json
from unittest.mock import MagicMock, patch

import frappe
from frappe.tests.utils import FrappeTestCase

from press import ai, credits
from press.ai import security, test_ai
from press.ai.test_ai import SITE

PATH = "ai/v1/security/signal"


def _agora(status=200, message=None):
	response = MagicMock(status_code=status)
	response.json.return_value = {"message": message if message is not None else {"ticket": "HD-9"}}
	return response


class TestSecuritySignal(FrappeTestCase):
	def setUp(self):
		test_ai.TestAIProxy.setUp(self)  # the same site, server and token
		settings = frappe.get_single("School Provisioning Settings")
		settings.update(
			{"agora_url": "https://aretenic.example.test/", "agora_api_key": "k", "agora_api_secret": "s"}
		)  # pragma: allowlist secret
		settings.save(ignore_permissions=True)
		self.clear_limit()

	def tearDown(self):
		self.clear_limit()
		frappe.db.rollback()

	def clear_limit(self):
		frappe.cache().delete(frappe.cache().make_key(security._limit_key(SITE)))

	def signal(self, body=None, **kw):
		body = body if body is not None else self.body()
		return test_ai.TestAIProxy.call(self, body, path=PATH, **kw)

	def body(self, **extra):
		return {
			"kind": "privileged_role",
			"summary": "System Manager granted to eve@school.test",
			"details": {"user": "eve@school.test", "role": "System Manager", "by": "admin@school.test"},
			**extra,
		}

	def test_a_signal_is_forwarded_to_agora_for_the_authenticated_site(self):
		reply = _agora(message={"ticket": "HD-9", "comment": None})
		with patch.object(security.requests, "post", return_value=reply) as post:
			response = self.signal()
		self.assertEqual(response.status_code, 200)
		self.assertEqual(json.loads(response.get_data()), {"ticket": "HD-9", "comment": None})
		self.assertEqual(
			post.call_args.args[0],
			"https://aretenic.example.test/api/method/agora.support.open_security_ticket",
		)
		sent = post.call_args.kwargs
		self.assertEqual(sent["headers"], {"Authorization": "token k:s"})
		self.assertEqual(
			(sent["json"]["site"], sent["json"]["kind"], sent["json"]["summary"]),
			(SITE, "privileged_role", "System Manager granted to eve@school.test"),
		)
		self.assertEqual(json.loads(sent["json"]["details"])["role"], "System Manager")

	def test_a_comment_on_an_open_ticket_comes_back(self):
		reply = _agora(message={"ticket": "HD-9", "comment": "C-3"})
		with patch.object(security.requests, "post", return_value=reply):
			response = self.signal(self.body(kind="failed_logins"))
		self.assertEqual(json.loads(response.get_data()), {"ticket": "HD-9", "comment": "C-3"})

	def test_only_the_sites_own_token_from_its_own_address(self):
		with patch.object(security.requests, "post") as post:
			self.assertEqual(self.signal(token="").status_code, 401)
			self.assertEqual(self.signal(token="stolen").status_code, 401)
			self.assertEqual(self.signal(ip="198.51.100.9").status_code, 403)
		post.assert_not_called()

	def test_hosted_ai_credits_and_help_off_still_relay(self):
		frappe.db.set_value(ai.SETTINGS, ai.SETTINGS, {"enabled": 0, "help_enabled": 0})
		frappe.clear_document_cache(ai.SETTINGS, ai.SETTINGS)
		self.assertFalse(ai.enabled())
		with (
			patch.object(credits, "balance", return_value=0),  # credits spent: still relayed
			patch.object(security.requests, "post", return_value=_agora()) as post,
		):
			response = self.signal()
		self.assertEqual(response.status_code, 200)
		post.assert_called_once()
		# while the AI routes themselves are refused
		self.assertEqual(test_ai.TestAIProxy.call(self, self.body()).status_code, 503)

	def test_the_contract_is_enforced_before_anything_is_sent(self):
		with patch.object(security.requests, "post") as post:
			self.assertEqual(self.signal(self.body(kind="anything_else")).status_code, 400)
			self.assertEqual(self.signal(self.body(kind=None)).status_code, 400)
			self.assertEqual(self.signal(self.body(summary="")).status_code, 400)
			self.assertEqual(self.signal(["not", "an", "object"]).status_code, 400)
			big = self.signal(self.body(details={"rows": "x" * (security.MAX_DETAILS + 1)}))
			self.assertEqual(big.status_code, 413)
		post.assert_not_called()
		with patch.object(security.requests, "post", return_value=_agora()) as post:
			self.signal(self.body(summary="s" * 2000))
		self.assertEqual(len(post.call_args.kwargs["json"]["summary"]), security.MAX_SUMMARY)

	def test_agora_unconfigured_or_failing_is_not_a_success(self):
		frappe.db.set_single_value("School Provisioning Settings", "agora_url", "")
		with patch.object(security.requests, "post") as post:
			self.assertEqual(self.signal().status_code, 503)
		post.assert_not_called()
		frappe.db.set_single_value(
			"School Provisioning Settings", "agora_url", "https://aretenic.example.test"
		)
		with patch.object(security.requests, "post", return_value=_agora(status=500)):
			self.assertEqual(self.signal().status_code, 502)
		with patch.object(security.requests, "post", side_effect=security.requests.ConnectionError("down")):
			self.assertEqual(self.signal().status_code, 502)

	def test_a_site_is_limited_per_hour(self):
		with patch.object(security.requests, "post", return_value=_agora()) as post:
			for _ in range(security.HOURLY_LIMIT):
				self.assertEqual(self.signal().status_code, 200)
			limited = self.signal()
		self.assertEqual(limited.status_code, 429)
		self.assertEqual(post.call_count, security.HOURLY_LIMIT)

	def test_an_aretenic_site_gets_its_token_with_hosted_ai_off(self):
		"""The token is the site's identity for signals, so it is minted without AI or a key."""
		from press.ai import tokens

		frappe.db.set_value(ai.SETTINGS, ai.SETTINGS, {"enabled": 0, "help_enabled": 0})
		frappe.clear_document_cache(ai.SETTINGS, ai.SETTINGS)
		frappe.db.delete("AI Token", {"site": SITE})
		site = frappe.get_doc("Site", SITE)
		site.append("apps", {"app": tokens.APP})  # in memory: the test site has no app rows
		with (
			patch.object(ai, "api_key", return_value=None),
			patch.object(type(site), "update_site_config") as push,
		):
			tokens.ensure_site_ai(site)
		self.assertTrue(frappe.db.exists("AI Token", {"site": SITE, "status": "Active"}))
		self.assertEqual(push.call_args.args[0][tokens.BASE_URL_KEY], ai.base_url())
