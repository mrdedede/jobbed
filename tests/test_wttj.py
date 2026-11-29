"""WTTJ search pages through Algolia's 1,000-hit cap by splitting on time."""

import re

import pytest

pytestmark = pytest.mark.anyio

from job_scraper.strategies import welcometothejungle as wttj

WINDOW = re.compile(r"published_at_timestamp>=(\d+) AND published_at_timestamp<(\d+)")


@pytest.fixture
def index(monkeypatch):
    """A fake Algolia index of 2,500 postings, with the cap enforced."""
    records = [{"objectID": str(i), "published_at_timestamp": 1_000 + i}
               for i in range(2500)]
    seen_sizes = []

    async def query(session, filters):
        lo, hi = map(int, WINDOW.search(filters).groups())
        hits = [r for r in records
                if lo <= r["published_at_timestamp"] < hi]
        seen_sizes.append(len(hits))

        return hits[:wttj._PAGE_CAP], len(hits)

    monkeypatch.setattr(wttj, "_query", query)

    return seen_sizes


async def test_search_returns_every_posting_once_past_the_cap(index):
    hits = await wttj._search(None, 'organization.slug:"big"')

    assert len(hits) == 2500
    assert len({h["objectID"] for h in hits}) == 2500


async def test_search_makes_one_call_when_under_the_cap(monkeypatch):
    calls = []

    async def query(session, filters):
        calls.append(filters)

        return [{"objectID": "1"}], 1

    monkeypatch.setattr(wttj, "_query", query)

    assert len(await wttj._search(None, 'organization.slug:"small"')) == 1
    assert len(calls) == 1
