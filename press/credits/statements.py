"""FTE readings and the monthly usage statement (Aretenic 045c §4, agora 014 §2 and §10).

Each day Press reads the site's FTE for its month (`aretenic.fte.fte_summary`) through the admin
connection Press already holds for every site, and keeps one `Site FTE Day` row. The month bills
its peak. On the first of the month Press writes one `Usage Statement` per account for the month
before and posts it to aretenic.com with the key in School Provisioning Settings. Totals only:
nothing on a statement names a person.

A statement that changes after it was posted is written as a new revision and posted again;
aretenic.com turns the difference into an adjustment line (014 §7).
"""

from __future__ import annotations

import json

import frappe
import requests
from frappe.utils import (
	add_days,
	add_months,
	flt,
	get_first_day,
	get_last_day,
	getdate,
	now_datetime,
	nowdate,
)

from press import credits as c

FTE_METHOD = "aretenic.fte.fte_summary"
METRICS_METHOD = "aretenic.metering.month_metrics"
AGORA_METHOD = "agora.usage.receive_statement"
STATEMENT = "Usage Statement"


# ---------------------------------------------------------------------------------- FTE


def _site_call(site: str, method: str, **data):
	return frappe.get_doc("Site", site).get_connection_as_admin().post_api(method, data)


def read_fte(site: str, day=None) -> dict | None:
	"""Read and keep the site's FTE for the month holding `day`."""
	day = getdate(day or nowdate())
	try:
		s = _site_call(site, FTE_METHOD, month=str(day))
	except Exception:
		frappe.log_error(f"FTE not read from {site}")
		return None
	if not isinstance(s, dict) or "fte" not in s:
		return None
	values = {
		"period": c.period_of(day),
		"fte": flt(s.get("fte")),
		"billed": flt(s.get("billed")),
		"by_tier": json.dumps(s.get("by_tier") or {}),
	}
	name = frappe.db.get_value(c.FTE_DAY, {"site": site, "date": day})
	if name:
		frappe.db.set_value(c.FTE_DAY, name, values)
	else:
		frappe.get_doc(
			{"doctype": c.FTE_DAY, "name": f"{site}|{day}", "site": site, "date": day, **values}
		).insert(ignore_permissions=True)
	return s


def daily_fte() -> int:
	if not c.enabled():
		return 0
	read = 0
	for site in frappe.get_all(c.ACCOUNT, pluck="site"):
		if frappe.db.get_value("Site", site, "status") != "Active":
			continue
		read += bool(read_fte(site))
		frappe.db.commit()  # nosemgrep: one site's failure must not lose the others' readings
	return read


def fte_peak(site: str, period: str) -> dict:
	row = frappe.db.sql(
		"""select date, fte, billed, by_tier from `tabSite FTE Day`
		where site = %s and period = %s order by fte desc, date limit 1""",
		(site, period),
		as_dict=True,
	)
	if not row:
		return {"fte": 0, "billed": 0, "date": None, "by_tier": {}}
	r = row[0]
	return {
		"fte": flt(r.fte),
		"billed": flt(r.billed),
		"date": r.date,
		"by_tier": json.loads(r.by_tier or "{}"),
	}


# ---------------------------------------------------------------------------------- storage and load


def storage(site: str, start, end) -> dict:
	"""Average and peak GB: the database and files on the server (Press's Site Usage, in MB) plus the
	media bucket (R2 Media Usage, 045b §3), added up day by day so the peak is one real day's total.
	Backups and binlogs are not counted (045b §3)."""
	from press.r2 import usage as r2_usage

	server = {}
	for day, mb in frappe.db.sql(
		"""select date(creation), max(coalesce(`database`, 0) + coalesce(public, 0) + coalesce(private, 0))
		from `tabSite Usage` where site = %s and creation >= %s and creation < %s
		group by date(creation)""",
		(site, start, add_days(end, 1)),
	):
		server[str(day)] = flt(mb) / 1024
	media = r2_usage.month(site, start, end)["by_day"]
	days = sorted(set(server) | set(media))
	if not days:
		return {"avg_gb": 0.0, "peak_gb": 0.0, "media_avg_gb": 0.0}
	totals, last_server, last_media = [], 0.0, 0.0
	for d in days:
		last_server = server.get(d, last_server)
		last_media = media.get(d, last_media)
		totals.append(last_server + last_media)
	return {
		"avg_gb": round(sum(totals) / len(totals), 2),
		"peak_gb": round(max(totals), 2),
		"media_avg_gb": round(sum(media.values()) / len(media), 2) if media else 0.0,
	}


def site_metrics(site: str, period: str) -> dict:
	"""School-side counts from the site (014 §10); empty when the site cannot say."""
	try:
		m = _site_call(site, METRICS_METHOD, period=period)
	except Exception:
		frappe.log_error(f"Metrics not read from {site}")
		return {}
	return m if isinstance(m, dict) else {}


# ---------------------------------------------------------------------------------- statement


