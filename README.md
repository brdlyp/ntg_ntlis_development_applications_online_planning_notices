# NT planning notices scraper

A [morph.io](https://morph.io) scraper for the Northern Territory Government's [Planning Proposals On Exhibition](https://www.ntlis.nt.gov.au/planning-notices-online/notices#/index) (Development Applications Online, NTLIS). It writes development applications in the [PlanningAlerts scraper format](https://www.planningalerts.org.au/how_to_write_a_scraper).

## How the site works

The notices page is a Vue single page app. The list, and the panel that slides out when you click "view proposal", are both rendered client side from a single JSON document:

```
GET https://www.ntlis.nt.gov.au/planning-notices-online/notices/json
```

That response holds every current notice in `currentNotices`, with parcels, zoning, exhibition dates, consent authority and document links. The scraper reads it directly, so it needs no headless browser.

The app bundle also references these endpoints, which the scraper does not use:

| Endpoint | Contents | Why not scraped |
| - | - | - |
| `/notices/archived/json` | Past notices | Only holds 69 records from 2019, so it looks abandoned |
| `/notices/pastoral/json` | Pastoral land clearing and non-pastoral use permits | Pastoral Land Act permits, not Planning Act development applications |
| `/notices/pastoral/archived/json` | Archived pastoral notices | As above |

## Output

The scraper writes a `data` table in `data.sqlite`, keyed on `council_reference`.

| Column | Source |
| - | - |
| `council_reference` | `applicationNumber`, e.g. `PA2026/0449` |
| `address` | First parcel with a street address, e.g. `205 ROSS HWY, ROSS, NT`. Remote parcels have no street address, so the land description and locality are used instead. |
| `description` | `purpose`, with any `variations` appended |
| `info_url` | `notices#/index?referenceNumber=<ref>`, which makes the app show only that application |
| `date_scraped` | Date the application was first seen, Darwin time. Not overwritten on later runs. |
| `on_notice_from`, `on_notice_to` | Exhibition start and finish dates |
| `application_type` | `D` development, `S` subdivision, `ED` exceptional development permit, `PS` planning scheme amendment, `CA` concurrent application |
| `consent_authority` | e.g. `Development Consent Authority (Darwin Division)` |
| `land_description` | Legal descriptions of every parcel, separated by `; ` |

Notices with no land parcel are skipped because PlanningAlerts requires an address. In practice these are Territory-wide planning scheme amendments.

## Known limitations

- `info_url` only resolves while the application is on exhibition. Afterwards the application drops out of the feed and the link shows an empty list. The site has no permanent per-application page.
- The feed has no lodgement date, so `date_received` is not set.
- Document links in the feed point at `https://localhost/planning-notices-online/...`, which is a bug on the site's side. The working path is `https://www.ntlis.nt.gov.au/ilis/planningPopup/lta.dar.viewDocument/<applicationId>?docId=<id>`. Documents are not scraped.

## morph.io configuration

These files matter, and none of them should be deleted:

- `platform` selects the `heroku-24` build image. Without it, morph.io builds on `cedar-14`.
- `runtime.txt` pins Python 3.12. morph.io copies only `requirements.txt`, `runtime.txt` and `Procfile` into the build step, so `.python-version` is never seen there. A missing `runtime.txt` is replaced with morph's default, `python-2.7.6`. The heroku-24 image's Python buildpack (v267) supports 3.10 to 3.13.
- `requirements.txt` is deliberately empty. A missing one is replaced with morph's Python 2 era default list.
- `.python-version` is only for local tooling such as pyenv, mise and uv.

## Running locally

```sh
python3 scraper.py           # writes ./data.sqlite
python3 -m unittest -v       # tests use a saved copy of the feed, no network
```
