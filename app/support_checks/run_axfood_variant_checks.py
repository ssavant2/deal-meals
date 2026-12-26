#!/usr/bin/env python3
"""Checks that Willys and Hemköp keep every variety in a promotion.

Both stores use the same Axfood API. The campaign list shows one product per
promotion, and the other varieties are fetched per promotion, 20 per page.
Uses a fake API with the same answer format, so no website is contacted.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
import sys
from unittest.mock import AsyncMock, patch

import httpx
from loguru import logger


APP_DIR = Path(__file__).resolve().parents[1]
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from scrapers.stores import hemkop, willys  # noqa: E402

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


PAGE_SIZE = 20

# Promotion code -> product codes in it. BIG needs two pages, ALIAS holds the
# same products as SMALL, BROKEN always answers with an error.
PROMOTIONS = {
    "BIG": [f"1{n:03d}_ST" for n in range(24)],
    "SMALL": ["2000_ST", "2001_ST", "2002_ST"],
    "ALIAS": ["2000_ST", "2001_ST", "2002_ST"],
    "BROKEN": ["3000_ST", "3001_ST"],
    "SINGLE": ["4000_ST"],
}


def item(code: str | None, promo: str) -> dict:
    """One product in Axfood's format, on sale for 19 kr instead of 25 kr."""
    codes = PROMOTIONS[promo]
    data = {
        "name": f"Vara {code or codes[0]}",
        "manufacturer": "Testmärket",
        "price": "25,00 kr",
        "priceValue": 25.0,
        "priceUnit": "kr/st",
        "savingsAmount": 6.0,
        "potentialPromotions": [{
            "code": promo,
            "description": "",
            "mainProductCode": codes[0],
            "productCodes": codes,
            "price": {"value": 19.0},
            "qualifyingCount": 1,
            "rewardLabel": "19,00/st",
            "savePrice": "Spara 6,00",
        }],
    }
    # Physical stores answer without an own product code
    if code:
        data["code"] = code
    return data


requests: list[str] = []


def fake_api(request: httpx.Request) -> httpx.Response:
    path = request.url.path
    page = int(request.url.params.get("page") or 0)
    if path.endswith("/search/campaigns/online"):
        # Only the first product of each promotion is listed
        results = [item(PROMOTIONS[promo][0], promo) for promo in PROMOTIONS if promo != "ALIAS"]
        # One product can be part of two promotions with the same varieties
        small = next(entry for entry in results if entry["code"] == "2000_ST")
        small["potentialPromotions"] += item("2000_ST", "ALIAS")["potentialPromotions"]
        return httpx.Response(200, json={
            "results": results,
            "pagination": {"totalNumberOfResults": len(results)},
        })

    promo = path.split("/promotions/")[1].split("/")[0]
    requests.append(f"{promo}:{page}")
    if promo == "BROKEN":
        return httpx.Response(500)
    codes = PROMOTIONS[promo]
    return httpx.Response(200, json={
        "items": [item(code, promo) for code in codes[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]],
        "page": page,
        "totalPages": (len(codes) + PAGE_SIZE - 1) // PAGE_SIZE,
    })


def run_online(module, scrape) -> list[dict]:
    """Run an e-commerce fetch against the fake API, without waiting between calls."""
    requests.clear()
    real_client = httpx.AsyncClient

    def fake_client(**kwargs):
        kwargs.pop("event_hooks", None)
        return real_client(transport=httpx.MockTransport(fake_api), **kwargs)

    with patch.object(module.httpx, "AsyncClient", fake_client), \
            patch.object(module.asyncio, "sleep", AsyncMock()):
        return asyncio.run(scrape())


def check_store(name: str, store, module, scrape) -> None:
    store._report_progress = AsyncMock()
    products = run_online(module, scrape)
    links = [product["product_url"] for product in products]

    # Everything except the hidden product in the broken promotion
    expected_codes = set(PROMOTIONS["BIG"]) | set(PROMOTIONS["SMALL"]) | {"3000_ST", "4000_ST"}
    test(
        f"{name}: every variety is fetched, also past the first 20",
        {link.rsplit("/", 1)[1] for link in links},
        expected_codes,
    )
    # Offers are saved once per link, so a shared link would drop varieties
    test(f"{name}: every product has its own link", len(links), len(set(links)))
    test(f"{name}: a promotion with one product needs no extra request", "SINGLE:0" in requests, False)
    test(f"{name}: the second page is fetched once", requests.count("BIG:1"), 1)
    test(f"{name}: promotions with only known products are skipped", "ALIAS:0" in requests, False)
    test(f"{name}: a failed promotion does not stop the others", "3000_ST" in str(links), True)
    test(
        f"{name}: base and variety counts",
        store._scrape_meta,
        {"base_count": 4, "variant_count": len(products) - 4},
    )
    test(f"{name}: varieties get the promotion price", {product["price"] for product in products}, {19.0})

    # Physical stores send no own code: the promotion's main product is used
    product = store._parse_campaign_product(item(None, "SMALL"))
    test(f"{name}: physical store link", product["product_url"], f"{store.base_url}/produkt/2000_ST")


willys_store = willys.WillysStore()
check_store("Willys", willys_store, willys, lambda: willys_store._scrape_ehandel_via_api("2583"))
hemkop_store = hemkop.HemkopStore()
check_store("Hemköp", hemkop_store, hemkop, lambda: hemkop_store._scrape_online_campaigns("4196"))

print(f"\n{passed} passed, {failed} failed")
if failed:
    sys.exit(1)
