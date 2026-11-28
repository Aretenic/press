"""Credits for Aretenic school sites (Aretenic ADR 045c §5-§6).

Everything a school pays for per use, at our cost, is counted in credits: texts in every country,
WhatsApp, email, and later AI, speech and lecture video. One credit is what one US/Canada text
segment costs us, Twilio's US price plus the carrier fee, refreshed monthly. Press holds no
prices: aretenic.com prices credits and invoices the overage (045b §6).

- Each month a site is granted `base_grant` + `per_fte_grant` x last month's billed FTE peak, and
  its credit packs. A grant expires `expiry_months` after it is made.
- Use spends the oldest open grant first. Use with no balance left is overage, billed in arrears.
- A school that chose to stop when its credits run out is refused before the send
  (`can_afford`); verification texts are never refused.

Use is counted per site, day and item on `Credit Usage`, and committed at once, as messaging and
geocoding count: the provider bills the attempt even if the request fails later.
"""

from __future__ import annotations

import frappe
from frappe.utils import add_months, flt, get_first_day, getdate, nowdate

SETTINGS = "Credit Settings"
ACCOUNT = "Credit Account"
GRANT = "Credit Grant"
USAGE = "Credit Usage"
FTE_DAY = "Site FTE Day"

CATEGORIES = ("Messaging", "AI", "Speech", "Video")
DEFAULT_CREDIT_USD = 0.011


def settings():
	return frappe.get_cached_doc(SETTINGS)


def enabled() -> bool:
	return bool(settings().enabled)


def credit_usd() -> float:
	return flt(settings().credit_usd) or DEFAULT_CREDIT_USD


def credits_for(usd: float) -> float:
	"""Our cost in credits, to two decimals."""
	return round(flt(usd) / credit_usd(), 2)


def period_of(day=None) -> str:
	return str(getdate(day or nowdate()))[:7]


# ---------------------------------------------------------------------------------- accounts


def ensure_account(site: str, billable: bool = True) -> str:
	"""Open a site's account and grant its first month. Idempotent."""
	if frappe.db.exists(ACCOUNT, site):
		return site
	frappe.get_doc({"doctype": ACCOUNT, "site": site, "billable": int(billable)}).insert(
		ignore_permissions=True
	)
	grant_month(site, period_of())
	return site


def balance(site: str) -> float:
	row = frappe.db.sql(
		"""select coalesce(sum(remaining), 0) from `tabCredit Grant`
		where site = %s and status = 'Open' and expires_on >= %s""",
		(site, nowdate()),
	)
	return round(flt(row[0][0]), 2)


def can_afford(site: str, credits: float) -> bool:
	return balance(site) >= flt(credits)


def _store_balance(site: str) -> float:
	value = balance(site)
	frappe.db.set_value(ACCOUNT, site, "balance", value, update_modified=False)
	return value


# ---------------------------------------------------------------------------------- grants


def last_month_billed_fte(site: str, period: str) -> float:
	"""The billed FTE peak of the month before `period` (045c §6: 100 credits per billed FTE)."""
	before = period_of(add_months(getdate(f"{period}-01"), -1))
	row = frappe.db.sql(
		"select coalesce(max(billed), 0) from `tabSite FTE Day` where site = %s and period = %s",
		(site, before),
	)
	return flt(row[0][0])


def _grant(site: str, period: str, source: str, credits: float, fte: float = 0) -> str | None:
	if credits <= 0 or frappe.db.exists(GRANT, {"site": site, "period": period, "source": source}):
		return None
	s = settings()
	start = getdate(f"{period}-01")
	return (
		frappe.get_doc(
			{
				"doctype": GRANT,
				"site": site,
				"period": period,
				"source": source,
				"credits": credits,
				"remaining": credits,
				"expires_on": add_months(start, s.expiry_months or 12),
				"status": "Open",
				"fte": fte,
			}
		)
		.insert(ignore_permissions=True)
		.name
	)


def grant_month(site: str, period: str) -> list[str]:
	"""The month's grant and packs for one site. Safe to run twice: each is made once."""
	s = settings()
	fte = last_month_billed_fte(site, period)
	made = [
		_grant(site, period, "Grant", (s.base_grant or 0) + (s.per_fte_grant or 0) * fte, fte),
		_grant(site, period, "Pack", (frappe.db.get_value(ACCOUNT, site, "packs") or 0) * (s.pack_size or 0)),
	]
	frappe.db.set_value(ACCOUNT, site, "last_granted", period, update_modified=False)
	_store_balance(site)
	return [g for g in made if g]


