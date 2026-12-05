"""morph.io scraper for NT Government planning and pastoral notices.

Source: Development Applications Online (NTLIS),
https://www.ntlis.nt.gov.au/planning-notices-online/notices

The site is a Vue single page app. Everything it shows, including the panel
that slides out on "view proposal", comes from four JSON endpoints that the
app calls itself:

    GET  notices/json                    planning notices on exhibition
    POST notices/archived/json           planning notices previously on exhibition
    GET  notices/pastoral/json           pastoral notices on exhibition
    POST notices/pastoral/archived/json  pastoral notices previously on exhibition

The archive endpoints take {"query": "byMonth", "year": 2026, "month": 2}
(month is a number) and return every notice whose exhibition overlapped that
month. A notice on exhibition right now is only in the current feed; once its
exhibition ends it appears in the archive for each month it spanned.

All four return the same notice shape, so one parser handles them. This
scraper keeps every notice, of every application type, one row per
exhibition. See notice_key() for why the feed's own `id` can't be the key.
"""

import json
import os
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta, timezone

BASE_URL = "https://www.ntlis.nt.gov.au/planning-notices-online"
DOCUMENT_BASE_URL = "https://www.ntlis.nt.gov.au/ilis/planningPopup/"
USER_AGENT = "Mozilla/5.0 (compatible; planning-notices-scraper; +https://morph.io)"
DATABASE = "data.sqlite"
STATE = "NT"

SOURCES = {
    "planning": {
        "current": f"{BASE_URL}/notices/json",
        "archive": f"{BASE_URL}/notices/archived/json",
        "current_page": f"{BASE_URL}/notices#/index",
        "archive_page": f"{BASE_URL}/notices#/archived",
    },
    "pastoral": {
        "current": f"{BASE_URL}/notices/pastoral/json",
        "archive": f"{BASE_URL}/notices/pastoral/archived/json",
        "current_page": f"{BASE_URL}/notices#/pastoral",
        "archive_page": f"{BASE_URL}/notices#/pastoral-archived",
    },
}

# The site's year menu starts at 2010, but the server answers for earlier
# years too. The oldest notices found are from 1995; 1990 leaves a margin.
ARCHIVE_START = (1990, 1)
# A notice joins the archive months it spanned only once its exhibition ends,
# so recent months keep gaining notices for a while. Months that ended less
# than this long ago are fetched again on every run.
ARCHIVE_SETTLE_DAYS = 120
REQUEST_PAUSE_SECONDS = 0.5

# Darwin has no daylight saving, so a fixed offset is exact and avoids
# depending on tzdata being installed in the build image.
DARWIN_TZ = timezone(timedelta(hours=9, minutes=30))

# Types found in the archive that the feeds' own appTypes lists leave out.
# The site doesn't say what they stand for.
EXTRA_TYPE_DESCRIPTIONS = {"AL": None, "CC": None, "V": None, "VE": None}

NOTICE_COLUMNS = [
    "notice_key", "archive_notice_id", "application_number", "application_id", "draft_id",
    "source", "status", "application_type", "application_type_description",
    "description", "variations", "assessment_category", "address", "suburbs",
    "land_description", "consent_authority", "consent_authority_formal",
    "applicants", "on_notice_from", "on_notice_to", "info_url",
    "parcel_overlays", "regional_land_use_plans", "sub_regional_land_use_plans",
    "area_plans", "proposed_zones", "document_count", "first_seen",
    "last_seen", "raw_json",
]
PARCEL_COLUMNS = [
    "notice_key", "seq", "par_id", "land_description", "property_name",
    "street_number", "street_name", "street_type", "suburb", "address",
    "zone_code", "zone_description", "region", "overlays",
]
DOCUMENT_COLUMNS = [
    "notice_key", "document_id", "application_id", "category", "name",
    "status", "url",
]
ARCHIVE_MONTH_COLUMNS = ["source", "year", "month", "notice_count", "fetched_at", "settled"]

