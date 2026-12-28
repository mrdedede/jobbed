"""Board scraper tests using mocked HTTP.

Tests verify wiring, payload mapping, dispatch order, and via bookkeeping.
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from job_scraper.board import Board, dedupe as _dedupe, linked_ats_url
from job_scraper.fetching import (
    MAX_FETCH_BYTES,
    dig as _dig,
    first_string as _first_string,
)
from job_scraper.models import Job
from job_scraper.strategies import (
    FEEDS,
    VENDOR_NOTES,
    VENDOR_SCRAPERS,
    Feed,
    scrape_comeet,
    scrape_feed,
    scrape_links,
    scrape_njoyn,
    scrape_sitemap,
    scrape_wordpress,
    scrape_workday,
    scrape_wttj,
)
from job_scraper.strategies.comeet import COMEET_API
from job_scraper.strategies.links import JOB_PATH
from job_scraper.urls import job_href_matches
from job_scraper.strategies.feed import _token
from job_scraper.strategies.sitemap import (
    _nested_sitemaps,
    job_urls_from_sitemap,
)
from job_scraper.strategies.welcometothejungle import ALGOLIA_URL, ORG_API
from job_scraper.urls import (
    JOB_URL_RE as _JOB_URL_RE,
    ats_from_host as _ats_from_host,
)
from job_scraper.detector import (
    ATS_NAMES,
    ATSName,
    DetectionResult,
)


pytestmark = pytest.mark.anyio


def page(body: str, head: str = "") -> str:
    return f"<html><head>{head}</head><body>{body}</body></html>"


# ======================================================================
# Test doubles
# ======================================================================


class FakeSession(httpx.AsyncClient):
    """A real AsyncClient whose network is a dict.

    Attributes:
        pages: URL -> body map. A body may be a string, None (404), or a
            callable given the decoded JSON request body (for POST payloads).
        requested: Every URL asked for, in order.
    """

    def __init__(self, pages: dict):
        self.pages = pages
        self.requested = []
        super().__init__(transport=httpx.MockTransport(self._answer),
                         follow_redirects=True)

    def _answer(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        self.requested.append(url)
        body = self.pages.get(url)

        if callable(body):
            body = body(json.loads(request.content) if request.content
                        else None)

        return httpx.Response(
            200 if body is not None else 404,
            content=(body or "").encode(),
            headers={"Content-Type": "text/html; charset=utf-8"},
        )


def board(pages: dict, ats=None, url="https://acme.fr/jobs",
          render=None) -> Board:
    made = Board("acme", url, session=FakeSession(pages), render=render)
    made.ats = ats

    return made


FEED_FIXTURES = Path(__file__).resolve().parent / "fixtures" / "feeds"


def recorded(name: str) -> str:
    """Read a vendor payload captured from the live endpoint.

    These are the only record of each feed's real field names, which is why
    they are committed while the rest of fixtures/ is ignored.
    """
    return (FEED_FIXTURES / name).read_text(encoding="utf-8")


# ======================================================================
# Sitemap parsing -- moved from test_detector.py unchanged
# ======================================================================


SITEMAP = """<?xml version="1.0"?><urlset>
  <url><loc>https://acme.fr/jobs/842306</loc></url>
  <url><loc>https://acme.fr/a-propos</loc></url>
  <url><loc>https://acme.fr/jobs/842306</loc></url>
  <url><loc>https://acme.fr/offres/dev-senior</loc></url>
  <url><loc>https://acme.fr/emplois/data-engineer</loc></url>
</urlset>"""

SITEMAP_INDEX = """<?xml version="1.0"?><sitemapindex>
  <sitemap><loc>https://acme.fr/sitemap-jobs.xml</loc></sitemap>
  <sitemap><loc>https://acme.fr/sitemap-stores.xml</loc></sitemap>
</sitemapindex>"""

POSTING = page(
    "<h1>Data Engineer</h1>",
    '<script type="application/ld+json">'
    '{"@type": "JobPosting", "title": "Data Engineer",'
    ' "jobLocation": {"address": {"addressLocality": "Lyon"}}}</script>',
)


def test_job_urls_from_sitemap_keeps_only_postings():
    assert job_urls_from_sitemap(SITEMAP) == [
        "https://acme.fr/jobs/842306",
        "https://acme.fr/offres/dev-senior",
        "https://acme.fr/emplois/data-engineer",
    ]


def test_job_urls_from_sitemap_unescapes_entities():
    """XML escapes `&` inside <loc>; bel and lactalis were stored with `&amp;`."""
    xml = "<urlset><url><loc>https://acme.fr/jobs/842306?a=1&amp;b=2</loc></url></urlset>"
    assert job_urls_from_sitemap(xml) == ["https://acme.fr/jobs/842306?a=1&b=2"]


def test_nested_sitemaps_follows_only_job_children():
    assert _nested_sitemaps(SITEMAP_INDEX) == [
        "https://acme.fr/sitemap-jobs.xml"
    ]


# ======================================================================
# Strategy 2: sitemap + JSON-LD
# ======================================================================


async def test_sitemap_reads_title_and_place_from_jsonld():
    jobs = await scrape_sitemap(board({
        "https://acme.fr/sitemap.xml": SITEMAP,
        "https://acme.fr/jobs/842306": POSTING,
    }))

    assert len(jobs) == 3
    assert jobs[0] == Job(
        company="acme",
        title="Data Engineer",
        url="https://acme.fr/jobs/842306",
        place="Lyon",
        via="sitemap",
    )


async def test_sitemap_falls_back_to_the_slug_when_a_posting_has_no_jsonld():
    """Enumeration still beats nothing; a title is never left blank."""
    jobs = await scrape_sitemap(board({
        "https://acme.fr/sitemap.xml": SITEMAP,
        "https://acme.fr/offres/dev-senior": page("<h1>Dev</h1>"),
    }))

    by_url = {job.url: job for job in jobs}

    assert by_url["https://acme.fr/offres/dev-senior"].title == "Dev Senior"
    assert by_url["https://acme.fr/offres/dev-senior"].place is None


async def test_sitemap_follows_an_index():
    """The postings live one level below the index -- as on leroymerlin."""
    jobs = await scrape_sitemap(board({
        "https://acme.fr/sitemap.xml": SITEMAP_INDEX,
        "https://acme.fr/sitemap-jobs.xml": SITEMAP,
        "https://acme.fr/jobs/842306": POSTING,
    }))

    assert len(jobs) == 3


async def test_sitemap_needs_more_than_a_couple_of_links():
    thin = """<urlset><url><loc>https://acme.fr/jobs/1</loc></url>
    <url><loc>https://acme.fr/jobs/2</loc></url></urlset>"""

    assert await scrape_sitemap(board({"https://acme.fr/sitemap.xml": thin})) == []


async def test_sitemap_falls_back_to_robots_txt():
    jobs = await scrape_sitemap(board({
        "https://acme.fr/robots.txt": "Sitemap: https://acme.fr/sm-jobs.xml",
        "https://acme.fr/sm-jobs.xml": SITEMAP,
    }))

    assert len(jobs) == 3


@pytest.mark.parametrize("path,is_posting", [
    ("/jobs/842306-chef-de-projet", True),
    ("/emplois/data-engineer", True),
    # French boards write the compound three ways; whize.fr uses the first,
    # and the pattern this was moved from matched none of them.
    ("/offre-emploi/1234-developpeur-backend", True),
    ("/offres-demploi/dev-senior", True),
    ("/offres-d-emploi/dev-senior", True),
    # Job word, but a content section rather than a posting collection.
    ("/career-advice/how-to-write-a-cv", False),
    ("/jobs-blog/our-culture", False),
    # The listing page itself is not a posting.
    ("/offres-demploi/", False),
    ("/about/team", False),

    # A hyphenated prefix before the job word. Without this Davidson and
    # Crédit Agricole return nothing at all -- the job word is never the
    # first thing after a slash on a French board.
    ("/nos-offres/acheteur-industrie-electronique", True),
    ("/fr/nos-offres-emploi/577-170470-401-analyste", True),
    # French "carrieres", which the English-only vocabulary missed (Inetum).
    ("/fr/accueil/carrieres/ingenieur-devops-h-f", True),
    ("/fr/accueil/carrieres/004ad9d7-7526-46b7-a966-ea4d9796a7ef", True),

    # The cost of that prefix, and what the slug guard has to hold back: a
    # single bare word after the job word is a filter or category page.
    ("/fr/nos-offres/localisations", False),
    ("/nos-offres/candidature-spontanee", True),
    ("/en/company/jobs/faq.html", False),
    # Section landing pages under a job word.
    ("/carrieres/", False),
    ("/nos-offres/", False),
])
def test_generic_job_url_shape(path, is_posting):
    assert bool(_JOB_URL_RE.search(path)) is is_posting


@pytest.mark.parametrize("ats,url,is_posting", [
    (ATSName.JOBPOSTINGPRO, "https://www.jobposting.pro/emploi-2731999-999",
     True),
    (ATSName.JOBPOSTINGPRO,
     "https://www.jobposting.pro/careers-meent+life+sciences-979513397",
     False),
    (ATSName.TALENTSOFT, "https://ugap-recrute.talent-soft.com/"
     "offre-de-emploi/emploi-acheteur-confirme-h-f_2827.aspx", True),
    # The listing pages share the posting prefix; the vendor shape is what
    # keeps them out.
    (ATSName.TALENTSOFT, "https://ugap-recrute.talent-soft.com/"
     "offre-de-emploi/liste-offres.aspx", False),
    (ATSName.GESTMAX, "https://recrutement.loire-atlantique.fr/3334/1/"
     "medecin-de-pmi?backlink=search", True),
    (ATSName.GESTMAX, "https://recrutement.loire-atlantique.fr/search", False),
    # Generic fallback, id in the query string.
    (None, "https://www.eps.fr/fr/offre.html?annonce=111520", True),
    (None, "https://www.eps.fr/fr/nos_offres.html?_tabi=I3&_pid=Offres",
     False),
    (None, "https://jobs.exoscale.com/recruit/PortalDetail.na?iframe=true"
     "&digest=eowukki.a85bxd-&jobid=4113640000", True),
])
def test_posting_shapes_from_the_no_jobs_corpus(ats, url, is_posting):
    """Boards whose postings were on the page but whose URLs matched no
    shape; each one is a real link from no_jobs.csv."""
    assert job_href_matches(url, ats, JOB_PATH) is is_posting


