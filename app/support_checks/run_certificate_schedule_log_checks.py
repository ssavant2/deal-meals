#!/usr/bin/env python3
"""Checks for certificate handling, schedule validation and the log file limit.

Uses generated certificates in temporary folders and a fake scheduler, so the
real certificates, schedules and logs are never touched.
"""

from __future__ import annotations

import datetime
import http.server
import os
from pathlib import Path
import re
import ssl
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from cryptography.x509.oid import NameOID
from fastapi import FastAPI
from fastapi.testclient import TestClient
from loguru import logger


APP_DIR = Path(__file__).resolve().parents[1]
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import healthcheck  # noqa: E402
from routers import schedules  # noqa: E402
from routers import ssl as ssl_router  # noqa: E402
import ssl_config  # noqa: E402
from utils.log_retention import limit_log_files  # noqa: E402

logger.remove()
# FORCE_HTTP in the environment would hide the behavior tested here
os.environ.pop("FORCE_HTTP", None)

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


def make_pair(key=None, password: bytes | None = None) -> tuple[bytes, bytes]:
    """Create a self-signed certificate and its key as PEM data."""
    key = key or ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "test.invalid")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=30))
        .sign(key, hashes.SHA256())
    )
    encryption = (
        serialization.BestAvailableEncryption(password) if password else serialization.NoEncryption()
    )
    return (
        cert.public_bytes(serialization.Encoding.PEM),
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, encryption),
    )


def new_manager(folder: str) -> ssl_config.SSLConfigManager:
    manager = ssl_config.SSLConfigManager()
    manager.certs_dir = Path(folder)
    return manager


GOOD = make_pair()
OTHER = make_pair()
WEAK = make_pair(rsa.generate_private_key(public_exponent=65537, key_size=1024))
ENCRYPTED = make_pair(password=b"secret")


def check_certificates() -> None:
    with tempfile.TemporaryDirectory() as folder:
        manager = new_manager(folder)

        def files() -> list[str]:
            return sorted(p.name for p in Path(folder).iterdir())

        test("enable without certificate", manager.set_ssl_enabled(True), (False, "ssl.no_cert"))
        test("weak first upload refused", manager.save_certificates(*WEAK), (False, "ssl.cert_too_weak"))
        test("refused upload leaves no files", files(), [])
        test("good upload saved", manager.save_certificates(*GOOD), (True, "ssl.cert_saved"))
        test("only the pair is left", files(), ["cert.pem", "key.pem"])
        test("key permissions", manager.key_path.stat().st_mode & 0o777, 0o600)
        test("certificate permissions", manager.cert_path.stat().st_mode & 0o777, 0o644)
        test("enable works", manager.set_ssl_enabled(True), (True, "ssl.enabled"))
        test("ready for HTTPS", manager.is_ssl_ready(), True)

        # A refused upload must never touch the working pair
        for desc, pair, message in (
            ("weak key", WEAK, "ssl.cert_too_weak"),
            ("password-protected key", ENCRYPTED, "ssl.key_password_protected"),
            ("mismatched pair", (GOOD[0], OTHER[1]), "ssl.cert_key_mismatch"),
            ("broken certificate", (b"nonsense", GOOD[1]), "ssl.cert_invalid_format"),
            ("broken key", (GOOD[0], b"nonsense"), "ssl.key_invalid_format"),
        ):
            test(f"{desc} refused", manager.save_certificates(*pair), (False, message))
            test(f"{desc} keeps old pair", (manager.cert_path.read_bytes(), manager.key_path.read_bytes()), GOOD)

        # The key cannot be moved into place: the old certificate must come back
        real_replace = os.replace

        def failing_replace(source, target):
            if Path(target) == manager.key_path:
                raise OSError("simulated disk error")
            real_replace(source, target)

        with patch.object(ssl_config.os, "replace", failing_replace):
            test("half-finished save reported", manager.save_certificates(*OTHER), (False, "ssl.save_failed"))
        test("half-finished save rolled back", (manager.cert_path.read_bytes(), manager.key_path.read_bytes()), GOOD)
        test("no temporary files left", files(), ["cert.pem", "key.pem", "ssl_config.json"])

        test("new pair replaces old", manager.save_certificates(*OTHER), (True, "ssl.cert_saved"))
        test("new pair in place", (manager.cert_path.read_bytes(), manager.key_path.read_bytes()), OTHER)

        # Files copied in by hand skip the upload checks but are caught later
        for desc, pair, message in (
            ("weak", WEAK, "ssl.cert_too_weak"),
            ("password-protected", ENCRYPTED, "ssl.key_password_protected"),
            ("mismatched", (GOOD[0], OTHER[1]), "ssl.cert_key_mismatch"),
        ):
            manager.cert_path.write_bytes(pair[0])
            manager.key_path.write_bytes(pair[1])
            test(f"{desc} files on disk not used", (manager.is_ssl_ready(), manager.get_uvicorn_ssl_args()), (False, {}))
            test(f"{desc} files cannot be enabled", manager.set_ssl_enabled(True), (False, message))
            test(f"{desc} files explained in status", manager.get_status()["certificate_message_key"], message)
        test("disable always works", manager.set_ssl_enabled(False), (True, "ssl.disabled"))


