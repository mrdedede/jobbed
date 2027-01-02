"""Playwright-backed Renderer for pages that draw their content in JS.

Optional by design. Nothing in the scraper imports this module at startup --
only the `--render` flag does, and Playwright itself is imported when the
first page is rendered. A machine with no browser installed runs the rest of
the project unchanged, which is the constraint requirements-render.txt records.

Install (not part of the default requirements):
    pip install -r job_scraper/requirements-render.txt && playwright install chromium

Usage:
    async with RenderPool() as pool:
        board = Board(company, url, render=pool.render)

One browser per pool, one context per page, and at most `contexts` pages in
flight: the browser is the expensive part (about 1.3 GB at 4 contexts) and a context is cheap. `pool.render` satisfies
detector.Renderer -- Callable[[str], Awaitable[Optional[str]]].
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from typing import Awaitable, Callable, Optional

from job_scraper.fetching import polite

log = logging.getLogger(__name__)


class RenderError(Exception):
    """A page the browser could not load or read.

    Raised by RenderPool.render, so a failed render is never mistaken for a
    page with no listings. The message names the cause.
    """

#: DOMContentLoaded, not networkidle: several boards (decathlon, casino) keep
#: at least one connection open indefinitely -- an analytics beacon, a
#: websocket -- so networkidle never fires and render() returns None on a
#: board whose listing finished rendering seconds earlier. `_settle` is what
#: waits for the listing's XHR instead.
WAIT_UNTIL = "domcontentloaded"

#: Per-page navigation ceiling in milliseconds.
TIMEOUT_MS = 30_000

#: Wall-clock ceiling in seconds for one page, load through last read. Only
#: goto is bounded by TIMEOUT_MS; content(), evaluate() and the CDP calls are
#: not, so one page that stops answering held a whole run until its deadline
#: killed it (exit 124), and a killed run writes nothing. It must cover the
#: load plus a full WALK_DEADLINE_S walk plus one last step, or the walk is
#: cancelled and its pages lost; 300 s leaves that margin.
# ponytail: per-page cap only; a browser that stops answering close() can
# still stall the cancel. Add a process-level kill if that ever shows up.
PAGE_BUDGET_S = 300

#: Pages rendered at once. Memory-bound: 1.3 GB at 4, 1.7 GB at 6 (M5).
DEFAULT_CONTEXTS = 4

#: The page counts as settled once its DOM signature is unchanged for
#: STABLE_POLLS polls POLL_MS apart, and never waits past SETTLE_MAX_MS. The
#: fixed 3.5 s + 1.75 s this replaces was about 88% of per-page time.
POLL_MS = 250
STABLE_POLLS = 3
SETTLE_MAX_MS = 6_000

#: Listing pages walked per render, first page included. A ceiling only: the
#: walk normally ends when the pager runs out or stops changing the list.
MAX_PAGES = 100

#: Seconds the pager walk may spend on one board. Past it the walk keeps the
#: pages it has read instead of being cancelled with nothing to show.
WALK_DEADLINE_S = 240

#: A pager click that hangs is a missing pager, not a failed render.
CLICK_TIMEOUT_MS = 2_000

#: Text of a control that advances a listing. Anchored, so a job titled
#: "NextGen Engineer" is never mistaken for a pager.
# ponytail: text-matched pager, English/French only; capture the listing's
# XHR and page it over HTTP if a board defeats this.
# The optional tail takes what sites append to the verb: "Afficher plus d'offres
# d'emploi" (nsi) was missed when the pattern ended at "afficher plus".
PAGER_TEXT = (r"^\s*(load more|show more|more jobs|next|voir plus"
              r"|afficher plus|plus d.offres|suivant)"
              r"(\s+(d.offres|d.emploi|jobs?|offers?|results?|positions?|postes?))*"
              r"\s*[›»>→]?\s*$")
#: Finds the first visible control whose text, or aria-label, is a pager, and
#: tags it so the caller can click it. Playwright's :text-matches did not
#: accept the full PAGER_TEXT (nsi's "Afficher plus d'offres d'emploi" was
#: missed while "Afficher plus" matched a hidden button), so the test runs here.
_PAGER_JS = """(pattern) => {
    const re = new RegExp(pattern, 'i');
    const els = [...document.querySelectorAll(
        'a[rel="next"], [aria-label*="next" i], button, a, [role="button"]')];
    const hit = els.find(e => e.getClientRects().length && (
        re.test((e.innerText || '').trim())
        || e.getAttribute('rel') === 'next'
        || /next/i.test(e.getAttribute('aria-label') || '')));

    if (!hit) return false;

    hit.setAttribute('data-jobbed-pager', '1');

    return true;
}"""

#: Resource types nobody reads the listing from.
BLOCKED_TYPES = {"image", "font", "media"}

#: Requests whose JSON bodies may hold a listing: what a page's own script
#: asks for after load. A document's JSON is not one, so it is not kept.
JSON_RESOURCE_TYPES = {"xhr", "fetch"}

#: Captured responses per page, and bytes per body. Caps, not tuned values:
#: a page that fetches more than this is a tracker farm, not a listing.
MAX_JSON_RESPONSES = 50
MAX_JSON_BYTES = 1_000_000

#: Something that changes while a listing is being built and not after.
_SIGNATURE_JS = ("document.body ? document.body.innerHTML.length + ':' + "
                 "document.querySelectorAll('a').length : ''")

Launch = Callable[[], Awaitable[object]]


def launch_args() -> list:
    """Chromium flags for running in a container.

    /dev/shm is 64 MB in a default container and Chromium crashes on heavy
    pages; --disable-dev-shm-usage moves that to /tmp. The sandbox needs
    kernel features a default container lacks, so it is switched off only
    where the image says so (CHROMIUM_NO_SANDBOX, set in the scrape target).
    """
    args = ["--disable-dev-shm-usage"]

    if os.environ.get("CHROMIUM_NO_SANDBOX") == "1":
        args.append("--no-sandbox")

    return args


class RenderPool:
    """A shared browser with a bounded number of concurrent pages."""

    def __init__(self, contexts: int = DEFAULT_CONTEXTS,
                 timeout: int = TIMEOUT_MS,
                 launch: Optional[Launch] = None) -> None:
        """
        Args:
            contexts: Pages rendered concurrently.
            timeout: Navigation timeout in milliseconds.
            launch: Coroutine returning a Playwright-like browser. Defaults
                to launching headless Chromium; tests pass a fake.
        """
        self.timeout = timeout
        self._launch = launch or self._launch_chromium
        self._slots = asyncio.Semaphore(contexts)
        self._lock = asyncio.Lock()
        self._browser = None
        self._playwright = None

    async def __aenter__(self) -> "RenderPool":
        return self

    async def __aexit__(self, *exc) -> None:
        await self.aclose()

    async def _launch_chromium(self):
        # Local import: this module must be importable for its docstring
        # alone, and this is the only place that needs Playwright present.
        from playwright.async_api import async_playwright

        self._playwright = await async_playwright().start()

        return await self._playwright.chromium.launch(args=launch_args())

    async def _get_browser(self, stale=None):
        """The live browser, (re)launching it under the lock if needed.

        Args:
            stale: A browser a caller just saw die. Only that one is
                replaced, so concurrent callers share one relaunch.
        """
        async with self._lock:
            if self._browser is None or self._browser is stale:
                if self._browser is not None:
                    try:
                        await self._browser.close()
                    except Exception:
                        pass

                self._browser = await self._launch()

            return self._browser

    async def render(self, url: str,
                     on_json: Optional[Callable[[str], None]] = None
                     ) -> Optional[str]:
        """Load a page and return its settled HTML.

        Args:
            url: Page to load.
            on_json: Called with the text of each XHR/fetch JSON response the
                page made while loading, in order. Those bodies are the data
                behind a client-side listing, which the HTML alone lacks.

        Returns:
            Rendered HTML. An empty listing is still a result: the page
            loaded, it just had no postings in it.

        Raises:
            RenderError: The browser is unavailable, or the page did not load
                or read (timeouts, crashed page, navigation that never
                settled). Callers decide whether that is a failure or just a
                log line.
        """
        async with self._slots:
            browser = None

            for attempt in range(2):
                try:
                    browser = await self._get_browser(stale=browser if attempt
                                                      else None)

                    return await asyncio.wait_for(
                        self._render_once(browser, url, on_json),
                        PAGE_BUDGET_S)
                except Exception as exc:
                    # Logged here, not only at the caller: the caller only
                    # sees None, which hides whether it was a timeout, a
                    # crashed page or a missing browser.
                    log.warning("render attempt %d failed for %s: %s: %s",
                                attempt + 1, url, type(exc).__name__, exc)

                    # Retry once, and only if the browser itself went away;
                    # a page that just fails (or runs past PAGE_BUDGET_S,
                    # which raises TimeoutError here) stays failed.
                    if (attempt or browser is None
                            or browser.is_connected()):
                        if isinstance(exc, asyncio.TimeoutError):
                            # str() of a bare TimeoutError is empty, which
                            # left "TimeoutError: " in the logs.
                            reason = (f"page exceeded its {PAGE_BUDGET_S} s "
                                      f"budget")
                        else:
                            reason = f"{type(exc).__name__}: {exc}"

                        raise RenderError(reason) from exc

    async def _render_once(self, browser, url: str,
                           on_json: Optional[Callable[[str], None]] = None
                           ) -> str:
        context = await browser.new_context(service_workers="block")

        try:
            await context.route("**/*", _block_heavy)
            page = await context.new_page()

            # Responses are collected as they arrive and their bodies read
            # only after the walk: a body is gone once the context closes.
            responses: list = []
            page.on("response", lambda response: _keep_json(responses, response))
            # CDP cache off: a plain context still lets Chromium serve cached
            # responses within one load, which makes a re-scraped board look
            # unchanged.
            cdp = await context.new_cdp_session(page)
            await cdp.send("Network.enable")
            await cdp.send("Network.setCacheDisabled", {"cacheDisabled": True})

            # Politeness is per host, as for plain fetches; only the load is
            # gated, not the settle.
            async with polite(url):
                await page.goto(url, wait_until=WAIT_UNTIL,
                                timeout=self.timeout)

            # Every page read, not just the last: "next" replaces the list
            # where scroll and "load more" grow it. dedupe() collapses the
            # overlap the growing kind leaves behind.
            html = await _read_settled(page,
                                       time.monotonic() + WALK_DEADLINE_S)

            if on_json is not None:
                await _emit_json(responses, on_json)

            return html
        finally:
            await context.close()

    async def aclose(self) -> None:
        """Close the browser. Safe to call twice."""
        async with self._lock:
            browser, self._browser = self._browser, None

            if browser is not None:
                try:
                    await browser.close()
                except Exception:
                    pass

            if self._playwright is not None:
                playwright, self._playwright = self._playwright, None
                await playwright.stop()


async def _block_heavy(route) -> None:
    if route.request.resource_type in BLOCKED_TYPES:
        await route.abort()
    else:
        await route.continue_()


def _keep_json(responses: list, response) -> None:
    """Note a response if it is a page-script JSON fetch within the cap."""
    if len(responses) >= MAX_JSON_RESPONSES:
        return

    if response.request.resource_type not in JSON_RESOURCE_TYPES:
        return

    if "json" in response.headers.get("content-type", "").lower():
        responses.append(response)


async def _emit_json(responses: list, on_json: Callable[[str], None]) -> None:
    """Hand each kept body to `on_json`. A body that cannot be read is skipped.

    Playwright refuses to return a body for some responses (redirects, ones
    the page aborted mid-stream); one unreadable response must not cost the
    others, nor the rendered HTML they came with.
    """
    for response in responses:
        try:
            text = await response.text()
        except Exception:
            continue

        if text and len(text) <= MAX_JSON_BYTES:
            on_json(text)


async def _pager(page):
    """The visible pager locator, or None when the listing has none."""
    found = await page.evaluate(_PAGER_JS, PAGER_TEXT)

    return page.locator('[data-jobbed-pager="1"]').first if found else None


async def _walk(page, deadline: Optional[float] = None) -> list:
    """Scroll, then click a pager, until the listing stops changing.

    Returns:
        The HTML of every listing page reached, at most MAX_PAGES. Never
        raises: a click that navigates away or hits a detached element ends
        the walk with the pages already read, as render() degrades too.
    """
    snapshots = [await page.content()]

    try:
        last = await page.evaluate(_SIGNATURE_JS)

        for _ in range(MAX_PAGES - 1):
            if deadline is not None and time.monotonic() >= deadline:
                break

            await page.mouse.wheel(0, 4000)
            await _settle(page)
            signature = await page.evaluate(_SIGNATURE_JS)

            if signature == last:
                pager = await _pager(page)

                if pager is None:
                    break

                await pager.click(timeout=CLICK_TIMEOUT_MS)
                await _settle(page)
                signature = await page.evaluate(_SIGNATURE_JS)

                # Covers a disabled "next" on the last page too.
                if signature == last:
                    break

            last = signature
            snapshots.append(await page.content())
    except Exception:
        pass

    return snapshots


#: Reads attempted when a page reloads itself while it is being read. Binance
#: redirects twice in its first second; a read that lands in that gap raises.
NAVIGATION_RETRIES = 3

#: Playwright's messages for a read that races a navigation.
NAVIGATION_ERRORS = ("Execution context was destroyed",
                     "page is navigating")


async def _read_settled(page, deadline: Optional[float] = None) -> str:
    """Settle and walk the page, waiting out a navigation that interrupts it."""
    for attempt in range(NAVIGATION_RETRIES):
        try:
            await _settle(page)

            return "\n".join(await _walk(page, deadline))
        except Exception as exc:
            if (attempt == NAVIGATION_RETRIES - 1
                    or not any(m in str(exc) for m in NAVIGATION_ERRORS)):
                raise

            await page.wait_for_load_state("load", timeout=TIMEOUT_MS)

    raise AssertionError("unreachable")


async def _settle(page) -> None:
    """Wait until the DOM stops changing, within SETTLE_MAX_MS."""
    last, stable, waited = None, 0, 0

    while waited < SETTLE_MAX_MS and stable < STABLE_POLLS:
        await page.wait_for_timeout(POLL_MS)
        waited += POLL_MS
        signature = await page.evaluate(_SIGNATURE_JS)
        stable = stable + 1 if signature == last else 0
        last = signature