# ======================================================================
# Strategy 1: the feed engine
# ======================================================================


GREENHOUSE_BODY = json.dumps({"jobs": [
    {
        "title": "Account Executive",
        "absolute_url": "https://job-boards.greenhouse.io/acme/jobs/1",
        "location": {"name": "Remote, Italy"},
    },
    {"title": "No URL here", "location": {"name": "Paris"}},
]})


async def test_feed_maps_a_greenhouse_payload():
    made = board(
        {"https://boards-api.greenhouse.io/v1/boards/acme/jobs":
            GREENHOUSE_BODY},
        ats=ATSName.GREENHOUSE,
        url="https://boards.greenhouse.io/acme",
    )

    jobs = await scrape_feed(made, FEEDS[ATSName.GREENHOUSE])

    assert jobs == [Job(
        company="acme",
        title="Account Executive",
        url="https://job-boards.greenhouse.io/acme/jobs/1",
        place="Remote, Italy",
        via="feed",
    )]


async def test_feed_builds_the_url_when_the_payload_omits_one():
    """SmartRecruiters returns an internal API ref, never the public URL."""
    made = board(
        {"https://api.smartrecruiters.com/v1/companies/Visa/postings"
         "?limit=100": json.dumps({"content": [
             {"id": "744000133907678", "name": "Sr. Manager",
              "location": {"fullLocation": "Austin, TX"}},
         ]})},
        ats=ATSName.SMARTRECRUITERS,
        url="https://jobs.smartrecruiters.com/Visa",
    )

    jobs = await scrape_feed(made, FEEDS[ATSName.SMARTRECRUITERS])

    assert jobs[0].url == (
        "https://jobs.smartrecruiters.com/Visa/744000133907678"
    )


SR_ENDPOINT = (
    "https://api.smartrecruiters.com/v1/companies/acme/postings?limit=100"
)


def smartrecruiters_pages(total: int):
    """Serve `total` postings 100 at a time, keyed by the offset in the URL."""
    pages = {}

    for offset in range(0, total + 100, 100):
        chunk = [
            {"id": str(n), "name": f"Dev {n}",
             "location": {"fullLocation": "Paris"}}
            for n in range(offset, min(offset + 100, total))
        ]
        # Page one keeps the bare endpoint: offset=0 is the default, so it is
        # never appended and unpaged vendors see no change at all.
        key = SR_ENDPOINT if offset == 0 else f"{SR_ENDPOINT}&offset={offset}"
        pages[key] = json.dumps(
            {"totalFound": total, "offset": offset, "limit": 100,
             "content": chunk}
        )

    return pages


async def test_feed_pages_past_the_vendor_response_cap():
    """SmartRecruiters caps a response at 100 and reports the real total.

    Without paging a 250-posting board silently returned its first 100 and
    looked complete.
    """
    made = board(smartrecruiters_pages(250), ats=ATSName.SMARTRECRUITERS,
                 url="https://jobs.smartrecruiters.com/acme")

    jobs = await scrape_feed(made, FEEDS[ATSName.SMARTRECRUITERS])

    assert len(jobs) == 250
    assert jobs[249].url == "https://jobs.smartrecruiters.com/acme/249"
    assert made.session.requested == [
        SR_ENDPOINT,
        f"{SR_ENDPOINT}&offset=100",
        f"{SR_ENDPOINT}&offset=200",
    ]


async def test_feed_stops_at_the_total_instead_of_fetching_an_empty_page():
    """An exact multiple of the page size must not cost a wasted request."""
    made = board(smartrecruiters_pages(200), ats=ATSName.SMARTRECRUITERS,
                 url="https://jobs.smartrecruiters.com/acme")

    assert len(await scrape_feed(made, FEEDS[ATSName.SMARTRECRUITERS])) == 200
    assert f"{SR_ENDPOINT}&offset=200" not in made.session.requested


async def test_an_unpaged_feed_still_makes_exactly_one_request():
    """Greenhouse and friends return the whole board; paging must stay off."""
    made = board(
        {"https://boards-api.greenhouse.io/v1/boards/acme/jobs":
            GREENHOUSE_BODY},
        ats=ATSName.GREENHOUSE,
        url="https://boards.greenhouse.io/acme",
    )

    await scrape_feed(made, FEEDS[ATSName.GREENHOUSE])

    assert made.session.requested == [
        "https://boards-api.greenhouse.io/v1/boards/acme/jobs"
    ]


async def test_feed_finds_the_token_in_an_embed_widget_when_the_url_has_none():
    """owkin.com embeds Ashby as a widget rather than linking to it, so the
    tenant token is only in the page body -- not in board_url or final_url."""
    owkin_page = page(
        '<div id="ashby_embed" data-ashby-src='
        '"https://jobs.ashbyhq.com/owkin/embed"></div>'
    )

    made = board(
        {
            "https://www.owkin.com/careers": owkin_page,
            "https://api.ashbyhq.com/posting-api/job-board/owkin":
                json.dumps({"jobs": [
                    {"title": "ML Engineer",
                     "jobUrl": "https://jobs.ashbyhq.com/owkin/1",
                     "location": "Paris"},
                ]}),
        },
        ats=ATSName.ASHBY,
        url="https://www.owkin.com/careers",
    )

    jobs = await scrape_feed(made, FEEDS[ATSName.ASHBY])

    assert jobs == [Job(
        company="acme",
        title="ML Engineer",
        url="https://jobs.ashbyhq.com/owkin/1",
        place="Paris",
        via="feed",
    )]


async def test_feed_returns_nothing_rather_than_raising_when_the_endpoint_is_down():
    made = board({}, ats=ATSName.GREENHOUSE,
                 url="https://boards.greenhouse.io/acme")

    assert await scrape_feed(made, FEEDS[ATSName.GREENHOUSE]) == []


@pytest.mark.parametrize("place", [
    "Paris",
    {"name": "Paris"},
    [{"city": "Paris"}],
])
async def test_feed_place_handles_string_dict_and_list_shapes(place):
    """One vendor uses all three, sometimes in the same payload."""
    feed = Feed(url="https://x/{token}", token=(r"//(\w+)\.x",),
                items="jobs", link="url", place="location")

    made = board(
        {"https://x/acme": json.dumps({"jobs": [
            {"title": "Dev", "url": "https://x/1", "location": place},
        ]})},
        url="https://acme.x",
    )

    assert (await scrape_feed(made, feed))[0].place == "Paris"


# ======================================================================
# Strategy 1c: feeds mapped against payloads recorded from the live vendor
#
# Every row below was captured from a real tenant, so these assert the field
# names the vendor actually ships -- not the ones its docs claim.
# ======================================================================


#: ats -> (recorded payload, board URL, endpoint the row should derive).
RECORDED_FEEDS = {
    ATSName.BREEZY: (
        "breezy_breezy.json",
        "https://breezy.breezy.hr/",
        "https://breezy.breezy.hr/json",
    ),
    ATSName.BAMBOOHR: (
        "bamboohr_skedulo.json",
        "https://skedulo.bamboohr.com/careers",
        "https://skedulo.bamboohr.com/careers/list",
    ),
    ATSName.PINPOINT: (
        "pinpoint_workwithus.json",
        "https://workwithus.pinpointhq.com/",
        "https://workwithus.pinpointhq.com/postings.json",
    ),
    ATSName.PERSONIO: (
        "personio_personio.xml",
        "https://personio.jobs.personio.de/",
        "https://personio.jobs.personio.de/xml",
    ),
    ATSName.JAZZHR: (
        "jazzhr_healthforce.xml",
        "https://healthforce.applytojob.com/apply",
        "https://app.jazz.co/feeds/export/jobs/healthforce",
    ),
    ATSName.HR_MANAGER: (
        "hr_manager_hrmanager.xml",
        "https://candidate.hr-manager.net/vacancies/list.aspx?"
        "customer=hrmanager",
        "https://api.hr-manager.net/JobPortal.svc/hrmanager/PositionList/"
        "rss/?incads=true",
    ),
}


@pytest.mark.parametrize("ats", sorted(RECORDED_FEEDS))
async def test_recorded_feed_derives_its_endpoint_and_yields_jobs(ats):
    """The token regex must reach the endpoint the payload came from."""
    fixture, board_url, endpoint = RECORDED_FEEDS[ats]
    made = board({endpoint: recorded(fixture)}, ats=ats, url=board_url)

    jobs = await scrape_feed(made, FEEDS[ats])

    assert made.session.requested == [endpoint]
    assert jobs, f"{ats} mapped no jobs from its recorded payload"
    assert all(job.via == "feed" for job in jobs)
    # A title that fell back to something non-empty but wrong (an id, a blank
    # CDATA) is the failure these feeds actually have.
    assert all(len(job.title) > 3 and job.url.startswith("http")
               for job in jobs)


@pytest.mark.parametrize("ats,expected", [
    (ATSName.BREEZY, Job(
        company="acme",
        title="Employee #12",
        url="https://breezy.breezy.hr/p/98323abf2296-employee-12",
        place="Chaos",
        via="feed",
    )),
    # No public URL in the payload -- built from the id via link_url.
    (ATSName.BAMBOOHR, Job(
        company="acme",
        title="Solution Consultant (Pre-Sales Engineer)",
        url="https://skedulo.bamboohr.com/careers/101",
        place="Denver",
        via="feed",
    )),
    (ATSName.PINPOINT, Job(
        company="acme",
        title="Product Reliability Engineer",
        url=("https://workwithus.pinpointhq.com/en/postings/"
             "0e968d34-78ce-4d50-bc33-1f3f28e816c6"),
        place="London",
        via="feed",
    )),
    # XML, and likewise URL-less: only <id> is published.
    (ATSName.PERSONIO, Job(
        company="acme",
        title="Staff Software Engineer, Data Platform",
        url="https://personio.jobs.personio.de/job/1834171",
        place="Munich",
        via="feed",
    )),
    # XML wrapped in CDATA, which ElementTree unwraps for us.
    (ATSName.JAZZHR, Job(
        company="acme",
        title="Travel Registered Nurse PACU Job",
        url=("http://healthforce.applytojob.com/apply/jU66d1wbId/"
             "Travel-Registered-Nurse-PACU-Job"),
        place="Lancaster",
        via="feed",
    )),
    # Standard RSS <item>, no location element at all -- place stays None.
    (ATSName.HR_MANAGER, Job(
        company="acme",
        title="Ar Project",
        url=(
            "https://candidate.hr-manager.net/ApplicationInit.aspx?cid=1&"
            "ProjectId=169330&DepartmentId=21326&MediaId=5"
        ),
        place=None,
        via="feed",
    )),
])
async def test_recorded_feed_maps_every_field(ats, expected):
    fixture, board_url, endpoint = RECORDED_FEEDS[ats]
    made = board({endpoint: recorded(fixture)}, ats=ats, url=board_url)

    assert (await scrape_feed(made, FEEDS[ats]))[0] == expected


