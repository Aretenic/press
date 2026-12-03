"""What a site asks of a lecture video (101a §1-§5, §8, §10), and what Mux tells us back.

A play brings the site's file key, a short-lived link to its R2 master and the captions the lesson
has. The first play of a video, or the first after it was removed for going unwatched, creates the
Mux asset from that link; until Mux has encoded it the site plays from R2 (§4). Once ready, each
play signs a stream for that viewer and brings the asset's text tracks in line with the captions.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time

import frappe
from frappe.utils import add_days, flt, now_datetime

from press import credits, video
from press.video import ASSET, AUDIO, AUDIO_RENDITION, VIDEO, VIDEO_RENDITION, MuxError

LECTURE, POST = "Lecture", "Post"  # 101b: a public post's minutes are their own line
PLAY_HOURS = 6  # a stream token outlives the lecture by this much
DOWNLOAD_MINUTES = 15  # 101a §10: a download link is valid for minutes
MAX_TRACKS = 20
WEBHOOK_TOLERANCE = 300


class VideoRefused(Exception):
	def __init__(self, status: int, message: str):
		super().__init__(message)
		self.status, self.message = status, message


def _source(body: dict) -> str:
	source = str(body.get("source") or "").strip()
	if not source or len(source) > 500:
		raise VideoRefused(400, "A video needs its source")
	return source


def find(site: str, source: str) -> str | None:
	return frappe.db.get_value(ASSET, {"site": site, "source": source, "status": ("!=", "Removed")})


def _language(code: str) -> str:
	return str(code or "").strip().replace("_", "-")[:20]


def _audio_key(language: str) -> str:
	return f"audio:{language}"


def wanted_tracks(captions, audio=None) -> list:
	"""The captions and dubbed audio a site sent, checked: one of each kind per language, each an
	https link with a hash. Audio tracks (101b §5) are kept under "audio:<language>", so a caption
	and a dub in the same language never replace each other."""
	out, seen = [], set()
	for kind, rows in (("text", captions), ("audio", audio)):
		for c in rows or []:
			if not isinstance(c, dict):
				continue
			language, url = _language(str(c.get("language") or "")), str(c.get("url") or "")
			key = language if kind == "text" else _audio_key(language)
			if not language or key in seen or not url.startswith("https://"):
				continue
			seen.add(key)
			out.append(
				{
					"type": kind,
					"key": key,
					"language": language,
					"name": str(c.get("name") or language)[:80],
					"url": url[:2000],
					"hash": str(c.get("hash") or "")[:64],
					"closed_captions": bool(c.get("closed_captions")),
				}
			)
	return out[:MAX_TRACKS]


def sync_tracks(doc) -> None:
	"""Mux's tracks follow the site's captions and dubs (101a §8, 101b §5): a removed or changed
	one's track goes, a new or changed one is added. A failure leaves it for the next play."""
	if doc.status != "Ready":
		return
	wanted = {t.get("key") or t["language"]: t for t in json.loads(doc.wanted_tracks or "[]")}
	applied = json.loads(doc.applied_tracks or "{}")
	for key, track in list(applied.items()):
		if wanted.get(key, {}).get("hash") != track.get("hash"):
			try:
				video.delete_track(doc.mux_asset_id, track["id"])
			except MuxError:
				continue
			applied.pop(key)
	for key, track in wanted.items():
		if key in applied:
			continue
		try:
			data = video.add_track(doc.mux_asset_id, track)
		except MuxError:
			frappe.log_error(title="Video: track not added", message=f"{doc.name} {key}")
			continue
		applied[key] = {"id": data.get("id"), "hash": track["hash"]}
	doc.applied_tracks = json.dumps(applied, sort_keys=True)


def _ready_reply(doc) -> dict:
	seconds = int(flt(doc.duration)) + PLAY_HOURS * 3600
	pid = doc.playback_id
	applied = json.loads(doc.applied_tracks or "{}")
	return {
		"status": "ready",
		"src": f"{video.STREAM}/{pid}.m3u8?token={video.sign(pid, 'v', seconds)}",
		"poster": f"{video.IMAGE}/{pid}/thumbnail.webp?token={video.sign(pid, 't', seconds)}",
		"languages": sorted(k for k in applied if not k.startswith("audio:")),
		"audio_languages": sorted(k.removeprefix("audio:") for k in applied if k.startswith("audio:")),
		"duration": flt(doc.duration),
		"downloads": {VIDEO: doc.video_download or "", AUDIO: doc.audio_download or ""},
	}


def _purpose(body: dict) -> str:
	return POST if body.get("purpose") == "post" else LECTURE


