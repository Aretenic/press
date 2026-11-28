"""Credits and usage statements (Aretenic ADR 045c §4-§6, agora 014 §2). Twilio and sites are mocked.

What a school and aretenic.com rely on: a month's grant sized on last month's billed FTE; the
oldest credits spent first and expiring after a year; use with no balance billed as overage, never
lost; a school that chose to stop refused before the send, whatever the country; a Brazilian text
costing its real price in credits; and a statement that is rewritten while a draft but gets a new
revision once posted.
"""

import json
from unittest.mock import patch

import frappe
from frappe.utils import add_months, getdate, nowdate

from press import credits
from press.credits import statements
from press.messaging import proxy, twilio
from press.messaging.test_messaging import BR, SITE, US, MessagingCase, approve, make_account


def _enable(**values):
	s = frappe.get_single(credits.SETTINGS)
	s.update(
		{
			"enabled": 1,
			"credit_usd": 0.01,
			"carrier_fee_usd": 0.002,
			"email_usd": 0.0001,
			"base_grant": 5000,
			"per_fte_grant": 100,
			"pack_size": 5000,
			"expiry_months": 12,
			**values,
		}
	)
	s.save(ignore_permissions=True)
	frappe.clear_document_cache(credits.SETTINGS, credits.SETTINGS)