@pytest.mark.parametrize("ats", [ATSName.BREEZY, ATSName.PINPOINT])
async def test_nested_location_reports_city_not_first_string_in_dict(ats):
    """Why these rows carry a dotted `place` path rather than bare "location".

    Both vendors nest location. Breezy's dict leads with country and Pinpoint's
    with a numeric id, so `_first_string` would label every Pinpoint posting
    "283" and every Breezy one by its country.
    """
    fixture, board_url, endpoint = RECORDED_FEEDS[ats]
    made = board({endpoint: recorded(fixture)}, ats=ats, url=board_url)

    places = [job.place for job in await scrape_feed(made, FEEDS[ats])]

    assert places[0] not in ("283", "United States")
    assert any(places)


async def test_a_feed_larger_than_the_page_cap_is_not_truncated():
    """JazzHR's real export is 2.7 MB.

    Read at MAX_FETCH_BYTES it gets cut mid-document, the XML parse fails, and
    the board falls through to the sitemap looking like it never had a feed.
    """
    head, _, tail = recorded("jazzhr_healthforce.xml").rpartition("</job>")
    padding = "<!--" + "x" * (MAX_FETCH_BYTES + 1000) + "-->"
    endpoint = "https://app.jazz.co/feeds/export/jobs/healthforce"

    made = board(
        {endpoint: head + "</job>" + padding + tail},
        ats=ATSName.JAZZHR,
        url="https://healthforce.applytojob.com/apply",
    )

    assert len(await scrape_feed(made, FEEDS[ATSName.JAZZHR])) == 3


@pytest.mark.parametrize("ats,url,expected", [
    (ATSName.GREENHOUSE, "https://boards.greenhouse.io/gitlab", "gitlab"),
    (ATSName.GREENHOUSE,
     "https://boards.greenhouse.io/embed/job_board?for=gitlab", "gitlab"),
    (ATSName.LEVER, "https://jobs.lever.co/scaleway/", "scaleway"),
    (ATSName.ASHBY, "https://jobs.ashbyhq.com/nabla?departmentId=8b", "nabla"),
    (ATSName.RECRUITEE, "https://aneo.recruitee.com", "aneo"),
    (ATSName.WORKABLE, "https://apply.workable.com/exotec/", "exotec"),
    # Page bodies, not board URLs: the shapes the no-ATS feed fallback reads,
    # each with the junk segment that used to be taken for the tenant.
    (ATSName.GREENHOUSE,
     'fetch("https://boards-api.greenhouse.io/v1/boards/togetherai/jobs")',
     "togetherai"),
    (ATSName.GREENHOUSE, 'src="https://api.greenhouse.io/v1"', None),
    (ATSName.SMARTRECRUITERS,
     "smartrecruiters.com/job-widget/1.6.10/script/smart_widget.js "
     "jobs.smartrecruiters.com/smgswissmarketplacegroup/1b8f",
     "smgswissmarketplacegroup"),
    (ATSName.RECRUITEE,
     "//careers-analytics.recruitee.com/t.js //pileje1.recruitee.com/o/dev",
     "pileje1"),
])
def test_token_regexes_match_real_board_urls(ats, url, expected):
    """The embed form is why `token` is a tuple: Python's alternation picks
    the leftmost position, so a single pattern captures "embed" instead."""
    assert _token(url, FEEDS[ats].token) == expected


GREENHOUSE_EMBED = page(
    '<iframe src="https://job-boards.greenhouse.io/embed/job_board?for=acme">'
    "</iframe>"
)


async def test_undetected_board_reads_the_feed_its_page_embeds():
    """betclic/algolia's shape: the embed carries the token, but too little
    else for detect_ats to name the vendor, so the feed was never tried."""
    made = board({
        "https://acme.fr/jobs": GREENHOUSE_EMBED,
        "https://boards-api.greenhouse.io/v1/boards/acme/jobs":
            GREENHOUSE_BODY,
    })

    jobs = await made._feed()

    assert [job.title for job in jobs] == ["Account Executive"]
    assert made.ats == ATSName.GREENHOUSE


async def test_feed_fallback_needs_the_vendor_host_on_the_page():
    """`?for=` is Greenhouse's token shape, but on its own it is just a query
    parameter -- no greenhouse.io on the page means no Greenhouse request."""
    made = board({"https://acme.fr/jobs": page('<a href="/x?for=team">x</a>')})

    assert await made._feed() == []
    assert not any("greenhouse" in url for url in made.session.requested)
    assert made.ats is None


async def test_feed_fallback_moves_past_an_empty_vendor():
    """A page can reference two vendors (flowdesk: Greenhouse and Workable);
    one that yields nothing must not stop the next from being tried."""
    made = board({
        "https://acme.fr/jobs": page(
            GREENHOUSE_EMBED + '<a href="https://jobs.lever.co/acme">x</a>'
        ),
        "https://api.lever.co/v0/postings/acme?mode=json": json.dumps([
            {"text": "Data Engineer", "hostedUrl": "https://jobs.lever.co/acme/1",
             "categories": {"location": "Paris"}},
        ]),
    })

    jobs = await made._feed()

    assert [job.title for job in jobs] == ["Data Engineer"]
    assert made.ats == ATSName.LEVER


async def test_feed_fallback_leaves_ats_unset_when_nothing_yields():
    made = board({"https://acme.fr/jobs": GREENHOUSE_EMBED})

    assert await made._feed() == []
    assert made.ats is None


async def test_recruitee_custom_domain_reads_the_api_on_its_own_host():
    """careers.maia-space.com: only the analytics script names Recruitee, so
    there is no tenant token -- but the board's own host serves the API."""
    made = board({
        "https://careers.acme.fr/jobs": page(
            '<script src="https://careers-analytics.recruitee.com/t.js">'
            "</script>"
        ),
        "https://careers.acme.fr/api/offers/": json.dumps({"offers": [
            {"title": "Data Engineer", "location": "Paris",
             "careers_url": "https://careers.acme.fr/o/data-engineer"},
        ]}),
    }, url="https://careers.acme.fr/jobs")

    jobs = await made._feed()

    assert [job.url for job in jobs] == [
        "https://careers.acme.fr/o/data-engineer"]
    assert made.ats == ATSName.RECRUITEE


# ======================================================================
# Linked ATS
# ======================================================================


@pytest.mark.parametrize("html,expected", [
    # Concentrix: the only Workday URL is in an inline JSON blob.
    ('<script>{"apply_url":"https://cnx.wd1.myworkdayjobs.com/ext/job/'
     'x/dev_R1/apply"}</script>',
     "https://cnx.wd1.myworkdayjobs.com/ext/job/x/dev_R1/apply"),
    # An asset on a vendor host is skipped for the board link after it.
    ('<script src="https://careers-analytics.recruitee.com/t.js"></script>'
     '<a href="https://acme.recruitee.com/o/dev">x</a>',
     "https://acme.recruitee.com/o/dev"),
    # eXalt: extensionless CDN images on the vendor's domain come first.
    ('<img src="https://cdn-images.welcometothejungle.com/UTX/w:2000/q:85">'
     '<a href="https://www.welcometothejungle.com/fr/companies/exalt">x</a>',
     "https://www.welcometothejungle.com/fr/companies/exalt"),
    # "Powered by" homepage links name no board.
    ('<a href="https://www.teamtailor.com/?utm_source=career-site">x</a>',
     None),
    ('<a href="https://www.linkedin.com/company/acme">x</a>', None),
])
def test_linked_ats_url(html, expected):
    assert linked_ats_url(html, "https://acme.fr/jobs") == expected


def test_linked_ats_url_skips_the_vendor_already_hosting_the_board():
    html = '<a href="https://app.teamtailor.com/companies/x/dashboard">x</a>'

    assert linked_ats_url(html, "https://acme.teamtailor.com/jobs") is None


LEVER_BODY = json.dumps([
    {"text": "Data Engineer", "hostedUrl": "https://jobs.lever.co/acme/1",
     "categories": {"location": "Paris"}},
])


async def test_linked_ats_reads_the_linked_vendor_board():
    made = board({
        "https://acme.fr/jobs": page(
            '<a href="https://jobs.lever.co/acme/123">Apply</a>'),
        "https://jobs.lever.co/acme/123": page("posting"),
        "https://api.lever.co/v0/postings/acme?mode=json": LEVER_BODY,
    })

    jobs = await made._linked_ats()

    assert [job.title for job in jobs] == ["Data Engineer"]
    assert made.ats == ATSName.LEVER


async def test_linked_ats_never_runs_the_vendor_sitemap():
    """broadpeak's werecruit link came back as 11,860 "jobs" when the child
    ran the full chain: the sitemap on a vendor host is the vendor's whole
    site. Only the vendor path may run on the linked board."""
    made = board({
        "https://acme.fr/jobs": page(
            '<a href="https://careers.werecruit.io/en/acme/5e92f1">Jobs</a>'),
        "https://careers.werecruit.io/en/acme/5e92f1": page("no offers"),
    })

    assert await made.scrape_board() == []
    assert not any("werecruit" in url and "sitemap" in url
                   for url in made.session.requested)


def test_dig_tolerates_missing_keys_and_list_wrappers():
    assert _dig({"a": {"b": "c"}}, "a.b") == "c"
    assert _dig({"a": [{"b": "c"}]}, "a.b") == "c"
    assert _dig({"a": {}}, "a.b.c") is None
    assert _dig({"a": "flat"}, "a.b") is None
    assert _dig({"a": 1}, "") == {"a": 1}


