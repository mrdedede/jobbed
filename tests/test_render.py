"""RenderPool: bounded contexts, blocking, recovery, no real browser."""

import asyncio
import re

import pytest

from job_scraper import render
from job_scraper.render import PAGER_TEXT, RenderError, RenderPool

pytestmark = pytest.mark.anyio


class FakeCDP:
    async def send(self, *args):
        pass


class FakeRequest:
    def __init__(self, kind):
        self.resource_type = kind


class FakeRoute:
    def __init__(self, kind):
        self.request = FakeRequest(kind)
        self.outcome = None

    async def abort(self):
        self.outcome = "abort"

    async def continue_(self):
        self.outcome = "continue"


class FakeMouse:
    async def wheel(self, x, y):
        pass


class FakeResponse:
    """A response as Playwright hands it to a `response` listener."""

    def __init__(self, resource_type, content_type, text, unreadable=False):
        self.request = FakeRequest(resource_type)
        self.headers = {"content-type": content_type}
        self._text, self._unreadable = text, unreadable

    async def text(self):
        if self._unreadable:
            raise RuntimeError("no body for this response")

        return self._text


class FakePage:
    def __init__(self, browser, context):
        self.browser, self.context = browser, context
        self.mouse = FakeMouse()
        self.url = None
        self._on_response = None

    def on(self, event, handler):
        if event == "response":
            self._on_response = handler

    async def goto(self, url, **kwargs):
        self.url = url

        # The page's requests happen while it loads, so the listener sees
        # them before the walk starts.
        for response in self.browser.responses:
            if self._on_response is not None:
                self._on_response(response)

        if self.browser.die_on and url in self.browser.die_on:
            self.browser.connected = False
            raise RuntimeError("Target closed")

        if url.endswith("/boom"):
            raise RuntimeError("navigation failed")

        await asyncio.sleep(0.01)

    async def wait_for_timeout(self, ms):
        await asyncio.sleep(0)

    async def evaluate(self, js):
        return "stable"

    async def content(self):
        return f"<html>{self.url}</html>"


class FakeContext:
    def __init__(self, browser):
        self.browser = browser
        self.router = None
        self.closed = False

    async def route(self, pattern, handler):
        self.router = handler

    async def new_page(self):
        return FakePage(self.browser, self)

    async def new_cdp_session(self, page):
        return FakeCDP()

    async def close(self):
        self.closed = True
        self.browser.open_contexts -= 1


class FakeBrowser:
    def __init__(self, die_on=(), responses=()):
        self.die_on = set(die_on)
        self.responses = list(responses)
        self.connected = True
        self.open_contexts = 0
        self.peak = 0
        self.contexts = []
        self.closed = False

    def is_connected(self):
        return self.connected

    async def new_context(self, **kwargs):
        self.open_contexts += 1
        self.peak = max(self.peak, self.open_contexts)
        context = FakeContext(self)
        self.contexts.append(context)

        return context

    async def close(self):
        self.closed = True


def pool_with(*browsers, **kwargs):
    queue = list(browsers)

    async def launch():
        return queue.pop(0)

    return RenderPool(launch=launch, **kwargs)


async def test_n_concurrent_renders_never_exceed_n_contexts():
    browser = FakeBrowser()

    async with pool_with(browser, contexts=3) as pool:
        results = await asyncio.gather(
            *(pool.render(f"https://h{n}.test/") for n in range(10)))

    assert results == [f"<html>https://h{n}.test/</html>" for n in range(10)]
    assert browser.peak == 3
    assert all(c.closed for c in browser.contexts)


async def test_a_failing_render_logs_its_cause(caplog):
    browser = FakeBrowser()

    async with pool_with(browser) as pool:
        with caplog.at_level("WARNING", logger="job_scraper.render"):
            with pytest.raises(RenderError):
                await pool.render("https://a.test/boom")

    assert "https://a.test/boom" in caplog.text
    assert "attempt 1 failed" in caplog.text


async def test_a_failing_page_raises_and_closes_its_context():
    browser = FakeBrowser()

    async with pool_with(browser) as pool:
        with pytest.raises(RenderError):
            await pool.render("https://a.test/boom")

        assert await pool.render("https://a.test/ok") is not None

    assert all(c.closed for c in browser.contexts)


async def test_a_killed_browser_is_relaunched_and_the_page_retried():
    first = FakeBrowser(die_on={"https://a.test/x"})
    second = FakeBrowser()

    async with pool_with(first, second) as pool:
        html = await pool.render("https://a.test/x")

    assert html == "<html>https://a.test/x</html>"
    assert first.closed


