"""The speech proxy Aretenic sites call instead of AssemblyAI (Aretenic ADR 091a §2-§7).

Served as a page renderer under `<base>/speech/`, like the geocoding, AI and video proxies. It
answers AssemblyAI's own paths, so a hosted site's connector only swaps the base URL and the key
(sent as AssemblyAI expects, in `Authorization`). Press checks the token and the caller's
address, builds the job from what it allows, and relays with our key:

- GET    `speech/v2/transcript`         the connection test; lists nothing of our account.
- POST   `speech/v2/upload`             audio from a site without object storage, up to a limit.
- POST   `speech/v2/transcript`         submit a job; its webhook may go only to the site itself.
- GET    `speech/v2/transcript/<id>`    the site's own job; once finished it is deleted at
                                        AssemblyAI before the answer, and its audio is billed.
- DELETE `speech/v2/transcript/<id>`    the site's own job.

Nothing of the audio or the transcript is stored or logged, here or in an error (091a §7).
"""

from __future__ import annotations

import json
import re
from urllib.parse import urlparse

import frappe
from frappe.utils import cint, now_datetime
from werkzeug.wrappers import Response

from press import credits, speech
from press.geocoding.proxy import ip_matches
from press.speech import FINISHED, JOB, SpeechRefused, assemblyai
from press.speech.tokens import site_for_token

PREFIX = "speech/"
LIST = "speech/v2/transcript"
UPLOAD = "speech/v2/upload"
ONE = re.compile(r"^speech/v2/transcript/([A-Za-z0-9_-]{1,64})$")
MAX_BODY = 64 * 1024
MAX_SPEAKERS = 10
LANGUAGE = re.compile(r"^[a-z]{2,3}(_[a-z]{2,4})?$")
HEADER_NAME = re.compile(r"^[A-Za-z0-9-]{1,64}$")
KEEP_GOING = "keep"


def is_proxy_path(path: str) -> bool:
	return path.strip("/").startswith(PREFIX)


def before_request():
	"""As geocoding's: the key in `Authorization` on these paths is not a Frappe login."""
	if frappe.request and is_proxy_path(frappe.request.path):
		frappe.local.speech_authorization = frappe.request.environ.pop("HTTP_AUTHORIZATION", "")


def reply(body: dict, status: int = 200) -> Response:
	return Response(
		json.dumps(body, default=str),
		status=status,
		content_type="application/json",
		headers={"Cache-Control": "no-store"},
	)


def authenticate() -> str:
	raw = (getattr(frappe.local, "speech_authorization", "") or "").strip()
	scheme, _, bearer = raw.partition(" ")
	token = bearer if scheme.lower() == "bearer" else raw
	site = site_for_token(token.strip() or (frappe.request.headers.get("x-api-key") or "").strip())
	if not site:
		raise SpeechRefused(401, "Invalid token")
	server = frappe.db.get_value("Site", site, "server")
	ip, ipv6 = frappe.db.get_value("Server", server, ["ip", "ipv6"]) or (None, None)
	if not ip_matches(frappe.local.request_ip, ip, ipv6):
		raise SpeechRefused(403, "This token is not valid from this address")
	return site


def json_body() -> dict:
	if (frappe.request.content_length or 0) > MAX_BODY:
		raise SpeechRefused(413, "Request too large")
	try:
		data = json.loads(frappe.request.get_data() or b"{}")
	except ValueError:
		raise SpeechRefused(400, "The body is not JSON") from None
	if not isinstance(data, dict):
		raise SpeechRefused(400, "The body is not a JSON object")
	return data


def site_domains(site: str) -> set[str]:
	return {site, *frappe.get_all("Site Domain", filters={"site": site}, pluck="domain")}


def https_url(value, what: str) -> str:
	url = str(value or "")
	if urlparse(url).scheme != "https" or not urlparse(url).hostname:
		raise SpeechRefused(400, f"{what} must be an https URL")
	return url


def job_body(site: str, data: dict) -> dict:
	"""What AssemblyAI receives: built here from what the proxy allows (091a §2, §4)."""
	body = {
		"audio_url": https_url(data.get("audio_url"), "audio_url"),
		"punctuate": True,
		"format_text": True,
	}
	language = str(data.get("language_code") or "").lower()
	if language and LANGUAGE.match(language):
		body["language_code"] = language
	else:
		body["language_detection"] = True
	if data.get("speaker_labels"):
		body["speaker_labels"] = True
		expected = cint(data.get("speakers_expected"))
		if expected > 1:
			body["speakers_expected"] = min(expected, MAX_SPEAKERS)
	model = speech.model_for(data.get("speech_models"))
	if model:
		body["speech_models"] = [model]
	webhook = data.get("webhook_url")
	if webhook:
		host = (urlparse(https_url(webhook, "webhook_url")).hostname or "").lower()
		if host not in site_domains(site):
			raise SpeechRefused(400, "The webhook must go to one of the site's own domains")
		name, value = data.get("webhook_auth_header_name"), data.get("webhook_auth_header_value")
		body["webhook_url"] = webhook
		if name and value and HEADER_NAME.match(str(name)) and len(str(value)) <= 256:
			body["webhook_auth_header_name"] = str(name)
			body["webhook_auth_header_value"] = str(value)
	return body


def check_credits(site: str) -> None:
	"""The school's choice when its credits are spent (065b §4): stop, unless it keeps going."""
	overuse = frappe.request.headers.get("x-aretenic-overuse") or ""
	if (
		credits.enabled()
		and overuse != KEEP_GOING
		and frappe.db.exists(credits.ACCOUNT, site)
		and credits.balance(site) <= 0
	):
		raise SpeechRefused(402, "The school's credits are used up")


