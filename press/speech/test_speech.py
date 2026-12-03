"""The speech proxy (Aretenic ADR 091a). AssemblyAI and the caller's request are mocked.

What must not regress: a token that works only from its own site's server; a job whose model,
speaker count or webhook the site can steer past what Press allows; one site reading another's
job; a finished transcript left at AssemblyAI after it was fetched, or never fetched at all; a job
billed twice, or billed when it failed; and a school past its credits that chose to stop.
"""

import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_days, now_datetime

from press import credits, speech
from press.credits.test_credits import _enable as enable_credits
from press.speech import JOB, proxy
from press.speech.tokens import hash_token

SITE = "zz-speech.example.test"
OTHER = "zz-speech-other.example.test"
SERVER = "zz-speech-server.example.test"
TOKEN = "zz-speech-token"
OTHER_TOKEN = "zz-speech-other-token"
SERVER_IP = "203.0.113.19"
AUDIO = "https://r2.example.test/presigned/answer.m4a"
WEBHOOK = f"https://{SITE}/api/method/aretenic.speech.receive?job=SJ-1"


def aai(body, status=200):
	r = MagicMock(status_code=status)
	r.json.return_value = body
	return r


class TestSpeech(FrappeTestCase):
	def setUp(self):
		if not frappe.db.exists("Server", SERVER):
			server = frappe.new_doc("Server")
			server.update({"name": SERVER, "ip": SERVER_IP})
			server.db_insert()
		for name, sub in ((SITE, "zz-speech"), (OTHER, "zz-speech-other")):
			if not frappe.db.exists("Site", name):
				site = frappe.new_doc("Site")
				site.update(
					{
						"name": name,
						"subdomain": sub,
						"domain": "example.test",
						"status": "Active",
						"server": SERVER,
					}
				)
				site.db_insert()
		s = frappe.get_single(speech.SETTINGS)
		s.update(
			{
				"enabled": 1,
				"base_url": "https://ai.example.test/speech",
				"assemblyai_api_key": "zz-aai-key",  # pragma: allowlist secret
				"models": "universal-3-5-pro\nuniversal-2",
				"default_model": "universal-3-5-pro",
				"max_upload_mb": 1,
				"usd_per_hour": 0.36,
				"speaker_labels_usd_per_hour": 0.04,
			}
		)
		s.save(ignore_permissions=True)
		frappe.clear_document_cache(speech.SETTINGS, speech.SETTINGS)
		for site, token in ((SITE, TOKEN), (OTHER, OTHER_TOKEN)):
			frappe.get_doc({"doctype": speech.TOKEN, "site": site, "token_hash": hash_token(token)}).insert(
				ignore_permissions=True
			)
		enable_credits()
		credits.ensure_account(SITE)

	def tearDown(self):
		frappe.db.rollback()

	def call(self, method, path, body=None, token=TOKEN, ip=SERVER_IP, headers=None, raw=None):
		data = raw if raw is not None else (json.dumps(body).encode() if body is not None else b"")
		request = SimpleNamespace(
			method=method,
			path=f"/{path}",
			headers=headers or {},
			content_length=len(data),
			get_data=lambda: data,
		)
		with (
			patch.object(frappe, "request", request, create=True),
			patch.object(frappe.local, "request_ip", ip, create=True),
			patch.object(frappe.local, "speech_authorization", token, create=True),
		):
			response = proxy.SpeechProxyRenderer(path).render()
		return response.status_code, json.loads(response.get_data())

	def submit(self, extra=None, reply=None):
		body = {"audio_url": AUDIO, "language_code": "pt", **(extra or {})}
		with patch.object(
			speech.requests, "request", return_value=aai(reply or {"id": "tr-1", "status": "queued"})
		) as r:
			status, out = self.call("POST", "speech/v2/transcript", body)
		return status, out, r

	def test_the_token_works_only_from_its_server(self):
		self.assertEqual(self.call("GET", "speech/v2/transcript", token="stolen")[0], 401)
		self.assertEqual(self.call("GET", "speech/v2/transcript", ip="198.51.100.1")[0], 403)
		status, out = self.call("GET", "speech/v2/transcript")
		self.assertEqual((status, out["transcripts"]), (200, []))  # our account's jobs are never listed

	def test_press_sets_the_model_speaker_count_and_sends_our_key(self):
		status, out, r = self.submit(
			{"speech_models": ["some-expensive-model"], "speaker_labels": True, "speakers_expected": 40}
		)
		self.assertEqual((status, out["id"]), (200, "tr-1"))
		sent = r.call_args.kwargs
		self.assertEqual(sent["headers"]["Authorization"], "zz-aai-key")
		self.assertEqual(sent["json"]["speech_models"], ["universal-3-5-pro"])
		self.assertEqual(sent["json"]["speakers_expected"], proxy.MAX_SPEAKERS)
		self.assertEqual(sent["json"]["language_code"], "pt")
		job = frappe.get_doc(JOB, "tr-1")
		self.assertEqual((job.site, job.speaker_labels, job.status), (SITE, 1, "Submitted"))

	def test_an_allowed_model_is_kept(self):
		_, _, r = self.submit({"speech_models": ["universal-2"]})
		self.assertEqual(r.call_args.kwargs["json"]["speech_models"], ["universal-2"])

	def test_the_webhook_goes_only_to_the_site_itself(self):
		status, _, r = self.submit({"webhook_url": "https://evil.example.test/hook"})
		self.assertEqual(status, 400)
		r.assert_not_called()
		status, _, r = self.submit(
			{
				"webhook_url": WEBHOOK,
				"webhook_auth_header_name": "X-Aretenic-Speech-Token",
				"webhook_auth_header_value": "per-job",
			}
		)
		self.assertEqual(status, 200)
		self.assertEqual(r.call_args.kwargs["json"]["webhook_url"], WEBHOOK)
		self.assertEqual(r.call_args.kwargs["json"]["webhook_auth_header_value"], "per-job")

	def test_a_site_reads_only_its_own_jobs(self):
		self.submit()
		with patch.object(speech.requests, "request") as r:
			status, _ = self.call("GET", "speech/v2/transcript/tr-1", token=OTHER_TOKEN)
		self.assertEqual(status, 404)
		r.assert_not_called()

	def minutes_billed(self):
		return (
			frappe.db.get_value("Credit Usage", {"site": SITE, "item": "speech:transcribe"}, "quantity") or 0
		)

	def test_a_fetched_transcript_is_deleted_at_assemblyai_and_billed_once(self):
		before = self.minutes_billed()
		self.submit({"speaker_labels": True, "speakers_expected": 2})
		done = {"id": "tr-1", "status": "completed", "audio_duration": 1800, "text": "…"}
		with patch.object(speech.requests, "request", side_effect=[aai(done), aai({}, 200)]) as r:
			status, out = self.call("GET", "speech/v2/transcript/tr-1")
		self.assertEqual((status, out["status"]), (200, "completed"))
		self.assertEqual([c.args[0] for c in r.call_args_list], ["GET", "DELETE"])
		job = frappe.get_doc(JOB, "tr-1")
		self.assertEqual((job.status, job.billed, job.audio_seconds), ("Deleted", 1, 1800))
		self.assertAlmostEqual(job.usd_cost, 0.20)  # half an hour at 0.36 + 0.04
		self.assertGreater(job.credits, 0)
		# Fetching again neither reaches AssemblyAI nor bills twice; the site's own delete is a no-op
		with patch.object(speech.requests, "request") as r:
			self.assertEqual(self.call("GET", "speech/v2/transcript/tr-1")[0], 404)
			self.assertEqual(self.call("DELETE", "speech/v2/transcript/tr-1")[0], 200)
		r.assert_not_called()
		self.assertEqual(self.minutes_billed() - before, 30)

	def test_a_failed_job_is_deleted_but_costs_nothing(self):
		self.submit()
		failed = {"id": "tr-1", "status": "error", "error": "unreadable audio", "audio_duration": 600}
		with patch.object(speech.requests, "request", side_effect=[aai(failed), aai({})]):
			self.call("GET", "speech/v2/transcript/tr-1")
		job = frappe.get_doc(JOB, "tr-1")
		self.assertEqual((job.status, job.usd_cost, job.billed), ("Deleted", 0, 1))

	def test_a_job_still_running_is_left_alone(self):
		self.submit()
		with patch.object(
			speech.requests, "request", return_value=aai({"id": "tr-1", "status": "processing"})
		) as r:
			self.call("GET", "speech/v2/transcript/tr-1")
		self.assertEqual(r.call_count, 1)
		self.assertEqual(frappe.db.get_value(JOB, "tr-1", "status"), "Submitted")

	def test_a_finished_job_nobody_fetched_leaves_assemblyai_within_a_day(self):
		self.submit()
		frappe.db.set_value(JOB, "tr-1", "creation", add_days(now_datetime(), -2), update_modified=False)
		done = {"id": "tr-1", "status": "completed", "audio_duration": 60}
		with patch.object(speech.requests, "request", side_effect=[aai(done), aai({})]):
			proxy.forget_unfetched_speech()
		self.assertEqual(frappe.db.get_value(JOB, "tr-1", ["status", "billed"]), ("Deleted", 1))

	def test_a_school_past_its_credits_is_refused_unless_it_keeps_going(self):
		with patch.object(credits, "balance", return_value=0):
			status, _, r = self.submit()
			self.assertEqual(status, 402)
			r.assert_not_called()
			body = {"audio_url": AUDIO}
			with patch.object(
				speech.requests, "request", return_value=aai({"id": "tr-2", "status": "queued"})
			):
				status, _ = self.call(
					"POST", "speech/v2/transcript", body, headers={"x-aretenic-overuse": "keep"}
				)
			self.assertEqual(status, 200)

	def test_an_upload_through_press_is_capped(self):
		with patch.object(
			speech.requests, "request", return_value=aai({"upload_url": "https://cdn/u1"})
		) as r:
			status, out = self.call("POST", "speech/v2/upload", raw=b"x" * 1000)
			self.assertEqual((status, out["upload_url"]), (200, "https://cdn/u1"))
			self.assertEqual(self.call("POST", "speech/v2/upload", raw=b"x" * (2 * 1024 * 1024))[0], 413)
		self.assertEqual(r.call_count, 1)

	def test_settings_cannot_be_enabled_without_a_price(self):
		s = frappe.get_single(speech.SETTINGS)
		s.usd_per_hour = 0
		self.assertRaises(frappe.ValidationError, s.save)