async def test_images_and_fonts_are_blocked():
    browser = FakeBrowser()

    async with pool_with(browser) as pool:
        await pool.render("https://a.test/")

    handler = browser.contexts[0].router
    image, document = FakeRoute("image"), FakeRoute("document")
    await handler(image)
    await handler(document)

    assert (image.outcome, document.outcome) == ("abort", "continue")


async def test_a_missing_browser_raises_render_error():
    async def launch():
        raise ImportError("no playwright")

    async with RenderPool(launch=launch) as pool:
        with pytest.raises(RenderError, match="ImportError"):
            await pool.render("https://a.test/")


async def test_settle_stops_at_the_ceiling_when_the_dom_never_settles():
    counter = iter(range(10_000))

    class Busy(FakePage):
        async def evaluate(self, js):
            return next(counter)

    waited = []

    class Timed(Busy):
        async def wait_for_timeout(self, ms):
            waited.append(ms)

    await render._settle(Timed(FakeBrowser(), None))

    assert sum(waited) == render.SETTLE_MAX_MS


def test_sandbox_is_only_disabled_when_the_image_asks(monkeypatch):
    monkeypatch.delenv("CHROMIUM_NO_SANDBOX", raising=False)
    assert render.launch_args() == ["--disable-dev-shm-usage"]

    monkeypatch.setenv("CHROMIUM_NO_SANDBOX", "1")
    assert "--no-sandbox" in render.launch_args()


class FakePager:
    def __init__(self, page):
        self.page = page
        self.first = self

    async def is_visible(self):
        return self.page.at + 1 < len(self.page.pages)

    async def click(self, **kwargs):
        if self.page.at + 1 == self.page.fail_at:
            raise RuntimeError("element detached")

        self.page.at += 1


class PagedPage(FakePage):
    """A listing whose pager advances through `pages` one click at a time."""

    def __init__(self, pages, fail_at=None):
        super().__init__(FakeBrowser(), None)
        self.pages, self.fail_at, self.at = pages, fail_at, 0

    def locator(self, selector):
        return FakePager(self)

    async def evaluate(self, js, arg=None):
        if "data-jobbed-pager" in js:
            return self.at + 1 < len(self.pages)

        return self.at

    async def content(self):
        return self.pages[self.at]


async def test_a_paged_listing_is_walked_until_the_pager_runs_out():
    assert await render._walk(PagedPage(["p1", "p2", "p3"])) == [
        "p1", "p2", "p3"]


async def test_walking_stops_at_max_pages():
    pages = [f"p{n}" for n in range(render.MAX_PAGES + 5)]

    assert len(await render._walk(PagedPage(pages))) == render.MAX_PAGES


async def test_a_walk_past_its_deadline_keeps_the_pages_it_has_read():
    """The deadline is checked before each step: an expired one stops the walk
    at the first page, with that page kept, instead of cancelling everything."""
    pages = [f"p{n}" for n in range(10)]

    assert await render._walk(PagedPage(pages), deadline=0.0) == ["p0"]


async def test_a_walk_without_a_deadline_is_not_time_limited():
    pages = [f"p{n}" for n in range(10)]

    assert len(await render._walk(PagedPage(pages), deadline=None)) == 10


async def test_a_pager_that_raises_keeps_the_pages_already_read():
    assert await render._walk(PagedPage(["p1", "p2", "p3"], fail_at=2)) == [
        "p1", "p2"]


def test_pager_text_matches_pagers_and_not_job_titles():
    import re

    def pager(text):
        return re.search(render.PAGER_TEXT, text, re.I)

    assert pager("Load more") and pager("  Suivant › ") and pager("Next")
    assert not pager("NextGen Engineer")
    assert not pager("Load more jobs about Python")


LISTING = '{"results": [{"title": "Dev", "url": "/jobs/1"}]}'


async def test_page_json_is_handed_over_in_order_and_documents_are_not():
    browser = FakeBrowser(responses=[
        FakeResponse("xhr", "application/json", LISTING),
        FakeResponse("document", "application/json", "{}"),
        FakeResponse("fetch", "application/json; charset=utf-8", '{"a": 2}'),
        FakeResponse("xhr", "text/html", "<p>not json</p>"),
    ])
    bodies = []

    async with pool_with(browser) as pool:
        html = await pool.render("https://a.test/", on_json=bodies.append)

    assert bodies == [LISTING, '{"a": 2}']
    assert html is not None