def _create(site: str, source: str, body: dict) -> dict:
	"""The first play of a video, or the first since it left Mux: Mux fetches the master."""
	url = str(body.get("url") or "")
	if not url.startswith("https://"):
		return {"status": "missing"}
	try:
		data = video.create_asset(site, source, url, body.get("title"))
	except MuxError as e:
		frappe.log_error(title="Video: asset not created", message=f"{site} {e}")
		return {"status": "local", "reason": "unavailable"}
	playback = (data.get("playback_ids") or [{}])[0].get("id")
	frappe.get_doc(
		{
			"doctype": ASSET,
			"site": site,
			"source": source,
			"title": str(body.get("title") or "")[:500],
			"status": "Preparing",
			"mux_asset_id": data.get("id"),
			"playback_id": playback,
			"purpose": _purpose(body),
			"wanted_tracks": json.dumps(wanted_tracks(body.get("captions"), body.get("audio"))),
			"last_played": now_datetime(),
		}
	).insert(ignore_permissions=True)
	return {"status": "preparing"}


def play(site: str, body: dict) -> dict:
	"""A signed stream for one viewer, or why the site should play its own file."""
	source = _source(body)
	if video.eu_only(site):
		return {"status": "local", "reason": "eu"}
	name = find(site, source)
	if not name:
		return _create(site, source, body)
	doc = frappe.get_doc(ASSET, name)
	captions, audio = body.get("captions"), body.get("audio")
	if captions is not None or audio is not None:
		doc.wanted_tracks = json.dumps(wanted_tracks(captions, audio))
	if _purpose(body) == POST:  # a lecture's file later shown on a public post counts as a post's
		doc.purpose = POST
	if doc.status == "Errored":
		doc.save(ignore_permissions=True)
		return {"status": "local", "reason": "errored"}
	if doc.status != "Ready":
		doc.save(ignore_permissions=True)
		return {"status": "preparing"}
	doc.last_played = now_datetime()
	sync_tracks(doc)
	doc.save(ignore_permissions=True)
	return _ready_reply(doc)


def _filename(body: dict, kind: str) -> str:
	base = "".join(c for c in str(body.get("filename") or "lecture") if c.isalnum() or c in " ._-()")
	base = base.strip()[:120] or "lecture"
	return f"{base}.{'mp4' if kind == VIDEO else 'm4a'}"


def _request_rendition(doc, kind: str, resolution: str) -> None:
	data = video.add_rendition(doc.mux_asset_id, resolution)
	status = data.get("status")
	if kind == VIDEO and status == "skipped" and resolution == VIDEO_RENDITION:
		# Mux never scales up: a source below 720p gets its own size, which costs nothing to make
		_request_rendition(doc, kind, "highest")
		return
	doc.set(f"{kind}_rendition_id", data.get("id"))
	if kind == VIDEO:
		doc.video_rendition_name = data.get("name")
	doc.set(f"{kind}_download", "Ready" if status == "ready" else "Preparing")


def download(site: str, body: dict) -> dict:
	"""A link valid for minutes, or "preparing" while Mux makes the file (101a §10)."""
	source = _source(body)
	kind = str(body.get("kind") or "")
	if kind not in (VIDEO, AUDIO):
		raise VideoRefused(400, "kind is video or audio")
	if video.eu_only(site):
		return {"status": "unavailable"}
	name = find(site, source)
	if not name:
		return {"status": "unavailable"}
	doc = frappe.get_doc(ASSET, name)
	if doc.status != "Ready":
		return {"status": "preparing" if doc.status == "Preparing" else "unavailable"}
	state = doc.get(f"{kind}_download")
	if state == "Ready":
		file = (doc.video_rendition_name or f"{VIDEO_RENDITION}.mp4") if kind == VIDEO else "audio.m4a"
		token = video.sign(doc.playback_id, "v", DOWNLOAD_MINUTES * 60, download=_filename(body, kind))
		return {"status": "ready", "url": f"{video.STREAM}/{doc.playback_id}/{file}?token={token}"}
	if state != "Preparing":
		try:
			_request_rendition(doc, kind, VIDEO_RENDITION if kind == VIDEO else AUDIO_RENDITION)
		except MuxError as e:
			frappe.log_error(title="Video: download not prepared", message=f"{doc.name} {kind} {e}")
			return {"status": "unavailable"}
		doc.save(ignore_permissions=True)
	return {"status": "preparing"}


def forget(site: str, body: dict) -> dict:
	"""The site deleted the master: the Mux copy goes too."""
	name = find(site, _source(body))
	if name:
		remove(frappe.get_doc(ASSET, name))
	return {"removed": bool(name)}