def test_first_string_ignores_blanks():
    assert _first_string({"a": "", "b": "  ", "c": "Paris"}) == "Paris"
    assert _first_string({}) is None


# ======================================================================
# Strategy 1d: Comeet -- discovery, then feed
# ======================================================================


COMEET_BOARD_URL = "https://www.comeet.com/jobs/team8/61.003"
COMEET_API_URL = COMEET_API.format(
    uid="61.003", token="16358C6EF2C61631639B558C0429"
)


def comeet_board(**overrides):
    pages = {
        COMEET_BOARD_URL: recorded("comeet_team8_board.html"),
        COMEET_API_URL: recorded("comeet_team8_positions.json"),
    }
    pages.update(overrides)

    return board(pages, ats=ATSName.COMEET, url=COMEET_BOARD_URL)


async def test_comeet_lifts_the_uid_and_token_off_the_board_page():
    """Both values, not just the UID.

    The careers API answers a UID on its own with "Token is missing", so a
    scraper that reads only the UID gets nothing back.
    """
    made = comeet_board()

    jobs = await scrape_comeet(made)

    assert made.session.requested == [COMEET_BOARD_URL, COMEET_API_URL]
    assert jobs[0] == Job(
        company="acme",
        title="AI Platform- Senior Full Stack Developer",
        url=("https://www.comeet.com/jobs/team8/61.003/"
             "ai-platform--senior-full-stack-developer/1E.A5F"),
        place="Tel Aviv-Yafo",
        via="comeet",
    )


async def test_comeet_gives_up_quietly_when_the_bootstrap_json_is_absent():
    """A rendered-only board must fall through, not raise -- `_feed` only
    catches NotImplementedError, so anything else would kill the board."""
    assert await scrape_comeet(comeet_board(**{
        COMEET_BOARD_URL: page("<h1>Careers</h1>"),
    })) == []


async def test_comeet_via_is_not_feed_so_a_misdetect_stays_visible():
    """Same reason Workday tags its own name rather than "feed"."""
    assert {job.via for job in await scrape_comeet(comeet_board())} == {"comeet"}


# ======================================================================
# Strategy 1b: Workday
# ======================================================================


def workday_pages(payload):
    """Two full pages then a short one -- and total=0 after the first.

    That quirk is real: only Workday's first response reports a total, so a
    scraper that trusts it on later pages stops at 40 of 83.
    """
    offset = payload["offset"]
    limit = payload["limit"]
    remaining = max(0, 45 - offset)
    count = min(limit, remaining)

    return json.dumps({
        "total": 45 if offset == 0 else 0,
        "jobPostings": [
            {
                "title": f"Dev {offset + n}",
                "externalPath": f"/job/Paris/Dev_{offset + n}",
                "locationsText": "Paris",
            }
            for n in range(count)
        ],
    })


async def test_workday_pages_past_the_zeroed_total():
    made = board(
        {"https://acme.wd3.myworkdayjobs.com/wday/cxs/acme/careers/jobs":
            workday_pages},
        ats=ATSName.WORKDAY,
        url="https://acme.wd3.myworkdayjobs.com/fr-FR/careers",
    )

    jobs = await scrape_workday(made)

    assert len(jobs) == 45
    assert jobs[0] == Job(
        company="acme",
        title="Dev 0",
        url=("https://acme.wd3.myworkdayjobs.com/fr-FR/careers"
             "/job/Paris/Dev_0"),
        place="Paris",
        via="workday",
    )


async def test_workday_stops_at_its_ceiling():
    """2,000: past that offset Workday replays page one (Airbus, Oct 31)."""
    def endless(payload):
        return json.dumps({"jobPostings": [
            {"title": f"Dev {n}", "externalPath": f"/job/Dev_{n}"}
            for n in range(payload["offset"],
                           payload["offset"] + payload["limit"])
        ]})

    made = board(
        {"https://acme.wd3.myworkdayjobs.com/wday/cxs/acme/careers/jobs":
            endless},
        ats=ATSName.WORKDAY,
        url="https://acme.wd3.myworkdayjobs.com/fr-FR/careers",
    )

    assert len(await scrape_workday(made)) == 2000


async def test_workday_ignores_a_missing_locale_segment():
    """`/Visa` has no locale; `/fr-FR/careers` does. Both must resolve."""
    made = board(
        {"https://visa.wd5.myworkdayjobs.com/wday/cxs/visa/Visa/jobs":
            workday_pages},
        ats=ATSName.WORKDAY,
        url="https://visa.wd5.myworkdayjobs.com/Visa",
    )

    assert len(await scrape_workday(made)) == 45


# ======================================================================
# Strategy 1e: njoyn -- the title lives in the row, not the anchor
# ======================================================================


NJOYN_URL = (
    "https://cgi.njoyn.com/corp/xweb/xweb.asp?clid=21001&Page=joblisting"
)

#: Shape taken from the CGI board: a header row, then one row per posting
#: linked twice -- by requisition id and by "View Job Details". Neither anchor
#: is the title.
NJOYN_BOARD = page("""
<table>
  <tr><th>Position ID</th><th>Title</th><th>Category</th><th>City</th></tr>
  <tr>
    <td><a href="xweb.asp?clid=21001&Page=JobDetails&Jobid=J0626-0971">
      J0626-0971</a></td>
    <td>SW Supply Chain Functional SME - Senior Software Engineer</td>
    <td>Software Development</td>
    <td>Bangalore</td>
  </tr>
  <tr>
    <td><a href="xweb.asp?clid=21001&Page=JobDetails&Jobid=J0826-0407">
      J0826-0407</a></td>
    <td>Director, Service Delivery</td>
    <td>Consulting</td>
    <td>Sherbrooke</td>
  </tr>
</table>
""")


async def test_njoyn_reads_the_title_from_the_row_not_the_link_text():
    jobs = await scrape_njoyn(board({NJOYN_URL: NJOYN_BOARD}, ats=ATSName.NJOYN,
                              url=NJOYN_URL))

    assert jobs == [
        Job(
            company="acme",
            title="SW Supply Chain Functional SME - Senior Software Engineer",
            url=("https://cgi.njoyn.com/corp/xweb/xweb.asp?clid=21001"
                 "&Page=JobDetails&Jobid=J0626-0971"),
            place="Bangalore",
            via="njoyn",
        ),
        Job(
            company="acme",
            title="Director, Service Delivery",
            url=("https://cgi.njoyn.com/corp/xweb/xweb.asp?clid=21001"
                 "&Page=JobDetails&Jobid=J0826-0407"),
            place="Sherbrooke",
            via="njoyn",
        ),
    ]


async def test_njoyn_locates_columns_by_header_not_position():
    """The board is localised, so column order is not guaranteed."""
    swapped = page("""
    <table>
      <tr><th>City</th><th>Title</th><th>Position ID</th></tr>
      <tr>
        <td>Lyon</td>
        <td>Data Engineer</td>
        <td><a href="xweb.asp?Page=JobDetails&Jobid=J1">J1</a></td>
      </tr>
    </table>
    """)

    jobs = await scrape_njoyn(board({NJOYN_URL: swapped}, ats=ATSName.NJOYN,
                              url=NJOYN_URL))

    assert [(job.title, job.place) for job in jobs] == [
        ("Data Engineer", "Lyon")
    ]


async def test_njoyn_ignores_tables_that_are_not_the_listing():
    """Layout tables are everywhere on a classic ASP board."""
    assert await scrape_njoyn(board(
        {NJOYN_URL: page("<table><tr><td>nav</td></tr></table>")},
        ats=ATSName.NJOYN, url=NJOYN_URL,
    )) == []


async def test_njoyn_job_path_still_covers_the_board_if_the_scraper_finds_nothing():
    """The fallback that made these postings visible in the first place.

    Matching the path alone found nothing: njoyn routes every posting through
    the same xweb.asp, so only the query tells a job from the board itself.
    """
    made = board({NJOYN_URL: NJOYN_BOARD}, ats=ATSName.NJOYN, url=NJOYN_URL)

    assert len(await scrape_links(made)) == 2

    generic = board({NJOYN_URL: NJOYN_BOARD}, url=NJOYN_URL)

    assert await scrape_links(generic) == []


DEEZER_URL = "https://www.deezerjobs.com/fr/offres/"

#: Deezer's WordPress plugin: the posting id lives entirely in the query
#: string, and the path carries no slug at all for JOB_URL_RE's path-only
#: match to land on.
DEEZER_BOARD = page(
    "<a href='/fr/details-doffre/?jid=7485457'>Design System Manager</a>"
    "<a href='/fr/details-doffre/?jid=7629174'>Senior Front End Engineer</a>"
    "<a href='/fr/'>Home</a>"
    "<a href='/fr/details-doffre/?utm_source=abc'>Not a posting</a>"
)


async def test_links_falls_back_to_a_query_string_job_id_when_no_ats_is_known():
    """Deezer's shape: no vendor JOB_PATH override, id only in `?jid=`.

    JOB_URL_RE alone never matches -- there is no path slug after the job
    word for its trailing /{_JOB_SLUG} to land on -- so scrape_links needs
    its own query-aware fallback, not just a widened JOB_URL_RE.
    """
    jobs = _dedupe(await scrape_links(board({DEEZER_URL: DEEZER_BOARD},
                                      url=DEEZER_URL)))

    assert [job.url for job in jobs] == [
        "https://www.deezerjobs.com/fr/details-doffre/?jid=7485457",
        "https://www.deezerjobs.com/fr/details-doffre/?jid=7629174",
    ]


async def test_query_id_fallback_is_skipped_when_an_ats_already_has_a_shape():
    """A vendor JOB_PATH override already says exactly where its ids live --
    the generic query-id guess must not run alongside it and risk a false
    positive on a board that already has a precise answer."""
    jobs = await scrape_links(board({DEEZER_URL: DEEZER_BOARD},
                              ats=ATSName.NJOYN, url=DEEZER_URL))

    assert jobs == []


# ======================================================================
# Strategy 1f: WordPress REST -- a platform, not an ATS
# ======================================================================


WP_ROOT = "https://carrieres.acme.com"
WP_TYPES = f"{WP_ROOT}/wp-json/wp/v2/types"

