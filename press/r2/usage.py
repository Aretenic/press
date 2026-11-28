"""Each school's media bucket size, recorded daily (Aretenic ADR 045b §3).

Cloudflare's GraphQL Analytics API reports R2 storage per bucket (`r2StorageAdaptiveGroups`) and
keeps 31 days, so Press reads one day at a time and keeps the history in `R2 Media Usage`. It reads
with its own read-only token (Account Analytics Read), never the token that creates buckets and
keys (041 §3). A failed read raises the R2 Job Failed alert, and a day with no successful run raises
R2 Job Stale, through the same heartbeat as the backup jobs (043 §2). Only the media bucket counts: backups and binlogs are not measured, their cost is in
the overage rate (045b §3).

One query a day covers every bucket in the tenant account; buckets are matched to sites through
`Site.r2_media_bucket`. A bucket under a jurisdiction comes back prefixed (`eu_<name>`).
"""

from __future__ import annotations

import frappe
import requests
from frappe.utils import add_days, flt, getdate, nowdate
from frappe.utils.password import get_decrypted_password

from press.r2 import heartbeat

GRAPHQL_URL = "https://api.cloudflare.com/client/v4/graphql"
USAGE = "R2 Media Usage"
BACKFILL_DAYS = 30  # Cloudflare keeps 31
TIMEOUT = 30

QUERY = """
query MediaSizes($account: string!, $from: Time!, $to: Time!) {
  viewer {
    accounts(filter: {accountTag: $account}) {
      r2StorageAdaptiveGroups(
        limit: 10000
        filter: {datetime_geq: $from, datetime_lt: $to}
      ) {
        max { payloadSize metadataSize objectCount }
        dimensions { bucketName }
      }
    }
  }
}
"""


class AnalyticsError(Exception):
	pass


def credentials() -> tuple[str | None, str | None]:
	account = frappe.db.get_single_value("Press Settings", "r2_account_id")
	token = get_decrypted_password(
		"Press Settings", "Press Settings", "r2_analytics_token", raise_exception=False
	)
	return account, token


def bucket_sizes(day) -> dict[str, dict]:
	"""{bucket: {"bytes", "objects"}} for one UTC day, the day's largest reading of each bucket."""
	account, token = credentials()
	if not (account and token):
		raise AnalyticsError("Press Settings has no R2 account id or analytics token.")
	day = getdate(day)
	response = requests.post(
		GRAPHQL_URL,
		json={
			"query": QUERY,
			"variables": {
				"account": account,
				"from": f"{day}T00:00:00Z",
				"to": f"{add_days(day, 1)}T00:00:00Z",
			},
		},
		headers={"Authorization": f"Bearer {token}"},
		timeout=TIMEOUT,
	)
	response.raise_for_status()
	body = response.json()
	if body.get("errors"):
		raise AnalyticsError(str(body["errors"])[:500])
	accounts = ((body.get("data") or {}).get("viewer") or {}).get("accounts") or []
	groups = accounts[0].get("r2StorageAdaptiveGroups") if accounts else []
	out: dict[str, dict] = {}
	for g in groups or []:
		name = (g.get("dimensions") or {}).get("bucketName")
		if not name:
			continue
		top = g.get("max") or {}
		size = int(top.get("payloadSize") or 0) + int(top.get("metadataSize") or 0)
		row = out.setdefault(name, {"bytes": 0, "objects": 0})
		row["bytes"] = max(row["bytes"], size)
		row["objects"] = max(row["objects"], int(top.get("objectCount") or 0))
	return out


def _plain(bucket: str) -> str:
	"""`eu_school-media` -> `school-media` (jurisdiction prefix, per Cloudflare's docs)."""
	head, sep, rest = bucket.partition("_")
	return rest if sep and head in ("eu", "fedramp") else bucket


def record(day) -> int:
	"""Keep one row per school site for `day`. Returns how many sites were recorded."""
	day = getdate(day)
	sizes = {_plain(b): v for b, v in bucket_sizes(day).items()}
	done = 0
	for site, bucket in frappe.get_all(
		"Site",
		filters={"r2_media_bucket": ("is", "set"), "status": ("!=", "Archived")},
		fields=["name", "r2_media_bucket"],
		as_list=True,
	):
		size = sizes.get(bucket)
		if size is None:
			continue  # Cloudflare reported nothing for it that day (empty or new bucket)
		values = {
			"bucket": bucket,
			"object_count": size["objects"],
			"gb": round(size["bytes"] / 1024**3, 3),
		}
		name = f"{site}|{day}"
		if frappe.db.exists(USAGE, name):
			frappe.db.set_value(USAGE, name, values)
		else:
			frappe.get_doc({"doctype": USAGE, "name": name, "site": site, "date": day, **values}).insert(
				ignore_permissions=True
			)
		done += 1
	return done


def daily() -> int:
	"""Record yesterday, and any day of the last 30 that has no rows yet (a missed run)."""
	account, token = credentials()
	if not (account and token):
		return 0
	recorded = set(
		str(d)
		for d in frappe.get_all(
			USAGE, filters={"date": (">=", add_days(nowdate(), -BACKFILL_DAYS))}, pluck="date", distinct=True
		)
	)
	done = 0
	for back in range(BACKFILL_DAYS, 0, -1):
		day = add_days(nowdate(), -back)
		if str(getdate(day)) in recorded and back > 1:
			continue
		try:
			done += record(day)
		except Exception:
			# The "R2 " title raises the R2 Job Failed alert (043 §2).
			frappe.log_error("R2 Media Meter Failed", message=f"{day}\n{frappe.get_traceback()}")
			return done  # Cloudflare is down or the token is wrong; the next run fills the gap
		frappe.db.commit()  # nosemgrep: each day's readings stand on their own
	# Silence is not success: R2 Job Stale fires when this is over 26 hours old (043 §2).
	heartbeat.record_success("media_meter")
	return done


def month(site: str, start, end) -> dict:
	"""Average and peak media GB for a site over a month."""
	rows = frappe.get_all(
		USAGE, filters={"site": site, "date": ("between", (start, end))}, fields=["date", "gb"]
	)
	if not rows:
		return {"avg_gb": 0.0, "peak_gb": 0.0, "by_day": {}}
	by_day = {str(r.date): flt(r.gb) for r in rows}
	return {
		"avg_gb": round(sum(by_day.values()) / len(by_day), 3),
		"peak_gb": round(max(by_day.values()), 3),
		"by_day": by_day,
	}