AGORA_TERMS_METHOD = "agora.usage.site_terms"


def sync_terms(site: str) -> bool:
	"""Packs and the billable flag come from the school's contract on aretenic.com (agora 014 §3),
	so they are kept in one place. When aretenic.com cannot be reached the last values stay."""
	import requests

	settings = frappe.get_single("School Provisioning Settings")
	secret = settings.get_password("agora_api_secret", raise_exception=False)
	if not (settings.agora_url and settings.agora_api_key and secret):
		return False
	try:
		response = requests.get(
			f"{settings.agora_url.rstrip('/')}/api/method/{AGORA_TERMS_METHOD}",
			params={"site": site},
			headers={"Authorization": f"token {settings.agora_api_key}:{secret}"},
			timeout=20,
		)
		response.raise_for_status()
		terms = response.json().get("message") or {}
	except Exception:
		frappe.log_error(f"Credit terms not read for {site}")
		return False
	frappe.db.set_value(
		ACCOUNT,
		site,
		{"packs": int(terms.get("packs") or 0), "billable": int(bool(terms.get("billable")))},
		update_modified=False,
	)
	return True


def monthly_grants() -> list[str]:
	"""Scheduled on the first of the month, after last month's FTE is in."""
	if not enabled():
		return []
	period = period_of()
	made = []
	for site in frappe.get_all(ACCOUNT, pluck="site"):
		sync_terms(site)
		made += grant_month(site, period)
	return made


def expire_grants() -> list[str]:
	"""Daily: close grants past their date. What they still held is the month's expired credits."""
	names = frappe.get_all(GRANT, filters={"status": "Open", "expires_on": ("<", nowdate())}, pluck="name")
	for name in names:
		frappe.db.set_value(GRANT, name, "status", "Expired")
	for site in {frappe.db.get_value(GRANT, n, "site") for n in names}:
		_store_balance(site)
	return names


# ---------------------------------------------------------------------------------- spending


def spend(site: str, category: str, item: str, quantity: float, usd_cost: float) -> dict:
	"""Count use at our cost and spend credits for it, oldest grant first.

	Returns {"credits", "overage", "balance"}. Never refuses: whether to send at all is decided
	before, with `can_afford` and the school's overuse setting.
	"""
	assert category in CATEGORIES
	credits = credits_for(usd_cost)
	left = credits
	if left > 0:
		for g in frappe.db.sql(
			"""select name, remaining from `tabCredit Grant`
			where site = %s and status = 'Open' and expires_on >= %s and remaining > 0
			order by expires_on, creation for update""",
			(site, nowdate()),
			as_dict=True,
		):
			take = min(flt(g.remaining), left)
			remaining = round(flt(g.remaining) - take, 2)
			frappe.db.set_value(
				GRANT,
				g.name,
				{"remaining": remaining, "status": "Open" if remaining > 0 else "Spent"},
				update_modified=False,
			)
			left = round(left - take, 2)
			if left <= 0:
				break
	overage = max(left, 0)
	day = nowdate()
	frappe.db.sql(
		"""insert into `tabCredit Usage`
			(name, site, date, category, item, quantity, usd_cost, credits, overage_credits,
			creation, modified, owner, modified_by, docstatus, idx)
		values (%(name)s, %(site)s, %(date)s, %(category)s, %(item)s, %(quantity)s, %(usd)s,
			%(credits)s, %(overage)s, now(6), now(6), 'Administrator', 'Administrator', 0, 0)
		on duplicate key update quantity = quantity + %(quantity)s, usd_cost = usd_cost + %(usd)s,
			credits = credits + %(credits)s, overage_credits = overage_credits + %(overage)s,
			modified = now(6)""",
		{
			"name": f"{site}|{day}|{item}",
			"site": site,
			"date": day,
			"category": category,
			"item": item,
			"quantity": quantity,
			"usd": flt(usd_cost),
			"credits": credits,
			"overage": overage,
		},
	)
	left_balance = _store_balance(site)
	if not frappe.flags.in_test:
		frappe.db.commit()  # nosemgrep: counted even if the request fails later (module docstring)
	return {"credits": credits, "overage": overage, "balance": left_balance}


# ---------------------------------------------------------------------------------- credit value


