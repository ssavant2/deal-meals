"""The browser container's only way out to the internet.

A minimal SOCKS5 proxy in the web container. It looks up each address itself,
refuses everything that is not a public internet address, and connects to
exactly the address it checked. A website can therefore not use the browser to
reach the app, the database, the server or devices on the home network.
"""

import asyncio
import ipaddress
from pathlib import Path
import socket
import struct
import threading

from loguru import logger

from browser_service import PROXY_SOCKET, socket_dir
from browser_service.relay import close_quietly, relay
from utils.security import is_public_ip

ALLOWED_PORTS = {80, 443}
MAX_CONNECTIONS = 512
HANDSHAKE_TIMEOUT = 15
CONNECT_TIMEOUT = 15

# SOCKS5 reply codes (RFC 1928)
REPLY_OK = 0
REPLY_NOT_ALLOWED = 2
REPLY_UNREACHABLE = 4
REPLY_BAD_COMMAND = 7
REPLY_BAD_ADDRESS_TYPE = 8


class ProxyRefused(Exception):
    """The request is not allowed or could not be completed."""

    def __init__(self, code: int, reason: str):
        super().__init__(reason)
        self.code = code


async def _read_request(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> tuple[str, int]:
    """Do the SOCKS5 handshake and return the requested host and port."""
    # Greeting: version, number of login methods, methods. We use no login: only
    # the browser container can reach this socket.
    version, method_count = await reader.readexactly(2)
    if version != 5 or 0 not in await reader.readexactly(method_count):
        raise ConnectionError("not a SOCKS5 client without login")
    writer.write(b"\x05\x00")
    await writer.drain()

    # Request: version, command, reserved, address type, address, port
    version, command, _, address_type = await reader.readexactly(4)
    if version != 5:
        raise ConnectionError("not a SOCKS5 request")
    if command != 1:  # 1 = CONNECT, the only thing a web browser needs
        raise ProxyRefused(REPLY_BAD_COMMAND, "unsupported command")
    if address_type == 1:  # IPv4 address
        host = str(ipaddress.IPv4Address(await reader.readexactly(4)))
    elif address_type == 3:  # Host name
        length = (await reader.readexactly(1))[0]
        try:
            host = (await reader.readexactly(length)).decode("ascii")
        except UnicodeDecodeError:
            raise ProxyRefused(REPLY_NOT_ALLOWED, "invalid host name") from None
    else:
        # IPv6: home devices often have public IPv6 addresses, so an address
        # check cannot tell them apart from the internet. Only IPv4 is used.
        raise ProxyRefused(REPLY_BAD_ADDRESS_TYPE, "IPv6 is not supported")
    port = struct.unpack("!H", await reader.readexactly(2))[0]
    return host, port


async def _open_public(host: str, port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    """Connect to a public website, or raise ProxyRefused."""
    if port not in ALLOWED_PORTS:
        raise ProxyRefused(REPLY_NOT_ALLOWED, f"port {port} is not allowed")

    loop = asyncio.get_running_loop()
    try:
        results = await loop.getaddrinfo(host, port, family=socket.AF_INET, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        raise ProxyRefused(REPLY_UNREACHABLE, "host name not found") from None
    addresses = list(dict.fromkeys(result[4][0] for result in results))
    if not addresses or not all(is_public_ip(address) for address in addresses):
        raise ProxyRefused(REPLY_NOT_ALLOWED, "not a public internet address")

    # Connect to the checked address, never to the name, so a second lookup
    # cannot give a different answer.
    for address in addresses:
        try:
            return await asyncio.wait_for(asyncio.open_connection(address, port), CONNECT_TIMEOUT)
        except (OSError, TimeoutError):
            continue
    raise ProxyRefused(REPLY_UNREACHABLE, "no answer")


class EgressProxy:
    """Handles connections from the browser container."""

    def __init__(self):
        self._connections = 0
        # Refused hosts that are already logged, so an ad cannot flood the log
        self._logged_hosts: set[str] = set()

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if self._connections >= MAX_CONNECTIONS:
            close_quietly(writer)
            return
        self._connections += 1
        try:
            await self._serve(reader, writer)
        except (OSError, TimeoutError, asyncio.IncompleteReadError):
            # The browser went away or sent something that is not SOCKS5
            pass
        finally:
            self._connections -= 1
            close_quietly(writer)

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        host = ""
        try:
            host, port = await asyncio.wait_for(_read_request(reader, writer), HANDSHAKE_TIMEOUT)
            target_reader, target_writer = await _open_public(host, port)
        except ProxyRefused as e:
            self._log_refused(host, e)
            writer.write(bytes([5, e.code, 0, 1]) + bytes(6))
            await writer.drain()
            return
        try:
            writer.write(bytes([5, REPLY_OK, 0, 1]) + bytes(6))
            await writer.drain()
            await relay(reader, writer, target_reader, target_writer)
        finally:
            close_quietly(target_writer)

    def _log_refused(self, host: str, error: ProxyRefused) -> None:
        if error.code == REPLY_UNREACHABLE or host in self._logged_hosts or len(self._logged_hosts) >= 200:
            return
        self._logged_hosts.add(host)
        # !r: the name comes from a website and may contain odd characters
        logger.warning(f"Browser request to {host!r} blocked: {error}")


async def serve(socket_path: Path) -> asyncio.Server:
    """Start the proxy on a Unix socket and return the running server."""
    # A socket left behind by an earlier run would block the new one
    socket_path.unlink(missing_ok=True)
    return await asyncio.start_unix_server(EgressProxy().handle, path=socket_path)


def start_in_background() -> bool:
    """Start the proxy in its own thread, so a busy app does not slow the browser down.

    Returns:
        True if the proxy is running, False if there is no browser container.
    """
    folder = socket_dir()
    if folder is None:
        logger.warning(
            "No separate browser container is configured, so Chromium runs inside the web "
            "container. Update docker-compose.yml to the latest version to isolate it."
        )
        return False

    ready = threading.Event()
    errors: list[Exception] = []

    async def run() -> None:
        try:
            server = await serve(folder / PROXY_SOCKET)
        except OSError as e:
            errors.append(e)
            ready.set()
            return
        ready.set()
        async with server:
            await server.serve_forever()

    # daemon: the thread stops together with the app
    threading.Thread(target=lambda: asyncio.run(run()), name="browser-egress-proxy", daemon=True).start()
    if not ready.wait(timeout=10) or errors:
        logger.error(f"Could not start the browser proxy: {errors[0] if errors else 'timeout'}")
        return False
    logger.info("Browser proxy started (public addresses only)")
    return True
