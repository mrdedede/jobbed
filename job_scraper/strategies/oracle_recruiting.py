"""Strategy: read an Oracle Fusion candidate site through its recruiting REST API.

Oracle's hosted career sites (Hexaware, among others) render the list in the
browser from ``recruitingCEJobRequisitions``. The board page names the
tenant's REST host and the site number is in the board URL, so no browser is
needed. The list is read by offset, 100 per page.

Two things were verified against the live tenant and must not change:

* ``expand=`` is required. Without it the endpoint answers HTTP 200 with zero
  records and the total still set, so an empty list here means a broken query,
  not an empty board.
* The response's own ``offset`` field always reads 0, so the walk stops on the
  reported total and on "no new ids", never on the response's offset.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Dict, List, Optional

from job_scraper.fetching import fetch_json
from job_scraper.models import Job

if TYPE_CHECKING:
    from job_scraper.board import Board

REST_PATH = "/hcmRestApi/resources/latest/recruitingCEJobRequisitions"

#: What the site itself asks for; the endpoint answers in its own media type.
ACCEPT = "application/vnd.oracle.adf.resourcecollection+json, application/json"

#: The expand list the site itself sends. Removing any part is not tested;
#: removing all of it empties the response.
EXPAND = (
    "onlyData=true&expand=requisitionList.workLocation,"
    "requisitionList.otherWorkLocations,requisitionList.secondaryLocations,"
    "flexFieldsFacet.values,requisitionList.requisitionFlexFields"
)

#: The server honours 100 per page (3 requests for 219 postings, against 9 at 25).
PAGE = 100

#: Safety stop: 5,000 postings. Not a tuned value.
MAX_PAGES = 50

_REST_HOST = re.compile(r"https://([a-z0-9-]+\.fa\.ocs\.oraclecloud\.com)")
_SITE = re.compile(r"/sites/([A-Za-z0-9_]+)")


def _endpoint(host: str, site: str, offset: int) -> str:
    finder = (f"findReqs;siteNumber={site},limit={PAGE},"
              f"sortBy=POSTING_DATES_DESC,offset={offset}")

    return f"https://{host}{REST_PATH}?{EXPAND}&finder={finder}"


async def scrape_oracle_recruiting(board: "Board") -> List[Job]:
    """Read every requisition of an Oracle Fusion candidate site.

    Args:
        board: Board to scrape. Its page must name the tenant's
            ``*.fa.ocs.oraclecloud.com`` host, and its URL must carry the
            site number (``/sites/CX_1/``).

    Returns:
        Jobs read from the site, or empty list if the page is not an Oracle
        candidate site or the first page has no records.
    """
    html = await board.get_html()
    host_match = _REST_HOST.search(html or "")
    site_match = _SITE.search(board.url or "")

    if not host_match or not site_match:
        return []

    host, site = host_match.group(1), site_match.group(1)
    found: Dict[str, Job] = {}
    total: Optional[int] = None

    for page in range(MAX_PAGES):
        body = await fetch_json(
            board.session,
            _endpoint(host, site, page * PAGE),
            headers={"Accept": ACCEPT},
        )

        item = _first_item(body)

        if item is None:
            break

        total = item.get("TotalJobsCount", total)
        records = item.get("requisitionList") or []
        fresh = [r for r in records if str(r.get("Id", "")) not in found]

        if not fresh:
            break

        for record in fresh:
            job = _job(board, host, site, record)

            if job is not None:
                found[str(record["Id"])] = job

        if isinstance(total, int) and len(found) >= total:
            break

    return list(found.values())


def _first_item(body: object) -> Optional[dict]:
    """The one wrapper item a page carries, or None when the body has none."""
    if not isinstance(body, dict):
        return None

    items = body.get("items")

    if not isinstance(items, list) or not items or not isinstance(items[0], dict):
        return None

    return items[0]


def _job(board: "Board", host: str, site: str, record: dict) -> Optional[Job]:
    """One requisition as a Job, or None when it has no title or id."""
    title = (record.get("Title") or "").strip()
    job_id = record.get("Id")

    if not title or job_id is None:
        return None

    # The Oracle host serves the posting itself over plain HTTP, which is what
    # the detail stage reads. The public hash-route URL serves only the shell.
    url = f"https://{host}/hcmUI/CandidateExperience/en/sites/{site}/job/{job_id}"

    return Job(
        company=board.company_name,
        title=title,
        url=url,
        place=(record.get("PrimaryLocation") or "").strip() or None,
        via="oracle_recruiting",
    )