class TestCredits(MessagingCase):
	def setUp(self):
		super().setUp()
		_enable()
		p = patch.object(
			twilio, "country_price", side_effect=lambda c: {"US": 0.008, "BR": 0.06}.get(c, 0.05)
		)
		p.start()
		self.addCleanup(p.stop)

	def _fte_day(self, period, billed, fte=None):
		frappe.get_doc(
			{
				"doctype": credits.FTE_DAY,
				"name": f"{SITE}|{period}-15",
				"site": SITE,
				"date": f"{period}-15",
				"period": period,
				"fte": fte if fte is not None else billed + 20,
				"billed": billed,
				"by_tier": "{}",
			}
		).insert(ignore_permissions=True)

	# ------------------------------------------------------------------------------ grants

	def test_a_new_account_gets_the_base_grant_and_packs_grow_it(self):
		credits.ensure_account(SITE)
		self.assertEqual(credits.balance(SITE), 5000)
		frappe.db.set_value(credits.ACCOUNT, SITE, "packs", 2)
		next_month = credits.period_of(add_months(getdate(nowdate()), 1))
		credits.grant_month(SITE, next_month)
		self.assertEqual(credits.balance(SITE), 5000 + 5000 + 10000)
		credits.grant_month(SITE, next_month)  # once only
		self.assertEqual(credits.balance(SITE), 20000)

	def test_the_grant_is_sized_on_last_months_billed_fte(self):
		frappe.get_doc({"doctype": credits.ACCOUNT, "site": SITE}).insert(ignore_permissions=True)
		this = credits.period_of()
		before = credits.period_of(add_months(getdate(nowdate()), -1))
		self._fte_day(before, 32.5)
		credits.grant_month(SITE, this)
		grant = frappe.get_doc(credits.GRANT, {"site": SITE, "period": this, "source": "Grant"})
		self.assertEqual((grant.credits, grant.fte), (5000 + 3250, 32.5))

	# ------------------------------------------------------------------------------ spending

	def test_the_oldest_credits_go_first_and_use_past_the_balance_is_overage(self):
		frappe.get_doc({"doctype": credits.ACCOUNT, "site": SITE}).insert(ignore_permissions=True)
		old = credits._grant(SITE, "2091-01", "Grant", 10)
		new = credits._grant(SITE, "2091-02", "Grant", 10)
		frappe.db.set_value(credits.GRANT, old, "expires_on", add_months(getdate(nowdate()), 1))
		frappe.db.set_value(credits.GRANT, new, "expires_on", add_months(getdate(nowdate()), 2))
		spent = credits.spend(SITE, "Messaging", "sms:US", 15, 0.15)  # 15 credits at $0.01
		self.assertEqual(frappe.db.get_value(credits.GRANT, old, ["remaining", "status"]), (0, "Spent"))
		self.assertEqual(frappe.db.get_value(credits.GRANT, new, "remaining"), 5)
		self.assertEqual((spent["overage"], spent["balance"]), (0, 5))
		spent = credits.spend(SITE, "Messaging", "sms:US", 8, 0.08)
		self.assertEqual((spent["overage"], spent["balance"]), (3, 0))
		row = frappe.get_doc(credits.USAGE, f"{SITE}|{nowdate()}|sms:US")
		self.assertEqual((row.quantity, row.credits, row.overage_credits), (23, 23, 3))

	def test_grants_expire_and_take_their_remainder_with_them(self):
		frappe.get_doc({"doctype": credits.ACCOUNT, "site": SITE}).insert(ignore_permissions=True)
		g = credits._grant(SITE, "2090-01", "Grant", 40)
		frappe.db.set_value(credits.GRANT, g, "expires_on", add_months(getdate(nowdate()), -1))
		self.assertEqual(credits.expire_grants(), [g])
		self.assertEqual(frappe.db.get_value(credits.GRANT, g, "status"), "Expired")
		self.assertEqual(credits.balance(SITE), 0)

	# ------------------------------------------------------------------------------ messaging

	def test_a_text_spends_its_countrys_price_in_credits(self):
		credits.ensure_account(SITE)
		account = make_account(international_countries="BR")
		approve(account)
		proxy.send_text(account, {"channel": "sms", "to": US, "body": "Class moved."})
		proxy.send_text(account, {"channel": "sms", "to": BR, "body": "Aula mudou."})
		day = nowdate()
		self.assertEqual(frappe.db.get_value(credits.USAGE, f"{SITE}|{day}|sms:US", "credits"), 1.0)
		self.assertEqual(frappe.db.get_value(credits.USAGE, f"{SITE}|{day}|sms:BR", "credits"), 6.0)
		self.assertEqual(credits.text_credits("BR"), 6.0)
		self.assertEqual(credits.balance(SITE), 5000 - 7)

	def test_a_school_that_chose_to_stop_is_refused_in_every_country(self):
		credits.ensure_account(SITE)
		account = make_account(international_countries="BR")
		approve(account)
		frappe.db.set_value(credits.GRANT, {"site": SITE}, "remaining", 3)
		with self.assertRaises(proxy.Refused) as refused:
			proxy.send_text(account, {"channel": "sms", "to": BR, "body": "Oi"})  # 6 credits
		self.assertEqual(refused.exception.code, "over_allowance")
		proxy.send_text(account, {"channel": "sms", "to": US, "body": "Hi"})  # 1 credit: fine
		# A verification code always goes, and a school that keeps going pays the overage.
		proxy.send_text(account, {"channel": "sms", "to": BR, "body": "Code 1", "verification": True})
		account.db_set("overuse", "keep")
		account.reload()
		proxy.send_text(account, {"channel": "sms", "to": BR, "body": "Oi"})
		overage = frappe.db.get_value(credits.USAGE, f"{SITE}|{nowdate()}|sms:BR", "overage_credits")
		self.assertEqual(overage, 6 + 6 - 2)

	def test_running_out_tells_the_site_once(self):
		credits.ensure_account(SITE)
		account = make_account(overuse="keep")
		approve(account)
		frappe.db.set_value(credits.GRANT, {"site": SITE}, "remaining", 1)
		proxy.send_text(account, {"channel": "sms", "to": US, "body": "Hi"})
		proxy.send_text(account, {"channel": "sms", "to": US, "body": "Hi"})
		spent = [e for e in self.events if e[0] == "site_event" and e[1][1].get("kind") == "texts_spent"]
		self.assertEqual(len(spent), 1)

	# ------------------------------------------------------------------------------ statements

	def test_a_statement_carries_the_fte_peak_and_the_credit_account(self):
		credits.ensure_account(SITE)
		this = credits.period_of()
		for day, fte in (("05", 41.0), ("20", 46.5), ("27", 44.0)):
			frappe.get_doc(
				{
					"doctype": credits.FTE_DAY,
					"name": f"{SITE}|{this}-{day}",
					"site": SITE,
					"date": f"{this}-{day}",
					"period": this,
					"fte": fte,
					"billed": fte - 20,
					"by_tier": json.dumps({"Master's": fte}),
				}
			).insert(ignore_permissions=True)
		credits.spend(SITE, "Messaging", "sms:US", 100, 1.0)
		credits.spend(SITE, "AI", "ai:help", 1, 0.5)
		doc = frappe.get_doc(statements.STATEMENT, statements.statement(SITE, this, metrics={"students": 50}))
		self.assertEqual((doc.fte_peak, doc.fte_billed, str(doc.fte_peak_date)), (46.5, 26.5, f"{this}-20"))
		self.assertEqual((doc.credits_granted, doc.credits_used, doc.credits_closing), (5000, 150, 4850))
		self.assertEqual(doc.credits_opening, 0)
		self.assertEqual(json.loads(doc.credits_by_category), {"Messaging": 100, "AI": 50})
		body = statements.payload(doc)
		self.assertEqual((body["revision"], body["metrics"]), (1, {"students": 50}))
		self.assertNotIn("students", json.dumps(body["fte"]))

	def test_a_posted_statement_that_changes_gets_a_new_revision(self):
		credits.ensure_account(SITE)
		this = credits.period_of()
		first = statements.statement(SITE, this)
		self.assertEqual(statements.statement(SITE, this), first)  # a draft is rewritten
		frappe.db.set_value(statements.STATEMENT, first, "status", "Posted")
		self.assertEqual(statements.statement(SITE, this), first)  # nothing changed
		credits.spend(SITE, "Messaging", "email", 100, 0.01)
		second = statements.statement(SITE, this)
		self.assertNotEqual(second, first)
		self.assertEqual(frappe.db.get_value(statements.STATEMENT, second, "revision"), 2)

	def test_reading_fte_keeps_one_row_a_day(self):
		credits.ensure_account(SITE)
		reply = {"fte": 30.4, "billed": 10.4, "by_tier": {"Master's": 30.4}}
		with patch.object(statements, "_site_call", return_value=reply):
			statements.read_fte(SITE)
			reply["fte"], reply["billed"] = 31.0, 11.0
			statements.read_fte(SITE)
		rows = frappe.get_all(credits.FTE_DAY, filters={"site": SITE}, fields=["fte", "billed"])
		self.assertEqual([(r.fte, r.billed) for r in rows], [(31.0, 11.0)])
		with patch.object(statements, "_site_call", side_effect=Exception("down")):
			self.assertIsNone(statements.read_fte(SITE))

	def test_packs_and_billable_come_from_the_contract(self):
		from unittest.mock import MagicMock

		credits.ensure_account(SITE)
		settings = frappe.get_single("School Provisioning Settings")
		settings.update(
			{"agora_url": "https://aretenic.example.test", "agora_api_key": "k", "agora_api_secret": "s"}
		)
		settings.save(ignore_permissions=True)
		reply = MagicMock()
		reply.json.return_value = {"message": {"packs": 3, "billable": 0, "contract": "CTR-00001"}}
		with patch("requests.get", return_value=reply) as get:
			self.assertTrue(credits.sync_terms(SITE))
		self.assertEqual(get.call_args.kwargs["params"], {"site": SITE})
		self.assertEqual(frappe.db.get_value(credits.ACCOUNT, SITE, ["packs", "billable"]), (3, 0))
		with patch("requests.get", side_effect=Exception("down")):
			self.assertFalse(credits.sync_terms(SITE))
		self.assertEqual(frappe.db.get_value(credits.ACCOUNT, SITE, "packs"), 3)  # the last values stay
