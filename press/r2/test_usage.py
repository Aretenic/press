"""The media bucket meter (Aretenic ADR 045b §3). Cloudflare's API is mocked.

What billing relies on: each school's own media bucket and nothing else (not its backups, not
another school's); a bucket under a jurisdiction still found; days Cloudflare will forget recorded
before it does; and the statement's storage adding server and media on the same day.
"""

from unittest.mock import MagicMock, patch

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_days, getdate, nowdate

from press.credits import statements
from press.r2 import usage

SITE = "zz-r2meter.example.test"
OTHER = "zz-r2meter-eu.example.test"
GB = 1024**3


def _site(name, bucket):
	if frappe.db.exists("Site", name):
		frappe.db.set_value("Site", name, "r2_media_bucket", bucket)
		return
	site = frappe.new_doc("Site")
	site.update(
		{
			"name": name,
			"subdomain": name.split(".")[0],
			"domain": "example.test",
			"status": "Active",
			"r2_media_bucket": bucket,
		}
	)
	site.db_insert()


def _reply(groups):
	response = MagicMock()
	response.json.return_value = {"data": {"viewer": {"accounts": [{"r2StorageAdaptiveGroups": groups}]}}}
	return response


def _group(bucket, payload, metadata=0, objects=10):
	return {
		"dimensions": {"bucketName": bucket},
		"max": {"payloadSize": payload, "metadataSize": metadata, "objectCount": objects},
	}


class TestR2Usage(FrappeTestCase):
	def setUp(self):
		_site(SITE, "zz-r2meter-media")
		_site(OTHER, "zz-r2meter-eu-media")
		p = patch.object(usage, "credentials", return_value=("acct", "read-only"))
		p.start()
		self.addCleanup(p.stop)

	def tearDown(self):
		frappe.db.rollback()

	def test_each_school_gets_its_media_bucket_only(self):
		groups = [
			_group("zz-r2meter-media", 2 * GB, GB // 2, 1200),
			_group("zz-r2meter-backups", 50 * GB),  # backups are never measured
			_group("eu_zz-r2meter-eu-media", GB),  # a jurisdiction prefix
		]
		with patch.object(usage.requests, "post", return_value=_reply(groups)) as post:
			self.assertEqual(usage.record("2091-03-04"), 2)
		self.assertEqual(post.call_args.kwargs["headers"], {"Authorization": "Bearer read-only"})
		mine = frappe.get_doc(usage.USAGE, f"{SITE}|2091-03-04")
		self.assertEqual((mine.gb, mine.object_count, mine.bucket), (2.5, 1200, "zz-r2meter-media"))
		self.assertEqual(frappe.db.get_value(usage.USAGE, f"{OTHER}|2091-03-04", "gb"), 1.0)

	def test_a_second_reading_of_a_day_replaces_the_first(self):
		with patch.object(usage.requests, "post", return_value=_reply([_group("zz-r2meter-media", GB)])):
			usage.record("2091-03-04")
		with patch.object(usage.requests, "post", return_value=_reply([_group("zz-r2meter-media", 3 * GB)])):
			usage.record("2091-03-04")
		rows = frappe.get_all(usage.USAGE, filters={"site": SITE}, pluck="gb")
		self.assertEqual(rows, [3.0])

	def test_an_api_error_is_raised_not_recorded_as_zero(self):
		response = MagicMock()
		response.json.return_value = {"errors": [{"message": "not authorized"}]}
		with (
			patch.object(usage.requests, "post", return_value=response),
			self.assertRaises(usage.AnalyticsError),
		):
			usage.record("2091-03-04")
		self.assertFalse(frappe.db.exists(usage.USAGE, f"{SITE}|2091-03-04"))

	def test_daily_fills_the_days_cloudflare_still_keeps(self):
		with (
			patch.object(usage, "record", return_value=1) as record,
			patch.object(frappe.db, "commit"),
		):
			usage.daily()
		days = [str(getdate(c.args[0])) for c in record.call_args_list]
		self.assertEqual(len(days), usage.BACKFILL_DAYS)
		self.assertEqual(days[-1], str(getdate(add_days(nowdate(), -1))))

	def test_statement_storage_adds_server_and_media_on_the_same_day(self):
		for day, gb in (("2091-03-01", 1.0), ("2091-03-02", 3.0)):
			frappe.get_doc(
				{"doctype": usage.USAGE, "name": f"{SITE}|{day}", "site": SITE, "date": day, "gb": gb}
			).insert(ignore_permissions=True)
		for day, mb in (("2091-03-01", 1024), ("2091-03-02", 2048)):
			u = frappe.get_doc(
				{"doctype": "Site Usage", "site": SITE, "database": mb, "public": 0, "private": 0}
			)
			u.db_insert()
			frappe.db.set_value("Site Usage", u.name, "creation", f"{day} 10:00:00", update_modified=False)
		s = statements.storage(SITE, getdate("2091-03-01"), getdate("2091-03-31"))
		self.assertEqual(s, {"avg_gb": 3.5, "peak_gb": 5.0, "media_avg_gb": 2.0})

	def test_a_run_records_its_heartbeat_and_a_failure_does_not(self):
		with (
			patch.object(usage, "record", return_value=1),
			patch.object(frappe.db, "commit"),
			patch.object(usage.heartbeat, "record_success") as beat,
		):
			usage.daily()
		beat.assert_called_once_with("media_meter")
		with (
			patch.object(usage, "record", side_effect=usage.AnalyticsError("no token")),
			patch.object(usage.heartbeat, "record_success") as beat,
			patch.object(frappe, "log_error") as logged,
		):
			usage.daily()
		beat.assert_not_called()
		self.assertEqual(logged.call_args.args[0], "R2 Media Meter Failed")