#: Any real WordPress page ships its theme assets out of wp-content. That
#: marker is what opts a board into the REST probe, so the double has to carry
#: it -- without a board page at all there is nothing to recognise.
WP_BOARD_PAGE = page(
    '<a href="/nos-offres/">Nos offres</a>',
    '<link rel="stylesheet" href="/wp-content/themes/acme/style.css">',
)


def wordpress_board(type_name="job", count=2, **extra):
    posts = [
        {"link": f"{WP_ROOT}/{type_name}/dev-{n}-h-f/",
         "title": {"rendered": f"D&#233;veloppeur {n} &#8211; Lyon"}}
        for n in range(count)
    ]
    pages = {
        f"{WP_ROOT}/": WP_BOARD_PAGE,
        WP_TYPES: json.dumps({"post": {}, "page": {}, type_name: {}}),
        f"{WP_ROOT}/wp-json/wp/v2/{type_name}?per_page=100&page=1":
            json.dumps(posts),
    }
    pages.update(extra)

    return board(pages, url=f"{WP_ROOT}/")


async def test_wordpress_reads_past_forty_pages():
    """Benin Digital has 4,127 posts over 42 pages. A 40-page ceiling stopped at
    4,000 and reported nothing, so the walk must run until a short page."""
    total = 4127
    pages = {
        f"{WP_ROOT}/": WP_BOARD_PAGE,
        WP_TYPES: json.dumps({"job": {}}),
    }

    for page in range(1, 43):
        chunk = [
            {"link": f"{WP_ROOT}/job/offre-{n}/",
             "title": {"rendered": f"Offre {n}"}}
            for n in range((page - 1) * 100, min(page * 100, total))
        ]
        pages[f"{WP_ROOT}/wp-json/wp/v2/job?per_page=100&page={page}"] = json.dumps(chunk)

    made = board(pages, url=f"{WP_ROOT}/")

    jobs = await scrape_wordpress(made)

    assert len(jobs) == total
    assert len(made.session.requested) == 1 + 1 + 42  # root, types, pages 1-42


async def test_wordpress_discovers_the_post_type_rather_than_guessing_it():
    """The type name is the site owner's choice: "job" here, "offres" on
    leboncoin. Both are real boards in the corpus."""
    made = wordpress_board(type_name="offres")

    jobs = await scrape_wordpress(made)

    assert WP_TYPES in made.session.requested
    assert jobs[0].url == f"{WP_ROOT}/offres/dev-0-h-f/"
    assert jobs[0].via == "wordpress"


async def test_wordpress_reads_the_ads_not_the_recruiter_pages():
    """mercato lists cabinet-recrutement (513 office pages) before annonce."""
    made = wordpress_board(type_name="annonce", count=1, **{
        WP_TYPES: json.dumps({"post": {}, "cabinet-recrutement": {},
                              "annonce": {}}),
    })

    jobs = await scrape_wordpress(made)

    assert [job.url for job in jobs] == [f"{WP_ROOT}/annonce/dev-0-h-f/"]
    assert not any("cabinet" in url for url in made.session.requested)


async def test_wordpress_unescapes_the_rendered_title():
    """WP escapes entities; raw these read "Go developer &#8211; Team"."""
    jobs = await scrape_wordpress(wordpress_board())

    assert jobs[0].title == "Développeur 0 – Lyon"


async def test_wordpress_ignores_a_site_with_no_job_shaped_post_type():
    made = board(
        {f"{WP_ROOT}/": WP_BOARD_PAGE,
         WP_TYPES: json.dumps({"post": {}, "page": {}, "attachment": {}})},
        url=f"{WP_ROOT}/",
    )

    assert await scrape_wordpress(made) == []


async def test_wordpress_is_skipped_when_the_site_is_not_wordpress():
    assert await scrape_wordpress(board({}, url=f"{WP_ROOT}/")) == []


async def test_wordpress_probe_is_skipped_when_the_page_has_no_wp_marker():
    """The probe is a request spent on every board, and 25 of the 35 in the
    corpus are not WordPress. A page with no wp- marker never gets one."""
    made = board(
        {f"{WP_ROOT}/": page("<a href='/jobs/dev-senior'>Dev</a>"),
         WP_TYPES: json.dumps({"post": {}, "job": {}})},
        url=f"{WP_ROOT}/",
    )

    assert await scrape_wordpress(made) == []
    assert WP_TYPES not in made.session.requested


async def test_wordpress_runs_before_the_sitemap_so_postings_cost_one_request():
    """Both strategies recover a real title; the sitemap pays one request per
    posting to do it, so the cheaper one has to win."""
    made = wordpress_board(**{
        f"{WP_ROOT}/sitemap.xml": SITEMAP,
    })

    jobs = await made.scrape_board()

    assert [job.via for job in jobs] == ["wordpress", "wordpress"]
    assert f"{WP_ROOT}/sitemap.xml" not in made.session.requested


# ======================================================================
# Strategy 3: anchor links
# ======================================================================


BOARD_PAGE = page(
    "<a href='/jobs/8142223-chef-de-projet'>Chef de projet</a>"
    "<a href='/jobs/8142224-dev-senior'>Dev senior</a>"
    "<a href='/about'>About us</a>"
    "<a href='/jobs/8142223-chef-de-projet'>&gt;</a>"
)


async def test_links_filters_by_the_ats_job_pattern():
    # BOARD_PAGE's chevron anchor points at the same URL as the first
    # posting; scrape_links keeps both raw rows (dedup is _dedupe's job, one
    # layer up), so the first title wins once deduped.
    jobs = _dedupe(await scrape_links(board(
        {"https://acme.fr/jobs": BOARD_PAGE}, ats=ATSName.TEAMTAILOR
    )))

    assert [job.title for job in jobs] == ["Chef de projet", "Dev senior"]
    assert all(job.via == "links" and job.place is None for job in jobs)


async def test_links_falls_back_to_the_generic_job_shape_for_an_unknown_ats():
    jobs = _dedupe(await scrape_links(board({"https://acme.fr/jobs": BOARD_PAGE})))

    assert len(jobs) == 2


#: Capgemini's page, cut down: every job-shaped link is in the site menus or
#: the header search widget, and the listing itself is drawn in JS.
MENU_ONLY_PAGE = page(
    "<header><div id='navigation'>"
    "<a href='/careers/why-join-capgemini/'>Why join Capgemini</a></div>"
    "<div role='search'><a href='/careers/join-us/'>Job offers</a></div>"
    "</header>"
    "<nav><a href='/careers/join-capgemini/interview-tips/'>Interview tips</a>"
    "</nav>"
    "<div role='navigation'><a href='/careers/life-at-capgemini/'>Life</a>"
    "</div>"
    "<footer><a href='/careers/candidate-privacy-notice'>Privacy</a></footer>"
)


async def test_a_board_on_a_bot_refusing_host_is_not_scraped():
    # APEC answers bots with a DataDome captcha: no strategy may touch it,
    # job-shaped links on the page or not.
    apec = "https://www.apec.fr/candidat/recherche-emploi.html/emploi?motsCles=x"
    made = board({apec: BOARD_PAGE}, url=apec)

    assert await made.scrape_board() == []
    assert made.session.requested == []


async def test_links_ignores_menu_banner_and_footer_links():
    # Left in, these made Capgemini a 15-job board, so it never reached
    # no_jobs.csv and RenderBoards never rendered it.
    assert await scrape_links(board({"https://acme.fr/jobs": MENU_ONLY_PAGE})) == []


async def test_links_keeps_postings_in_a_card_s_own_header():
    # TOHTEM, proxiad and the rest of one platform's boards: a <header>
    # inside an <article> is the card's, not the page banner.
    listing = page(
        "<header><nav><a href='/careers/why-join-us'>Why join us</a></nav>"
        "</header><main>"
        "<article><header><a href='/offres/ingenieur-devops-h-f'>"
        "Ingénieur DevOps H/F</a></header></article>"
        "<section><footer><a href='/offres/scrum-master-h-f'>Scrum Master"
        "</a></footer></section></main>"
    )

    jobs = await scrape_links(board({"https://acme.fr/jobs": listing}))

    assert [job.title for job in jobs] == ["Ingénieur DevOps H/F",
                                           "Scrum Master"]


async def test_links_skips_a_site_footer_inside_main():
    # hellowork: its footer sits in <main>, its offer cards are a <header>
    # in <main>. Soors, sogescot and synchrone filed the footer as jobs.
    listing = page(
        "<main><div><header><a href='/fr-fr/emplois/82121281.html'>"
        "Data Engineer H/F</a></header></div>"
        "<footer><a href='/fr-fr/emploi/index-categorie.html'>"
        "Offres d'emploi par métier</a></footer></main>"
    )

    jobs = await scrape_links(board({"https://acme.fr/jobs": listing}))

    assert [job.title for job in jobs] == ["Data Engineer H/F"]


#: URL shapes taken from real boards in the fixture corpus. Reproduced inline
#: because the HTML corpus itself is gitignored -- only feeds/ is committed.
AVATURE_PAGE = page(
    "<a href='/en_US/externaljobs/JobDetail/498916'>Architecte Cyber f/h</a>"
    "<a href='/de_DE/externaljobs/JobDetail/512004'>Data Engineer m/w</a>"
    "<a href='/en_US/externaljobs/SearchJobs/'>Search jobs</a>"
    "<a href='https://www.siemens.com/global/en/company/jobs/faq.html'>"
    "FAQs &amp; Support</a>"
)

RADANCY_PAGE = page(
    "<a href='/job/villeurbanne/sr-staff-engineer-f-m/44408/95396147344'>"
    "Sr Staff Engineer</a>"
    "<a href='/search-jobs'>Search jobs</a>"
    "<a href='/software-engineering-jobs'>Software engineering</a>"
    "<a href='/saved-jobs'>Saved jobs</a>"
)


