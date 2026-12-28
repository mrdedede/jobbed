"""Strategy: read a paged listing whose records ship as an inline JSON array.

Ferchau's search page prints its offers into a script tag as an ``Offers``
array, 25 per page, and pages with an ``offset`` query parameter. No anchor
carries the offers and inline_json never reaches them: the records give a
``slug`` rather than a URL, and the array sits inside a larger object.

Only hosts listed in PAGED_HOSTS are read, because each one's paging
parameter is checked by hand. The array is read by its key, not by
inline_json's record finder, which cannot reach it (see inline_json).
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Dict, List, Optional
from urllib.parse import urljoin, urlparse

from job_scraper.fetching import fetch
from job_scraper.models import Job
from job_scraper.strategies.feed import _with_param

if TYPE_CHECKING:
    from job_scraper.board import Board

#: Safety stop, not a tuned value. Ferchau's 1,276 offers take 52 pages of 25.
MAX_PAGES = 200

#: host -> the query parameter that pages it.
PAGED_HOSTS: Dict[str, str] = {
    "touch.ferchau.com": "offset",
}

_OFFERS_KEY = '"Offers":'


def _offers(html: Optional[str]) -> Optional[List[dict]]:
    """The offers in one page's Offers array, or None when there is none."""
    if not html:
        return None

    start = html.find(_OFFERS_KEY)

    if start < 0:
        return None

    try:
        offers, _ = json.JSONDecoder().raw_decode(
            html[start + len(_OFFERS_KEY):].lstrip())
    except ValueError:
        return None

    if not isinstance(offers, list):
        return None

    return [o for o in offers if isinstance(o, dict) and o.get("id")
            and o.get("slug")]


async def scrape_inline_paged(board: "Board") -> List[Job]:
    """Read every page of a host's offers array, stopping at the first repeat.

    The stop is "a page adds no new ids", not "a page came back short": the
    server replays page one past the end of the list, which adds nothing, and
    a failed page reads as empty and ends the walk with what was already read.

    Args:
        board: Board to scrape.

    Returns:
        Jobs from the paged offers, or empty list if the host is not paged or
        its first page has no offers.
    """
    param = PAGED_HOSTS.get(urlparse(board.url).hostname or "")

    if not param:
        return []

    first = _offers(await board.get_html())

    if not first:
        return []

    step = len(first)
    found: Dict[str, Job] = {}

    for page in range(MAX_PAGES):
        if page == 0:
            offers = first
        else:
            body = await fetch(board.session,
                               _with_param(board.url, param, page * step))
            offers = _offers(body)

        fresh = [o for o in offers or [] if str(o["id"]) not in found]

        if not fresh:
            break

        for offer in fresh:
            title = (offer.get("title") or "").strip()

            if not title:
                continue

            found[str(offer["id"])] = Job(
                company=board.company_name,
                title=title,
                url=urljoin(board.url, offer["slug"]),
                place=(offer.get("locationCity") or "").strip() or None,
                via="inline_paged",
            )

    return list(found.values())