def check_ssl_api() -> None:
    with tempfile.TemporaryDirectory() as folder:
        app = FastAPI()
        app.include_router(ssl_router.router)
        client = TestClient(app)
        with patch.object(ssl_router, "ssl_manager", new_manager(folder)):
            response = client.post("/api/ssl/upload", json={"cert": WEAK[0].decode(), "key": WEAK[1].decode()})
            test("API explains refused upload", (response.status_code, response.json()["message_key"]), (400, "ssl.cert_too_weak"))
            response = client.post("/api/ssl/upload", json={"cert": GOOD[0].decode(), "key": GOOD[1].decode()})
            test("API accepts good pair", response.status_code, 200)

    # Every message must exist in both languages and on the settings page
    source = (APP_DIR / "ssl_config.py").read_text() + (APP_DIR / "routers/ssl.py").read_text()
    template = (APP_DIR / "templates/config.html").read_text()
    keys = set(re.findall(r'"(ssl\.[a-z_]+)"', source))
    swedish = (APP_DIR / "languages/sv/ui.py").read_text()
    english = (APP_DIR / "languages/en_gb/ui.py").read_text()
    for desc, text in (("Swedish", swedish), ("English", english), ("settings page", template)):
        test(f"all SSL messages in {desc}", sorted(k for k in keys if f"'{k}':" not in text), [])


def check_healthcheck() -> None:
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()

        def log_message(self, *args):
            pass

    def run(server_uses_https: bool, https_expected: bool) -> int:
        server = http.server.ThreadingHTTPServer(("localhost", 0), Handler)
        if server_uses_https:
            with tempfile.TemporaryDirectory() as folder:
                manager = new_manager(folder)
                manager.save_certificates(*GOOD)
                context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                context.load_cert_chain(manager.cert_path, manager.key_path)
            server.socket = context.wrap_socket(server.socket, server_side=True)
        # The server prints a traceback when it gets HTTP on an HTTPS port
        server.handle_error = lambda *args: None
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            with patch.dict(os.environ, {"APP_PORT": str(server.server_port)}), patch.object(
                healthcheck, "https_is_expected", return_value=https_expected
            ):
                return healthcheck.main()
        finally:
            server.shutdown()
            server.server_close()

    for https in (False, True):
        for expected in (False, True):
            test(f"healthy: https={https}, expected={expected}", run(https, expected), 0)

    with patch.object(healthcheck, "check", side_effect=OSError("down")), patch.object(sys, "stderr", open(os.devnull, "w")):
        test("app that does not answer is unhealthy", healthcheck.main(), 1)

    with tempfile.TemporaryDirectory() as folder:
        config = Path(folder) / "ssl_config.json"
        config.write_text('{"enabled": true}')
        test("HTTPS expected from settings", healthcheck.https_is_expected(str(config)), True)
        with patch.dict(os.environ, {"FORCE_HTTP": "true"}):
            test("FORCE_HTTP wins", healthcheck.https_is_expected(str(config)), False)


def check_schedules() -> None:
    saved = []
    fake_scheduler = SimpleNamespace(
        set_schedule=lambda **kwargs: saved.append(kwargs["scraper_id"]) or True,
        get_schedule=lambda scraper_id: None,
        delete_schedule=lambda scraper_id: True,
    )
    fake_manager = SimpleNamespace(get_scraper=lambda scraper_id: object() if scraper_id == "ica" else None)
    app = FastAPI()
    app.include_router(schedules.router)
    client = TestClient(app)
    body = {"frequency": "daily", "hour": 5}
    with patch.object(schedules, "scraper_scheduler", fake_scheduler), patch.object(
        schedules, "scraper_manager", fake_manager
    ):
        for scraper_id, status in (("ica", 200), ("__all_active__", 200), ("unknown", 404), ("<b>x", 404)):
            test(f"schedule for {scraper_id}", client.post(f"/api/schedules/{scraper_id}", json=body).status_code, status)
        test("only known sources saved", saved, ["ica", "__all_active__"])
        test("unknown schedule can be deleted", client.delete("/api/schedules/unknown").status_code, 200)

    # The schedule tables are built as HTML, so stored values must be escaped
    for script, values in (
        ("recipes.js", ("schedule.scraper_id", "scraperName", "description")),
        ("stores.js", ("schedule.store_id", "storeName", "description")),
    ):
        text = (APP_DIR / "static/js" / script).read_text()
        for value in values:
            unescaped = [
                line.strip() for line in text.splitlines()
                if f"${{{value}}}" in line and ("<td>" in line or "data-arg" in line)
            ]
            test(f"{script}: {value} escaped", unescaped, [])


def check_log_limit() -> None:
    with tempfile.TemporaryDirectory() as folder:
        # Files aged 0-4 days and one of 8 days
        now = time.time()
        for age in (0, 1, 2, 3, 4, 8):
            path = Path(folder) / f"{age}.log"
            path.write_text("x")
            os.utime(path, (now - age * 86400, now - age * 86400))
        paths = [str(p) for p in Path(folder).iterdir()] + [f"{folder}/missing.log"]
        limit_log_files(max_age_days=7, max_files=10)(paths)
        test("old file removed", sorted(p.name for p in Path(folder).iterdir()), ["0.log", "1.log", "2.log", "3.log", "4.log"])
        limit_log_files(max_age_days=7, max_files=3)(paths)
        test("newest files kept", sorted(p.name for p in Path(folder).iterdir()), ["0.log", "1.log", "2.log"])

    with tempfile.TemporaryDirectory() as folder:
        # Same setup as the app but with tiny files, and an unrelated file nearby
        (Path(folder) / "other.log").write_text("keep")
        sink = logger.add(
            f"{folder}/app.log", rotation="1 KB", retention=limit_log_files(7, 3), format="{message}"
        )
        for _ in range(60):
            logger.info("x" * 200)
        logger.remove(sink)
        test("real log rotation is limited", len(list(Path(folder).glob("app*.log"))), 4)
        test("other logs untouched", (Path(folder) / "other.log").exists(), True)


check_certificates()
check_ssl_api()
check_healthcheck()
check_schedules()
check_log_limit()

print(f"\n{passed} passed, {failed} failed")
raise SystemExit(1 if failed else 0)
