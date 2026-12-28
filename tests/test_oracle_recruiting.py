"""Oracle Fusion candidate sites read through recruitingCEJobRequisitions."""

from __future__ import annotations

import json
import re

import httpx
import pytest

from job_scraper.board import Board
from job_scraper.strategies.oracle_recruiting import (
    PAGE,
    scrape_oracle_recruiting,
)

pytestmark = pytest.mark.anyio

HOST = "fa-etqo-saasfaprod1.fa.ocs.oraclecloud.com"
BOARD = "https://jobs.example.com/#en/sites/CX_1/jobs"
BOARD_HTML = (
    "<html><head><script src='https://" + HOST + "/hcmUI/CandidateExperience/"
    "en/sites/CX_1/jobs'></script></head><body></body></html>"
)


def requisition(n: int) -> dict:
    return {"Id": str(700000 + n), "Title": f"Engineer {n}",
            "PrimaryLocation": "Munich"}


def page_body(total: int, offset: int) -> str:
    """One response: the wrapper item carries the page's records and the total."""
    records = [requisition(n) for n in range(offset, min(offset + PAGE, total))]

    return json.dumps({
        "items": [{"TotalJobsCount": total, "requisitionList": records}],
        "offset": 0, "limit": 200, "hasMore": False, "count": 1,
    })


class Tenant(httpx.AsyncClient):
    """An Oracle candidate site of `total` requisitions.

    The board page names the REST host. The REST endpoint serves PAGE records
    per offset, and an offset past the end returns an empty page.
    """

    def __init__(self, total: int, board_html: str = BOARD_HTML,
                 broken_offset: int | None = None,
                 drop_expand: bool = False):
        self.total = total
        self.board_html = board_html
        self.broken_offset = broken_offset
        self.drop_expand = drop_expand
        self.requested: list[str] = []
        super().__init__(transport=httpx.MockTransport(self._answer),
                         follow_redirects=True)

    def _answer(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        self.requested.append(url)

        if "hcmRestApi" not in url:
            return httpx.Response(200, content=self.board_html.encode(),
                                  headers={"Content-Type": "text/html"})

        offset = int(re.search(r"offset=(\d+)", url).group(1))

        if offset == self.broken_offset:
            return httpx.Response(500, content=b"")

        if self.drop_expand or "expand=" not in url:
            # The real failure mode: 200 with an empty list and the total intact.
            body = json.dumps({"items": [{"TotalJobsCount": self.total,
                                          "requisitionList": []}]})
        else:
            body = page_body(self.total, offset)

        return httpx.Response(200, content=body.encode(),
                              headers={"Content-Type": "application/json"})

    def rest_requests(self) -> list[str]:
        return [u for u in self.requested if "hcmRestApi" in u]


def board(tenant: Tenant, url: str = BOARD) -> Board:
    return Board("hexaware", url, session=tenant)


async def test_walks_every_page_and_stops_at_the_total():
    """230 requisitions at 100 a page is three requests, not a fourth to find nothing."""
    tenant = Tenant(total=230)

    jobs = await scrape_oracle_recruiting(board(tenant))

    assert len(jobs) == 230
    assert len({job.url for job in jobs}) == 230
    offsets = [int(re.search(r"offset=(\d+)", u).group(1))
               for u in tenant.rest_requests()]
    assert offsets == [0, 100, 200]


async def test_request_carries_the_site_number_from_the_board_url_and_expand():
    tenant = Tenant(total=5)

    await scrape_oracle_recruiting(board(tenant))

    first = tenant.rest_requests()[0]
    assert "finder=findReqs;siteNumber=CX_1,limit=100," in first
    assert "sortBy=POSTING_DATES_DESC,offset=0" in first
    assert "expand=requisitionList.workLocation" in first


async def test_maps_title_location_and_the_oracle_host_url():
    job = (await scrape_oracle_recruiting(board(Tenant(total=1))))[0]

    assert job.title == "Engineer 0"
    assert job.place == "Munich"
    assert job.url == (f"https://{HOST}/hcmUI/CandidateExperience/en/sites/"
                       "CX_1/job/700000")
    assert job.via == "oracle_recruiting"
    assert job.company == "hexaware"


async def test_a_zero_record_first_page_yields_nothing_rather_than_guessing():
    """A broken query answers 200 with an empty list. That is not an empty board
    to report as data, so the strategy returns nothing and the chain moves on."""
    tenant = Tenant(total=219, drop_expand=True)

    assert await scrape_oracle_recruiting(board(tenant)) == []


async def test_keeps_the_pages_read_before_a_failed_one():
    tenant = Tenant(total=230, broken_offset=100)

    jobs = await scrape_oracle_recruiting(board(tenant))

    assert len(jobs) == 100


async def test_a_page_that_is_not_an_oracle_site_makes_no_rest_request():
    tenant = Tenant(total=230, board_html="<html>plain careers page</html>")

    assert await scrape_oracle_recruiting(board(tenant)) == []
    assert tenant.rest_requests() == []


async def test_a_board_url_without_a_site_number_is_skipped():
    tenant = Tenant(total=230)

    assert await scrape_oracle_recruiting(
        board(tenant, "https://jobs.example.com/careers")) == []
    assert tenant.rest_requests() == []
