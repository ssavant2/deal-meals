#!/usr/bin/env python3
"""Simple healthcheck script that works for both HTTP and HTTPS."""
import json
import os
import ssl
import sys
import urllib.request

CONFIG_FILE = "/certs/ssl_config.json"


def https_is_expected(config_file: str = CONFIG_FILE) -> bool:
    """Return True if the settings say that the app should use HTTPS."""
    if os.environ.get("FORCE_HTTP", "").lower() in ("true", "1", "yes"):
        return False
    try:
        with open(config_file) as f:
            return bool(json.load(f).get("enabled", False))
    except Exception:
        return False


def check(scheme: str, port: int) -> None:
    """Request /health and raise an exception if the app does not answer."""
    context = None
    if scheme == "https":
        # Only checks that the app answers, so self-signed certificates are fine.
        context = ssl.create_default_context()
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    urllib.request.urlopen(f"{scheme}://localhost:{port}/health", timeout=4, context=context)


def main() -> int:
    port = int(os.environ.get("APP_PORT", "20080"))

    # The settings can differ from what the running app uses: a change applies
    # after a restart, and the app falls back to HTTP if the certificate cannot
    # be loaded. So try the expected protocol first and then the other one.
    schemes = ["https", "http"] if https_is_expected() else ["http", "https"]
    errors = []
    for scheme in schemes:
        try:
            check(scheme, port)
            return 0
        except Exception as e:
            errors.append(f"{scheme}: {e}")

    print(f"Health check failed: {'; '.join(errors)}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