async def test_avature_postings_are_missed_entirely_without_its_job_path():
    """The generic shape cannot reach an Avature posting at all.

    "externaljobs" is not a job word even with the prefix allowance, so the
    generic pass finds nothing here. It used to return the marketing FAQ page
    instead -- worse than nothing, since the board then looked scraped -- and
    the slug guard now rejects that too ("faq.html" is neither hyphenated nor
    an id).
    """
    generic = await scrape_links(board({"https://jobs.siemens.com/x": AVATURE_PAGE},
                                 url="https://jobs.siemens.com/x"))

    assert generic == []

    tuned = await scrape_links(board({"https://jobs.siemens.com/x": AVATURE_PAGE},
                               ats=ATSName.AVATURE,
                               url="https://jobs.siemens.com/x"))

    assert [job.url for job in tuned] == [
        "https://jobs.siemens.com/en_US/externaljobs/JobDetail/498916",
        "https://jobs.siemens.com/de_DE/externaljobs/JobDetail/512004",
    ]


ASHBY_PAGE = page(
    "<a href='https://jobs.ashbyhq.com/notion/"
    "a59ae31e-059e-4f6b-84a7-0fa9db88c72b'>Software Engineer</a>"
    "<a href='https://jobs.ashbyhq.com/notion/"
    "9fe70944-f84f-421c-8168-bbf21d4b4ca4'>Product Designer</a>"
    "<a href='/careers'>All careers</a>"
)


async def test_ashby_postings_are_missed_entirely_without_its_job_path():
    """Ashby puts "jobs" in the hostname, not the path -- the generic shape
    looks only at the path, so it finds nothing here."""
    generic = await scrape_links(board({"https://notion.com/careers": ASHBY_PAGE},
                                 url="https://notion.com/careers"))

    assert generic == []

    tuned = await scrape_links(board({"https://notion.com/careers": ASHBY_PAGE},
                               ats=ATSName.ASHBY,
                               url="https://notion.com/careers"))

    assert [job.url for job in tuned] == [
        "https://jobs.ashbyhq.com/notion/a59ae31e-059e-4f6b-84a7-0fa9db88c72b",
        "https://jobs.ashbyhq.com/notion/9fe70944-f84f-421c-8168-bbf21d4b4ca4",
    ]


async def test_radancy_job_path_keeps_listing_pages_out():
    """/search-jobs and /software-engineering-jobs are collections, not
    postings, and the generic shape lets the last one through."""
    jobs = await scrape_links(board({"https://careers.synopsys.com/x": RADANCY_PAGE},
                              ats=ATSName.RADANCY,
                              url="https://careers.synopsys.com/x"))

    assert [job.url for job in jobs] == [
        "https://careers.synopsys.com/job/villeurbanne/"
        "sr-staff-engineer-f-m/44408/95396147344"
    ]


async def test_links_skips_anchors_whose_label_is_not_a_title():
    """The `>` chevron points at a real posting and must still be dropped."""
    jobs = await scrape_links(board(
        {"https://acme.fr/jobs": BOARD_PAGE}, ats=ATSName.TEAMTAILOR
    ))

    assert ">" not in [job.title for job in jobs]


async def test_links_keeps_the_posting_when_the_label_is_empty():
    """An out-of-range label is a reason to distrust the title, not drop the
    posting -- same trade the boilerplate branch makes.

    Legrand's Oracle CX cards put the title in a nested element and leave the
    anchor's own text empty; before this the length guard `continue`d past
    the fallback chain below it and every one of these postings vanished.
    """
    jobs = await scrape_links(board(
        {"https://acme.fr/jobs": page(
            "<div class='card'><h3>Ingenieur DevOps</h3>"
            "<a href='/jobs/8142223-ingenieur-devops'></a></div>"
        )},
        ats=ATSName.TEAMTAILOR,
    ))

    assert [job.title for job in jobs] == ["Ingenieur DevOps"]


async def test_links_keeps_the_posting_when_the_label_is_the_whole_card():
    """An anchor that wraps an entire card renders hundreds of characters of
    text -- ferchau's shape. That must fall back to the slug, not disappear.
    """
    jobs = await scrape_links(board(
        {"https://acme.fr/jobs": page(
            "<a href='/jobs/8142223-ingenieur-devops'>"
            + "Ingenieur DevOps. " * 20 +
            "</a>"
        )},
        ats=ATSName.TEAMTAILOR,
    ))

    assert [job.title for job in jobs] == ["Ingenieur Devops"]


#: A posting page linking back to itself by fragment, as Radancy boards do.
POSTING_WITH_SECTION_NAV = page(
    "<a href='#anchor-overview'>Overview</a>"
    "<a href='#anchor-benefits'>Benefits</a>"
    "<a href='/job/lyon/dev-senior/44408/95675646064'>Career Areas</a>"
    "<a href='/job/paris/data-engineer/44408/98232395056'>Data Engineer</a>"
)


async def test_links_ignores_anchors_pointing_at_the_current_page():
    """Section jumps are navigation, and _dedupe strips the fragment.

    Without this the whole in-page nav collapses onto the posting being read
    and the first label wins, so a real job ends up titled "Career Areas".
    """
    here = "https://careers.synopsys.com/job/lyon/dev-senior/44408/95675646064"

    jobs = _dedupe(await scrape_links(board(
        {here: POSTING_WITH_SECTION_NAV}, ats=ATSName.RADANCY, url=here,
    )))

    assert [job.title for job in jobs] == ["Data Engineer"]


@pytest.mark.parametrize("label", [
    "Skip to main content", "Learn more", "En savoir plus", "Postuler",
    "APPLY NOW", "Voir l'offre", "Lire la suite",
])
async def test_links_falls_back_to_the_slug_when_the_label_is_boilerplate(label):
    """The posting is kept; only its label is distrusted.

    Inetum labels all 1620 of its postings "Lire la suite", so dropping the
    anchor would lose the entire board rather than just its titles.
    """
    jobs = await scrape_links(board(
        {"https://acme.fr/jobs": page(
            f"<a href='/jobs/8142223-chef-de-projet'>{label}</a>"
        )},
        ats=ATSName.TEAMTAILOR,
    ))

    assert [job.title for job in jobs] == ["Chef De Projet"]


#: Inetum's shape: the anchor says "Lire la suite", the title is a heading
#: beside it, and the slug is a bare UUID.
CARD_BOARD = page(
    "<div class='card'>"
    "  <h3>Senior Data Engineer</h3>"
    "  <span>Warsaw</span>"
    "  <a href='/fr/accueil/carrieres/c7d3cf7c-3fa8-43bf-b34b-91ff69500ce6"
    ".html'>Lire la suite</a>"
    "</div>"
)


async def test_links_takes_the_card_heading_when_the_label_is_boilerplate():
    """The slug is a UUID here, so without the heading these 1442 Inetum
    rows read "C7d3cf7c 3fa8 43bf B34b 91ff69500ce6"."""
    jobs = await scrape_links(board({"https://www.inetum.com/x": CARD_BOARD},
                              url="https://www.inetum.com/x"))

    assert [job.title for job in jobs] == ["Senior Data Engineer"]


async def test_links_still_prefers_the_anchor_label_over_the_card_heading():
    """A card heading may be a section title; the link's own text wins."""
    marked = page(
        "<div><h3>Nos offres</h3>"
        "<a href='/offres/data-engineer-h-f'>Data Engineer H/F</a></div>"
    )

    jobs = await scrape_links(board({"https://acme.fr/x": marked},
                              url="https://acme.fr/x"))

    assert [job.title for job in jobs] == ["Data Engineer H/F"]


async def test_links_prefers_a_real_label_over_the_slug():
    """Both anchors point at one posting; _dedupe keeps the first.

    Boards put the card heading before the "read more" button, so the real
    title is the one that survives.
    """
    jobs = _dedupe(await scrape_links(board(
        {"https://acme.fr/jobs": page(
            "<a href='/jobs/8142223-chef-de-projet'>Chef de projet</a>"
            "<a href='/jobs/8142223-chef-de-projet'>Learn more</a>"
        )},
        ats=ATSName.TEAMTAILOR,
    )))

    assert [job.title for job in jobs] == ["Chef de projet"]


# ======================================================================
# Strategy 4: browser render -- opt-in, last resort
# ======================================================================


class FakeRenderer:
    """A Renderer that counts its calls. No browser is ever launched here.

    Same signature as job_scraper.render.render and detector.Renderer, so the
    suite exercises the wiring without Playwright installed.
    """

    def __init__(self, html=None, json_bodies=()):
        self.html = html
        self.json_bodies = list(json_bodies)
        self.calls = []

    async def __call__(self, url: str, on_json=None):
        self.calls.append(url)

        if on_json is not None:
            for body in self.json_bodies:
                on_json(body)

        return self.html


#: A JS shell: the anchors the board really has arrive only after rendering.
SHELL_PAGE = page("<div id='root'></div>")


async def test_rendering_is_off_unless_a_renderer_is_supplied():
    """The default Board stays byte-identical on a browser-less machine."""
    made = board({"https://acme.fr/jobs": SHELL_PAGE})

    assert made.render is None
    assert await made.scrape_board() == []


async def test_the_browser_runs_only_after_every_cheaper_strategy_is_empty():
    """It is the most expensive strategy by orders of magnitude. A board the
    anchors already cover must never pay for it."""
    renderer = FakeRenderer(BOARD_PAGE)
    made = board({"https://acme.fr/jobs": BOARD_PAGE}, render=renderer)

    jobs = await made.scrape_board()

    assert [job.via for job in jobs] == ["links", "links"]
    assert renderer.calls == []


async def test_the_browser_recovers_a_board_whose_listing_is_drawn_in_js():
    """The ~13 uncovered boards in the corpus all fail this way: the served
    HTML is a shell, and the postings exist only after the JS runs."""
    renderer = FakeRenderer(BOARD_PAGE)
    made = board({"https://acme.fr/jobs": SHELL_PAGE}, render=renderer)

    jobs = await made.scrape_board()

    assert renderer.calls == ["https://acme.fr/jobs"]
    assert [job.title for job in jobs] == ["Chef de projet", "Dev senior"]


async def test_rendered_via_is_not_links_so_a_browser_only_board_stays_visible():
    """Same reason `via` distinguishes feed from sitemap: a board that cannot
    be scraped without a browser must not read like an ordinary anchor page."""
    made = board(
        {"https://acme.fr/jobs": SHELL_PAGE},
        render=FakeRenderer(BOARD_PAGE),
    )

    assert all(job.via == "rendered" for job in await made.scrape_board())


