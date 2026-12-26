#!/usr/bin/env python3
"""Checks for safe recipe image conversion, storage and disk limits.

Uses generated images, a fake website and a fake database, so no network access
or real recipe data is involved.
"""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from io import BytesIO
import os
from pathlib import Path
import sys
import tempfile
import time
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from loguru import logger
from PIL import Image


APP_DIR = Path(__file__).resolve().parents[1]
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from routers import images  # noqa: E402
from utils import recipe_image_processing as processing  # noqa: E402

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


def make_image(image_format: str, mode: str = "RGB", size=(1600, 900)) -> bytes:
    buffer = BytesIO()
    Image.new(mode, size).save(buffer, image_format)
    return buffer.getvalue()


def make_noise(image_format: str, size=(1600, 900)) -> bytes:
    """Random pixels are the hardest case for compression."""
    buffer = BytesIO()
    Image.frombytes("RGB", size, os.urandom(size[0] * size[1] * 3)).save(buffer, image_format)
    return buffer.getvalue()


def convert(data: bytes) -> str:
    """Return "WEBP <size>" or the rejection message."""
    try:
        result = asyncio.run(processing.convert_recipe_image(data))
    except processing.RecipeImageError as error:
        return str(error)
    image = Image.open(BytesIO(result))
    return f"{image.format} {image.width}x{image.height}"


def check_conversion() -> None:
    for image_format in ("JPEG", "PNG", "WEBP", "GIF"):
        test(f"{image_format} is converted", convert(make_image(image_format)), "WEBP 711x400")
    for image_format, mode in (("JPEG", "CMYK"), ("JPEG", "L"), ("PNG", "RGBA"), ("PNG", "P"), ("PNG", "LA"), ("PNG", "I;16"), ("PNG", "1")):
        test(f"{image_format} in mode {mode} is converted", convert(make_image(image_format, mode)), "WEBP 711x400")
    test("small images are not enlarged", convert(make_image("PNG", size=(300, 200))), "WEBP 300x200")
    test("one-pixel image works", convert(make_image("PNG", size=(1, 1))), "WEBP 1x1")
    test("extreme proportions work", convert(make_image("PNG", size=(20000, 2))), "WEBP 800x1")
    test("large JPEG photo works", convert(make_image("JPEG", size=(8000, 6000))), "WEBP 533x400")
    test("large PNG fits in the memory limit", convert(make_image("PNG", "RGBA", (6000, 4000))), "WEBP 600x400")

    noisy = asyncio.run(processing.convert_recipe_image(make_noise("JPEG")))
    test("hard-to-compress image stays small", len(noisy) < 200 * 1024, True)


