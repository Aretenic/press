"""Speech for Aretenic sites through our AssemblyAI account (Aretenic ADR 091a).

A hosted site's speech connector points at `<base>/speech` with its speech token as the key, and
calls AssemblyAI's own paths there; the proxy (`proxy`) relays them with our key. The audio never
passes through Press when the site has object storage: AssemblyAI fetches it from a short-lived
link (091a §3). Press keeps one row per job, with no audio and no text, so a site reaches only its
own jobs, and the transcript is deleted at AssemblyAI the moment the site fetches it (§5). The
audio hours are spent from the school's credits (045c §5).
"""

from __future__ import annotations

import frappe
import requests
from frappe.utils import flt

from press import credits

SETTINGS = "Speech Settings"
TOKEN = "Speech Token"
JOB = "Speech Proxy Job"

ASSEMBLYAI = "https://api.assemblyai.com"
TIMEOUT = 60
UPLOAD_TIMEOUT = 600
FINISHED = ("completed", "error")


class SpeechRefused(Exception):
	def __init__(self, status: int, message: str):
		super().__init__(message)
		self.status, self.message = status, message


def settings():
	return frappe.get_cached_doc(SETTINGS)


def api_key() -> str | None:
	return settings().get_password("assemblyai_api_key", raise_exception=False)


def enabled() -> bool:
	return bool(settings().enabled and api_key())


def base_url() -> str:
	return (settings().base_url or "").rstrip("/")


def allowed_models() -> list[str]:
	return [m.strip() for m in (settings().models or "").splitlines() if m.strip()]


def model_for(asked) -> str | None:
	"""The model the proxy sends (091a §2): the site's choice when allowed, else ours."""
	if isinstance(asked, list) and len(asked) == 1 and asked[0] in allowed_models():
		return asked[0]
	return (settings().default_model or "").strip() or None


# ---------------------------------------------------------------------------- AssemblyAI API


def assemblyai(method: str, path: str, json=None, data=None, timeout=TIMEOUT) -> requests.Response:
	headers = {"Authorization": api_key()}
	if data is not None:
		headers["Content-Type"] = "application/octet-stream"
	try:
		return requests.request(
			method, f"{ASSEMBLYAI}{path}", json=json, data=data, headers=headers, timeout=timeout
		)
	except requests.RequestException as exc:
		raise SpeechRefused(502, f"Could not reach AssemblyAI ({type(exc).__name__})") from None


def delete_at_provider(transcript_id: str) -> bool:
	"""True once AssemblyAI holds nothing of the job; a job already gone counts."""
	response = assemblyai("DELETE", f"/v2/transcript/{transcript_id}")
	return response.status_code < 400 or response.status_code == 404


# ------------------------------------------------------------------------------------- billing


def cost(seconds: float, speaker_labels: bool) -> float:
	s = settings()
	per_hour = flt(s.usd_per_hour) + (flt(s.speaker_labels_usd_per_hour) if speaker_labels else 0)
	return flt(seconds) / 3600 * per_hour


def bill(job: str, result: dict) -> None:
	"""Spend a finished job's audio once. A failed job costs nothing."""
	row = frappe.db.sql(
		f"select site, speaker_labels, billed from `tab{JOB}` where name = %s for update", job, as_dict=True
	)
	if not row or row[0].billed:
		return
	row = row[0]
	seconds = flt(result.get("audio_duration")) if result.get("status") == "completed" else 0
	usd = cost(seconds, bool(row.speaker_labels))
	spent = 0.0
	if usd > 0 and credits.enabled() and frappe.db.exists(credits.ACCOUNT, row.site):
		spent = credits.spend(row.site, "Speech", "speech:transcribe", round(seconds / 60, 2), usd)["credits"]
	frappe.db.set_value(
		JOB,
		job,
		{"audio_seconds": seconds, "usd_cost": usd, "credits": spent, "billed": 1},
		update_modified=False,
	)
