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


def _board(url, company="Acme"):
    from types import SimpleNamespace

    return SimpleNamespace(url=url, company_name=company, session=None)


def _hit(**fields):
    hit = {"name": "Dev", "slug": "dev-1", "offices": [{"city": "Lille"}],
           "summary": "Build things", "profile": "Python", "key_missions": ["ship", "test"]}
    hit.update(fields)

    return hit


async def test_extract_slug_reads_both_board_url_shapes():
    assert wttj._extract_slug("https://www.welcometothejungle.com/fr/companies-v1/acme/jobs") == "acme"
    assert wttj._extract_slug("https://www.welcometothejungle.com/en/companies/acme") == "acme"
    assert wttj._extract_slug("https://example.com/careers") is None


async def test_scrape_without_slug_makes_no_call(monkeypatch):
    async def query(session, filters):
        raise AssertionError("no API call expected")

    monkeypatch.setattr(wttj, "_query", query)

    assert await wttj.scrape_wttj(_board("https://example.com/careers")) == []


async def test_scrape_maps_hits_to_jobs(monkeypatch):
    async def query(session, filters):
        return [_hit(), {"name": None, "slug": "x"}, "junk", _hit(name="QA", slug=None)], 3

    monkeypatch.setattr(wttj, "_query", query)

    jobs = await wttj.scrape_wttj(_board("https://www.welcometothejungle.com/en/companies/acme/jobs"))

    assert len(jobs) == 1
    job = jobs[0]
    assert job.title == "Dev"
    assert job.url == "https://www.welcometothejungle.com/en/companies/acme/jobs/dev-1"
    assert job.place == "Lille"
    assert job.company == "Acme"
    assert job.via == "wttj"
    assert job.description == "Build things\n\nPython\n\n- ship\n- test"


async def test_scrape_uses_french_locale_from_url(monkeypatch):
    async def query(session, filters):
        return [_hit()], 1

    monkeypatch.setattr(wttj, "_query", query)

    jobs = await wttj.scrape_wttj(_board("https://www.welcometothejungle.com/fr/companies-v1/acme/jobs"))

    assert jobs[0].url.startswith("https://www.welcometothejungle.com/fr/companies/acme/jobs/")


async def test_scrape_retries_on_renamed_org_name(monkeypatch):
    filters_seen = []

    async def query(session, filters):
        filters_seen.append(filters)

        if "organization.name" in filters:
            return [_hit()], 1

        return [], 0

    async def resolve(session, slug):
        return "Acme Group"

    monkeypatch.setattr(wttj, "_query", query)
    monkeypatch.setattr(wttj, "_resolve_org_name", resolve)

    jobs = await wttj.scrape_wttj(_board("https://www.welcometothejungle.com/en/companies/old-acme/jobs"))

    assert len(jobs) == 1
    assert 'organization.slug:"old-acme"' in filters_seen[0]
    assert 'organization.name:"Acme Group"' in filters_seen[1]


async def test_scrape_gives_nothing_when_org_cannot_be_resolved(monkeypatch):
    async def query(session, filters):
        return [], 0

    async def resolve(session, slug):
        return None

    monkeypatch.setattr(wttj, "_query", query)
    monkeypatch.setattr(wttj, "_resolve_org_name", resolve)

    assert await wttj.scrape_wttj(_board("https://www.welcometothejungle.com/en/companies/gone/jobs")) == []


async def test_description_is_capped():
    assert len(wttj._description({"summary": "x" * 30_000})) == wttj._MAX_DESCRIPTION
    assert wttj._description({}) == ""
