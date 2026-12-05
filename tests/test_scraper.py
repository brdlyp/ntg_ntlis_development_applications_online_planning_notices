import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

import scraper

FIXTURE = Path(__file__).parent / "fixtures" / "notices.json"


def load_notices():
    return {n["applicationNumber"]: n for n in json.loads(FIXTURE.read_text())["currentNotices"]}


class NoticeToRecordTest(unittest.TestCase):
    def setUp(self):
        self.notices = load_notices()

    def record(self, reference):
        return scraper.notice_to_record(self.notices[reference], "2026-12-05")

    def test_single_parcel_maps_planningalerts_fields(self):
        record = self.record("PA2026/0449")
        self.assertEqual(record["council_reference"], "PA2026/0449")
        self.assertEqual(record["address"], "205 ROSS HWY, ROSS, NT")
        self.assertEqual(record["description"], "Subdivision to create 2 lots")
        self.assertEqual(
            record["info_url"],
            "https://www.ntlis.nt.gov.au/planning-notices-online/notices#/index?referenceNumber=PA2026/0449",
        )
        self.assertEqual(record["date_scraped"], "2026-12-05")
        self.assertEqual(record["on_notice_from"], "2026-12-04")
        self.assertEqual(record["on_notice_to"], "2026-12-18")
        self.assertEqual(record["application_type"], "S")
        self.assertEqual(record["consent_authority"], "Development Consent Authority (Alice Springs Division)")

    def test_variations_are_appended_to_description(self):
        record = self.record("PA2026/0155")
        self.assertEqual(
            record["description"],
            "Change of use from office to medical clinic (Dental) (variations sought: Car Parking)",
        )

    def test_multiple_parcels_use_first_address_and_list_all_land(self):
        record = self.record("PA2026/0445")
        self.assertEqual(record["address"], "8837 STUART HWY, EMUNGALAN, NT")
        self.assertEqual(record["land_description"].count(";"), 1)

    def test_parcel_without_street_falls_back_to_land_description(self):
        # Remote parcels arrive as streetNumber 0 and a blank streetName.
        record = self.record("PA2026/0452")
        self.assertEqual(record["address"], "N.T. Portion 01647, EAST ARNHEM, NT")

    def test_notice_without_parcels_is_skipped(self):
        self.assertIsNone(self.record("PA2026/0310"))


class ParseExhibitionDateTest(unittest.TestCase):
    def test_parses_long_form(self):
        self.assertEqual(scraper.parse_exhibition_date("Friday, 4 December 2026"), "2026-12-04")

    def test_blank_is_none(self):
        self.assertIsNone(scraper.parse_exhibition_date(None))
        self.assertIsNone(scraper.parse_exhibition_date("  "))


class SaveRecordTest(unittest.TestCase):
    def test_upsert_keeps_first_date_scraped_and_refreshes_other_fields(self):
        notice = load_notices()["PA2026/0449"]
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "data.sqlite")
            connection = scraper.open_database(path)
            scraper.save_record(connection, scraper.notice_to_record(notice, "2026-12-01"))
            later = scraper.notice_to_record(notice, "2026-12-05")
            later["description"] = "Amended"
            scraper.save_record(connection, later)
            connection.commit()
            rows = connection.execute("SELECT date_scraped, description FROM data").fetchall()
            connection.close()
        self.assertEqual(rows, [("2026-12-01", "Amended")])

    def test_table_has_planningalerts_columns(self):
        with tempfile.TemporaryDirectory() as tmp:
            connection = scraper.open_database(os.path.join(tmp, "data.sqlite"))
            columns = [row[1] for row in connection.execute("PRAGMA table_info(data)")]
            connection.close()
        for required in ("council_reference", "address", "description", "info_url", "date_scraped"):
            self.assertIn(required, columns)


if __name__ == "__main__":
    unittest.main()