SCHEMA = """
CREATE TABLE IF NOT EXISTS data (
    notice_key TEXT PRIMARY KEY, archive_notice_id INTEGER, application_number TEXT,
    application_id INTEGER,
    draft_id INTEGER, source TEXT, status TEXT, application_type TEXT,
    application_type_description TEXT, description TEXT, variations TEXT,
    assessment_category TEXT, address TEXT, suburbs TEXT, land_description TEXT,
    consent_authority TEXT, consent_authority_formal TEXT, applicants TEXT,
    on_notice_from TEXT, on_notice_to TEXT, info_url TEXT, parcel_overlays TEXT,
    regional_land_use_plans TEXT, sub_regional_land_use_plans TEXT, area_plans TEXT,
    proposed_zones TEXT, document_count INTEGER, first_seen TEXT, last_seen TEXT,
    raw_json TEXT
);
CREATE INDEX IF NOT EXISTS data_application_number ON data (application_number);
CREATE TABLE IF NOT EXISTS parcels (
    notice_key TEXT, seq INTEGER, par_id INTEGER, land_description TEXT,
    property_name TEXT, street_number TEXT, street_name TEXT, street_type TEXT,
    suburb TEXT, address TEXT, zone_code TEXT, zone_description TEXT, region INTEGER,
    overlays TEXT, PRIMARY KEY (notice_key, seq)
);
CREATE TABLE IF NOT EXISTS documents (
    notice_key TEXT, document_id INTEGER, application_id INTEGER, category TEXT,
    name TEXT, status TEXT, url TEXT, PRIMARY KEY (notice_key, document_id)
);
CREATE TABLE IF NOT EXISTS archive_months (
    source TEXT, year INTEGER, month INTEGER, notice_count INTEGER,
    fetched_at TEXT, settled INTEGER, PRIMARY KEY (source, year, month)
);
"""


# --- HTTP -------------------------------------------------------------------

def http_json(url, body=None, attempts=3, timeout=120):
    """GET (or POST a JSON body to) a URL and decode the JSON response."""
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode()
    request = urllib.request.Request(url, data=data, headers=headers)
    for attempt in range(1, attempts + 1):
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return json.load(response)
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as error:
            if attempt == attempts:
                raise
            print(f"  {url} failed ({error}), retrying", file=sys.stderr)
            time.sleep(5 * attempt)
    raise AssertionError("unreachable")


# --- Parsing ----------------------------------------------------------------

def clean(value):
    """Collapse whitespace; the feed pads fixed-width fields like 'HWY '."""
    if value is None:
        return ""
    return re.sub(r"\s+", " ", str(value)).strip()


def join(values, separator="; "):
    return separator.join(v for v in (clean(x) for x in values or []) if v) or None


def parse_exhibition_date(text):
    """Turn 'Friday, 4 December 2026' into '2026-12-04'. Returns None if blank."""
    text = clean(text)
    if not text:
        return None
    # Drop the weekday rather than parse it, so a mismatch can't fail the row.
    return datetime.strptime(text.split(",", 1)[-1].strip(), "%d %B %Y").date().isoformat()


def has_street_address(parcel):
    return bool(clean(parcel.get("streetName")))


def format_parcel_address(parcel):
    """Build a geocodable address from one parcelDetails entry, or ''."""
    if has_street_address(parcel):
        number = clean(parcel.get("streetNumber"))
        if number == "0":  # the feed's "no street number"
            number = ""
        street = " ".join(
            p for p in (number, clean(parcel.get("streetName")), clean(parcel.get("streetType"))) if p
        )
    else:
        # Remote and rural parcels come through as streetNumber 0 with a blank
        # streetName. Fall back to the property name or legal description.
        street = clean(parcel.get("propertyName")) or clean(parcel.get("landDescription"))
    parts = [p for p in (street, clean(parcel.get("suburb"))) if p]
    return ", ".join(parts + [STATE]) if parts else ""


def fix_document_url(url):
    """The feed's document links point at https://localhost/...; repair them."""
    if not url:
        return None
    return re.sub(r"^https?://[^/]+/planning-notices-online/planningPopup/", DOCUMENT_BASE_URL, url)


def info_url(source, status, application_number):
    pages = SOURCES[source]
    if status == "on_exhibition":
        # Filters the app to this one application, but only while it is on
        # exhibition. The archive views have no equivalent deep link.
        return f"{pages['current_page']}?referenceNumber={application_number}"
    return pages["archive_page"]


def parse_parcel(notice_key, seq, parcel):
    return {
        "notice_key": notice_key,
        "seq": seq,
        "par_id": parcel.get("parId"),
        "land_description": clean(parcel.get("landDescription")) or None,
        "property_name": clean(parcel.get("propertyName")) or None,
        "street_number": clean(parcel.get("streetNumber")) or None,
        "street_name": clean(parcel.get("streetName")) or None,
        "street_type": clean(parcel.get("streetType")) or None,
        "suburb": clean(parcel.get("suburb")) or None,
        "address": format_parcel_address(parcel) or None,
        "zone_code": clean(parcel.get("townPlanZoneCode")) or None,
        "zone_description": clean(parcel.get("townPlanZoneDescription")) or None,
        "region": parcel.get("region"),
        "overlays": join(o.get("type") for o in parcel.get("parcelOverlays") or []),
    }


