#!/usr/bin/env python3
"""Checks that a full recipe fetch never deletes recipes it merely failed to read.

A full fetch ends by deleting saved recipes that were not seen. These checks run
every recipe source against a made-up site that breaks in different ways.
Contacts no website and writes nothing to the database.
"""

from __future__ import annotations

import asyncio
from contextlib import ExitStack
import importlib
import json
from pathlib import Path
import sys
from unittest.mock import patch

import httpx
from loguru import logger


APP_DIR = Path(__file__).resolve().parents[1]
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from scrapers.recipes import _common  # noqa: E402

logger.remove()

passed = 0
failed = 0


def test(desc: str, actual, expected) -> None:
    global passed, failed
    if actual == expected:
        passed += 1
        print(f"OK {desc}")
        return
    failed += 1
    print(f"FAIL: {desc}")
    print(f"  got:      {actual}")
    print(f"  expected: {expected}")


RECIPE_PAGE = '<script type="application/ld+json">' + json.dumps({
    "@type": "Recipe",
    "name": "Testkaka",
    "recipeYield": "4 portioner",
    "recipeIngredient": ["3 msk strösocker", "3 msk vetemjöl", "1 ägg", "1 morot", "2 dl mjölk"],
}) + "</script>"

# Module, class and the address form of a recipe page for each source that reads
# a public recipe list. Coop and My Recipes are checked separately.
SOURCES = {
    "arla": ("ArlaScraper", "https://www.arla.se/recept/testkaka-{}/"),
    "ica": ("IcaScraper", "https://www.ica.se/recept/testkaka-{}/"),
    "javligtgott": ("JavligtGottScraper", "https://javligtgott.se/recept/testkaka-{}/"),
    "koket": ("KoketScraper", "https://www.koket.se/testkaka-{}"),
    "mathem": ("MathemScraper", "https://www.mathem.se/se/recipes/testkaka-{}/"),
    "recepten": ("ReceptenScraper", "https://www.recepten.se/recept/testkaka-{}.html"),
    "undertian": ("UndertianScraper", "https://undertian.com/recept/testkaka-{}/"),
    "zeta": ("ZetaScraper", "https://www.zeta.nu/recept/testkaka-{}/"),
}
PAGE_COUNT = 40
# Sources that split their recipes over several lists. The others have one list.
SEVERAL_LISTS = ("ica", "mathem", "recepten", "zeta")


