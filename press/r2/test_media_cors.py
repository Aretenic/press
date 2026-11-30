"""The media bucket's CORS rule (ADR 041 §3a). Cloudflare and the database are mocked.

What must not regress: a school's bucket open to an origin that isn't the school's; another rule on
the bucket dropped when ours is written; a write when the rule is already in place.
"""

import unittest
from unittest.mock import MagicMock, patch

from press.r2 import storage
from press.r2.cloudflare import _jurisdiction

#: The real one, before setUp patches it
ORIGINS = storage.site_origins


class TestMediaCors(unittest.TestCase):
	def setUp(self):
		for target, value in (("is_enabled", True), ("site_origins", ["https://a.test", "https://b.test"])):
			p = patch.object(storage, target, return_value=value)
			p.start()
			self.addCleanup(p.stop)
		self.client = MagicMock()

	def rule(self):
		return {
			"id": storage.CORS_RULE_ID,
			"allowed": {
				"origins": ["https://a.test", "https://b.test"],
				"methods": ["GET", "HEAD", "PUT"],
				"headers": ["content-type"],
			},
			"exposeHeaders": ["ETag"],
			"maxAgeSeconds": 3600,
		}

	def test_the_rule_names_only_the_schools_origins_and_keeps_other_rules(self):
		other = {"id": "someone-elses", "allowed": {"origins": ["https://x.test"], "methods": ["GET"]}}
		stale = {**self.rule(), "allowed": {**self.rule()["allowed"], "origins": ["https://old.test"]}}
		self.client.get_cors_rules.return_value = [other, stale]
		storage.ensure_media_cors("a.test", "a-media", self.client)
		self.client.set_cors_rules.assert_called_once_with("a-media", [other, self.rule()])

	def test_a_rule_already_in_place_is_not_written_again(self):
		self.client.get_cors_rules.return_value = [self.rule()]
		storage.ensure_media_cors("a.test", "a-media", self.client)
		self.client.set_cors_rules.assert_not_called()

	def test_origins_are_the_site_and_its_domains(self):
		with patch.object(storage.frappe, "get_all", return_value=["a.org", "a.test"]):
			self.assertEqual(ORIGINS("a.test"), ["https://a.org", "https://a.test"])

	def test_an_eu_bucket_is_addressed_by_its_bare_name_and_a_header(self):
		self.assertEqual(_jurisdiction("eu_a-media"), ("a-media", {"cf-r2-jurisdiction": "eu"}))
		self.assertEqual(_jurisdiction("a-media"), ("a-media", None))
