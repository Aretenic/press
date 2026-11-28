"""In-app help (Aretenic ADR 102). Anthropic and aretenic.com are mocked.

What must not regress: the help answering anything other than how to use the software; an answer
from outside the site's manuals; the school billed for our help; a site reading another site's
manuals; caps that never stop; a ticket sent for someone else's question; and questions kept past
90 days.
"""

import json
from unittest.mock import MagicMock, patch

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_days, now_datetime

from press import ai, credits
from press.ai import help, test_ai
from press.ai.test_ai import SITE

OTHER = "zz-ai-other.example.test"


def _reply(text, usage=None):
	response = MagicMock()
	response.status_code = 200
	response.json.return_value = {
		"content": [{"type": "text", "text": text}],
		"usage": usage or {"input_tokens": 1000, "output_tokens": 100},
	}
	return response


def verdict(about=True, covered=("SWM-SIS-GRADES-SEND",)):
	return _reply(json.dumps({"about_software": about, "covered_by": list(covered)}))


CHAPTERS = [
	{
		"code": "SWM-SIS-GRADES-SEND",
		"title": "Sending grades",
		"audience": ["Instructor"],
		"hash": "a",
		"text": "To send grades, open the course schedule, check every grade, then choose Send Grades.",
	},
	{
		"code": "SWM-SIS-ATTENDANCE",
		"title": "Taking attendance",
		"audience": ["Instructor"],
		"hash": "b",
		"text": "Attendance is taken per meeting from the class roster.",
	},
]


