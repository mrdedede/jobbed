"""Paged inline-JSON offers (Ferchau): offset walk, wrap-around, and gates."""

from __future__ import annotations

import json

import httpx
import pytest

from job_scraper.board import Board
from job_scraper.strategies.inline_paged import scrape_inline_paged

pytestmark = pytest.mark.anyio

BASE = ("https://touch.ferchau.com/de/en"
        "?type=3&rangeAndFaculty%5B0%5D=12004&sortingType=actuality"
        "&sortingDirection=DESC")


def offer(n: int) -> dict:
    return {"id": 1000 + n, "title": f"Engineer {n}",
            "slug": f"/de/en/job/{1000 + n}/engineer-{n}",
            "locationCity": "Munich"}


def listing_page(offers: list) -> str:
    """Shape of the real page: the Offers array sits inside a larger object."""
    blob = {"OffersCount": {"total": 0}, "Offers": offers, "Other": {"a": 1}}

    return ("<html><body><script>window.x = "
            + json.dumps(blob) + ";</script></body></html>")


class PagedSite(httpx.AsyncClient):
    """A listing of `total` offers, 25 per page, that replays page one past
    the end the way the real site does."""

    def __init__(self, total: int, broken_offset: int | None = None):
        self.total = total
        self.broken_offset = broken_offset
        self.requested: list[str] = []
        super().__init__(transport=httpx.MockTransport(self._answer),
                         follow_redirects=True)

    def _answer(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        self.requested.append(url)
        offset = 0 if "offset=" not in url else int(url.split("offset=")[1])

        if offset == self.broken_offset:
            return httpx.Response(404, content=b"")

        if offset >= self.total:
            offset = 0

        page = [offer(n) for n in range(offset, min(offset + 25, self.total))]

        return httpx.Response(200, content=listing_page(page).encode(),
                              headers={"Content-Type": "text/html"})


def ferchau(site: PagedSite, url: str = BASE) -> Board:
    return Board("ferchau", url, session=site)


async def test_walks_every_page_and_stops_at_the_wrap_around():
    """60 offers = 3 pages; offset 75 replays page one and ends the walk."""
    site = PagedSite(total=60)

    jobs = await scrape_inline_paged(ferchau(site))

    assert len(jobs) == 60
    assert len({job.url for job in jobs}) == 60
    assert site.requested == [BASE, f"{BASE}&offset=25",
                              f"{BASE}&offset=50", f"{BASE}&offset=75"]


async def test_maps_slug_title_and_city_onto_a_job():
    job = (await scrape_inline_paged(ferchau(PagedSite(total=1))))[0]

    assert job.url == "https://touch.ferchau.com/de/en/job/1000/engineer-0"
    assert job.title == "Engineer 0"
    assert job.place == "Munich"
    assert job.via == "inline_paged"
    assert job.company == "ferchau"


async def test_keeps_what_it_read_when_a_later_page_fails():
    """A page that errors reads as empty: the walk ends with the pages it had."""
    site = PagedSite(total=60, broken_offset=25)

    jobs = await scrape_inline_paged(ferchau(site))

    assert len(jobs) == 25


async def test_a_host_that_is_not_paged_makes_no_request():
    site = PagedSite(total=60)

    jobs = await scrape_inline_paged(ferchau(site, "https://acme.fr/jobs"))

    assert jobs == []
    assert site.requested == []


async def test_a_page_without_an_offers_array_yields_nothing():
    class Plain(PagedSite):
        def _answer(self, request):
            self.requested.append(str(request.url))

            return httpx.Response(200, content=b"<html>no list</html>")

    site = Plain(total=0)

    assert await scrape_inline_paged(ferchau(site)) == []
    assert len(site.requested) == 1
