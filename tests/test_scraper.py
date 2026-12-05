import json
import os
import random
import sqlite3
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

import scraper

FEEDS = json.loads((Path(__file__).parent / "fixtures" / "feeds.json").read_text())
NOW = datetime(2026, 12, 5, 9, 0, tzinfo=scraper.DARWIN_TZ)
PLANNING_TYPES = scraper.type_descriptions_from(FEEDS["planning_current"])


def key_of(notice, source="planning"):
    exhibition = notice["exhibition"]
    return scraper.notice_key(
        source,
        notice["applicationId"],
        scraper.parse_exhibition_date(exhibition["formattedStartDate"]),
        scraper.parse_exhibition_date(exhibition["formattedFinishDate"]),
    )


def by_number(notices):
    return {n["applicationNumber"]: n for n in notices}


class FakeFeeds:
    """Serves fixture data in place of the live endpoints.

    Like the real site, the current feeds give every notice a new random `id`
    on each request. Archive months return the archive fixture for November
    2026 and nothing for any other month. `fail` lists (source, year, month)
    to raise on.
    """

    def __init__(self, fail=()):
        self.fail = set(fail)
        self.calls = []

    def __call__(self, url, body=None):
        self.calls.append((url, body))
        for source, urls in scraper.SOURCES.items():
            if url == urls["current"]:
                feed = json.loads(json.dumps(FEEDS[f"{source}_current"]))
                for notice in feed["currentNotices"]:
                    notice["id"] = random.randrange(10**8, 2 * 10**9)
                return feed
            if url == urls["archive"]:
                key = (source, body["year"], body["month"])
                if key in self.fail:
                    raise OSError("simulated failure")
                return FEEDS[f"{source}_archive"] if (body["year"], body["month"]) == (2026, 11) else []
        raise AssertionError(f"unexpected url {url}")


class ParseNoticeTest(unittest.TestCase):
    def parse(self, notice, status="on_exhibition", source="planning"):
        return scraper.parse_notice(notice, source, status, PLANNING_TYPES)

    def test_current_notice_fields(self):
        row, parcels, _ = self.parse(by_number(FEEDS["planning_current"]["currentNotices"])["PA2026/0449"])
        self.assertEqual(row["application_number"], "PA2026/0449")
        self.assertEqual(row["application_type"], "S")
        self.assertEqual(row["application_type_description"], "Subdivision")
        self.assertEqual(row["address"], "205 ROSS HWY, ROSS, NT")
        self.assertEqual(row["on_notice_from"], "2026-12-04")
        self.assertEqual(row["on_notice_to"], "2026-12-18")
        self.assertEqual(row["consent_authority_formal"], "Development Consent Authority (Alice Springs Division)")
        self.assertTrue(row["info_url"].endswith("notices#/index?referenceNumber=PA2026/0449"))
        self.assertEqual(row["notice_key"], "planning:125502932:2026-12-04:2026-12-18")
        self.assertIsNone(row["archive_notice_id"])  # current-feed ids aren't stable
        self.assertEqual(parcels[0]["zone_description"], "Rural Residential")

    def test_variations_are_kept(self):
        row, _, _ = self.parse(by_number(FEEDS["planning_current"]["currentNotices"])["PA2026/0155"])
        self.assertEqual(row["variations"], "Car Parking")

    def test_remote_parcel_falls_back_to_land_description(self):
        row, _, _ = self.parse(by_number(FEEDS["planning_current"]["currentNotices"])["PA2026/0452"])
        self.assertEqual(row["address"], "N.T. Portion 01647, EAST ARNHEM, NT")

    def test_notice_without_parcels_is_kept_with_no_address(self):
        row, parcels, _ = self.parse(by_number(FEEDS["planning_current"]["currentNotices"])["PA2026/0310"])
        self.assertEqual(row["application_type"], "PS")
        self.assertIsNone(row["address"])
        self.assertEqual(parcels, [])

    def test_archived_notice_links_to_archive_page(self):
        row, _, _ = self.parse(by_number(FEEDS["planning_archive"])["PA2009/1301"], status="archived")
        self.assertEqual(row["info_url"], scraper.SOURCES["planning"]["archive_page"])

    def test_type_missing_from_feed_list_has_no_description(self):
        row, _, _ = self.parse(by_number(FEEDS["planning_archive"])["PA2009/0281"], status="archived")
        self.assertEqual(row["application_type"], "VE")
        self.assertIsNone(row["application_type_description"])

    def test_repeated_documents_are_counted_once(self):
        notice = json.loads(json.dumps(by_number(FEEDS["planning_archive"])["PA2010/0357"]))
        category, docs = next(iter(notice["documents"].items()))
        notice["documents"][category] = docs + docs + docs
        row, _, documents = self.parse(notice, status="archived")
        self.assertEqual(row["document_count"], len(documents))
        self.assertEqual(len({d["document_id"] for d in documents}), len(documents))

    def test_document_urls_are_repaired(self):
        _, _, documents = self.parse(by_number(FEEDS["planning_archive"])["PA2010/0357"], status="archived")
        self.assertTrue(documents)
        for document in documents:
            self.assertTrue(
                document["url"].startswith("https://www.ntlis.nt.gov.au/ilis/planningPopup/lta.dar.viewDocument/"),
                document["url"],
            )