def parse_document(notice_key, document):
    return {
        "notice_key": notice_key,
        "document_id": document.get("id"),
        "application_id": document.get("proposalId"),
        "category": clean(document.get("category")) or None,
        "name": clean(document.get("name")) or None,
        "status": clean(document.get("status")) or None,
        "url": fix_document_url(document.get("url")),
    }


def notice_key(source, application_id, on_notice_from, on_notice_to):
    """Identify one exhibition of one application.

    The feed's `id` can't be used: the current feeds generate a new one on
    every request, and only the archive's ids are stable. `applicationId`
    is stable in both, but one application can be exhibited more than once,
    and an exhibition that is extended appears in the archive twice with the
    same start and different finish dates. So the key is the application
    plus the exhibition period, which also matches a current notice to its
    archive record once its exhibition ends.
    """
    return f"{source}:{application_id}:{on_notice_from}:{on_notice_to}"


def parse_notice(notice, source, status, type_descriptions):
    """Split one feed notice into (data row, parcel rows, document rows)."""
    parcels = notice.get("parcelDetails") or []
    # Prefer the first parcel with a real street address for `address`.
    ordered = sorted(parcels, key=lambda p: not has_street_address(p))
    addresses = [a for a in (format_parcel_address(p) for p in ordered) if a]
    exhibition = notice.get("exhibition") or {}
    authority = notice.get("consentAuthority") or {}
    documents = [d for docs in (notice.get("documents") or {}).values() for d in docs or []]
    application_number = clean(notice.get("applicationNumber"))
    application_type = clean(notice.get("applicationType"))
    on_notice_from = parse_exhibition_date(exhibition.get("formattedStartDate"))
    on_notice_to = parse_exhibition_date(exhibition.get("formattedFinishDate"))
    key = notice_key(source, notice.get("applicationId"), on_notice_from, on_notice_to)

    row = {
        "notice_key": key,
        # Only archive ids are stable; current-feed ids change per request.
        "archive_notice_id": notice.get("id") if status == "archived" else None,
        "application_number": application_number,
        "application_id": notice.get("applicationId"),
        "draft_id": notice.get("draftId"),
        "source": source,
        "status": status,
        "application_type": application_type,
        "application_type_description": type_descriptions.get(application_type),
        "description": clean(notice.get("purpose")),
        "variations": join(notice.get("variations"), ", "),
        "assessment_category": clean(notice.get("assessmentCategory")) or None,
        "address": addresses[0] if addresses else None,
        "suburbs": join(dict.fromkeys(clean(p.get("suburb")) for p in parcels)),
        "land_description": join(p.get("landDescription") for p in parcels),
        "consent_authority": clean(authority.get("consentAuthority")) or None,
        "consent_authority_formal": clean(authority.get("consentAuthorityFormal")) or None,
        "applicants": join(a.get("name") for a in notice.get("applicants") or []),
        "on_notice_from": on_notice_from,
        "on_notice_to": on_notice_to,
        "info_url": info_url(source, status, application_number),
        "parcel_overlays": join(notice.get("parcelOverlays")),
        "regional_land_use_plans": join(notice.get("regionalLandUsePlans")),
        "sub_regional_land_use_plans": join(notice.get("subRegionalLandUsePlans")),
        "area_plans": join(notice.get("areaPlans")),
        "proposed_zones": json.dumps(notice["proposedZones"]) if notice.get("proposedZones") else None,
        "document_count": None,  # set below, after de-duplication
        "raw_json": json.dumps(notice, sort_keys=True),
    }
    parcel_rows = [parse_parcel(key, seq, p) for seq, p in enumerate(parcels)]
    # The feed often repeats a document several times within its category,
    # identical down to the id (about 45,000 entries for 8,800 documents
    # across the archive), so keep one row per document id.
    document_rows = list({d["document_id"]: d for d in (parse_document(key, d) for d in documents)}.values())
    row["document_count"] = len(document_rows)
    return row, parcel_rows, document_rows


# --- Storage ----------------------------------------------------------------

def open_database(path=DATABASE):
    connection = sqlite3.connect(path)
    connection.executescript(SCHEMA)
    return connection


def upsert(connection, table, columns, rows, key, keep=()):
    """Insert rows, or update them in place, leaving `keep` columns untouched."""
    if not rows:
        return
    updates = ", ".join(f"{c} = excluded.{c}" for c in columns if c not in key and c not in keep)
    connection.executemany(
        f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({', '.join(':' + c for c in columns)}) "
        f"ON CONFLICT({', '.join(key)}) DO UPDATE SET {updates}",
        rows,
    )


