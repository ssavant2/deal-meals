"""Run Chromium in its own container, without network access or credentials.

Scrapers open third-party websites. A website that manages to break out of
Chromium must not reach the app, the database or the home network, so the
"browser" container has no network at all. It only shares a small folder with
two sockets with the web container:

    playwright.sock  web -> browser: controls the browser
    proxy.sock       browser -> web: the only way out to the internet, limited
                     to public addresses (see egress_proxy.py)

Modules:
    client.py        used by scrapers to open a browser
    egress_proxy.py  runs in the web container
    server.py        runs in the browser container
    relay.py         copies data between two connections
"""

import os
from pathlib import Path

PLAYWRIGHT_SOCKET = "playwright.sock"
PROXY_SOCKET = "proxy.sock"


def socket_dir() -> Path | None:
    """Return the shared socket folder, or None if there is no browser container."""
    value = os.environ.get("BROWSER_SOCKET_DIR", "").strip()
    return Path(value) if value else None