class HelpersTest(unittest.TestCase):
    def test_parse_exhibition_date(self):
        self.assertEqual(scraper.parse_exhibition_date("Friday, 4 December 2026"), "2026-12-04")
        self.assertIsNone(scraper.parse_exhibition_date(" "))

    def test_months_between_crosses_year(self):
        self.assertEqual(
            list(scraper.months_between((2025, 11), (2026, 2))),
            [(2025, 11), (2025, 12), (2026, 1), (2026, 2)],
        )


class RunTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self.tmp.name, "data.sqlite")
        patches = [
            mock.patch.object(scraper, "ARCHIVE_START", (2026, 1)),
            mock.patch.object(scraper, "REQUEST_PAUSE_SECONDS", 0),
            mock.patch.dict(os.environ, {"MORPH_FULL_REFRESH": ""}),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.tmp.cleanup)

    def query(self, sql, *args):
        connection = sqlite3.connect(self.db)
        try:
            return connection.execute(sql, args).fetchall()
        finally:
            connection.close()

    def test_captures_every_source_and_type(self):
        self.assertEqual(scraper.run(fetch=FakeFeeds(), database=self.db, now=NOW), 0)
        counts = dict(((s, st), c) for s, st, c in self.query(
            "SELECT source, status, COUNT(*) FROM data GROUP BY 1, 2"))
        self.assertEqual(counts[("planning", "on_exhibition")], len(FEEDS["planning_current"]["currentNotices"]))
        self.assertEqual(counts[("planning", "archived")], len(FEEDS["planning_archive"]))
        self.assertEqual(counts[("pastoral", "archived")], len(FEEDS["pastoral_archive"]))
        types = {t for (t,) in self.query("SELECT DISTINCT application_type FROM data")}
        self.assertTrue({"D", "S", "PS", "VE", "PLC"} <= types)

    def test_one_application_exhibited_twice_gives_two_notices(self):
        scraper.run(fetch=FakeFeeds(), database=self.db, now=NOW)
        rows = self.query("SELECT notice_key FROM data WHERE application_number = 'PA2024/0002'")
        self.assertEqual(len(rows), 2)

    def test_child_tables_are_filled(self):
        scraper.run(fetch=FakeFeeds(), database=self.db, now=NOW)
        self.assertGreater(self.query("SELECT COUNT(*) FROM parcels")[0][0], 0)
        self.assertGreater(self.query("SELECT COUNT(*) FROM documents")[0][0], 0)
        mismatched = self.query(
            "SELECT COUNT(*) FROM data d WHERE document_count != "
            "(SELECT COUNT(*) FROM documents x WHERE x.notice_key = d.notice_key)")
        self.assertEqual(mismatched[0][0], 0)
        orphans = self.query("SELECT COUNT(*) FROM parcels WHERE notice_key NOT IN (SELECT notice_key FROM data)")
        self.assertEqual(orphans[0][0], 0)

    def test_rerun_does_not_duplicate_current_notices(self):
        scraper.run(fetch=FakeFeeds(), database=self.db, now=NOW)
        first = self.query("SELECT COUNT(*) FROM data")[0][0]
        scraper.run(fetch=FakeFeeds(), database=self.db, now=NOW)
        self.assertEqual(self.query("SELECT COUNT(*) FROM data")[0][0], first)
        on_exhibition = self.query("SELECT COUNT(*) FROM data WHERE status = 'on_exhibition'")[0][0]
        self.assertEqual(on_exhibition, len(FEEDS["planning_current"]["currentNotices"]))

    def test_archive_record_replaces_current_row_when_exhibition_ends(self):
        scraper.run(fetch=FakeFeeds(), database=self.db, now=NOW)
        ended = json.loads(json.dumps(FEEDS["planning_current"]["currentNotices"][0]))
        ended["id"] = 987654321
        shrunk = json.loads(json.dumps(FEEDS))
        shrunk["planning_current"]["currentNotices"] = shrunk["planning_current"]["currentNotices"][1:]
        shrunk["planning_archive"] = shrunk["planning_archive"] + [ended]
        with mock.patch.dict(FEEDS, shrunk):
            scraper.run(fetch=FakeFeeds(), database=self.db, now=NOW)
        rows = self.query(
            "SELECT status, archive_notice_id, first_seen FROM data WHERE application_id = ?", ended["applicationId"])
        self.assertEqual(rows, [("archived", 987654321, "2026-12-05")])

    def test_settled_months_are_not_fetched_again(self):
        scraper.run(fetch=FakeFeeds(), database=self.db, now=NOW)
        second = FakeFeeds()
        scraper.run(fetch=second, database=self.db, now=NOW)
        months = sorted({(b["year"], b["month"]) for _, b in second.calls if b})
        # Months ending within ARCHIVE_SETTLE_DAYS of NOW are fetched again.
        self.assertEqual(months, [(2026, 8), (2026, 9), (2026, 10), (2026, 11), (2026, 12)])

    def test_failed_month_is_reported_and_retried(self):
        failures = scraper.run(fetch=FakeFeeds(fail={("planning", 2026, 2)}), database=self.db, now=NOW)
        self.assertEqual(failures, 1)
        retry = FakeFeeds()
        scraper.run(fetch=retry, database=self.db, now=NOW)
        self.assertIn({"query": "byMonth", "year": 2026, "month": 2}, [b for _, b in retry.calls])

    def test_first_seen_is_kept_and_finished_exhibitions_are_archived(self):
        scraper.run(fetch=FakeFeeds(), database=self.db, now=NOW)
        later = NOW.replace(day=20)
        shrunk = json.loads(json.dumps(FEEDS))
        shrunk["planning_current"]["currentNotices"] = shrunk["planning_current"]["currentNotices"][1:]
        with mock.patch.dict(FEEDS, shrunk):
            scraper.run(fetch=FakeFeeds(), database=self.db, now=later)
        gone = key_of(FEEDS["planning_current"]["currentNotices"][0])
        status, info_url = self.query("SELECT status, info_url FROM data WHERE notice_key = ?", gone)[0]
        self.assertEqual(status, "archived")
        self.assertEqual(info_url, scraper.SOURCES["planning"]["archive_page"])
        first_seen, last_seen = self.query(
            "SELECT first_seen, last_seen FROM data WHERE notice_key = ?",
            key_of(FEEDS["planning_current"]["currentNotices"][1]),
        )[0]
        self.assertEqual((first_seen, last_seen), ("2026-12-05", "2026-12-20"))


if __name__ == "__main__":
    unittest.main()