def save_notices(connection, notices, source, status, type_descriptions, today):
    """Save a batch of feed notices. Returns the set of notice keys saved."""
    saved = set()
    for notice in notices:
        row, parcels, documents = parse_notice(notice, source, status, type_descriptions)
        row["first_seen"] = row["last_seen"] = today
        # first_seen records when this scraper first saw the notice.
        upsert(connection, "data", NOTICE_COLUMNS, [row], ["notice_key"], keep=["first_seen"])
        connection.execute("DELETE FROM parcels WHERE notice_key = ?", (row["notice_key"],))
        connection.execute("DELETE FROM documents WHERE notice_key = ?", (row["notice_key"],))
        upsert(connection, "parcels", PARCEL_COLUMNS, parcels, ["notice_key", "seq"])
        upsert(connection, "documents", DOCUMENT_COLUMNS, documents, ["notice_key", "document_id"])
        saved.add(row["notice_key"])
    return saved


# --- Archive months ---------------------------------------------------------

def months_between(start, end):
    year, month = start
    while (year, month) <= end:
        yield year, month
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)


def month_end(year, month):
    first_of_next = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)
    return first_of_next - timedelta(days=1)


def months_to_fetch(connection, source, today, full_refresh=False):
    """Archive months not yet fetched after they settled, oldest first."""
    settled = set()
    if not full_refresh:
        settled = set(
            connection.execute(
                "SELECT year, month FROM archive_months WHERE source = ? AND settled = 1", (source,)
            )
        )
    return [ym for ym in months_between(ARCHIVE_START, (today.year, today.month)) if ym not in settled]


# --- Run --------------------------------------------------------------------

def type_descriptions_from(feed):
    descriptions = dict(EXTRA_TYPE_DESCRIPTIONS)
    for t in feed.get("appTypes") or []:
        descriptions[clean(t.get("type"))] = clean(t.get("description")) or None
    return descriptions


def scrape_archive(connection, source, fetch, now, types, full_refresh):
    """Fetch every unsettled archive month. Returns the number that failed."""
    urls = SOURCES[source]
    months = months_to_fetch(connection, source, now.date(), full_refresh)
    print(f"{source}: fetching {len(months)} archive month(s)")
    failures = 0
    for year, month in months:
        try:
            notices = fetch(urls["archive"], {"query": "byMonth", "year": year, "month": month})
        except Exception as error:  # keep going; the month stays unsettled and is retried
            failures += 1
            print(f"{source}: archive {year}-{month:02} failed: {error}", file=sys.stderr)
            continue
        settled = (now.date() - month_end(year, month)).days > ARCHIVE_SETTLE_DAYS
        with connection:
            save_notices(connection, notices, source, "archived", types, now.date().isoformat())
            upsert(
                connection, "archive_months", ARCHIVE_MONTH_COLUMNS,
                [{"source": source, "year": year, "month": month, "notice_count": len(notices),
                  "fetched_at": now.isoformat(timespec="seconds"), "settled": int(settled)}],
                ["source", "year", "month"],
            )
        if notices:
            print(f"{source}: archive {year}-{month:02}: {len(notices)} notices")
        time.sleep(REQUEST_PAUSE_SECONDS)
    return failures


def scrape_source(connection, source, fetch, now, full_refresh=False):
    urls = SOURCES[source]
    feed = fetch(urls["current"])
    if "currentNotices" not in feed:
        raise RuntimeError(f"{source}: unexpected feed shape, keys {sorted(feed)}")
    types = type_descriptions_from(feed)
    with connection:
        current_keys = save_notices(
            connection, feed["currentNotices"], source, "on_exhibition", types, now.date().isoformat()
        )
    print(f"{source}: {len(current_keys)} notices on exhibition")

    failures = scrape_archive(connection, source, fetch, now, types, full_refresh)

    # Anything listed as on exhibition before, but not now, has finished.
    with connection:
        placeholders = ", ".join("?" for _ in current_keys) or "NULL"
        connection.execute(
            f"UPDATE data SET status = 'archived', info_url = ? WHERE source = ? "
            f"AND status = 'on_exhibition' AND notice_key NOT IN ({placeholders})",
            [urls["archive_page"], source, *current_keys],
        )
    return failures


def run(fetch=http_json, database=DATABASE, now=None):
    now = now or datetime.now(DARWIN_TZ)
    full_refresh = os.environ.get("MORPH_FULL_REFRESH", "").lower() in ("1", "true", "yes")
    connection = open_database(database)
    failures = 0
    try:
        for source in SOURCES:
            failures += scrape_source(connection, source, fetch, now, full_refresh)
        for source, status, count in connection.execute(
            "SELECT source, status, COUNT(*) FROM data GROUP BY source, status ORDER BY 1, 2"
        ):
            print(f"total {source} {status}: {count}")
    finally:
        connection.close()
    if failures:
        print(f"{failures} archive month(s) failed and will be retried next run", file=sys.stderr)
    return failures


if __name__ == "__main__":
    run()
