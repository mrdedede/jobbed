"""Strategy 3: enumerate postings from the site's sitemap, then read each one.

This carries 71% of every row scraped, and it is also the expensive path: the
sitemap gives URLs and nothing else, so a title costs one request per posting.
"""

from __future__ import annotations

import asyncio
import re
from html import unescape
from typing import TYPE_CHECKING, Dict, List, Optional, Tuple
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup

from job_scraper.fetching import (
    fetch,
    jobposting_place,
    jsonld_nodes,
    walk_jobpostings,
    first_string,
)
from job_scraper.models import Job
from job_scraper.urls import JOB_URL_RE, title_from_url

if TYPE_CHECKING:
    from job_scraper.board import Board

# Budget for sitemap discovery requests.
MAX_SITEMAP_REQUESTS = 4

# Minimum job URLs to treat as a valid sitemap.
MIN_JOB_URLS = 3

# Maximum detail postings to fetch individually (one request each).
MAX_DETAIL = 200

LOC_RE = re.compile(r"<loc>\s*([^<\s]+)\s*</loc>", re.I)


def job_urls_from_sitemap(xml: str) -> List[str]:
    """Extract job posting URLs from sitemap XML.

    Args:
        xml: Sitemap XML content.

    Returns:
        List of posting URLs matching job URL pattern.
    """
    seen: Dict[str, None] = {}

    # XML escapes `&` as `&amp;` inside <loc>; the regex doesn't decode it.
    for url in map(unescape, LOC_RE.findall(xml)):
        if JOB_URL_RE.search(urlparse(url).path or ""):
            seen.setdefault(url, None)

    return list(seen)


def _nested_sitemaps(xml: str) -> List[str]:
    """Find job-related child sitemaps from sitemap index.

    Args:
        xml: Sitemap index XML content.

    Returns:
        List of child sitemap URLs mentioning jobs.
    """
    return [
        url
        for url in map(unescape, LOC_RE.findall(xml))
        if url.lower().endswith(".xml")
        and re.search(r"job|offre|emploi|vacanc|career|stellen", url, re.I)
    ]


async def _find_sitemap_jobs(session, url: str) -> Optional[Tuple[str, List[str]]]:
    """Discover and crawl sitemaps for job URLs.

    Args:
        session: Shared httpx.AsyncClient.
        url: Starting URL to search for sitemaps.

    Returns:
        Tuple of (sitemap_url, job_urls) or None if no jobs found.
    """
    parsed = urlparse(url)
    root = f"{parsed.scheme}://{parsed.netloc}"
    budget = MAX_SITEMAP_REQUESTS

    queue = [
        urljoin(root, "/sitemap.xml"),
        urljoin(root, "/sitemap_index.xml"),
    ]
    # Children of a sitemap index. Drained before robots.txt is tried: a
    # `sitemap-jobs.xml` we already know about beats re-reading robots only to
    # be pointed back at the index we just parsed.
    nested: List[str] = []
    seen: set = set()
    robots_tried = False

    while budget > 0:
        if not queue:
            if nested:
                queue, nested = nested, []
            elif not robots_tried:
                robots_tried = True
                budget -= 1
                robots = await fetch(session, urljoin(root, "/robots.txt"))
                queue = [
                    urljoin(root, line)
                    for line in re.findall(
                        r"(?im)^\s*sitemap:\s*(\S+)", robots or ""
                    )
                ]
            else:
                return None

            continue

        target = queue.pop(0)

        if target in seen:
            continue

        seen.add(target)
        budget -= 1
        xml = await fetch(session, target)

        if not xml:
            continue

        jobs = job_urls_from_sitemap(xml)

        if len(jobs) >= MIN_JOB_URLS:
            return target, jobs

        nested.extend(_nested_sitemaps(xml))

    return None


def posting_fields(html: str) -> Tuple[Optional[str], Optional[str]]:
    """Extract title and place from a posting page's JobPosting JSON-LD.

    Args:
        html: Posting HTML.

    Returns:
        Tuple of (title, place), or (None, None) if the page publishes no
        JobPosting with a title.
    """
    soup = BeautifulSoup(html, "html.parser")

    for node in walk_jobpostings(jsonld_nodes(soup)):
        title = first_string(node.get("title"))

        if title:
            return title, jobposting_place(node)

    return None, None


#: A title that is only an id: Avanade's R00342275, a bare 10-digit number.
_ID_TITLE = re.compile(r"[A-Za-z]{0,3}[-_]?\d{4,}")


def is_id_title(title: Optional[str]) -> bool:
    """True when a title says nothing a reader could use: empty, or an id."""
    text = (title or "").strip()

    return not text or bool(_ID_TITLE.fullmatch(text))


def page_title(html: str) -> Optional[str]:
    """The title a posting page states for itself.

    Order: JSON-LD JobPosting, then og:title, then the first h1. The page's
    <title> is left out: it carries a site suffix ("... | Avanade").

    Args:
        html: Posting HTML.

    Returns:
        The title, or None if the page states none.
    """
    title, _ = posting_fields(html)

    if title:
        return title

    soup = BeautifulSoup(html, "html.parser")
    og = soup.find("meta", attrs={"property": "og:title"})

    if og and (og.get("content") or "").strip():
        return og["content"].strip()

    h1 = soup.find("h1")

    if h1 and h1.get_text(" ", strip=True):
        return h1.get_text(" ", strip=True)

    return None


async def _detail(session, url: str) -> Tuple[Optional[str], Optional[str]]:
    """Fetch one posting and read its structured fields.

    Args:
        session: Shared httpx.AsyncClient.
        url: Posting URL.

    Returns:
        Tuple of (title, place); both None if the page is dead or bare.
    """
    html = await fetch(session, url)

    if not html:
        return None, None

    title, place = await asyncio.to_thread(posting_fields, html)

    # Only an id slug is worth a page's own heading: a readable slug is already
    # a title, and the page's heading can be a site name.
    if not title and is_id_title(title_from_url(url)):
        title = await asyncio.to_thread(page_title, html)

    return title, place


async def scrape_sitemap(board: "Board") -> List[Job]:
    """Enumerate postings from a sitemap, then read each one's JSON-LD.

    The detail pass fans out with gather. It was serial, one blocking request
    per posting across every sitemap board, which made it the dominant
    wall-clock cost of an entire run -- up to ~6,400 round trips end to end.
    Every request goes to one host, so fetching.PER_HOST is what bounds it;
    gather returns in submission order, so the result still follows sitemap
    order.

    Args:
        board: Board instance with session and URL.

    Returns:
        List of Job results, or empty list if no sitemap found.
    """
    found = await _find_sitemap_jobs(board.session, board.url)

    if found is None:
        return []

    _, job_urls = found

    # One request per posting, so the cap is the real cost ceiling. Past it we
    # still emit the job, just with a slug title.
    detailed = job_urls[:MAX_DETAIL]

    if detailed:
        fields = list(await asyncio.gather(
            *(_detail(board.session, url) for url in detailed)
        ))
    else:
        fields = []

    # Pad so the zip below covers every URL, detailed or not.
    fields.extend((None, None) for _ in range(len(job_urls) - len(fields)))

    return [
        Job(
            company=board.company_name,
            title=title or title_from_url(url),
            url=url,
            place=place,
            via="sitemap",
        )
        for url, (title, place) in zip(job_urls, fields)
    ]