def check_rejection() -> None:
    unsupported = "Not a supported image (JPEG, PNG, WebP or GIF)"
    test("web page is refused", convert(b"<html><script>alert(1)</script></html>"), unsupported)
    test("empty file is refused", convert(b""), unsupported)
    for image_format in ("TIFF", "BMP", "ICO", "PDF"):
        test(f"{image_format} is refused", convert(make_image(image_format, size=(200, 200))), unsupported)

    jpeg = make_noise("JPEG")
    test("truncated JPEG is refused", convert(jpeg[: len(jpeg) // 2]), "Image file is damaged")

    # Small files that expand to a very large image in memory.
    test("26 megapixel PNG is refused", convert(make_image("PNG", "1", (5200, 5000))), "Image has too many pixels (5200x5000)")
    test("144 megapixel PNG is refused", convert(make_image("PNG", "1", (12000, 12000))), "Image has too many pixels")
    test("400 megapixel PNG is refused", convert(make_image("PNG", "1", (20000, 20000))), "Image has too many pixels")


def check_isolation() -> None:
    def run_worker(source: str, timeout: float = 30) -> str:
        """Replace the worker with a misbehaving one."""
        with tempfile.TemporaryDirectory() as directory:
            worker = Path(directory) / "worker.py"
            worker.write_text(source, encoding="utf-8")
            with patch.object(processing, "WORKER_PATH", worker), patch.object(processing, "WORKER_TIMEOUT_SECONDS", timeout):
                return convert(b"x")

    limits = f"import sys\nsys.path.insert(0, {str(APP_DIR / 'utils')!r})\nimport recipe_image_worker as w\nw._apply_process_limits()\n"
    test("hanging worker is stopped", run_worker("import time\ntime.sleep(60)", timeout=0.5), "Image took too long to process")
    test("crashing worker is handled", run_worker("import os\nos.abort()"), "Image could not be processed")
    test("memory limit is enforced", run_worker(limits + "x = bytearray(1024 ** 3)"), "Image could not be processed")

    with patch.dict(os.environ, {"DB_PASSWORD": "secret-for-test"}):
        leaked = run_worker("import os, sys\nprint('leaked' if 'DB_PASSWORD' in os.environ or 'DATABASE_URL' in os.environ else 'clean', file=sys.stderr)\nsys.exit(2)")
    test("worker gets no credentials", leaked, "clean")

    async def longest_pause() -> float:
        """Measure how long the web server would be blocked during conversion."""
        task = asyncio.create_task(processing.convert_recipe_image(photo))
        longest, last = 0.0, time.monotonic()
        while not task.done():
            await asyncio.sleep(0.005)
            longest, last = max(longest, time.monotonic() - last), time.monotonic()
        await task
        return longest

    photo = make_image("PNG", "RGBA", (6000, 4000))
    test("web server is not blocked during conversion", asyncio.run(longest_pause()) < 0.25, True)


def check_storage() -> None:
    with tempfile.TemporaryDirectory() as directory:
        path = os.path.join(directory, "a.webp")
        processing.save_recipe_image(path, b"12345")
        test("image is saved without leftovers", os.listdir(directory), ["a.webp"])
        test("storage size is counted", processing.recipe_image_storage_bytes(directory), 5)
        with patch.object(processing.os, "replace", side_effect=OSError("disk full")):
            try:
                processing.save_recipe_image(os.path.join(directory, "b.webp"), b"123")
            except OSError:
                pass
        test("failed save leaves no partial file", os.listdir(directory), ["a.webp"])


class FakeSession:
    """Answers the few queries the download task runs."""

    def __init__(self, urls: list[str], failures: list[str], saved: list[str]):
        self.urls, self.failures, self.saved = urls, failures, saved

    def execute(self, statement, params=None):
        sql, params = str(statement), params or {}
        rows = []
        if "SELECT id, image_url FROM found_recipes" in sql:
            rows = [SimpleNamespace(id=index, image_url=url) for index, url in enumerate(self.urls)]
        elif "INSERT INTO image_download_failures" in sql:
            self.failures.append(params["error"])
        elif "SET local_image_path = :local_path" in sql:
            self.saved.append(params["local_path"])
        return SimpleNamespace(fetchall=lambda: rows, fetchone=lambda: None, rowcount=0)

    def commit(self) -> None:
        pass


def download(responses: dict[str, bytes], limit_mb: int = 2048, existing_bytes: int = 0):
    """Run the real download task against a fake website and database."""
    failures: list[str] = []
    saved: list[str] = []
    session = FakeSession([f"https://example.com/{name}" for name in responses], failures, saved)

    @contextmanager
    def fake_db():
        yield session

    real_client = httpx.AsyncClient

    def fake_client(**_kwargs):
        transport = httpx.MockTransport(lambda request: httpx.Response(200, content=responses[request.url.path[1:]]))
        return real_client(transport=transport)

    with (
        tempfile.TemporaryDirectory() as directory,
        patch.object(images, "RECIPE_IMAGES_DIR", directory),
        patch.object(images, "get_db_session", fake_db),
        patch.object(images, "is_safe_url", lambda _url: True),
        patch.object(images, "IMAGE_DELAY_PER_IMAGE", 0),
        patch.object(images, "_prune_recipe_image_orphans_after_download", lambda: None),
        patch.object(images.httpx, "AsyncClient", fake_client),
        patch.object(images.settings, "recipe_image_storage_max_mb", limit_mb),
    ):
        if existing_bytes:
            (Path(directory) / "existing.webp").write_bytes(b"0" * existing_bytes)
        images.image_download_state.update({"running": True, "downloaded": 0, "errors": 0, "skipped": 0, "processed": 0})
        asyncio.run(images._download_images_task(batch_pause=0))
        formats = [Image.open(entry).format for entry in Path(directory).iterdir() if entry.name != "existing.webp"]
    return formats, failures, len(saved), dict(images.image_download_state)


def check_download_flow() -> None:
    formats, failures, saved, state = download({
        "good.jpg": make_image("JPEG"),
        "page.jpg": b"<html>not an image</html>",
        "good.png": make_image("PNG"),
    })
    test("only converted images are stored", formats, ["WEBP", "WEBP"])
    test("bad file is recorded once as failed", failures, ["Not a supported image (JPEG, PNG, WebP or GIF)"])
    test("only good images are linked to recipes", saved, 2)
    test("download completes despite a bad file", (state["status"], state["downloaded"], state["errors"]), ("complete", 2, 1))

    megabyte = 1024 * 1024
    formats, failures, _saved, state = download({"a.jpg": make_image("JPEG")}, limit_mb=1, existing_bytes=megabyte)
    test("full image folder stops the download", (formats, state["status"], state["message_key"]), ([], "error", "config.images_progress_storage_full"))
    test("full image folder is not an image failure", failures, [])
    test("download can be started again", state["running"], False)

    two_images = {"a.jpg": make_noise("JPEG"), "b.jpg": make_noise("JPEG")}
    formats, _failures, _saved, state = download(two_images, limit_mb=1, existing_bytes=megabyte - 1000)
    test("limit also applies during a download", (formats, state["status"]), (["WEBP"], "error"))

    formats, _failures, _saved, state = download({"a.jpg": make_image("JPEG")}, limit_mb=0, existing_bytes=megabyte)
    test("0 disables the storage limit", (formats, state["status"]), (["WEBP"], "complete"))


Image.MAX_IMAGE_PIXELS = None  # This script creates oversized test images itself

check_conversion()
check_rejection()
check_isolation()
check_storage()
check_download_flow()

print("\n========================================")
print(f"TOTAL: {passed}/{passed + failed} checks passed")
print("ALL PASSED!" if not failed else f"{failed} FAILED")
print("========================================")
sys.exit(1 if failed else 0)
