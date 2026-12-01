"""What aretenic.com's helpdesk may ask Press (agora 016 §4, §5). The agent is mocked.

What must not regress: an answer for a site that is archived or has no Aretenic; a caller without
the School Provisioner role; a line carrying a secret reaching the evidence; lines outside the
window; evidence without a size bound; an agent failure turning into a 500.
"""

from datetime import datetime
from unittest.mock import PropertyMock, patch

import frappe
from frappe.tests.utils import FrappeTestCase

from press.ai import help, test_ai, test_help
from press.ai.test_ai import SITE
from press.api import aretenic_support as support
from press.school_provisioning.install import PROVISIONER_ROLE

SITE_CLASS = "press.press.doctype.site.site.Site"
UNTIL = "2026-12-01 21:00:00"

SECURITY_LOG = "\n".join(
	[
		'2026-11-29 10:00:00,000 WARNING seminary.security {"kind": "http_403", "actor": "old@x.test"}',
		'2026-12-01 20:49:05,821 WARNING seminary.security {"kind": "http_403", "actor": "a@x.test"}',
		'2026-12-01 20:50:00,000 WARNING seminary.security {"signal": "privileged_role", "user": "b@x.test"}',
		"2026-12-01 20:51:00,000 INFO frappe Authorization: token abc:def",
		"2026-12-01 22:00:00,000 WARNING seminary.security after the window",
	]
)
FRAPPE_LOG = "\n".join(
	[
		"2026-12-01 20:55:00,000 ERROR frappe Traceback follows",
		"Traceback (most recent call last):",
		'  File "x.py", line 1',
	]
)