class FakeSite:
    """Answers like a recipe site with 40 recipes on one or two recipe lists."""

    def __init__(self, page_form: str, *, list_count=2, broken=None, block_after=None, broken_list=None):
        self.pages = [page_form.format(index) for index in range(PAGE_COUNT)]
        self.list_size = PAGE_COUNT // list_count
        self.broken = broken or {}
        self.block_after = block_after
        self.broken_list = broken_list
        self.lists: list[str] = []
        self.page_requests = 0

    def answer(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url in self.pages:
            self.page_requests += 1
            if self.block_after is not None and self.page_requests > self.block_after:
                return httpx.Response(403, text="The request is blocked.")
            problem = self.broken.get(self.pages.index(url))
            if problem == "timeout":
                raise httpx.ReadTimeout("too slow", request=request)
            if problem == "empty":
                return httpx.Response(200, text="<html>Are you a robot?</html>")
            if problem:
                return httpx.Response(problem)
            return httpx.Response(200, text=RECIPE_PAGE)

        host = f"https://{request.url.host}"
        if url.endswith("robots.txt"):
            return httpx.Response(200, text=f"Sitemap: {host}/sitemap-index.xml")
        if url.endswith("sitemap-index.xml"):
            locations = "".join(
                f"<sitemap><loc>{host}/sitemap/sv/recipes/{number}.xml</loc></sitemap>"
                for number in (1, 2)
            )
            return self._xml("sitemapindex", locations)

        # Any other address is a recipe list. The first ones hold the recipes.
        if url not in self.lists:
            self.lists.append(url)
        number = self.lists.index(url)
        if number == self.broken_list:
            return httpx.Response(500)
        pages = self.pages[number * self.list_size:(number + 1) * self.list_size]
        if not pages and "mathem" in host:
            # Mathem's scraper also guesses at lists that may not exist.
            return httpx.Response(404)
        return self._xml("urlset", "".join(
            f"<url><loc>{page}</loc><lastmod>2026-01-01</lastmod></url>" for page in pages
        ))

    @staticmethod
    def _xml(tag: str, content: str) -> httpx.Response:
        return httpx.Response(200, text=(
            f'<{tag} xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{content}</{tag}>'
        ))


async def allow_all_addresses(_request) -> None:
    """Stands in for the internal address check, which would look up real names."""


def fake_environment(stack: ExitStack, module, answer, existing: set[str]) -> dict:
    """Replace network, waiting and database. Returns what the run saved and deleted."""
    outcome = {"deleted": set(), "saved": set()}
    real_client = httpx.AsyncClient
    real_sleep = asyncio.sleep

    def client(**kwargs):
        return real_client(transport=httpx.MockTransport(answer), **kwargs)

    def save(result, *_args):
        urls = {recipe["url"] for recipe in result.recipes}
        new = urls - existing - outcome["saved"]
        outcome["saved"] |= urls
        return {"created": len(new), "updated": len(urls) - len(new)}

    def delete(_source, keep):
        outcome["deleted"] = (existing | outcome["saved"]) - set(keep)
        return {"deleted": len(outcome["deleted"]), "removed_recipe_ids": []}

    replacements = [
        patch("httpx.AsyncClient", client),
        patch("asyncio.sleep", lambda _seconds: real_sleep(0)),
        patch.object(_common, "ssrf_safe_event_hook", allow_all_addresses),
        patch.object(_common, "save_recipes_to_database", save),
        patch.object(_common, "delete_stale_source_recipes_with_ids", delete),
        patch.object(_common, "touch_source_scraped_at", return_value=0),
        patch.object(
            _common, "get_source_recipe_urls", lambda _source: existing | outcome["saved"]
        ),
    ]
    if hasattr(module, "ssrf_safe_event_hook"):
        replacements.append(patch.object(module, "ssrf_safe_event_hook", allow_all_addresses))
    for replacement in replacements:
        stack.enter_context(replacement)
    return outcome


def run_source(name: str, *, existing=None, max_recipes=None, **problems):
    """Run one full fetch. Returns the result, saved, deleted and page addresses."""
    class_name, page_form = SOURCES[name]
    module = importlib.import_module(f"scrapers.recipes.{name}_scraper")
    site = FakeSite(page_form, list_count=2 if name in SEVERAL_LISTS else 1, **problems)
    removed_page = page_form.format("borttagen")
    known = set(site.pages) | {removed_page} if existing is None else existing
    with ExitStack() as stack:
        outcome = fake_environment(stack, module, site.answer, known)
        scraper = getattr(module, class_name)()
        if hasattr(scraper, "_parse_recipe_html"):
            # These sources read their own page layout, which is not tested here.
            stack.enter_context(patch.object(
                scraper,
                "_parse_recipe_html",
                lambda page, url: {"url": url, "name": "Testkaka"} if "Testkaka" in page else None,
            ))
        stats = asyncio.run(scraper.scrape_and_save(overwrite=True, max_recipes=max_recipes))
    return stats, outcome, site.pages, removed_page


def check_every_source() -> None:
    for name in SOURCES:
        stats, outcome, pages, removed = run_source(name)
        test(f"{name}: a complete run saves every recipe", len(outcome["saved"]), PAGE_COUNT)
        test(f"{name}: a complete run deletes only the removed recipe", outcome["deleted"], {removed})
        test(f"{name}: a complete run is a success", stats["scrape_status"], "success")

        stats, outcome, pages, removed = run_source(name, broken={3: "timeout", 5: 500, 7: 410})
        test(
            f"{name}: pages that failed are kept, pages that are gone are deleted",
            outcome["deleted"],
            {removed, pages[7]},
        )

        stats, outcome, pages, removed = run_source(name, block_after=12)
        test(f"{name}: a blocked run deletes nothing", outcome["deleted"], set())
        test(
            f"{name}: a blocked run is not reported as complete",
            stats["scrape_status"] in {"partial", "failed"},
            True,
        )

        stats, outcome, pages, removed = run_source(name, block_after=0)
        test(f"{name}: a run that is refused at once deletes nothing", outcome["deleted"], set())
        test(
            f"{name}: a run that is refused at once is a failure",
            (stats["scrape_status"], stats["scrape_reason"]),
            ("failed", "source_rate_limited"),
        )

        stats, outcome, pages, removed = run_source(
            name, broken={index: "empty" for index in range(10, PAGE_COUNT)}
        )
        test(f"{name}: pages without recipes on a large scale delete nothing", outcome["deleted"], set())

        stats, outcome, pages, removed = run_source(name, max_recipes=5)
        test(
            f"{name}: a limit chosen by the user still replaces the old recipes",
            (len(outcome["saved"]), len(outcome["deleted"])),
            (5, PAGE_COUNT + 1 - 5),
        )


def check_broken_list() -> None:
    """Recipes on a list that could not be read were never tried at all."""
    for name in SEVERAL_LISTS:
        stats, outcome, _pages, _removed = run_source(name, broken_list=1)
        test(f"{name}: a recipe list that failed deletes nothing", outcome["deleted"], set())
        test(f"{name}: a recipe list that failed is told to the user",
             (stats["scrape_status"], stats["scrape_reason"]),
             ("partial", "incomplete_full_fetch"))


def check_page_log() -> None:
    """Redirects and helper requests must count for the right recipe page."""
    async def run() -> _common.StreamingRecipeSaver:
        saver = _common.StreamingRecipeSaver("Test", overwrite=True)

        def answer(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if path == "/old":
                return httpx.Response(301, headers={"location": "https://example.com/new"})
            return httpx.Response({"/new": 503, "/api": 500, "/busy": 429}.get(path, 200))

        with patch.object(_common, "ssrf_safe_event_hook", allow_all_addresses):
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(answer),
                follow_redirects=True,
                event_hooks=_common.recipe_page_hooks(saver),
            ) as client:
                await client.get("https://example.com/old")
                await client.get("https://example.com/page/")
                await client.get(
                    "https://example.com/api",
                    extensions={_common.RECIPE_PAGE_EXTENSION: "https://example.com/page/"},
                )
                await client.get("https://example.com/busy")
                await client.get("https://example.com/fine")
        return saver

    saver = asyncio.run(run())
    log = saver.page_log
    test("a failed redirect counts for the first address", log.result_of("https://example.com/old"), "failed")
    test("a failed redirect counts for the last address", log.result_of("https://example.com/new"), "failed")
    test("a failed helper request counts for its page", log.result_of("https://example.com/page"), "failed")
    test("a page never asked for is unknown", log.result_of("https://example.com/other"), None)
    test("four pages were tried", log.count(), 4)
    test("a refused page is tried again soon", saver.miss_reason("https://example.com/busy"), "http_error")
    test("a page without recipe is left alone", saver.miss_reason("https://example.com/fine"), "parse_error")


def check_coop() -> None:
    """Coop reads pages through an API first and a browser second."""
    from scrapers.recipes import coop_scraper
    from scrapers.recipes.coop_scraper import CoopScraper

    pages = {f"https://www.coop.se/recept/testkaka-{index}/" for index in range(PAGE_COUNT)}

    def run(refused, *, cancel_after=None, crash=False):
        scraper = CoopScraper()
        tried = []

        async def page_list():
            return sorted(pages)

        async def read_page(client, url):
            # Uses the real client, so that the page log sees the answer.
            response = await client.get(url)
            tried.append(url)
            if cancel_after and len(tried) >= cancel_after:
                scraper.cancel()
            if response.status_code >= 400:
                return None
            return {"url": url, "name": "Testkaka"}

        async def read_in_browser(_page, _url):
            return None

        class Browser:
            async def new_context(self, **_kwargs):
                if crash:
                    raise RuntimeError("browser is gone")
                return self

            async def new_page(self):
                return self

            async def close(self):
                return None

        class Playwright:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_args):
                return None

        async def launch(*_args, **_kwargs):
            return Browser()

        def answer(request: httpx.Request) -> httpx.Response:
            return httpx.Response(403 if str(request.url) in refused else 200)

        with ExitStack() as stack:
            outcome = fake_environment(stack, coop_scraper, answer, set(pages))
            for replacement in (
                patch.object(scraper, "get_recipe_urls_from_sitemap", page_list),
                patch.object(scraper, "scrape_recipe_api_httpx", read_page),
                patch.object(scraper, "scrape_recipe_playwright", read_in_browser),
                patch.object(coop_scraper, "async_playwright", Playwright),
                patch.object(coop_scraper, "launch_chromium", launch),
            ):
                stack.enter_context(replacement)
            stats = asyncio.run(scraper.scrape_and_save(overwrite=True))
        return stats, outcome

    _stats, outcome = run(set(sorted(pages)[:2]))
    test("coop: two refused pages are kept", outcome["deleted"], set())
    stats, outcome = run(set(sorted(pages)[:30]))
    test("coop: a blocked run deletes nothing", outcome["deleted"], set())
    test("coop: a blocked run is told to the user", stats["scrape_status"], "partial")
    stats, outcome = run(set(sorted(pages)[:2]), crash=True)
    test("coop: a crashed browser deletes nothing", outcome["deleted"], set())
    test("coop: a crashed browser is told to the user", stats["scrape_status"], "partial")
    stats, outcome = run(pages - set(sorted(pages)[20:]), cancel_after=5)
    test("coop: a cancelled run stays cancelled", stats["scrape_status"], "cancelled")
    test("coop: a cancelled run deletes nothing", outcome["deleted"], set())