class TestHelp(FrappeTestCase):
	def setUp(self):
		test_ai.TestAIProxy.setUp(self)  # the same site, token, prices and credits
		if not frappe.db.exists("Site", OTHER):
			site = frappe.new_doc("Site")
			site.update(
				{"name": OTHER, "subdomain": "zz-ai-other", "domain": "example.test", "status": "Active"}
			)
			site.db_insert()
		s = frappe.get_single(ai.SETTINGS)
		s.update(
			{
				"help_enabled": 1,
				"help_api_key": "sk-help",  # pragma: allowlist secret
				"help_site_monthly_usd": 5,
				"help_user_daily_questions": 3,
			}
		)  # pragma: allowlist secret
		s.save(ignore_permissions=True)
		frappe.clear_document_cache(ai.SETTINGS, ai.SETTINGS)
		help.upload_manuals(SITE, CHAPTERS)

	def tearDown(self):
		frappe.db.rollback()

	def ask(self, question="How do I send grades?", user="ann@school.test", **extra):
		return help.ask(
			SITE, {"question": question, "user": user, "roles": ["Instructor"], "language": "pt", **extra}
		)

	def test_an_answer_comes_only_from_the_covering_chapters_on_our_key(self):
		answer = _reply("1. Open the course schedule. 2. Choose Send Grades. [SWM-SIS-GRADES-SEND]")
		with patch.object(help.requests, "post", side_effect=[verdict(), answer]) as post:
			result = self.ask("How do I send grades once attendance is taken?")
		self.assertEqual((result["outcome"], result["chapters"]), ("Answered", ["SWM-SIS-GRADES-SEND"]))
		first, second = post.call_args_list
		self.assertEqual(first.kwargs["headers"]["x-api-key"], "sk-help")
		self.assertEqual(first.kwargs["json"]["model"], "claude-haiku-5-5")
		self.assertIn(
			"SWM-SIS-ATTENDANCE", first.kwargs["json"]["system"]
		)  # retrieved, offered to the decider
		system = second.kwargs["json"]["system"]
		self.assertIn("Send Grades", system)
		self.assertNotIn("Attendance is taken", system)  # only what covers it reaches the answer
		self.assertIn("(pt)", system)
		self.assertEqual(credits.balance(SITE), 5000)  # never the school's credits
		self.assertGreater(ai.month_cost(SITE, ai.HELP), 0)

	def test_off_topic_and_uncovered_questions_get_no_generated_answer(self):
		with patch.object(help.requests, "post", return_value=verdict(about=False)) as post:
			self.assertEqual(self.ask("Write my sermon on John 3:16")["answer"], help.OFF_TOPIC)
		self.assertEqual(post.call_count, 1)
		with patch.object(help.requests, "post", return_value=verdict(covered=())) as post:
			self.assertEqual(self.ask("How do I bulk-import alumni photos?")["outcome"], "Not covered")
		self.assertEqual(post.call_count, 1)
		with patch.object(help.requests, "post", return_value=verdict(covered=("SWM-NOT-HERE",))):
			self.assertEqual(self.ask()["outcome"], "Not covered")  # a code the site doesn't have

	def test_a_site_reads_only_its_own_manuals(self):
		help.upload_manuals(
			OTHER, [{"code": "SWM-OTHER-SECRET", "title": "Send grades elsewhere", "text": "send grades"}]
		)
		codes = [c.code for c in help.retrieve(SITE, "send grades", [])]
		self.assertNotIn("SWM-OTHER-SECRET", codes)
		self.assertEqual(codes[0], "SWM-SIS-GRADES-SEND")
		help.upload_manuals(SITE, CHAPTERS[:1])  # a chapter that no longer applies goes
		self.assertEqual(sorted(help.manual_hashes(SITE)), ["SWM-SIS-GRADES-SEND"])

	def test_caps_stop_before_any_call(self):
		with patch.object(help.requests, "post", return_value=verdict(about=False)):
			for _ in range(3):
				self.ask()
		with patch.object(help.requests, "post") as post:
			self.assertEqual(self.ask()["outcome"], "Capped")  # Ann's fourth today
		post.assert_not_called()
		with patch.object(help.requests, "post", return_value=verdict(about=False)):
			self.assertEqual(self.ask(user="bob@school.test")["outcome"], "Off topic")  # Bob's first
		frappe.db.set_value(ai.SETTINGS, ai.SETTINGS, "help_site_monthly_usd", 0)
		frappe.clear_document_cache(ai.SETTINGS, ai.SETTINGS)
		with patch.object(help.requests, "post") as post:
			self.assertEqual(self.ask(user="carol@school.test")["outcome"], "Capped")
		post.assert_not_called()

	def test_a_ticket_carries_the_context_and_only_for_the_sites_own_question(self):
		with patch.object(help.requests, "post", return_value=verdict(covered=())):
			log = self.ask()["log"]
		settings = frappe.get_single("School Provisioning Settings")
		settings.update(
			{"agora_url": "https://aretenic.example.test", "agora_api_key": "k", "agora_api_secret": "s"}
		)  # pragma: allowlist secret
		settings.save(ignore_permissions=True)
		reply = MagicMock(status_code=200)
		reply.json.return_value = {"message": {"ticket": "HD-1"}}
		with self.assertRaises(help.HelpRefused):
			help.escalate(OTHER, {"log": log})
		with patch.object(help.requests, "post", return_value=reply) as post:
			self.assertEqual(
				help.escalate(SITE, {"log": log, "name": "Ann", "email": "ann@school.test"}),
				{"ticket": "HD-1"},
			)
		sent = post.call_args.kwargs["json"]
		self.assertEqual((sent["question"], sent["email"]), ("How do I send grades?", "ann@school.test"))
		self.assertEqual(frappe.db.get_value(help.LOG, log, ["outcome", "ticket"]), ("Escalated", "HD-1"))

	def test_questions_are_cleared_after_ninety_days(self):
		with patch.object(help.requests, "post", return_value=verdict(about=False)):
			log = self.ask()["log"]
		frappe.db.set_value(help.LOG, log, "creation", add_days(now_datetime(), -91), update_modified=False)
		self.assertEqual(help.clear_old(), 1)
		row = frappe.db.get_value(
			help.LOG, log, ["question", "answer", "texts_cleared", "outcome"], as_dict=True
		)
		self.assertEqual(
			(row.question, row.answer, row.texts_cleared, row.outcome), (None, None, 1, "Off topic")
		)

	def test_the_help_routes_go_through_the_proxys_checks(self):
		call = test_ai.TestAIProxy.call
		ask = {"question": "How do I send grades?", "user": "ann@school.test"}
		self.assertEqual(call(self, ask, path="ai/v1/help/ask", token="stolen").status_code, 401)
		with patch.object(help.requests, "post", return_value=verdict(about=False)):
			reply = call(self, ask, path="ai/v1/help/ask")
		self.assertEqual(json.loads(reply.get_data())["outcome"], "Off topic")
		listed = json.loads(call(self, {}, path="ai/v1/help/manuals", method="GET").get_data())
		self.assertEqual(sorted(listed["hashes"]), ["SWM-SIS-ATTENDANCE", "SWM-SIS-GRADES-SEND"])
		frappe.db.set_value(ai.SETTINGS, ai.SETTINGS, "help_enabled", 0)
		frappe.clear_document_cache(ai.SETTINGS, ai.SETTINGS)
		self.assertEqual(call(self, ask, path="ai/v1/help/ask").status_code, 503)
