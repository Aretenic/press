"""Which R2 heartbeats reach Prometheus (ADR 043 §2). No database: frappe.get_all is patched."""

import unittest
from unittest.mock import patch

import frappe

from press.r2 import heartbeat


def defaults(*keys):
	return [frappe._dict(defkey=f"{heartbeat.PREFIX}:{key}", defvalue="100.0") for key in keys]


class TestLastSuccesses(unittest.TestCase):
	def run_with(self, rows, live_sites):
		def get_all(doctype, *args, **kwargs):
			return rows if doctype == "DefaultValue" else live_sites

		with patch.object(heartbeat.frappe, "get_all", side_effect=get_all) as get_all_mock:
			return heartbeat.last_successes(), get_all_mock

	def test_an_archived_sites_heartbeat_is_left_out(self):
		rows = defaults("media_backup:live.example.com", "media_backup:archived.example.com")
		result, _ = self.run_with(rows, ["live.example.com"])
		self.assertEqual(result, [("media_backup", "live.example.com", 100.0)])

	def test_jobs_not_run_per_site_are_always_kept(self):
		result, get_all = self.run_with(defaults("offsite_rotation", "bucket_verify"), [])
		self.assertEqual(result, [("offsite_rotation", "", 100.0), ("bucket_verify", "", 100.0)])
		get_all.assert_called_once()  # no Site lookup without per-site rows