def check_my_recipes() -> None:
    """The user's own links are read again, and only the user removes them."""
    from scrapers.recipes import myrecipes_scraper
    from scrapers.recipes.myrecipes_scraper import MyRecipesScraper

    own = {f"https://example.com/recept/{index}" for index in range(4)}
    tried = []
    scraper = MyRecipesScraper()

    async def read_page(_client, url):
        tried.append(url)
        return {"url": url, "name": "Testkaka"} if url.endswith("0") else None

    def saved_links(*, include_own=True):
        return {url: "Testkaka" for url in own} if include_own else {}

    with ExitStack() as stack:
        outcome = fake_environment(stack, myrecipes_scraper, lambda _request: None, set(own))
        for replacement in (
            patch.object(scraper, "_reset_all_statuses"),
            patch.object(scraper, "_update_url_status"),
            patch.object(scraper, "_get_urls_by_status", return_value=[{"url": url} for url in sorted(own)]),
            patch.object(scraper, "_get_existing_recipe_urls", saved_links),
            patch.object(scraper, "_scrape_single_url", read_page),
        ):
            stack.enter_context(replacement)
        asyncio.run(scraper.scrape_and_save(overwrite=True))
    test("own recipes: a full fetch reads saved links again", sorted(tried), sorted(own))
    test("own recipes: links that failed keep their recipe", outcome["deleted"], set())


check_page_log()
check_every_source()
check_broken_list()
check_coop()
check_my_recipes()

print(f"\n{passed} passed, {failed} failed")
if failed:
    sys.exit(1)