#: A listing the page's own XHR returned: no anchors anywhere in the DOM.
LISTING_JSON = (
    '{"jobs": [{"title": "Chef de projet", "location": "Lyon",'
    ' "url": "/offres/8142223"},'
    ' {"title": "Dev senior", "location": "Paris",'
    ' "url": "/offres/8142224"}]}'
)
#: The same page's menu data: title/url pairs with no posting fields.
MENU_JSON = '{"nav": [{"name": "Accueil", "url": "/"}]}'


async def test_a_listing_that_only_arrives_as_json_is_recovered():
    """The browser saw the listing as an XHR body, not as anchors."""
    made = board(
        {"https://acme.fr/jobs": SHELL_PAGE},
        render=FakeRenderer(SHELL_PAGE, json_bodies=[LISTING_JSON, MENU_JSON]),
    )

    jobs = await made.scrape_board()

    assert [job.title for job in jobs] == ["Chef de projet", "Dev senior"]
    assert all(job.via == "rendered" for job in jobs)
    assert jobs[0].url == "https://acme.fr/offres/8142223"


async def test_json_is_not_read_when_the_anchors_already_gave_jobs():
    made = board(
        {"https://acme.fr/jobs": SHELL_PAGE},
        render=FakeRenderer(BOARD_PAGE, json_bodies=[LISTING_JSON]),
    )

    jobs = await made.scrape_board()

    assert [job.title for job in jobs] == ["Chef de projet", "Dev senior"]
    assert all(job.url.startswith("https://acme.fr/jobs/") for job in jobs)


async def test_a_failed_render_yields_nothing_rather_than_raising():
    """render() returns None for a timeout, a crashed page, or no browser at
    all -- none of which may kill a hundred-board run."""
    made = board({"https://acme.fr/jobs": SHELL_PAGE}, render=FakeRenderer())

    assert await made.scrape_board() == []
    # Kept for diagnose: a failed render must not read like an empty page.
    assert made.render_ran is True and made.rendered_html is None


EMBED_URL = "https://hr.example/search/index"
EMBED_PAGE = page(
    "<a href='/6483/1/data-engineer'>Data engineer</a>"
    "<a href='https://hr.example/jobs/6482-dev-senior'>Dev senior</a>"
)


async def test_a_listing_iframe_is_scraped_as_a_board_of_its_own():
    """Région Hauts-de-France's careers page holds only a Gestmax iframe;
    the postings live in the frame's own document."""
    made = board({
        "https://acme.fr/jobs": page(f"<iframe src='{EMBED_URL}'></iframe>"),
        EMBED_URL: EMBED_PAGE,
    })

    jobs = await made.scrape_board()

    assert [job.title for job in jobs] == ["Dev senior"]
    assert all(job.via == "links" for job in jobs)
    # On a vendor host the sitemap is the vendor's whole site.
    assert not any(url.startswith("https://hr.example/sitemap")
                   for url in made.session.requested)


async def test_a_video_iframe_is_never_followed():
    youtube = "https://www.youtube.com/embed/abc"
    made = board({"https://acme.fr/jobs": page(
        f"<iframe src='{youtube}'></iframe>")})

    assert await made.scrape_board() == []
    assert youtube not in made.session.requested


async def test_an_iframe_that_only_exists_after_render_is_followed():
    """Lille Métropole's Gestmax frame is injected by script."""
    made = board(
        {"https://acme.fr/jobs": SHELL_PAGE, EMBED_URL: EMBED_PAGE},
        render=FakeRenderer(page(f"<iframe src='{EMBED_URL}'></iframe>")),
    )

    assert [job.title for job in await made.scrape_board()] == ["Dev senior"]


async def test_the_rendered_page_is_kept_when_it_holds_no_postings():
    drawn = page("<div id='root'><a href='/about'>About</a></div>")
    made = board({"https://acme.fr/jobs": SHELL_PAGE},
                 render=FakeRenderer(drawn))

    assert await made.scrape_board() == []
    assert made.render_ran is True and made.rendered_html == drawn


async def test_the_renderer_reaches_the_detector_too(monkeypatch):
    """ATSDetector has its own rendered-retry path; handing it the same
    renderer can name an ATS on a shell page and so unlock a feed."""
    seen = {}

    class SpyDetector:
        def __init__(self, render=None, session=None):
            seen["render"] = render
            seen["session"] = session

        async def detect(self, url):
            return DetectionResult(
                input_url=url, final_url=url,
                detected_ats=None, confidence=0.0, scores={},
            )

    monkeypatch.setattr("job_scraper.board.ATSDetector", SpyDetector)

    renderer = FakeRenderer()
    await board({}, render=renderer).detect_ats()

    assert seen["render"] is renderer


# ======================================================================
# Dispatch -- the guard this design rests on
# ======================================================================


FEED_BOARD = {
    "https://boards-api.greenhouse.io/v1/boards/acme/jobs": GREENHOUSE_BODY,
    "https://boards.greenhouse.io/acme": BOARD_PAGE,
    "https://boards.greenhouse.io/sitemap.xml": SITEMAP,
}


async def test_dispatch_prefers_the_feed_over_sitemap_and_links():
    made = board(FEED_BOARD, ats=ATSName.GREENHOUSE,
                 url="https://boards.greenhouse.io/acme")

    jobs = await made.scrape_board()

    assert [job.via for job in jobs] == ["feed"]
    # The cheaper path won outright: no sitemap discovery was paid for.
    assert "https://boards.greenhouse.io/sitemap.xml" not in (
        made.session.requested
    )


async def test_via_records_a_fallback_so_a_broken_feed_is_visible():
    """A named ATS scraped by anchors must not look like a normal result.

    This is the whole reason `via` exists -- otherwise "fallback" quietly
    becomes the bucket for everything and a real ATS is scraped badly forever.
    """
    made = board(
        {"https://boards.greenhouse.io/acme": BOARD_PAGE},
        ats=ATSName.GREENHOUSE,
        url="https://boards.greenhouse.io/acme",
    )

    jobs = await made.scrape_board()

    assert jobs and all(job.via == "links" for job in jobs)


async def test_the_board_page_is_fetched_once_for_all_strategies():
    """wordpress, sitemap and links all want the same document. Before the
    Board cached it they each fetched their own copy."""
    url = "https://acme.fr/jobs"
    made = board({url: BOARD_PAGE}, url=url)

    await made.scrape_board()

    assert made.session.requested.count(url) == 1


async def test_a_dead_board_page_is_not_re_fetched_by_every_strategy():
    """None is a real cached value here, so a plain None-check would send each
    strategy in turn back out to the same broken board."""
    url = "https://acme.fr/jobs"
    made = board({}, url=url)

    assert await made.scrape_board() == []
    assert made.html is None
    assert made.session.requested.count(url) == 1


def test_every_detectable_ats_has_a_slot():
    """A new registry entry must not silently arrive with no scraping plan.

    Every ATS the detector can name is a FEEDS row, a VENDOR_SCRAPERS
    function, or a VENDOR_NOTES entry saying what was probed and why there is
    no scraper yet. The third is how a known gap stays a recorded decision
    instead of an oversight.
    """
    missing = [
        name for name in ATS_NAMES
        if name not in FEEDS
        and name not in VENDOR_SCRAPERS
        and name not in VENDOR_NOTES
    ]

    assert not missing, f"no scraping plan for: {missing}"


def test_no_ats_is_claimed_by_both_tables():
    """Two dispatch tables, disjoint -- otherwise one silently shadows the
    other and a working feed can be masked by an unwritten stub."""
    assert not set(FEEDS) & set(VENDOR_SCRAPERS)


async def test_an_unwritten_vendor_scraper_falls_through_instead_of_crashing():
    """The reason NotImplementedError is caught.

    Teamtailor has no vendor scraper, but its boards scrape fine from a
    sitemap. Letting the stub propagate would take those from 51 jobs to a
    traceback.
    """
    made = board(
        {
            "https://acme.fr/sitemap.xml": SITEMAP,
            "https://acme.fr/jobs/842306": POSTING,
        },
        ats=ATSName.TEAMTAILOR,
    )

    jobs = await made.scrape_board()

    assert jobs and all(job.via == "sitemap" for job in jobs)


def test_vendor_notes_carry_their_lead():
    """The note is the point -- an empty entry teaches nothing.

    These used to be functions that raised NotImplementedError so the caller
    could catch it. The research survived the rewrite; the control flow did
    not need to.
    """
    assert "API key" in VENDOR_NOTES[ATSName.TEAMTAILOR]
    assert all(note.strip() for note in VENDOR_NOTES.values())


def test_notes_never_shadow_a_real_scraper():
    """A note is documentation. The moment one names an ATS that also has a
    scraper, the reader cannot tell which is live."""
    assert not set(VENDOR_NOTES) & set(VENDOR_SCRAPERS)
    assert not set(VENDOR_NOTES) & set(FEEDS)


async def test_a_board_with_nothing_returns_no_jobs_rather_than_raising():
    made = board({}, ats=ATSName.GREENHOUSE,
                 url="https://boards.greenhouse.io/acme")

    assert await made.scrape_board() == []


@pytest.mark.parametrize("url,expected", [
    # Personio blocks the detector's fetch with a 429 and a redirect to
    # marketing, so without this its working XML feed is never reached.
    ("https://personio.jobs.personio.de/", ATSName.PERSONIO),
    ("https://breezy.breezy.hr/", ATSName.BREEZY),
    ("https://acme.wd3.myworkdayjobs.com/careers", ATSName.WORKDAY),
    ("https://healthforce.applytojob.com/apply", ATSName.JAZZHR),
    # An employer's own careers domain says nothing about the ATS behind it --
    # guessing here is exactly what detector.py scores evidence to avoid.
    ("https://careers.acme.com/jobs", None),
    # Suffix, not substring: notpersonio.de is not personio.
    ("https://www.notpersonio.de/jobs", None),
])
def test_host_alone_names_the_ats_when_the_page_cannot_be_read(url, expected):
    assert _ats_from_host(url) == expected


def test_dedupe_collapses_fragments_and_trailing_slashes():
    jobs = [
        Job("acme", "Dev", "https://acme.fr/jobs/1"),
        Job("acme", "Dev again", "https://acme.fr/jobs/1/"),
        Job("acme", "Dev thrice", "https://acme.fr/jobs/1#apply"),
        Job("acme", "Other", "https://acme.fr/jobs/2"),
    ]

    assert [job.title for job in _dedupe(jobs)] == ["Dev", "Other"]