def refresh_credit_value() -> float:
	"""Monthly: one credit = Twilio's US text price + the carrier fee (045c §5). Keeps the last value
	when Twilio cannot be reached."""
	from press.messaging import twilio

	if not enabled():
		return credit_usd()
	s = frappe.get_single(SETTINGS)
	try:
		us = twilio.country_price("US")
	except Exception:
		frappe.log_error("Credit value not refreshed")
		return flt(s.credit_usd) or DEFAULT_CREDIT_USD
	if us > 0:
		s.credit_usd = round(us + flt(s.carrier_fee_usd), 6)
		s.credit_value_refreshed_on = nowdate()
		s.save(ignore_permissions=True)
	return flt(s.credit_usd)


# ---------------------------------------------------------------------------------- month totals


def month_totals(site: str, period: str) -> dict:
	"""The credit account for one month, as the usage statement shows it (agora 014 §2)."""
	start = get_first_day(getdate(f"{period}-01"))
	end = add_months(start, 1)
	used = frappe.db.sql(
		"""select category, coalesce(sum(credits), 0) as credits, coalesce(sum(overage_credits), 0) as overage
		from `tabCredit Usage` where site = %s and date >= %s and date < %s group by category""",
		(site, start, end),
		as_dict=True,
	)
	by_category = {u.category: round(flt(u.credits), 2) for u in used}
	grants = frappe.get_all(GRANT, filters={"site": site, "period": period}, fields=["source", "credits"])
	expired = frappe.db.sql(
		"""select coalesce(sum(remaining), 0) from `tabCredit Grant`
		where site = %s and status = 'Expired' and expires_on >= %s and expires_on < %s""",
		(site, start, end),
	)[0][0]
	granted = sum(flt(g.credits) for g in grants if g.source == "Grant")
	packs = sum(flt(g.credits) for g in grants if g.source == "Pack")
	used_total = round(sum(by_category.values()), 2)
	overage = round(sum(flt(u.overage) for u in used), 2)
	closing = balance(site) if period == period_of() else _balance_at(site, end)
	expired = round(flt(expired), 2)
	opening = round(closing - granted - packs + (used_total - overage) + expired, 2)
	return {
		"opening": opening,
		"granted": round(granted, 2),
		"packs": round(packs, 2),
		"used": used_total,
		"by_category": by_category,
		"expired": expired,
		"overage": overage,
		"closing": round(closing, 2),
	}


def _balance_at(site: str, day) -> float:
	"""What a closed month left: grants made before `day`, minus what was spent from them before it.

	Spending is not dated per grant, so this is the open balance now plus what was spent since
	`day` and what expired since, which is exact as long as the month is closed when it is asked.
	"""
	now = balance(site)
	since = frappe.db.sql(
		"""select coalesce(sum(credits - overage_credits), 0) from `tabCredit Usage`
		where site = %s and date >= %s""",
		(site, day),
	)[0][0]
	granted_since = frappe.db.sql(
		"""select coalesce(sum(credits), 0) from `tabCredit Grant`
		where site = %s and creation >= %s""",
		(site, day),
	)[0][0]
	expired_since = frappe.db.sql(
		"""select coalesce(sum(remaining), 0) from `tabCredit Grant`
		where site = %s and status = 'Expired' and expires_on >= %s""",
		(site, day),
	)[0][0]
	return round(now + flt(since) - flt(granted_since) + flt(expired_since), 2)


# ---------------------------------------------------------------------------------- messaging


def text_usd(region: str, whatsapp: bool = False) -> float:
	"""Our cost of one text segment, or one WhatsApp message, to a country (045c §5)."""
	from press import messaging as m
	from press.messaging import twilio

	if whatsapp:
		return flt(m.settings().whatsapp_cost_per_message)
	price = twilio.country_price(region)
	if region in m.ALLOWANCE_REGIONS:
		price += flt(settings().carrier_fee_usd)
	return price


def text_credits(region: str, whatsapp: bool = False) -> float:
	"""Credits per text, to one decimal, for the compose preview and the refusal check."""
	return round(text_usd(region, whatsapp) / credit_usd(), 1)


def backfill() -> list[str]:
	"""Open accounts for live school sites provisioned before credits. Run once from the console."""
	sites = frappe.get_all(
		"School Provisioning", filters={"status": "Live", "site": ("is", "set")}, pluck="site"
	)
	return [ensure_account(s) for s in sites if not frappe.db.exists(ACCOUNT, s)]
