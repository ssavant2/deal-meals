"""Open a browser for scraping, in the browser container when there is one."""

import asyncio
import json
import time

from loguru import logger
from playwright.async_api import Browser, Playwright

from browser_service import PLAYWRIGHT_SOCKET, socket_dir
from browser_service.relay import relay_to

# Address of the proxy as seen from inside the browser container (see server.py)
BROWSER_PROXY = "socks5://127.0.0.1:1080"
STARTUP_WAIT_SECONDS = 30
# Includes waiting for a free place when several scrapers run at once
CONNECT_TIMEOUT_MS = 180_000


async def _wait_for_browser_container(socket_path) -> None:
    """Wait for the browser container, which may still be starting."""
    deadline = time.monotonic() + STARTUP_WAIT_SECONDS
    while True:
        try:
            _, writer = await asyncio.open_unix_connection(socket_path)
            writer.close()
            return
        except OSError as e:
            if time.monotonic() >= deadline:
                raise RuntimeError(
                    "The browser container does not answer. Check it with "
                    "'docker compose ps browser' and 'docker compose logs browser'."
                ) from e
            await asyncio.sleep(1)


async def launch_chromium(playwright: Playwright, **options) -> Browser:
    """Start a new browser. Use instead of playwright.chromium.launch().

    Takes the same options. In the browser container "args" is ignored, since
    the container already uses the right settings for Docker.

    Every call gets its own browser process. It is shut down when the browser is
    closed or when the Playwright session ends.
    """
    folder = socket_dir()
    if folder is None:
        # Older docker-compose.yml without a browser container
        return await playwright.chromium.launch(**options)

    socket_path = folder / PLAYWRIGHT_SOCKET
    await _wait_for_browser_container(socket_path)

    options.pop("args", None)
    slow_mo = options.pop("slow_mo", None)
    launch_options = {**options, "proxy": {"server": BROWSER_PROXY}}

    # Playwright can only connect to a network address, not to a Unix socket.
    # Open a temporary local port for just this connection.
    server = await asyncio.start_server(
        relay_to(lambda: asyncio.open_unix_connection(socket_path)), host="127.0.0.1", port=0
    )
    try:
        port = server.sockets[0].getsockname()[1]
        browser = await playwright.chromium.connect(
            f"ws://127.0.0.1:{port}/",
            headers={"x-playwright-launch-options": json.dumps(launch_options)},
            slow_mo=slow_mo,
            timeout=CONNECT_TIMEOUT_MS,
        )
    finally:
        # Stops new connections only; the browser connection stays open
        server.close()
    logger.debug("Connected to the browser container")
    return browser