# ======================================================================
# Strategy 1e: Welcome to the Jungle -- Algolia, with a rename fallback
# ======================================================================


WTTJ_BOARD_URL = "https://www.welcometothejungle.com/fr/companies-v1/acme/jobs"

WTTJ_HIT = {
    "name": "Ingénieur Logiciel",
    "slug": "ingenieur-logiciel_paris",
    "summary": "Rejoignez notre équipe.",
    "profile": "Vous avez 3 ans d'expérience.",
    "key_missions": ["Concevoir des API.", "Écrire des tests."],
    "offices": [{"city": "Paris"}],
}


def _algolia_page(filters_by_hits):
    """Build a FakeSession page value that reads the request's own filter.

    Algolia POSTs to one fixed URL for every query; the fake has to branch on
    the request body, not the URL, or a slug retry can never be distinguished
    from the first attempt.
    """
    def responder(payload):
        params = payload["requests"][0]["params"]

        for needle, hits in filters_by_hits.items():
            if needle in params:
                return json.dumps({"results": [{"hits": hits}]})

        return json.dumps({"results": [{"hits": []}]})

    return responder


def wttj_board(**overrides):
    pages = {
        ALGOLIA_URL: _algolia_page({'organization.slug:"acme"': [WTTJ_HIT]}),
    }
    pages.update(overrides)

    return board(pages, ats=ATSName.WTTJ, url=WTTJ_BOARD_URL)


async def test_wttj_reads_the_slug_off_the_board_url():
    jobs = await scrape_wttj(wttj_board())

    assert jobs[0] == Job(
        company="acme",
        title="Ingénieur Logiciel",
        url=("https://www.welcometothejungle.com/fr/companies/acme/jobs/"
             "ingenieur-logiciel_paris"),
        place="Paris",
        via="wttj",
        description=(
            "Rejoignez notre équipe.\n\n"
            "Vous avez 3 ans d'expérience.\n\n"
            "- Concevoir des API.\n- Écrire des tests."
        ),
    )


async def test_wttj_falls_back_to_the_org_name_when_the_url_slug_has_moved():
    """swile.job_boards.csv still points at /lunchr/ from before the rename;
    Algolia's own organization.slug moved to "swile" and no longer answers to
    the old one, so a 0-hit slug query has to resolve through the org API."""
    made = wttj_board(**{
        ALGOLIA_URL: _algolia_page({
            'organization.name:"Acme Renamed"': [WTTJ_HIT],
        }),
        ORG_API.format(slug="acme"): json.dumps({
            "organization": {"name": "Acme Renamed"},
        }),
    })

    jobs = await scrape_wttj(made)

    assert jobs[0].title == "Ingénieur Logiciel"
    assert made.session.requested == [
        ALGOLIA_URL, ORG_API.format(slug="acme"), ALGOLIA_URL,
    ]


async def test_wttj_gives_up_quietly_when_the_org_cannot_be_resolved():
    assert await scrape_wttj(wttj_board(**{
        ALGOLIA_URL: _algolia_page({}),
        ORG_API.format(slug="acme"): json.dumps({"organization": {}}),
    })) == []


async def test_wttj_gives_up_quietly_with_no_slug_in_the_url():
    made = board(
        {ALGOLIA_URL: _algolia_page({})},
        ats=ATSName.WTTJ,
        url="https://www.welcometothejungle.com/fr/",
    )

    assert await scrape_wttj(made) == []


async def test_widget_and_form_iframes_are_never_followed():
    """Measured on 48 pages: a frame that is a review, form or player widget
    never holds a listing, and each one costs a detection and a fetch."""
    from job_scraper.board import listing_iframes

    html = page(
        "<iframe src='https://widget.trustpilot.com/trustboxes/x'></iframe>"
        "<iframe src='https://webforms.pipedrive.com/f/abc'></iframe>"
        "<iframe src='https://app.hubspot.com/feedback'></iframe>"
        "<iframe src='https://player.ausha.co/index.html?showId=1'></iframe>"
        "<iframe src='https://apply.workable.com/acme/'></iframe>"
    )

    assert listing_iframes(html, "https://acme.fr/jobs") == [
        "https://apply.workable.com/acme/"
    ]


TALENTSOFT_HOME = page(
    "<a href='/offre-de-emploi/ma-selection-offres.aspx'>Ma sélection</a>"
)
TALENTSOFT_LIST = page(
    "<a href='/offre-de-emploi/emploi-agent-de-restauration-h-f_6323.aspx'>"
    "Agent de restauration H/F</a>"
    "<a href='/offre-de-emploi/emploi-charge-d-operation_6324.aspx'>"
    "Chargé d'opération</a>"
)


async def test_a_talentsoft_board_reads_its_listing_page_when_the_home_has_none():
    from job_scraper.detector import ATSName

    made = board(
        {
            "https://rge.test/accueil.aspx": TALENTSOFT_HOME,
            "https://rge.test/offre-de-emploi/liste-toutes-offres.aspx"
            "?all=1&mode=layer": TALENTSOFT_LIST,
        },
        ats=ATSName.TALENTSOFT,
        url="https://rge.test/accueil.aspx",
    )

    jobs = await made.scrape_board()

    assert [job.title for job in jobs] == [
        "Agent de restauration H/F", "Chargé d'opération"
    ]
    assert all(job.via == "links" for job in jobs)


async def test_the_listing_page_is_fetched_only_for_its_own_ats():
    """Any other ATS must not spend a request on a Talentsoft path."""
    from job_scraper.detector import ATSName

    made = board(
        {"https://acme.test/careers": page("<p>nothing</p>")},
        ats=ATSName.LEVER,
        url="https://acme.test/careers",
    )

    assert await made._ats_listing() == []
    assert made.session.requested == []


async def test_the_talentsoft_pager_is_followed_until_it_wraps():
    """Measured on five tenants: page 1 holds 10 postings and the pager goes on
    to page 2; past the last page it wraps back to page 1, which adds nothing."""
    from job_scraper.detector import ATSName

    base = "https://rge.test/offre-de-emploi/liste-toutes-offres.aspx"
    made = board(
        {
            "https://rge.test/accueil.aspx": TALENTSOFT_HOME,
            base + "?all=1&mode=layer": TALENTSOFT_LIST,
            base + "?page=2&LCID=1036": page(
                "<a href='/offre-de-emploi/emploi-page-two_7001.aspx'>Page two</a>"),
            base + "?page=3&LCID=1036": TALENTSOFT_LIST,
        },
        ats=ATSName.TALENTSOFT,
        url="https://rge.test/accueil.aspx",
    )

    jobs = await made.scrape_board()

    assert [job.title for job in jobs] == [
        "Agent de restauration H/F", "Chargé d'opération", "Page two"
    ]


AVANADE_POSTING = (
    "<html><head><title>Sales Lead - Resources | Avanade</title>"
    "<meta property='og:title' content='Sales Lead - Resources'></head>"
    "<body><h1>Ignored heading</h1></body></html>"
)


async def test_an_anchor_without_a_label_takes_the_title_its_posting_states():
    """Avanade's job-details links carry no text; the slug is an id there."""
    from job_scraper.detector import ATSName

    made = board(
        {
            "https://av.test/career/search-jobs": page(
                "<a href='/en/career/job-details/R00342275'></a>"),
            "https://av.test/en/career/job-details/R00342275": AVANADE_POSTING,
        },
        ats=ATSName.AVATURE,
        url="https://av.test/career/search-jobs",
    )

    jobs = await made.scrape_board()

    assert [job.title for job in jobs] == ["Sales Lead - Resources"]


def test_page_title_prefers_json_ld_then_og_then_h1_and_ignores_site_suffix():
    from job_scraper.strategies.sitemap import is_id_title, page_title

    jsonld = ("<script type='application/ld+json'>"
              '{"@type": "JobPosting", "title": "Chef de projet"}</script>')

    assert page_title(page(jsonld + AVANADE_POSTING)) == "Chef de projet"
    assert page_title(AVANADE_POSTING) == "Sales Lead - Resources"
    assert page_title(page("<h1>Ingénieur</h1>")) == "Ingénieur"
    assert page_title(page("")) is None
    assert is_id_title("R00342275") and is_id_title("1384519833")
    assert is_id_title("") and not is_id_title("Comptable")


async def test_a_sitemap_posting_with_an_id_slug_reads_the_page_heading(monkeypatch):
    from job_scraper.strategies import sitemap

    async def fake_fetch(session, url):
        return page("<h1>Account Manager H/F</h1>")

    monkeypatch.setattr(sitemap, "fetch", fake_fetch)

    title, _ = await sitemap._detail(None, "https://jobs.acme.test/job/R5048332")

    assert title == "Account Manager H/F"


async def test_a_sitemap_posting_with_a_readable_slug_keeps_its_slug(monkeypatch):
    from job_scraper.strategies import sitemap

    async def fake_fetch(session, url):
        return page("<h1>Careers at Acme</h1>")

    monkeypatch.setattr(sitemap, "fetch", fake_fetch)

    title, _ = await sitemap._detail(None, "https://jobs.acme.test/job/hamburg-audit-assistant")

    assert title is None


def test_linked_ats_url_reads_a_teamtailor_bare_host_as_its_jobs_page():
    html = '<a href="https://devensys.teamtailor.com/">Jobs</a>'

    assert linked_ats_url(html, "https://www.devensys.com/carrieres") == (
        "https://devensys.teamtailor.com/jobs")


async def test_linked_ats_reads_a_vendor_with_no_feed_from_its_anchors():
    """Teamtailor has no public feed: the child board's anchors carry the list."""
    made = board({
        "https://www.devensys.com/carrieres": page(
            '<a href="https://devensys.teamtailor.com/">Jobs</a>'),
        "https://devensys.teamtailor.com/jobs": page(
            '<a href="/jobs/8479959-stage-marketing-evenementiel-h-f">'
            'Stage Marketing Evenementiel H F</a>'),
    }, url="https://www.devensys.com/carrieres")

    jobs = await made._linked_ats()

    assert [job.title for job in jobs] == ["Stage Marketing Evenementiel H F"]
    assert made.ats == ATSName.TEAMTAILOR