class TestAretenicSupport(FrappeTestCase):
	def setUp(self):
		test_ai.TestAIProxy.setUp(self)
		if not frappe.db.exists("Role", PROVISIONER_ROLE):
			frappe.get_doc({"doctype": "Role", "role_name": PROVISIONER_ROLE}).insert(ignore_permissions=True)
		email = "zz-provisioner@example.test"
		if not frappe.db.exists("User", email):
			user = frappe.get_doc(
				{"doctype": "User", "email": email, "first_name": "ZZ", "send_welcome_email": 0}
			)
			user.append("roles", {"role": PROVISIONER_ROLE})
			user.insert(ignore_permissions=True)
		self.user = email
		self.patches = [patch.object(support, "has_aretenic", return_value=True)]
		for p in self.patches:
			p.start()
		frappe.set_user(self.user)

	def tearDown(self):
		frappe.set_user("Administrator")
		for p in self.patches:
			p.stop()
		frappe.db.rollback()

	def _agent(self, logs=None, fail=None):
		logs = logs if logs is not None else {"seminary.security.log": SECURITY_LOG, "frappe.log": FRAPPE_LOG}
		listing = [{"name": n} for n in [*logs, "database.log"]]

		def get_log(_self, name):
			if fail and name == fail:
				raise RuntimeError("agent says no, token=zz-secret")
			return {name: logs.get(name, "")}

		return (
			patch(f"{SITE_CLASS}.server_logs", new_callable=PropertyMock, return_value=listing),
			patch(f"{SITE_CLASS}.get_server_log", get_log),
		)

	# ---------------------------------------------------------------- who may ask

	def test_only_the_provisioner(self):
		frappe.set_user("Guest")
		# frappe.only_for lets everything through while tests run.
		with patch.dict(frappe.local.flags, {"in_test": False}), self.assertRaises(frappe.PermissionError):
			support.manual_chapters(SITE, "enrol")

	def test_only_active_aretenic_sites(self):
		with (
			patch.object(support, "has_aretenic", return_value=False),
			self.assertRaises(frappe.DoesNotExistError),
		):
			support.manual_chapters(SITE, "enrol")
		with self.assertRaises(frappe.DoesNotExistError):
			support.security_evidence("zz-missing.example.test")
		frappe.db.set_value("Site", SITE, "status", "Archived")
		with self.assertRaises(frappe.DoesNotExistError):
			support.security_evidence(SITE)

	# ---------------------------------------------------------------- manual chapters

	def test_manual_chapters_from_the_sites_release(self):
		help.upload_manuals(SITE, test_help.CHAPTERS)
		found = support.manual_chapters(SITE, test_help.CHAPTERS[0]["title"], limit=99)
		self.assertTrue(found)
		self.assertLessEqual(len(found), support.MAX_CHAPTERS)
		self.assertEqual(set(found[0]), {"code", "title", "text"})
		self.assertEqual(support.manual_chapters(SITE, "zzqqxx nothing matches"), [])

	# ---------------------------------------------------------------- security evidence

	def test_evidence_window_and_redaction(self):
		a, b = self._agent()
		with a, b:
			out = support.security_evidence(SITE, until=UNTIL, hours=24)
		security = out["logs"]["seminary.security.log"]
		self.assertIn("a@x.test", security)
		self.assertIn("privileged_role", security)
		self.assertNotIn("old@x.test", security)  # before the window
		self.assertNotIn("after the window", security)
		self.assertNotIn("abc:def", security)  # a secret line is dropped
		# A traceback stays with its stamped line.
		self.assertIn('File "x.py"', out["logs"]["frappe.log"])
		self.assertNotIn("database.log", out["logs"])  # not evidence
		self.assertEqual((out["from"], out["until"]), ("2026-11-30 21:00:00", UNTIL))
		self.assertFalse(out["truncated"])
		self.assertEqual(out["errors"], [])

	def test_hours_are_bounded(self):
		a, b = self._agent()
		with a, b:
			out = support.security_evidence(SITE, until=UNTIL, hours=10_000)
		self.assertIn("old@x.test", out["logs"]["seminary.security.log"])  # 11-29 10:00 is within 72 h
		self.assertEqual(out["from"], "2026-11-28 21:00:00")

	def test_an_agent_failure_is_reported_not_raised(self):
		a, b = self._agent(fail="frappe.log")
		with a, b:
			out = support.security_evidence(SITE, until=UNTIL)
		self.assertIn("seminary.security.log", out["logs"])
		self.assertEqual(out["errors"], ["frappe.log: RuntimeError"])
		self.assertNotIn("zz-secret", frappe.as_json(out))
		with patch(f"{SITE_CLASS}.server_logs", new_callable=PropertyMock, side_effect=OSError("down")):
			out = support.security_evidence(SITE, until=UNTIL)
		self.assertEqual((out["logs"], out["errors"]), ({}, ["log list: OSError"]))

	def test_press_activity_on_the_site(self):
		frappe.set_user("Administrator")
		activity = frappe.get_doc(
			{"doctype": "Site Activity", "site": SITE, "action": "Login as Administrator", "reason": "zz"}
		)
		activity.set_new_name()
		activity.creation = activity.modified = frappe.utils.now_datetime()
		activity.db_insert()  # insert() notifies the site's team, which the test site has none of
		frappe.set_user(self.user)
		a, b = self._agent(logs={})
		with a, b:
			out = support.security_evidence(SITE)
		self.assertEqual([(r.action, r.reason) for r in out["activity"]], [("Login as Administrator", "zz")])


class TestEvidenceHelpers(FrappeTestCase):
	def test_redact_lines(self):
		kept = support._redact_lines(
			[
				"2026-12-01 20:49:05 WARNING plain line about http_403",
				"Authorization: token k:s",
				"Bearer eyJhbGciOi",
				"password=hunter2",
				"api_secret: x",
				"sid=abc",
				"hash " + "a" * 40,
				"blob " + "Q" * 44 + "==",
				"/api/method/frappe.desk.desk_page.getpage",
			]
		)
		self.assertEqual(
			kept,
			[
				"2026-12-01 20:49:05 WARNING plain line about http_403",
				"/api/method/frappe.desk.desk_page.getpage",
			],
		)

	def test_cap_keeps_the_newest(self):
		lines = [f"2026-12-01 20:00:{i:02d} line {i}" for i in range(60)]
		out, truncated = support._cap({"a.log": lines, "b.log": ["short"]}, 400)
		self.assertTrue(truncated)
		self.assertTrue(out["a.log"].endswith("line 59"))
		self.assertLessEqual(len(out["a.log"]), 200)
		self.assertEqual(out["b.log"], "short")

	def test_window_with_a_t_separator(self):
		start, end = datetime(2026, 12, 1, 20), datetime(2026, 12, 1, 21)
		self.assertEqual(
			support._in_window(["2026-12-01T20:30:00 in", "2026-12-01T21:30:00 out", "tail"], start, end),
			["2026-12-01T20:30:00 in"],
		)