async def test_an_unreadable_body_is_skipped_not_fatal():
    browser = FakeBrowser(responses=[
        FakeResponse("xhr", "application/json", "", unreadable=True),
        FakeResponse("xhr", "application/json", LISTING),
    ])
    bodies = []

    async with pool_with(browser) as pool:
        html = await pool.render("https://a.test/", on_json=bodies.append)

    assert bodies == [LISTING]
    assert html == "<html>https://a.test/</html>"


async def test_an_oversized_body_is_skipped():
    huge = "[" + "1," * render.MAX_JSON_BYTES + "1]"
    browser = FakeBrowser(responses=[
        FakeResponse("xhr", "application/json", huge),
        FakeResponse("xhr", "application/json", LISTING),
    ])
    bodies = []

    async with pool_with(browser) as pool:
        await pool.render("https://a.test/", on_json=bodies.append)

    assert bodies == [LISTING]


async def test_json_is_capped_per_page():
    browser = FakeBrowser(responses=[
        FakeResponse("xhr", "application/json", "{}")
        for _ in range(render.MAX_JSON_RESPONSES + 10)
    ])
    bodies = []

    async with pool_with(browser) as pool:
        await pool.render("https://a.test/", on_json=bodies.append)

    assert len(bodies) == render.MAX_JSON_RESPONSES


async def test_render_without_a_callback_still_returns_html():
    browser = FakeBrowser(responses=[
        FakeResponse("xhr", "application/json", LISTING),
    ])

    async with pool_with(browser) as pool:
        assert await pool.render("https://a.test/") == (
            "<html>https://a.test/</html>")


@pytest.mark.parametrize("text", [
    "Afficher plus d'offres d'emploi",
    "Load more jobs",
    "Voir plus",
    "Show more",
    "Next",
])
def test_pager_text_accepts_listing_controls(text):
    assert re.search(PAGER_TEXT, text, re.I)


@pytest.mark.parametrize("text", [
    "NextGen Engineer",
    "Show more details about this role",
    "Plus d'options",
    "Afficher plus de filtres",
])
def test_pager_text_rejects_titles_and_card_controls(text):
    assert not re.search(PAGER_TEXT, text, re.I)


async def test_a_page_that_never_answers_is_cut_off_and_the_run_goes_on(monkeypatch):
    # content() is the call with no timeout of its own: a stuck page used to
    # hold the whole run until its deadline killed it.
    monkeypatch.setattr(render, "PAGE_BUDGET_S", 0.1)

    class Hung(FakePage):
        async def content(self):
            await asyncio.Event().wait()

    class HungContext(FakeContext):
        async def new_page(self):
            return Hung(self.browser, self)

    class HungBrowser(FakeBrowser):
        async def new_context(self, **kwargs):
            context = await super().new_context(**kwargs)
            context.__class__ = HungContext

            return context

    stuck = HungBrowser()

    async with pool_with(stuck) as pool:
        with pytest.raises(RenderError):
            await pool.render("https://a.test/stuck")

    assert all(c.closed for c in stuck.contexts)


async def test_a_read_that_races_a_navigation_is_retried_after_load():
    # Binance-shaped: the page reloads while settle runs, then settles.
    class Reloading(FakePage):
        def __init__(self):
            super().__init__(FakeBrowser(), None)
            self.loads = 0
            self.evaluates = 0

        async def evaluate(self, js):
            self.evaluates += 1
            if self.evaluates == 1:
                raise RuntimeError(
                    "Page.evaluate: Execution context was destroyed, most "
                    "likely because of a navigation")
            return "stable"

        async def wait_for_load_state(self, state, timeout=None):
            self.loads += 1

        async def content(self):
            return "<html>done</html>"

    page = Reloading()

    assert await render._read_settled(page) == "<html>done</html>"
    assert page.loads == 1


async def test_a_read_error_that_is_not_a_navigation_is_not_retried():
    class Broken(FakePage):
        async def evaluate(self, js):
            raise RuntimeError("something else broke")

        async def wait_for_load_state(self, state, timeout=None):
            raise AssertionError("must not wait and retry")

    with pytest.raises(RuntimeError, match="something else broke"):
        await render._read_settled(Broken(FakeBrowser(), None))


async def test_a_page_that_keeps_navigating_gives_up_after_the_retry_limit():
    class Forever(FakePage):
        def __init__(self):
            super().__init__(FakeBrowser(), None)
            self.loads = 0

        async def evaluate(self, js):
            raise RuntimeError("page is navigating and changing the content")

        async def wait_for_load_state(self, state, timeout=None):
            self.loads += 1

    page = Forever()

    with pytest.raises(RuntimeError, match="navigating"):
        await render._read_settled(page)

    assert page.loads == render.NAVIGATION_RETRIES - 1
