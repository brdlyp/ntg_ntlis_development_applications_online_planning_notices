"""morph.io scraper for NT Government "Planning Proposals On Exhibition".

The public site (https://www.ntlis.nt.gov.au/planning-notices-online/notices)
is a Vue single page app. Every notice it shows, including the detail panel
that slides out when you click "view proposal", is rendered from one JSON
document fetched from NOTICES_JSON_URL. So this scraper reads that JSON
directly and needs no browser.

Output follows the PlanningAlerts scraper format
(https://www.planningalerts.org.au/how_to_write_a_scraper): a `data` table in
`data.sqlite`, keyed on `council_reference`.
"""

import json
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

BASE_URL = "https://www.ntlis.nt.gov.au/planning-notices-online"
NOTICES_JSON_URL = f"{BASE_URL}/notices/json"
# The SPA filters its list to one application when given this query string,
# which makes it the most specific link available. It only resolves while the
# notice is still on exhibition: afterwards the application drops out of the
# feed and the page shows an empty list.
INFO_URL_TEMPLATE = f"{BASE_URL}/notices#/index?referenceNumber={{reference}}"
STATE = "NT"
DATABASE = "data.sqlite"
USER_AGENT = "Mozilla/5.0 (compatible; planning-notices-scraper; +https://morph.io)"

# Darwin has no daylight saving, so a fixed offset is exact and avoids
# depending on tzdata being installed in the build image.
DARWIN_TZ = timezone(timedelta(hours=9, minutes=30))

COLUMNS = [
    "council_reference",
    "address",
    "description",
    "info_url",
    "date_scraped",
    "on_notice_from",
    "on_notice_to",
    "application_type",
    "consent_authority",
    "land_description",
]


def fetch_json(url, attempts=3, timeout=60):
    """GET a URL and decode it as JSON, retrying transient failures."""
    request = urllib.request.Request(
        url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"}
    )
    for attempt in range(1, attempts + 1):
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return json.load(response)
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as error:
            if attempt == attempts:
                raise
            print(f"Fetch failed ({error}), retrying in {5 * attempt}s", file=sys.stderr)
            time.sleep(5 * attempt)
    raise AssertionError("unreachable")


def clean(value):
    """Collapse whitespace; the feed pads fixed-width fields like 'HWY '."""
    if value is None:
        return ""
    return re.sub(r"\s+", " ", str(value)).strip()


def parse_exhibition_date(text):
    """Turn 'Friday, 4 December 2026' into '2026-12-04'. Returns None if blank."""
    text = clean(text)
    if not text:
        return None
    # Drop the weekday rather than parse it, so a mismatch can't fail the row.
    text = text.split(",", 1)[-1].strip()
    return datetime.strptime(text, "%d %B %Y").date().isoformat()


def has_street_address(parcel):
    return bool(clean(parcel.get("streetName")))


def format_parcel_address(parcel):
    """Build a geocodable address from one parcelDetails entry, or ''."""
    if has_street_address(parcel):
        number = clean(parcel.get("streetNumber"))
        # The feed uses 0 for "no street number".
        if number == "0":
            number = ""
        street = " ".join(
            p for p in (number, clean(parcel.get("streetName")), clean(parcel.get("streetType"))) if p
        )
    else:
        # Remote and rural parcels come through as streetNumber 0 with a blank
        # streetName. Fall back to the property name or legal description so
        # the record still carries a location alongside the locality.
        street = clean(parcel.get("propertyName")) or clean(parcel.get("landDescription"))
    suburb = clean(parcel.get("suburb"))
    parts = [p for p in (street, suburb) if p]
    if not parts:
        return ""
    return ", ".join(parts + [STATE])


def build_description(notice):
    description = clean(notice.get("purpose"))
    variations = [clean(v) for v in notice.get("variations") or [] if clean(v)]
    if variations:
        description += f" (variations sought: {', '.join(variations)})"
    return description


def notice_to_record(notice, today):
    """Map one entry of `currentNotices` to a PlanningAlerts record.

    Returns None for notices with no land parcel, which in practice are
    planning scheme amendments covering no single site. PlanningAlerts
    requires an address, so those cannot be represented.
    """
    parcels = notice.get("parcelDetails") or []
    # PlanningAlerts geocodes a single address. Prefer the first parcel with a
    # real street address, keeping the feed's order otherwise.
    ordered = sorted(parcels, key=lambda p: not has_street_address(p))
    addresses = [a for a in (format_parcel_address(p) for p in ordered) if a]
    if not addresses:
        return None

    reference = clean(notice["applicationNumber"])
    exhibition = notice.get("exhibition") or {}
    consent_authority = notice.get("consentAuthority") or {}
    return {
        "council_reference": reference,
        "address": addresses[0],
        "description": build_description(notice),
        "info_url": INFO_URL_TEMPLATE.format(reference=reference),
        "date_scraped": today,
        "on_notice_from": parse_exhibition_date(exhibition.get("formattedStartDate")),
        "on_notice_to": parse_exhibition_date(exhibition.get("formattedFinishDate")),
        "application_type": clean(notice.get("applicationType")),
        "consent_authority": clean(consent_authority.get("consentAuthorityFormal"))
        or clean(consent_authority.get("consentAuthority")),
        "land_description": "; ".join(
            clean(p.get("landDescription")) for p in parcels if clean(p.get("landDescription"))
        ),
    }


def open_database(path=DATABASE):
    connection = sqlite3.connect(path)
    column_sql = ", ".join(
        f"{c} TEXT PRIMARY KEY" if c == "council_reference" else f"{c} TEXT" for c in COLUMNS
    )
    connection.execute(f"CREATE TABLE IF NOT EXISTS data ({column_sql})")
    return connection


def save_record(connection, record):
    """Insert a record, or refresh it while keeping its first date_scraped.

    Keeping date_scraped stable means it records when the application was
    first seen, which is what PlanningAlerts treats it as.
    """
    columns = ", ".join(COLUMNS)
    placeholders = ", ".join(f":{c}" for c in COLUMNS)
    updates = ", ".join(
        f"{c} = excluded.{c}" for c in COLUMNS if c not in ("council_reference", "date_scraped")
    )
    connection.execute(
        f"INSERT INTO data ({columns}) VALUES ({placeholders}) "
        f"ON CONFLICT(council_reference) DO UPDATE SET {updates}",
        record,
    )


def run():
    feed = fetch_json(NOTICES_JSON_URL)
    if "currentNotices" not in feed:
        raise RuntimeError(f"Unexpected feed shape, keys: {sorted(feed)}")
    notices = feed["currentNotices"]
    today = datetime.now(DARWIN_TZ).date().isoformat()

    connection = open_database()
    saved = skipped = 0
    with connection:
        for notice in notices:
            record = notice_to_record(notice, today)
            if record is None:
                skipped += 1
                print(f"Skipping {notice.get('applicationNumber')}: no land parcel / address")
                continue
            save_record(connection, record)
            saved += 1
            print(f"Saved {record['council_reference']}: {record['address']}")
    connection.close()
    print(f"{len(notices)} notices on exhibition, {saved} saved, {skipped} skipped")


if __name__ == "__main__":
    run()