def remove(doc) -> None:
	try:
		if doc.mux_asset_id:
			video.delete_asset(doc.mux_asset_id)
	except MuxError as e:
		frappe.log_error(title="Video: asset not removed from Mux", message=f"{doc.name} {e}")
		return
	doc.update(
		{
			"status": "Removed",
			"removed_on": now_datetime(),
			"applied_tracks": "{}",
			"video_download": "",
			"audio_download": "",
			"video_rendition_id": None,
			"audio_rendition_id": None,
		}
	)
	doc.save(ignore_permissions=True)


def remove_unwatched() -> int:
	"""Daily: a video nobody played for `unwatched_days` leaves Mux (101a §5)."""
	if not video.enabled():
		return 0
	days = int(video.settings().unwatched_days or 90)
	cutoff = add_days(now_datetime(), -days)
	names = frappe.get_all(
		ASSET, filters={"status": ("!=", "Removed"), "last_played": ("<", cutoff)}, pluck="name"
	)
	for name in names:
		remove(frappe.get_doc(ASSET, name))
	return len(names)


# ---------------------------------------------------------------------------------- webhook


def verify_signature(header: str, raw: bytes, now: float | None = None) -> bool:
	"""`Mux-Signature: t=<unix>,v1=<hex>`, an HMAC-SHA256 of `<t>.<body>`."""
	secret = video.settings().get_password("webhook_secret", raise_exception=False)
	if not secret or not header:
		return False
	parts = dict(p.split("=", 1) for p in header.split(",") if "=" in p)
	stamp, given = parts.get("t", ""), parts.get("v1", "")
	if not stamp.isdigit() or abs((now or time.time()) - int(stamp)) > WEBHOOK_TOLERANCE:
		return False
	expected = hmac.new(secret.encode(), f"{stamp}.".encode() + raw, hashlib.sha256).hexdigest()
	return hmac.compare_digest(expected, given)


def _asset_of_event(event: dict) -> str | None:
	data = event.get("data") or {}
	kind = event.get("type") or ""
	mux_id = data.get("asset_id") if ".static_rendition." in kind else data.get("id")
	mux_id = mux_id or (event.get("object") or {}).get("id")
	return frappe.db.get_value(ASSET, {"mux_asset_id": mux_id}) if mux_id else None


def on_event(event: dict) -> None:
	kind = event.get("type") or ""
	name = _asset_of_event(event)
	if not name:
		return
	doc = frappe.get_doc(ASSET, name)
	data = event.get("data") or {}
	if kind == "video.asset.ready":
		doc.status = "Ready"
		doc.duration = flt(data.get("duration"))
		doc.resolution_tier = data.get("resolution_tier")
		doc.playback_id = doc.playback_id or (data.get("playback_ids") or [{}])[0].get("id")
		sync_tracks(doc)
	elif kind == "video.asset.errored":
		doc.status = "Errored"
		doc.error = "; ".join((data.get("errors") or {}).get("messages") or [])[:1000]
	elif kind == "video.asset.deleted" and doc.status != "Removed":
		doc.status, doc.removed_on = "Removed", now_datetime()
	elif kind.startswith("video.asset.static_rendition."):
		_on_rendition(doc, kind.rsplit(".", 1)[-1], data)
	doc.save(ignore_permissions=True)


def _rendition_kind(doc, data: dict) -> str | None:
	rendition = data.get("id")
	if (rendition and rendition == doc.audio_rendition_id) or data.get("ext") == "m4a":
		return AUDIO
	if (rendition and rendition == doc.video_rendition_id) or data.get("ext") == "mp4":
		return VIDEO
	return None


def _on_rendition(doc, outcome: str, data: dict) -> None:
	kind = _rendition_kind(doc, data)
	if not kind:
		return
	if outcome == "ready":
		if doc.get(f"{kind}_download") != "Ready":
			doc.set(f"{kind}_download", "Ready")
			if kind == VIDEO:
				doc.video_rendition_name = data.get("name") or doc.video_rendition_name
				if data.get("resolution") == VIDEO_RENDITION:
					_spend_preparation(doc)
	elif outcome == "skipped" and kind == VIDEO:
		_request_rendition(doc, VIDEO, "highest")
	elif outcome == "errored":
		doc.set(f"{kind}_download", "Errored")


def _spend_preparation(doc) -> None:
	"""The one-time 720p file (101a §10). Mux makes audio for nothing."""
	minutes = flt(doc.duration) / 60
	usd = minutes * flt(video.settings().video_download_preparation)
	if usd > 0 and credits.enabled() and frappe.db.exists(credits.ACCOUNT, doc.site):
		credits.spend(doc.site, "Video", "video:download-preparation", round(minutes, 2), usd)
