#!/usr/bin/env python3
"""Checks for Coop e-commerce offers from Coop's API.

Uses a fake Coop API with the same answer format as the real one, so no website
is contacted.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import sys
from unittest.mock import AsyncMock, patch

import httpx
from loguru import logger


APP_DIR = Path(__file__).resolve().parents[1]
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from scrapers.stores import coop  # noqa: E402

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


def money(value: float) -> dict:
    # b2bPrice is the price without VAT for companies and must never be used
    return {"b2cPrice": value, "b2bPrice": round(value / 1.06, 2)}


def item(ean: str, name: str, brand: str, size: str, ordinary: float, promotions: list, **extra) -> dict:
    return {
        "ean": ean,
        "name": name,
        "manufacturerName": brand,
        "packageSizeInformation": size,
        "imageUrl": f"http://res.cloudinary.com/coopsverige/image/upload/v1/cloud/{ean}.tiff",
        "salesUnit": "Styck",
        "salesPriceData": money(ordinary),
        "piecePriceData": money(ordinary),
        "onlinePromotions": promotions,
        "promotionProductsEans": [ean],
        **extra,
    }


def multi_buy(promotion_id: str, quantity: int, total: float) -> dict:
    return {"id": promotion_id, "numberOfProductRequired": quantity, "priceData": money(total)}


LAX_PROMOTIONS = [multi_buy("lax", 2, 69.0), multi_buy("lax-old", 2, 89.0)]
LAX = item("111", "Lax Kallrökt Skivad", "Coop", "150 g", 46.5, LAX_PROMOTIONS, promotionProductsEans=["111", "222"])
GRAVAD = item("222", "Gravad Lax Skivad", "Coop", "150 g", 47.5, LAX_PROMOTIONS)
OST = item(
    "333", "Ost Port Salut", "Arla®", "375 gram ungefärlig vikt", 44.03,
    [{"id": "ost", "priceData": money(79.0), "piecePriceData": money(29.63)}],
    salesUnit="Vikt", salesPriceData=money(117.41), pieceWeight=0.375,
)
SMOR = item("444", "Smör Normalsaltat", "Svenskt Smör från Arla", "500g", 58.95, [multi_buy("smor", 1, 45.0)])
BROKEN = item("555", "Trasig vara", "Coop", "1 st", 10.0, [{"id": "broken"}])
OFFERS = [LAX, OST, SMOR, BROKEN]


def fake_coop(requests: list, *, delivery_status: int = 200, promotion_status: int = 200, offers_status: int = 200):
    """Return an httpx transport that answers like Coop's API."""
    def answer(request: httpx.Request) -> httpx.Response:
        query = dict(request.url.params)
        body = json.loads(request.content) if request.content else {}
        requests.append((request.url.path.rsplit("/", 1)[-1], query, body))
        kind = requests[-1][0]
        if kind == "coopstore":
            return httpx.Response(delivery_status, json={"code": "252500", "name": "Stora Coop Bäckebol"})
        if kind == "promotion":
            return httpx.Response(promotion_status, json={"results": {"count": 2, "items": [LAX, GRAVAD]}})
        skip, take = body["resultsOptions"]["skip"], body["resultsOptions"]["take"]
        return httpx.Response(
            offers_status, json={"results": {"count": len(OFFERS), "items": OFFERS[skip:skip + take]}}
        )

    return httpx.MockTransport(answer)


async def scrape(postal_code="416 58", **options):
    """Run the scraper against the fake API. Returns (products by name, scraper, requests)."""
    requests: list = []
    real_client = httpx.AsyncClient
    store = coop.CoopStore()
    store.OFFERS_PAGE_SIZE = 3  # forces a second page
    store.OFFER_REQUEST_DELAY_SECONDS = 0
    store.SEARCH_API_RETRY_BACKOFF_SECONDS = 0
    store._scrape_ehandel_browser = AsyncMock(return_value=[{"name": "from web page"}])
    with patch.object(
        coop.httpx, "AsyncClient", lambda **_: real_client(transport=fake_coop(requests, **options))
    ):
        products = await store._scrape_ehandel_offers(postal_code)
    return {p["name"]: p for p in products}, store, requests


def prices(product: dict) -> tuple:
    return product["price"], product["original_price"], product["savings"]


async def main() -> None:
    products, store, requests = await scrape()
    test(
        "all products, no duplicates, broken one skipped",
        sorted(products),
        ["Gravad Lax Skivad, Coop", "Lax Kallrökt Skivad, Coop", "Ost Port Salut, Arla",
         "Smör Normalsaltat, Svenskt Smör från Arla"],
    )
    lax = products["Lax Kallrökt Skivad, Coop"]
    test("multi-buy price per piece", prices(lax), (34.5, 46.5, 12.0))
    test("multi-buy details", (lax["is_multi_buy"], lax["multi_buy_quantity"], lax["multi_buy_total_price"]), (True, 2, 69.0))
    test("other product in the offer has its own ordinary price", prices(products["Gravad Lax Skivad, Coop"]), (34.5, 47.5, 13.0))
    test("weighed product uses the price per piece", prices(products["Ost Port Salut, Arla"]), (29.63, 44.03, 14.4))
    smor = products["Smör Normalsaltat, Svenskt Smör från Arla"]
    test("'1 for 45' is a normal price", (prices(smor), "is_multi_buy" in smor), ((45.0, 58.95, 13.95), False))
    test("weight and unit", (lax["weight_grams"], lax["unit"]), (150.0, "st"))
    test("link to the product", lax["product_url"], "https://www.coop.se/handla/varor/lax-kallrokt-skivad-111")
    test("image in a browser format", lax["image_url"].startswith("https://res.cloudinary.com/coopsverige/image/upload/f_auto,"), True)

    test("delivery area from the postal code", requests[0][1]["postCode"], "41658")
    test("offers from that area's store", {q["store"] for _, q, _ in requests[1:]}, {"252500"})
    test("all pages fetched", [b["resultsOptions"]["skip"] for k, _, b in requests if k == "promotions"], [0, 3])
    test("only offers with several products are looked up", [b["promotionId"] for k, _, b in requests if k == "promotion"], ["lax"])
    test("offer count for the UI", store._scrape_meta["card_count"], 4)
    test("web page not used", store._scrape_ehandel_browser.await_count, 0)

    _, _, requests = await scrape(postal_code=None)
    test("default area without postal code", (requests[0][0], requests[0][1]["store"]), ("promotions", "251300"))
    _, _, requests = await scrape(delivery_status=400)
    test("default area when Coop does not deliver there", requests[1][1]["store"], "251300")

    products, _, _ = await scrape(promotion_status=500)
    test("failed lookup keeps the offer's first product", "Lax Kallrökt Skivad, Coop" in products, True)
    products, _, _ = await scrape(offers_status=404)
    test("web page is used if the API fails", list(products), ["from web page"])


asyncio.run(main())

print(f"\n{passed} passed, {failed} failed")
raise SystemExit(1 if failed else 0)
