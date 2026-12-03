"""Lecture video through Mux (Aretenic ADR 101a). Mux and the caller's request are mocked.

What must not regress: a token that works only from its own site's server; playback that is never
public; an EU-only school's video sent to Mux; captions on Mux drifting from the site's; a download
link without a token, or one for a file never prepared; a webhook nobody signed; a video kept on
Mux forever; and a day of video counted twice or not at all.
"""

import base64
import hashlib
import hmac
import json
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import frappe
import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_days, now_datetime, nowdate

from press import credits, video
from press.credits.test_credits import _enable as enable_credits
from press.video import assets, proxy, usage
from press.video.tokens import hash_token

SITE = "zz-video.example.test"
SERVER = "zz-video-server.example.test"
TOKEN = "zz-video-token"
SERVER_IP = "203.0.113.9"
WEBHOOK_SECRET = "zz-webhook-secret"  # pragma: allowlist secret
MASTER = "/api/method/seminary.storage.api.download_file?key=zz/lecture.mp4"
CAPTION = {
	"language": "pt-BR",
	"name": "Português",
	"url": "https://zz-video.example.test/vtt?s=1",
	"hash": "h1",
}

KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
PEM = KEY.private_bytes(
	serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL, serialization.NoEncryption()
)


def mux_reply(data, status=201):
	r = MagicMock(status_code=status)
	r.json.return_value = {"data": data}
	return r