def relayed(response) -> dict:
	"""AssemblyAI's answer, or a refusal that names its status and nothing of the request."""
	if response.status_code == 429 or response.status_code >= 500:
		raise SpeechRefused(503, f"AssemblyAI is busy ({response.status_code})")
	if response.status_code >= 400:
		raise SpeechRefused(502, f"AssemblyAI refused the call ({response.status_code})")
	try:
		return response.json() or {}
	except ValueError:
		return {}


def submit(site: str) -> dict:
	check_credits(site)
	body = job_body(site, json_body())
	out = relayed(assemblyai("POST", "/v2/transcript", json=body))
	if not out.get("id"):
		raise SpeechRefused(502, "AssemblyAI did not return a job")
	frappe.get_doc(
		{
			"doctype": JOB,
			"transcript_id": out["id"],
			"site": site,
			"speaker_labels": int(bool(body.get("speaker_labels"))),
			"model": (body.get("speech_models") or [""])[0],
		}
	).insert(ignore_permissions=True)
	return {"id": out["id"], "status": out.get("status")}


def upload(site: str) -> dict:
	check_credits(site)
	limit = cint(speech.settings().max_upload_mb) * 1024 * 1024
	if not frappe.request.content_length or frappe.request.content_length > limit:
		raise SpeechRefused(
			413, f"Audio through Press is limited to {cint(speech.settings().max_upload_mb)} MB"
		)
	out = relayed(
		assemblyai("POST", "/v2/upload", data=frappe.request.get_data(), timeout=speech.UPLOAD_TIMEOUT)
	)
	if not out.get("upload_url"):
		raise SpeechRefused(502, "AssemblyAI did not accept the audio")
	return {"upload_url": out["upload_url"]}


def own_job(site: str, transcript_id: str):
	job = frappe.db.get_value(JOB, {"name": transcript_id, "site": site}, ["name", "status"], as_dict=True)
	if not job:
		raise SpeechRefused(404, "No such job")
	return job


def finish(job: str, result: dict) -> None:
	"""Delete at AssemblyAI first, then bill (091a §5): a crash after this leaves nothing there."""
	deleted = speech.delete_at_provider(job)
	speech.bill(job, result)
	frappe.db.set_value(
		JOB,
		job,
		{"status": "Deleted" if deleted else "Delete Failed", "finished_on": now_datetime()},
		update_modified=False,
	)


def fetch(site: str, transcript_id: str) -> dict:
	job = own_job(site, transcript_id)
	if job.status == "Deleted":
		raise SpeechRefused(404, "The job was fetched and deleted")
	result = relayed(assemblyai("GET", f"/v2/transcript/{job.name}"))
	if result.get("status") in FINISHED:
		finish(job.name, result)
	return result


def forget(site: str, transcript_id: str) -> dict:
	job = own_job(site, transcript_id)
	if job.status != "Deleted":
		if not speech.delete_at_provider(job.name):
			raise SpeechRefused(503, "AssemblyAI did not delete the job; try again")
		frappe.db.set_value(JOB, job.name, "status", "Deleted", update_modified=False)
	return {"id": job.name, "status": "deleted"}


def forget_unfetched_speech() -> None:
	"""Hourly (091a §5): a finished job nobody fetched within a day, or whose deletion failed, is
	deleted at AssemblyAI and billed. One still running after three days is deleted unbilled."""
	if not speech.enabled():
		return
	day_ago = frappe.utils.add_days(now_datetime(), -1)
	for job in frappe.get_all(
		JOB,
		filters=[[JOB, "status", "in", ("Submitted", "Delete Failed")], [JOB, "creation", "<", day_ago]],
		fields=["name", "status", "creation"],
		limit=200,
	):
		try:
			if job.status == "Delete Failed":
				if speech.delete_at_provider(job.name):
					frappe.db.set_value(JOB, job.name, "status", "Deleted", update_modified=False)
				continue
			result = relayed(assemblyai("GET", f"/v2/transcript/{job.name}"))
			stale = job.creation < frappe.utils.add_days(now_datetime(), -3)
			if result.get("status") in FINISHED or stale:
				finish(job.name, result)
		except SpeechRefused as e:
			frappe.log_error(title="Speech: unfetched job not cleared", message=f"{job.name}: {e.message}")
		if not frappe.flags.in_test:
			frappe.db.commit()  # nosemgrep: each job is final on its own


class SpeechProxyRenderer:
	def __init__(self, path, status_code=None):
		self.path = path.strip("/")

	def can_render(self):
		return is_proxy_path(self.path)

	def render(self):
		try:
			if not speech.enabled():
				raise SpeechRefused(503, "Speech is not configured")
			site = authenticate()
			method = frappe.request.method
			if self.path == LIST and method == "GET":
				return reply({"transcripts": [], "page_details": {}})
			if self.path == LIST and method == "POST":
				return reply(submit(site))
			if self.path == UPLOAD and method == "POST":
				return reply(upload(site))
			match = ONE.match(self.path)
			if match and method == "GET":
				return reply(fetch(site, match.group(1)))
			if match and method == "DELETE":
				return reply(forget(site, match.group(1)))
			raise SpeechRefused(404, "Not found")
		except SpeechRefused as refusal:
			return reply({"error": refusal.message}, refusal.status)
