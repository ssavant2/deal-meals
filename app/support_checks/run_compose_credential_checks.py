#!/usr/bin/env python3
"""Check that only the migrate container gets the database admin password.

The release compose file and the source compose file are maintained separately,
so this guards against one of them being forgotten.
"""

from __future__ import annotations

import os
from pathlib import Path
import sys
from unittest.mock import patch

import yaml


APP_DIR = Path(__file__).resolve().parents[1]
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import startup_migrations  # noqa: E402


ADMIN_VARIABLES = ("DB_USER", "DB_PASSWORD", "DATABASE_MIGRATION_URL")
COMPOSE_FILES = ("docker-compose.yml", "deploy/docker-compose.yml")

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


def _repo_dir() -> Path:
    for candidate in (APP_DIR.parent, Path("/repo"), Path.cwd(), Path.cwd().parent):
        if (candidate / "deploy" / "docker-compose.yml").exists():
            return candidate
    raise FileNotFoundError("could not locate deploy/docker-compose.yml")


for compose_file in COMPOSE_FILES:
    services = yaml.safe_load((_repo_dir() / compose_file).read_text(encoding="utf-8"))["services"]
    web, migrate = services["web"], services["migrate"]
    for variable in ADMIN_VARIABLES:
        # The web service reads all of .env, so each value must be blanked explicitly.
        test(f"{compose_file}: web blanks {variable}", web["environment"].get(variable), "")
    test(
        f"{compose_file}: web waits for migrate",
        web["depends_on"].get("migrate"),
        {"condition": "service_completed_successfully"},
    )
    test(f"{compose_file}: migrate gets DB_PASSWORD", "DB_PASSWORD" in migrate["environment"], True)
    test(f"{compose_file}: migrate publishes no ports", "ports" in migrate, False)
    test(f"{compose_file}: migrate and web share an image", migrate["image"], web["image"])
    test(f"{compose_file}: migrate runs migrations", migrate["entrypoint"], ["python", "startup_migrations.py"])

with patch.dict(os.environ, dict.fromkeys(ADMIN_VARIABLES, "")):
    test("blank credentials give no admin engine", startup_migrations._build_admin_engine_from_env(), None)

with patch.object(startup_migrations, "run_startup_migrations", side_effect=RuntimeError("test")):
    test("a failed migration does not block web startup", startup_migrations.main(), 0)

print("\n========================================")
print(f"TOTAL: {passed}/{passed + failed} checks passed")
print("ALL PASSED!" if not failed else f"{failed} FAILED")
print("========================================")
sys.exit(1 if failed else 0)