def build(site: str, period: str) -> dict:
	start = get_first_day(getdate(f"{period}-01"))
	fte = fte_peak(site, period)
	store = storage(site, start, get_last_day(start))
	credits = c.month_totals(site, period)
	return {
		"site": site,
		"period": period,
		"billable": int(frappe.db.get_value(c.ACCOUNT, site, "billable") or 0),
		"fte_peak": fte["fte"],
		"fte_peak_date": fte["date"],
		"fte_billed": fte["billed"],
		"fte_by_tier": json.dumps(fte["by_tier"]),
		"storage_avg_gb": store["avg_gb"],
		"storage_peak_gb": store["peak_gb"],
		"storage_media_avg_gb": store["media_avg_gb"],
		"credits_opening": credits["opening"],
		"credits_granted": credits["granted"],
		"credits_packs": credits["packs"],
		"credits_used": credits["used"],
		"credits_expired": credits["expired"],
		"credits_overage": credits["overage"],
		"credits_closing": credits["closing"],
		"credits_by_category": json.dumps(credits["by_category"]),
	}


COMPARED = (
	"billable",
	"fte_peak",
	"fte_billed",
	"storage_avg_gb",
	"credits_granted",
	"credits_packs",
	"credits_used",
	"credits_expired",
	"credits_overage",
)


def statement(site: str, period: str, metrics: dict | None = None) -> str:
	"""Write the month's statement. A Draft is rewritten; a posted one that changed gets a new revision."""
	values = build(site, period)
	if metrics is not None:
		values["metrics"] = json.dumps(metrics)
	latest = frappe.get_all(
		STATEMENT,
		filters={"site": site, "period": period},
		fields=["name", "revision", "status"],
		order_by="revision desc",
		limit=1,
	)
	if latest:
		doc = frappe.get_doc(STATEMENT, latest[0].name)
		if doc.status != "Posted":
			doc.update(values)
			doc.save(ignore_permissions=True)
			return doc.name
		if all(flt(doc.get(f)) == flt(values.get(f)) for f in COMPARED):
			return doc.name
		values["revision"] = doc.revision + 1
	return frappe.get_doc({"doctype": STATEMENT, **values}).insert(ignore_permissions=True).name


def payload(doc) -> dict:
	"""What aretenic.com receives (014 §2). The key is site + period + revision."""
	return {
		"site": doc.site,
		"period": doc.period,
		"revision": doc.revision,
		"billable": doc.billable,
		"fte": {
			"peak": doc.fte_peak,
			"peak_date": str(doc.fte_peak_date or ""),
			"billed": doc.fte_billed,
			"by_tier": json.loads(doc.fte_by_tier or "{}"),
		},
		"storage": {
			"avg_gb": doc.storage_avg_gb,
			"peak_gb": doc.storage_peak_gb,
			"media_avg_gb": doc.storage_media_avg_gb,
		},
		"credits": {
			"opening": doc.credits_opening,
			"granted": doc.credits_granted,
			"packs": doc.credits_packs,
			"used": doc.credits_used,
			"by_category": json.loads(doc.credits_by_category or "{}"),
			"expired": doc.credits_expired,
			"overage": doc.credits_overage,
			"closing": doc.credits_closing,
		},
		"metrics": json.loads(doc.metrics or "{}"),
	}


def post(name: str) -> bool:
	doc = frappe.get_doc(STATEMENT, name)
	settings = frappe.get_single("School Provisioning Settings")
	secret = settings.get_password("agora_api_secret", raise_exception=False)
	if not (c.settings().post_statements and settings.agora_url and settings.agora_api_key and secret):
		return False
	try:
		response = requests.post(
			f"{settings.agora_url.rstrip('/')}/api/method/{AGORA_METHOD}",
			json={"statement": payload(doc)},
			headers={"Authorization": f"token {settings.agora_api_key}:{secret}"},
			timeout=30,
		)
		response.raise_for_status()
	except Exception as e:
		doc.db_set({"status": "Failed", "post_error": str(e)[:500]})
		frappe.log_error(f"Usage statement not posted: {name}")
		return False
	doc.db_set({"status": "Posted", "posted_on": now_datetime(), "post_error": None})
	return True


def monthly_statements() -> list[str]:
	"""On the first of the month, after the last FTE reading: last month, for every account."""
	if not c.enabled():
		return []
	period = c.period_of(add_months(get_first_day(nowdate()), -1))
	names = []
	for site in frappe.get_all(c.ACCOUNT, pluck="site"):
		name = statement(site, period, metrics=site_metrics(site, period))
		post(name)
		frappe.db.commit()  # nosemgrep: each school's statement stands on its own
		names.append(name)
	return names


def retry_failed() -> int:
	"""Daily: post what aretenic.com did not take."""
	done = 0
	for name in frappe.get_all(STATEMENT, filters={"status": ("in", ["Failed", "Draft"])}, pluck="name"):
		if frappe.db.get_value(STATEMENT, name, "period") >= c.period_of():
			continue  # the month is not over
		done += post(name)
	return done
