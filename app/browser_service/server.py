"""Main program of the browser container: python -m browser_service.server

Starts Playwright's own server and connects it to the shared sockets. The
container has no network, so everything goes through those two sockets.
Only uses the Python standard library.
"""

import asyncio
import os
import signal
import sys

from browser_service import PLAYWRIGHT_SOCKET, PROXY_SOCKET, socket_dir
from browser_service.relay import relay_to

# Local ports, only reachable from inside this container
PLAYWRIGHT_PORT = 3000
PROXY_PORT = 1080
# More scrapers than this wait for a free place. Each browser uses about 100
# processes and threads and 200 MB to 1 GB of memory, so also check pids_limit and
# mem_limit in docker-compose.yml before raising it.
MAX_BROWSERS = 3


async def is_healthy(socket_path) -> bool:
    """Return True if Playwright's server answers through the shared socket."""
    try:
        async with asyncio.timeout(5):
            reader, writer = await asyncio.open_unix_connection(socket_path)
            try:
                writer.write(b"GET / HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n")
                return (await reader.readline()).startswith(b"HTTP/1.1 200")
            finally:
                writer.close()
    except (OSError, TimeoutError):
        return False


async def main() -> int:
    folder = socket_dir()
    if folder is None:
        print("BROWSER_SOCKET_DIR is not set", file=sys.stderr)
        return 1
    playwright_socket = folder / PLAYWRIGHT_SOCKET
    if "--check" in sys.argv:
        return 0 if await is_healthy(playwright_socket) else 1

    # Way out: Chromium -> local port -> proxy in the web container
    proxy = await asyncio.start_server(
        relay_to(lambda: asyncio.open_unix_connection(folder / PROXY_SOCKET)),
        host="127.0.0.1", port=PROXY_PORT,
    )

    # Playwright's server starts one Chromium per connection, at most MAX_BROWSERS
    playwright = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "playwright", "run-server",
        "--host", "127.0.0.1", "--port", str(PLAYWRIGHT_PORT), "--max-clients", str(MAX_BROWSERS),
    )

    # Way in: web container -> shared socket -> Playwright's server
    playwright_socket.unlink(missing_ok=True)
    control = await asyncio.start_unix_server(
        relay_to(lambda: asyncio.open_connection("127.0.0.1", PLAYWRIGHT_PORT)), path=playwright_socket
    )
    os.chmod(playwright_socket, 0o600)

    loop = asyncio.get_running_loop()
    for stop_signal in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(stop_signal, playwright.terminate)

    async with proxy, control:
        # Ends when Docker stops the container, or if Playwright crashes. In the
        # latter case Docker restarts the container.
        code = await playwright.wait()
        print(f"Playwright server stopped (exit code {code})", file=sys.stderr, flush=True)
        # Leave at once instead of waiting for open connections to finish
        os._exit(0 if code in (0, -signal.SIGTERM, -signal.SIGINT) else 1)


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
