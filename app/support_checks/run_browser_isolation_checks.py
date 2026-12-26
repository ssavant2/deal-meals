#!/usr/bin/env python3
"""Checks that the scraping browser stays isolated from the app and home network.

Uses local test servers and fake name lookups, so no website is contacted. When
the browser container is available, its real isolation is checked too.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import os
from pathlib import Path
import socket
import struct
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from loguru import logger
import yaml


APP_DIR = Path(__file__).resolve().parents[1]
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from browser_service import client, egress_proxy, socket_dir  # noqa: E402
from utils.security import is_public_ip  # noqa: E402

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


def check_addresses() -> None:
    for address, public in (
        ("93.184.215.14", True),
        ("127.0.0.1", False),
        ("10.0.0.5", False),
        ("172.17.0.1", False),
        ("192.168.1.1", False),
        ("169.254.169.254", False),
        ("100.64.0.1", False),
        ("0.0.0.0", False),
        ("224.0.0.1", False),
        ("::1", False),
    ):
        test(f"{address} public={public}", is_public_ip(address), public)


@asynccontextmanager
async def running_proxy():
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "proxy.sock"
        async with await egress_proxy.serve(path):
            yield path


async def socks_request(path: Path, host: str, port: int, address_type: int = 3, command: int = 1):
    """Ask the proxy for a connection. Returns (reply code, reader, writer)."""
    reader, writer = await asyncio.open_unix_connection(path)
    writer.write(b"\x05\x01\x00")
    await reader.readexactly(2)
    if address_type == 1:
        address = socket.inet_aton(host)
    elif address_type == 4:
        address = socket.inet_pton(socket.AF_INET6, host)
    else:
        address = bytes([len(host)]) + host.encode()
    writer.write(bytes([5, command, 0, address_type]) + address + struct.pack("!H", port))
    reply = await asyncio.wait_for(reader.readexactly(10), 5)
    return reply[1], reader, writer


def fake_lookup(*addresses: str):
    """Pretend that every host name has these addresses."""
    return AsyncMock(return_value=[(None, None, None, "", (address, 443)) for address in addresses])


async def check_proxy() -> None:
    refused = egress_proxy.REPLY_NOT_ALLOWED
    async with running_proxy() as path:
        loop = asyncio.get_running_loop()

        async def code(*args, **kwargs):
            result, _, writer = await socks_request(path, *args, **kwargs)
            writer.close()
            return result

        for host in ("127.0.0.1", "192.168.1.1", "172.17.0.1", "169.254.169.254", "224.0.0.1"):
            test(f"proxy refuses {host}", await code(host, 443, address_type=1), refused)
        # Other ways to write an internal address, and names for the web container itself
        for host in ("127.0.0.1", "2130706433", "0x7f.1", "localhost"):
            test(f"proxy refuses the name {host}", await code(host, 80), refused)
        test("proxy refuses other ports", await code("93.184.215.14", 5432, address_type=1), refused)
        test("proxy refuses IPv6", await code("2606:4700::1111", 443, address_type=4), egress_proxy.REPLY_BAD_ADDRESS_TYPE)
        test("proxy refuses listening", await code("example.com", 443, command=2), egress_proxy.REPLY_BAD_COMMAND)
        with patch.object(loop, "getaddrinfo", fake_lookup("93.184.215.14", "192.168.1.1")):
            test("one internal address is enough to refuse", await code("mixed.test", 443), refused)

        # An allowed website: a local server stands in for the public address
        async def website(reader, writer):
            writer.write(b"got:" + await reader.read())  # read() waits until the client is done
            writer.write_eof()

        async with await asyncio.start_server(website, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            real_open = asyncio.open_connection
            opened = []

            async def open_local(host, _port):
                opened.append(host)
                return await real_open("127.0.0.1", port)

            lookup = fake_lookup("93.184.215.14")
            with patch.object(loop, "getaddrinfo", lookup), patch.object(asyncio, "open_connection", open_local):
                result, reader, writer = await socks_request(path, "site.test", 443)
                writer.write(b"x" * 200_000)
                writer.write_eof()
                answer = await asyncio.wait_for(reader.read(), 5)
                writer.close()
            test("public website allowed", result, egress_proxy.REPLY_OK)
            test("all data passes through", len(answer), 200_004)
            test("connects to the checked address", (opened, lookup.await_count), (["93.184.215.14"], 1))

        # Garbage must not stop the proxy
        reader, writer = await asyncio.open_unix_connection(path)
        writer.write(b"GET / HTTP/1.1\r\n\r\n")
        test("other protocols are closed", await asyncio.wait_for(reader.read(), 5), b"")
        test("proxy still works afterwards", await code("127.0.0.1", 80, address_type=1), refused)


async def check_client() -> None:
    local = AsyncMock(return_value="local browser")
    playwright = SimpleNamespace(chromium=SimpleNamespace(launch=local))
    with patch.dict(os.environ, {"BROWSER_SOCKET_DIR": ""}):
        test("older compose file uses the local browser", await client.launch_chromium(playwright, headless=True), "local browser")
        test("proxy is not started without a container", egress_proxy.start_in_background(), False)
    with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {"BROWSER_SOCKET_DIR": folder}):
        with patch.object(client, "STARTUP_WAIT_SECONDS", 0):
            try:
                await client.launch_chromium(playwright, headless=True)
                message = ""
            except RuntimeError as e:
                message = str(e)
        test("missing container is explained", "docker compose logs browser" in message, True)
    test("never falls back to the local browser", local.await_count, 1)


async def check_real_container() -> None:
    folder = socket_dir()
    if folder is None or not (folder / "playwright.sock").exists():
        print("SKIP real browser container (not available here)")
        return
    from playwright.async_api import Error, async_playwright

    async with async_playwright() as p:
        browser = await client.launch_chromium(p, headless=True, args=["--disable-gpu"])
        page = await browser.new_page()
        await page.set_content("<h1>hello</h1>")
        test("browser container works", await page.inner_text("h1"), "hello")
        # "web" is this app, "db" the database, 3000 the browser's own control port
        for url in ("http://web/", "http://db/", "http://127.0.0.1:3000/", "http://localhost:1080/", "http://192.168.1.1/"):
            try:
                await page.goto(url, timeout=10_000)
                reached = True
            except Error as e:
                reached = "ERR_SOCKS_CONNECTION_FAILED" not in str(e)
            test(f"browser cannot reach {url}", reached, False)
        await browser.close()


def check_configuration() -> None:
    repo = next(d for d in (APP_DIR.parent, Path("/repo")) if (d / "deploy/docker-compose.yml").exists())
    for name in ("docker-compose.yml", "deploy/docker-compose.yml"):
        config = yaml.safe_load((repo / name).read_text(encoding="utf-8"))
        browser, web = config["services"]["browser"], config["services"]["web"]
        test(f"{name}: no network", browser.get("network_mode"), "none")
        test(f"{name}: no networks, ports or .env", [k for k in ("networks", "ports", "env_file") if k in browser], [])
        test(f"{name}: no settings from .env", [v for v in browser["environment"].values() if "$" in v], [])
        test(f"{name}: no capabilities", (browser["cap_drop"], browser.get("cap_add")), (["ALL"], None))
        test(f"{name}: read-only and not root", (browser["read_only"], browser["user"]), (True, "1000:1000"))
        writable = [v for v in browser["volumes"] if not v.endswith(":ro")]
        test(f"{name}: only the socket folder is writable", writable, ["browser_socket:/browser-socket"])
        test(f"{name}: same image as web", browser["image"], web["image"])
        test(f"{name}: web uses the container", web["environment"]["BROWSER_SOCKET_DIR"], "/browser-socket")

    # A scraper that starts Chromium directly would run it in the web container
    direct = [
        str(p.relative_to(APP_DIR)) for p in (APP_DIR / "scrapers").rglob("*.py")
        if "chromium.launch(" in p.read_text(encoding="utf-8")
    ]
    test("all scrapers use the browser container", direct, [])


check_addresses()
check_configuration()
asyncio.run(check_proxy())
asyncio.run(check_client())
asyncio.run(check_real_container())

print(f"\n{passed} passed, {failed} failed")
raise SystemExit(1 if failed else 0)
