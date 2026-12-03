"""Each day, each site's lecture video in credits (101a §6, §10): the minutes Mux stored for it and
the minutes it delivered, streamed or downloaded, at Mux's prices in Video Settings.

Mux's free monthly minutes are our margin and are not passed on. Delivery comes from Mux's
delivery-usage listing for the day, by asset; storage from the assets Press keeps, a month's price
spread over the days.
"""

from __future__ import annotations

from collections import defaultdict

import frappe
from frappe.utils import add_days, flt, get_datetime, getdate, nowdate

from press import credits, video
from press.video import ASSET, USAGE, MuxError

DAYS_PER_MONTH = 365 / 12
PAGE = 100


def delivered(day) -> dict:
	"""{mux asset id: (1080p-tier seconds, 720p-or-less seconds, audio seconds)} for one day."""
	start = int(get_datetime(f"{day} 00:00:00").timestamp())
	end = start + 86400
	out: dict[str, tuple[float, float, float]] = {}
	page = 1
	while True:
		rows, total = video.mux_page(
			"/video/v1/delivery-usage",
			{"timeframe[]": [start, end], "limit": PAGE, "page": page},
		)
		for r in rows:
			by = r.get("delivered_seconds_by_resolution") or {}
			audio = flt(by.get("tier_audio_only"))
			small = sum(flt(v) for k, v in by.items() if k in ("tier_720p", "tier_540p", "tier_480p"))
			whole = flt(r.get("delivered_seconds"))
			out[r.get("asset_id")] = (max(whole - audio - small, 0), small, audio)
		if page * PAGE >= total or not rows:
			return out
		page += 1


def stored(day) -> dict:
	"""{site: (stream minutes, 720p file minutes, audio file minutes)} held on that day."""
	start, end = get_datetime(f"{day} 00:00:00"), get_datetime(f"{add_days(day, 1)} 00:00:00")
	out: defaultdict[str, list[float]] = defaultdict(lambda: [0.0, 0.0, 0.0])
	for a in frappe.get_all(
		ASSET,
		filters={"creation": ("<", end), "mux_asset_id": ("is", "set"), "status": ("!=", "Errored")},
		fields=["site", "duration", "status", "removed_on", "video_download", "audio_download"],
	):
		if a.removed_on and get_datetime(a.removed_on) < start:
			continue
		minutes = flt(a.duration) / 60
		row = out[a.site]
		row[0] += minutes
		row[1] += minutes if a.video_download == "Ready" else 0
		row[2] += minutes if a.audio_download == "Ready" else 0
	return out


def _site_use(day) -> dict:
	"""{site: {"stored": [...], "delivered": [minutes at 1080p, at 720p or less, audio], "post": the
	minutes of those on public posts}}."""
	sites: defaultdict[str, dict[str, list[float]]] = defaultdict(
		lambda: {"stored": [0.0, 0.0, 0.0], "delivered": [0.0, 0.0, 0.0]}
	)
	for site, row in stored(day).items():
		sites[site]["stored"] = row
	assets = {a.mux_asset_id: a for a in frappe.get_all(ASSET, fields=["mux_asset_id", "site", "purpose"])}
	for mux_id, seconds in delivered(day).items():
		asset = assets.get(mux_id)
		if asset:
			use = sites[asset.site]
			use["delivered"] = [a + b / 60 for a, b in zip(use["delivered"], seconds, strict=False)]
			if asset.purpose == "Post":  # 101b: a public post's minutes, shown on their own
				use["post"] = use.get("post", 0.0) + sum(seconds) / 60
	return sites


def _costs(use: dict) -> tuple[float, float]:
	"""(storage, delivery) in USD for one site's day, at Video Settings' prices."""
	s = video.settings()
	stream, video_file, audio_file = use["stored"]
	big, small, audio = use["delivered"]
	storage = (
		stream * flt(s.storage_per_minute_month)
		+ video_file * flt(s.video_download_storage)
		+ audio_file * flt(s.audio_download_storage)
	) / DAYS_PER_MONTH
	delivery = (
		big * flt(s.delivery_per_minute)
		+ small * flt(s.delivery_720p_per_minute)
		+ audio * flt(s.delivery_audio_per_minute)
	)
	return storage, delivery


def _spend(site: str, use: dict, storage_usd: float, delivery_usd: float) -> float:
	if not (credits.enabled() and frappe.db.exists(credits.ACCOUNT, site)):
		return 0.0
	spent = 0.0
	if storage_usd > 0:
		spent += credits.spend(site, "Video", "video:storage", round(use["stored"][0], 2), storage_usd)[
			"credits"
		]
	if delivery_usd > 0:
		minutes = round(sum(use["delivered"]), 2)
		spent += credits.spend(site, "Video", "video:delivery", minutes, delivery_usd)["credits"]
	return spent


def bill_day(day) -> list[str]:
	"""One Video Usage per site for `day`, and its credits. A day already counted is skipped."""
	day = getdate(day)
	done = []
	for site, use in _site_use(day).items():
		name = f"{site}|{day}"
		if frappe.db.exists(USAGE, name):
			continue
		storage_usd, delivery_usd = _costs(use)
		doc = frappe.get_doc(
			{
				"doctype": USAGE,
				"site": site,
				"date": day,
				"stored_minutes": use["stored"][0],
				"download_stored_minutes": use["stored"][1] + use["stored"][2],
				"delivered_minutes": use["delivered"][0] + use["delivered"][1],
				"delivered_audio_minutes": use["delivered"][2],
				"post_delivered_minutes": use.get("post", 0.0),
				"usd_cost": storage_usd + delivery_usd,
				"credits": _spend(site, use, storage_usd, delivery_usd),
			}
		)
		doc.name = name
		doc.insert(ignore_permissions=True)
		done.append(name)
	return done


def daily_video() -> None:
	"""Yesterday's video, and anything unwatched long enough leaves Mux."""
	from press.video import assets

	if not video.enabled():
		return
	try:
		bill_day(add_days(nowdate(), -1))
	except MuxError as e:
		frappe.log_error(title="Video: usage not counted", message=str(e))
	assets.remove_unwatched()
