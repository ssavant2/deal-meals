#!/usr/bin/env python3
"""Checks how recipe pages are read and how fetched recipes are saved in batches.

Contacts no website and writes nothing to the database.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import sys
import time
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from loguru import logger


APP_DIR = Path(__file__).resolve().parents[1]
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from scrapers.recipes import _common, arla_scraper  # noqa: E402
from scrapers.recipes.arla_scraper import ArlaScraper  # noqa: E402
from utils.errors import friendly_error  # noqa: E402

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


def check_json_ld() -> None:
    """Recipe data must be found however the plus sign is written."""
    recipe = {
        "@type": "Recipe",
        "name": "Testkaka",
        "recipeIngredient": ["3 msk strösocker", "3 msk vetemjöl", "1 ägg", "1 morot"],
    }
    body = json.dumps([{"@type": "Organization"}, recipe])
    for plus in ("+", "&#x2B;", "&#43;"):
        page = f'<script type="application/ld{plus}json">{body}</script>'
        found = _common.extract_json_ld_recipe(page)
        test(f"shared reader finds the recipe with {plus}", (found or {}).get("name"), "Testkaka")
        found = ArlaScraper()._extract_json_ld(page, "https://www.arla.se/recept/testkaka/")
        test(f"Arla finds the recipe with {plus}", (found or {}).get("name"), "Testkaka")
    test(
        "other scripts are ignored",
        _common.extract_json_ld_recipe(f'<script type="text/javascript">{body}</script>'),
        None,
    )


def check_parallel_saving() -> None:
    """Workers that add recipes during a save must not cause doubles or losses."""
    saved: list[str] = []

    def slow_save(result, *_args):
        urls = [recipe["url"] for recipe in result.recipes]
        time.sleep(0.02)
        saved.extend(urls)
        return {"created": len(urls)}

    async def run() -> _common.StreamingRecipeSaver:
        saver = _common.StreamingRecipeSaver("Test", batch_size=5)

        async def worker(number: int) -> None:
            for index in range(13):
                await saver.add({"url": f"https://example.com/{number}/{index}", "name": "Test"})
                await asyncio.sleep(0.003)

        await asyncio.gather(*(worker(number) for number in range(4)))
        await saver.flush()
        return saver

    with patch.object(_common, "save_recipes_to_database", slow_save):
        saver = asyncio.run(run())

    test("every recipe is saved", len(set(saved)), 52)
    test("no recipe is saved twice", len(saved), 52)
    test("the number of new recipes is right", saver.stats["created"], 52)


def check_arla_block() -> None:
    """When Arla says stop, the run ends and no saved recipe is put at risk."""
    recipe = {
        "@type": "Recipe",
        "name": "Testkaka",
        "recipeIngredient": ["3 msk strösocker", "3 msk vetemjöl", "1 ägg", "1 morot"],
    }
    good_page = f'<script type="application/ld+json">{json.dumps([recipe])}</script>'
    urls = [f"https://www.arla.se/recept/testkaka-{index}/" for index in range(10)]

    async def run(pages_before_block: int, *, full: bool):
        requests: list[str] = []
        forgotten: list[str] = []

        def answer(request: httpx.Request) -> httpx.Response:
            requests.append(str(request.url))
            if len(requests) > pages_before_block:
                return httpx.Response(403, text="The request is blocked.")
            return httpx.Response(200, text=good_page)

        async def fake_urls(_client):
            return urls

        real_client = httpx.AsyncClient

        def fake_client(**_kwargs):
            return real_client(transport=httpx.MockTransport(answer))

        scraper = ArlaScraper()
        saver = _common.StreamingRecipeSaver("Test", overwrite=full)
        with (
            patch.object(arla_scraper, "REQUEST_DELAY", 0),
            patch.object(arla_scraper.httpx, "AsyncClient", fake_client),
            patch.object(scraper, "get_all_recipe_urls", fake_urls),
            patch.object(scraper, "_get_existing_urls", return_value=set()),
            patch.object(
                arla_scraper,
                "select_urls_for_scrape",
                return_value=(urls, SimpleNamespace(format_log_suffix=lambda: "")),
            ),
            patch.object(arla_scraper, "record_recipe_url"),
            patch.object(
                arla_scraper,
                "record_non_recipe_url",
                lambda **details: forgotten.append(details["url"]),
            ),
        ):
            result = await scraper.scrape_all_recipes(force_all=full, stream_saver=saver)
        return result, saver, requests, forgotten

    result, saver, requests, forgotten = asyncio.run(run(2, full=False))
    test("blocked new-recipes run keeps what it found", saver.seen_count, 2)
    test("blocked new-recipes run is not a failure", result.status != "failed", True)
    test("the run stops asking after two refusals", len(requests), 4)
    test("refused pages are not remembered as non-recipes", forgotten, [])

    result, saver, _requests, _forgotten = asyncio.run(run(2, full=True))
    test("blocked full run is a failure", result.status, "failed")
    test("blocked full run names the reason", result.reason, "source_rate_limited")
    with (
        patch.object(_common, "save_recipes_to_database", return_value={}),
        patch.object(_common, "delete_stale_source_recipes_with_ids") as delete_old,
    ):
        asyncio.run(_common.finish_streaming_recipe_scrape(saver, result))
    test("blocked full run deletes no saved recipes", delete_old.called, False)

    result, saver, _requests, _forgotten = asyncio.run(run(0, full=False))
    test("run that is refused at once is a failure", result.status, "failed")

    result, saver, requests, _forgotten = asyncio.run(run(99, full=True))
    test("unblocked full run reads every page", (saver.seen_count, len(requests)), (10, 10))
    test("unblocked full run is not a failure", result.status != "failed", True)

    test(
        "the user is told about the rate limit",
        friendly_error(RuntimeError("source_rate_limited")),
        "error.rate_limited",
    )


check_json_ld()
check_parallel_saving()
check_arla_block()

print(f"\n{passed} passed, {failed} failed")
if failed:
    sys.exit(1)