class TestVideo(FrappeTestCase):
	def setUp(self):
		if not frappe.db.exists("Server", SERVER):
			server = frappe.new_doc("Server")
			server.update({"name": SERVER, "ip": SERVER_IP})
			server.db_insert()
		if not frappe.db.exists("Site", SITE):
			site = frappe.new_doc("Site")
			site.update(
				{
					"name": SITE,
					"subdomain": "zz-video",
					"domain": "example.test",
					"status": "Active",
					"server": SERVER,
				}
			)
			site.db_insert()
		s = frappe.get_single(video.SETTINGS)
		s.update(
			{
				"enabled": 1,
				"base_url": "https://ai.example.test/video",
				"mux_token_id": "zz-id",
				"mux_token_secret": "zz-secret",  # pragma: allowlist secret
				"signing_key_id": "zz-kid",
				"signing_private_key": base64.b64encode(PEM).decode(),
				"webhook_secret": WEBHOOK_SECRET,
			}
		)
		s.save(ignore_permissions=True)
		frappe.clear_document_cache(video.SETTINGS, video.SETTINGS)
		frappe.get_doc({"doctype": video.TOKEN, "site": SITE, "token_hash": hash_token(TOKEN)}).insert(
			ignore_permissions=True
		)
		enable_credits()
		credits.ensure_account(SITE)

	def tearDown(self):
		frappe.db.rollback()

	def call(self, path, body, ip=SERVER_IP, token=TOKEN, headers=None, raw=None):
		data = raw if raw is not None else json.dumps(body).encode()
		request = SimpleNamespace(
			method="POST",
			path=f"/{path}",
			headers={"x-api-key": token, **(headers or {})},
			content_length=len(data),
			get_data=lambda: data,
		)
		with (
			patch.object(frappe, "request", request, create=True),
			patch.object(frappe.local, "request_ip", ip, create=True),
		):
			response = proxy.VideoProxyRenderer(path).render()
		return response.status_code, json.loads(response.get_data())

	def play(self, **extra):
		body = {"source": MASTER, "url": "https://r2.example.test/presigned", "captions": [CAPTION], **extra}
		return self.call("video/v1/play", body)

	def webhook(self, event):
		raw = json.dumps(event).encode()
		stamp = str(int(time.time()))
		sig = hmac.new(WEBHOOK_SECRET.encode(), f"{stamp}.".encode() + raw, hashlib.sha256).hexdigest()
		return self.call(
			"video/v1/mux", None, token="", raw=raw, headers={"Mux-Signature": f"t={stamp},v1={sig}"}
		)

	def ready_asset(self):
		created = {"id": "mux-a1", "playback_ids": [{"id": "pb-1", "policy": "signed"}]}
		with patch.object(video.requests, "request", return_value=mux_reply(created)):
			self.play()
		with patch.object(video.requests, "request", return_value=mux_reply({"id": "tr-pt"})):
			self.webhook({"type": "video.asset.ready", "data": {"id": "mux-a1", "duration": 600.0}})
		return frappe.get_doc(video.ASSET, {"mux_asset_id": "mux-a1"})

	def test_the_first_play_creates_a_signed_basic_asset_and_plays_from_r2_meanwhile(self):
		created = {"id": "mux-a1", "playback_ids": [{"id": "pb-1", "policy": "signed"}]}
		with patch.object(video.requests, "request", return_value=mux_reply(created)) as call:
			status, body = self.play()
		self.assertEqual((status, body), (200, {"status": "preparing"}))
		sent = call.call_args.kwargs["json"]
		self.assertEqual(sent["playback_policies"], ["signed"])
		self.assertEqual((sent["video_quality"], sent["max_resolution_tier"]), ("basic", "1080p"))
		self.assertEqual(sent["inputs"], [{"url": "https://r2.example.test/presigned"}])
		self.assertEqual(call.call_args.kwargs["auth"], ("zz-id", "zz-secret"))
		with patch.object(video.requests, "request") as call:
			self.assertEqual(self.play()[1], {"status": "preparing"})  # never a second asset
		call.assert_not_called()

	def test_a_ready_play_is_signed_for_the_viewer_and_carries_the_captions(self):
		doc = self.ready_asset()
		self.assertEqual(json.loads(doc.applied_tracks), {"pt-BR": {"id": "tr-pt", "hash": "h1"}})
		with patch.object(video.requests, "request") as call:
			status, body = self.play()
		call.assert_not_called()  # the same captions: nothing to change
		self.assertEqual((status, body["status"], body["languages"]), (200, "ready", ["pt-BR"]))
		self.assertTrue(body["src"].startswith(f"{video.STREAM}/pb-1.m3u8?token="))
		token = body["src"].split("token=")[1]
		claims = jwt.decode(token, KEY.public_key(), algorithms=["RS256"], audience="v")
		self.assertEqual(claims["sub"], "pb-1")
		self.assertGreater(claims["exp"], time.time() + 600)  # outlives the lecture
		self.assertEqual(jwt.get_unverified_header(token)["kid"], "zz-kid")
		# A reviewed caption replaces the draft's track; a removed one goes.
		with patch.object(
			video.requests, "request", side_effect=[mux_reply({}, 204), mux_reply({"id": "tr-pt2"})]
		):
			self.play(captions=[{**CAPTION, "hash": "h2"}])
		self.assertEqual(
			json.loads(frappe.db.get_value(video.ASSET, doc.name, "applied_tracks"))["pt-BR"]["id"], "tr-pt2"
		)
		with patch.object(video.requests, "request", return_value=mux_reply({}, 204)) as call:
			self.play(captions=[])
		self.assertEqual(
			call.call_args.args, ("DELETE", f"{video.MUX_API}/video/v1/assets/mux-a1/tracks/tr-pt2")
		)

	def test_the_token_works_only_from_its_server_and_webhooks_must_be_signed(self):
		self.assertEqual(self.call("video/v1/play", {"source": MASTER}, token="stolen")[0], 401)
		self.assertEqual(self.call("video/v1/play", {"source": MASTER}, ip="198.51.100.1")[0], 403)
		raw = json.dumps({"type": "video.asset.ready", "data": {"id": "x"}}).encode()
		forged = f"t={int(time.time())},v1={'0' * 64}"
		self.assertEqual(self.call("video/v1/mux", None, raw=raw, headers={"Mux-Signature": forged})[0], 401)

	def test_an_eu_only_school_never_reaches_mux(self):
		frappe.db.set_value("Site", SITE, "r2_media_bucket", "eu_zz-video-media")
		with patch.object(video.requests, "request") as call:
			self.assertEqual(self.play()[1], {"status": "local", "reason": "eu"})
			self.assertEqual(
				self.call("video/v1/download", {"source": MASTER, "kind": "audio"})[1]["status"],
				"unavailable",
			)
		call.assert_not_called()

	def test_a_download_is_made_once_when_first_asked_and_then_linked_for_minutes(self):
		doc = self.ready_asset()
		ask = {"source": MASTER, "kind": "video", "filename": "ST-501 Lesson 3"}
		skipped = {"id": "r1", "status": "skipped", "resolution": "720p"}
		highest = {"id": "r2", "status": "preparing", "name": "highest.mp4", "ext": "mp4"}
		with patch.object(
			video.requests, "request", side_effect=[mux_reply(skipped), mux_reply(highest)]
		) as call:
			self.assertEqual(self.call("video/v1/download", ask)[1], {"status": "preparing"})
		self.assertEqual([c.kwargs["json"]["resolution"] for c in call.call_args_list], ["720p", "highest"])
		with patch.object(video.requests, "request") as call:
			self.call("video/v1/download", ask)  # still preparing: not asked again
		call.assert_not_called()
		balance = credits.balance(SITE)
		self.webhook(
			{
				"type": "video.asset.static_rendition.ready",
				"data": {**highest, "status": "ready", "asset_id": "mux-a1", "resolution": "highest"},
			}
		)
		self.assertEqual(credits.balance(SITE), balance)  # "highest" costs nothing to make
		_, body = self.call("video/v1/download", ask)
		self.assertTrue(body["url"].startswith(f"{video.STREAM}/pb-1/highest.mp4?token="))
		claims = jwt.decode(
			body["url"].split("token=")[1], KEY.public_key(), algorithms=["RS256"], audience="v"
		)
		self.assertEqual(claims["download"], "ST-501 Lesson 3.mp4")
		self.assertLess(claims["exp"], time.time() + 3600)
		# A 720p file is spent once, when ready: 10 minutes at $0.008.
		doc.reload()
		doc.db_set({"video_download": "Preparing", "video_rendition_id": "r3"})
		self.webhook(
			{
				"type": "video.asset.static_rendition.ready",
				"data": {
					"id": "r3",
					"asset_id": "mux-a1",
					"ext": "mp4",
					"name": "720p.mp4",
					"resolution": "720p",
				},
			}
		)
		row = frappe.get_doc(credits.USAGE, f"{SITE}|{nowdate()}|video:download-preparation")
		self.assertAlmostEqual(row.usd_cost, 0.08)

	def test_an_unwatched_video_leaves_mux_and_comes_back_on_its_next_play(self):
		doc = self.ready_asset()
		doc.db_set("last_played", add_days(now_datetime(), -91))
		with patch.object(video.requests, "request", return_value=mux_reply({}, 204)) as call:
			self.assertEqual(assets.remove_unwatched(), 1)
		self.assertEqual(call.call_args.args, ("DELETE", f"{video.MUX_API}/video/v1/assets/mux-a1"))
		self.assertEqual(frappe.db.get_value(video.ASSET, doc.name, "status"), "Removed")
		again = {"id": "mux-a2", "playback_ids": [{"id": "pb-2"}]}
		with patch.object(video.requests, "request", return_value=mux_reply(again)):
			self.assertEqual(self.play()[1], {"status": "preparing"})
		self.assertEqual(frappe.db.count(video.ASSET, {"site": SITE, "status": "Preparing"}), 1)

	def test_a_day_of_video_is_spent_once_from_storage_and_delivery(self):
		self.ready_asset()  # 10 minutes stored
		listing = MagicMock(status_code=200)
		listing.json.return_value = {
			"total_row_count": 1,
			"data": [
				{
					"asset_id": "mux-a1",
					"delivered_seconds": 6000 + 1200 + 600,
					"delivered_seconds_by_resolution": {
						"tier_1080p": 6000,
						"tier_720p": 1200,
						"tier_audio_only": 600,
					},
				}
			],
		}
		with patch.object(video.requests, "get", return_value=listing) as get:
			self.assertEqual(usage.bill_day(nowdate()), [f"{SITE}|{nowdate()}"])
			self.assertEqual(usage.bill_day(nowdate()), [])  # counted once
		self.assertEqual(
			get.call_args.kwargs["params"]["timeframe[]"][1]
			- get.call_args.kwargs["params"]["timeframe[]"][0],
			86400,
		)
		row = frappe.get_doc(video.USAGE, f"{SITE}|{nowdate()}")
		self.assertEqual(
			(row.stored_minutes, row.delivered_minutes, row.delivered_audio_minutes), (10, 120, 10)
		)
		# 100 min at $0.001 + 20 at $0.0008 + 10 at $0.00008 + a day of 10 stored minutes at $0.003/month
		self.assertAlmostEqual(row.usd_cost, 0.1 + 0.016 + 0.0008 + 10 * 0.003 / (365 / 12), places=6)
		self.assertGreater(row.credits, 0)

	def test_a_dub_is_an_audio_track_beside_the_caption_in_its_language(self):
		"""101b §5: a post's uploaded dub goes to Mux as an audio track, kept apart from the caption
		in the same language, and a post's video is marked as one."""
		doc = self.ready_asset()
		dub = {
			"language": "pt-BR",
			"name": "Português",
			"url": "https://zz-video.example.test/a?s=1",
			"hash": "a1",
		}
		with patch.object(video.requests, "request", return_value=mux_reply({"id": "au-pt"})) as call:
			_, body = self.play(audio=[dub], purpose="post")
		sent = call.call_args.kwargs["json"]
		self.assertEqual((sent["type"], sent["language_code"]), ("audio", "pt-BR"))
		self.assertNotIn("text_type", sent)
		self.assertEqual((body["languages"], body["audio_languages"]), (["pt-BR"], ["pt-BR"]))
		applied = json.loads(frappe.db.get_value(video.ASSET, doc.name, "applied_tracks"))
		self.assertEqual(applied["audio:pt-BR"]["id"], "au-pt")
		self.assertEqual(applied["pt-BR"]["id"], "tr-pt")  # the caption is untouched
		self.assertEqual(frappe.db.get_value(video.ASSET, doc.name, "purpose"), "Post")
		with patch.object(video.requests, "request", return_value=mux_reply({}, 204)) as call:
			self.play(audio=[])
		self.assertEqual(
			call.call_args.args, ("DELETE", f"{video.MUX_API}/video/v1/assets/mux-a1/tracks/au-pt")
		)

	def test_a_posts_minutes_are_counted_on_their_own_line(self):
		doc = self.ready_asset()
		doc.db_set("purpose", "Post")
		listing = MagicMock(status_code=200)
		listing.json.return_value = {
			"total_row_count": 1,
			"data": [
				{
					"asset_id": "mux-a1",
					"delivered_seconds": 1200,
					"delivered_seconds_by_resolution": {"tier_720p": 1200},
				}
			],
		}
		with patch.object(video.requests, "get", return_value=listing):
			usage.bill_day(nowdate())
		row = frappe.get_doc(video.USAGE, f"{SITE}|{nowdate()}")
		self.assertEqual((row.delivered_minutes, row.post_delivered_minutes), (20, 20))
