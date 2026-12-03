"""Lecture video through Mux for Aretenic sites (Aretenic ADR 101a).

One Mux account of ours. A site asks Press to play a lecture; Press gives Mux a short-lived link to
the site's R2 master, which Mux fetches itself (video never passes through Press), and answers with
a signed stream for that one viewer. Downloads are Mux static renditions, made the first time
someone asks. Captions stay the site's: each is pushed to the Mux asset as a text track. A video
unwatched for `unwatched_days` is removed from Mux and sent again on its next play. Minutes stored
and watched are spent from the school's credits each day (`usage`).

A school whose media must stay in the EU (its R2 bucket is under the EU jurisdiction) is refused,
and the site plays from R2 as before (101a §11).
"""

from __future__ import annotations

import base64
import time

import frappe
import jwt
import requests

SETTINGS = "Video Settings"
TOKEN = "Video Token"
ASSET = "Video Asset"
USAGE = "Video Usage"

MUX_API = "https://api.mux.com"
STREAM = "https://stream.mux.com"
IMAGE = "https://image.mux.com"
TIMEOUT = 30
VIDEO, AUDIO = "video", "audio"
VIDEO_RENDITION = "720p"  # 101a §10; a source below 720p falls back to "highest"
AUDIO_RENDITION = "audio-only"


class MuxError(Exception):
	pass


def settings():
	return frappe.get_cached_doc(SETTINGS)


def enabled() -> bool:
	s = settings()
	return bool(s.enabled and s.mux_token_id and s.get_password("mux_token_secret", raise_exception=False))


def base_url() -> str:
	return (settings().base_url or "").rstrip("/")


def eu_only(site: str) -> bool:
	"""A bucket under the EU jurisdiction comes back prefixed `eu_` (press/r2/usage.py)."""
	bucket = frappe.db.get_value("Site", site, "r2_media_bucket") or ""
	return bucket.startswith("eu_")


# ---------------------------------------------------------------------------------- Mux API


def mux(method: str, path: str, body: dict | None = None, params: dict | None = None):
	s = settings()
	try:
		response = requests.request(
			method,
			f"{MUX_API}{path}",
			json=body,
			params=params,
			auth=(s.mux_token_id, s.get_password("mux_token_secret")),
			timeout=TIMEOUT,
		)
	except requests.RequestException as exc:
		raise MuxError(type(exc).__name__) from None
	if response.status_code == 204:
		return {}
	if response.status_code == 404 and method == "DELETE":
		return {}
	if response.status_code >= 400:
		raise MuxError(f"Mux answered {response.status_code} to {method}")
	return (response.json() or {}).get("data") or {}


def mux_page(path: str, params: dict) -> tuple[list, int]:
	"""One page of a listing, with the total row count."""
	s = settings()
	try:
		response = requests.get(
			f"{MUX_API}{path}",
			params=params,
			auth=(s.mux_token_id, s.get_password("mux_token_secret")),
			timeout=TIMEOUT,
		)
	except requests.RequestException as exc:
		raise MuxError(type(exc).__name__) from None
	if response.status_code >= 400:
		raise MuxError(f"Mux answered {response.status_code} to GET")
	body = response.json() or {}
	return body.get("data") or [], int(body.get("total_row_count") or 0)


def create_asset(site: str, source: str, url: str, title: str | None) -> dict:
	"""Basic quality up to 1080p, signed playback only (101a §1, §3)."""
	return mux(
		"POST",
		"/video/v1/assets",
		{
			"inputs": [{"url": url}],
			"playback_policies": ["signed"],
			"video_quality": "basic",
			"max_resolution_tier": "1080p",
			"passthrough": site[:255],
			# Mux may show meta through its player: the site, never a person's name
			"meta": {"external_id": source[-128:], "creator_id": site[:128]},
		},
	)


def delete_asset(mux_asset_id: str) -> None:
	mux("DELETE", f"/video/v1/assets/{mux_asset_id}")


def add_rendition(mux_asset_id: str, resolution: str) -> dict:
	return mux("POST", f"/video/v1/assets/{mux_asset_id}/static-renditions", {"resolution": resolution})


def add_track(mux_asset_id: str, track: dict) -> dict:
	"""A caption (text) or a dubbed audio track (101b §5) in one language."""
	body = {
		"url": track["url"],
		"language_code": track["language"],
		"name": track.get("name") or track["language"],
	}
	if track.get("type") == "audio":
		body["type"] = "audio"
	else:
		body.update(
			{"type": "text", "text_type": "subtitles", "closed_captions": bool(track.get("closed_captions"))}
		)
	return mux("POST", f"/video/v1/assets/{mux_asset_id}/tracks", body)


def delete_track(mux_asset_id: str, track_id: str) -> None:
	mux("DELETE", f"/video/v1/assets/{mux_asset_id}/tracks/{track_id}")


def sign(playback_id: str, audience: str, seconds: int, **claims) -> str:
	"""A playback token for one viewer (101a §3). `aud` is "v" for video, captions and downloads,
	"t" for the poster. A signed URL carries only the token, so options go in as claims."""
	s = settings()
	key = base64.b64decode(s.get_password("signing_private_key"))
	token = jwt.encode(
		{
			"sub": playback_id,
			"aud": audience,
			"exp": int(time.time()) + seconds,
			"kid": s.signing_key_id,
			**claims,
		},
		key,
		algorithm="RS256",
		headers={"kid": s.signing_key_id},
	)
	return token.decode() if isinstance(token, bytes) else token
