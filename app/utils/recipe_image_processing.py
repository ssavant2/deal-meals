"""Safe processing and storage of downloaded recipe images."""

import asyncio
import os
from pathlib import Path
import sys

from loguru import logger


WORKER_PATH = Path(__file__).with_name("recipe_image_worker.py")
WORKER_TIMEOUT_SECONDS = 30
WORKER_EXIT_REJECTED = 2


class RecipeImageError(Exception):
    """The image could not be used. The message is shown in the failure list."""


async def convert_recipe_image(image_data: bytes) -> bytes:
    """Convert an untrusted image to WebP in a separate, limited process.

    Raises RecipeImageError if the image is refused, damaged or too demanding.
    The original bytes are never returned.
    """
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-I",  # Isolated mode: ignore PYTHON* variables and the current directory
        "-B",  # Do not write .pyc files
        str(WORKER_PATH),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env={},  # The worker must not inherit database passwords
    )
    try:
        output, errors = await asyncio.wait_for(
            process.communicate(image_data),
            timeout=WORKER_TIMEOUT_SECONDS,
        )
    except TimeoutError as error:
        raise RecipeImageError("Image took too long to process") from error
    finally:
        # Also reached when the download task is cancelled.
        if process.returncode is None:
            process.kill()
            await process.wait()

    if process.returncode == 0 and output:
        return output

    details = errors.decode("utf-8", errors="replace").strip()
    if process.returncode == WORKER_EXIT_REJECTED and details:
        raise RecipeImageError(details[:100])

    # Crashed or stopped by a limit. Log the details, show a simple message.
    logger.warning(f"Image worker stopped (exit={process.returncode}): {details[-300:]}")
    raise RecipeImageError("Image could not be processed")


def save_recipe_image(filepath: str, image_data: bytes) -> None:
    """Write the file completely or not at all.

    A half-written file, for example on a full disk, would otherwise be treated
    as an already downloaded image.
    """
    temporary_path = f"{filepath}.tmp"
    try:
        with open(temporary_path, "wb") as image_file:
            image_file.write(image_data)
        os.replace(temporary_path, filepath)
    except OSError:
        Path(temporary_path).unlink(missing_ok=True)
        raise


def recipe_image_storage_bytes(directory: str) -> int:
    """Return the total size of all files in the recipe image directory."""
    with os.scandir(directory) as entries:
        return sum(entry.stat().st_size for entry in entries if entry.is_file())
