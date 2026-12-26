"""Convert one untrusted image to a small WebP file, in its own process.

Reads the original image from stdin and writes WebP to stdout. Started by
utils/recipe_image_processing.py, once per image.

Recipe images come from arbitrary websites, and image decoders are a common
source of crashes and memory problems. Running the decoder here, with hard
limits, means a harmful image can stop this process but not the web app.

Keep this file free from app imports: it must start fast and must not load
settings or database credentials.
"""

from io import BytesIO
import resource
import sys
import warnings

from PIL import Image


# Exit code that means "the image was refused", with the reason on stderr.
EXIT_REJECTED = 2

# Only the formats recipe sites normally use. Pillow supports many more, and
# most of its security fixes concern the unusual ones.
ALLOWED_FORMATS = ("JPEG", "PNG", "WEBP", "GIF")

# JPEG can be decoded directly to a reduced size, so large photos are cheap.
# Other formats must be decoded in full: 25 megapixels needs about 200 MB.
MAX_PIXELS_JPEG = 50_000_000
MAX_PIXELS_OTHER = 25_000_000

# Hard limits enforced by the kernel for this process only.
MEMORY_LIMIT_BYTES = 768 * 1024 * 1024
CPU_LIMIT_SECONDS = 15

# Display sizes: cards show images at max ~400x120px (800x240 for retina).
MAX_WIDTH = 800
MAX_HEIGHT = 400
TARGET_SIZE_BYTES = 70 * 1024
START_QUALITY = 75
LOWEST_QUALITY = 20


class ImageRejected(Exception):
    """The image is not something we want to process."""


def _apply_process_limits() -> None:
    resource.setrlimit(resource.RLIMIT_AS, (MEMORY_LIMIT_BYTES, MEMORY_LIMIT_BYTES))
    resource.setrlimit(resource.RLIMIT_CPU, (CPU_LIMIT_SECONDS, CPU_LIMIT_SECONDS))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    try:
        # If the container runs out of memory, stop this process, not the web app.
        with open("/proc/self/oom_score_adj", "w") as score_file:
            score_file.write("1000")
    except OSError:
        pass


def convert_to_webp(image_data: bytes) -> bytes:
    """Return the image as WebP, scaled down and compressed for recipe cards."""
    try:
        image = Image.open(BytesIO(image_data), formats=ALLOWED_FORMATS)
    except (Image.DecompressionBombError, Image.DecompressionBombWarning) as error:
        raise ImageRejected("Image has too many pixels") from error
    except Exception as error:
        raise ImageRejected("Not a supported image (JPEG, PNG, WebP or GIF)") from error

    # The size comes from the file header, so this runs before any decoding.
    # MPO is the JPEG variant written by some cameras and phones.
    is_jpeg = image.format in ("JPEG", "MPO")
    pixels = image.width * image.height
    if pixels > (MAX_PIXELS_JPEG if is_jpeg else MAX_PIXELS_OTHER):
        raise ImageRejected(f"Image has too many pixels ({image.width}x{image.height})")

    ratio = min(MAX_WIDTH / image.width, MAX_HEIGHT / image.height, 1)
    new_size = (max(1, int(image.width * ratio)), max(1, int(image.height * ratio)))

    try:
        if is_jpeg:
            # Decode at reduced size, but keep twice the target for a sharp result.
            image.draft("RGB", (new_size[0] * 2, new_size[1] * 2))
        image = image.convert("RGB")
    except MemoryError as error:
        raise ImageRejected("Image needs too much memory") from error
    except Exception as error:
        raise ImageRejected("Image file is damaged") from error

    if image.size != new_size:
        image = image.resize(new_size, Image.Resampling.LANCZOS)

    # Lower the quality step by step until the target file size is reached.
    quality = START_QUALITY
    while True:
        buffer = BytesIO()
        image.save(buffer, format="WEBP", quality=quality)
        if buffer.tell() <= TARGET_SIZE_BYTES or quality <= LOWEST_QUALITY:
            return buffer.getvalue()
        quality = max(LOWEST_QUALITY, quality - 10)


def main() -> int:
    _apply_process_limits()
    # Pillow only warns about moderately oversized images; treat that as an error.
    warnings.simplefilter("error", Image.DecompressionBombWarning)
    try:
        result = convert_to_webp(sys.stdin.buffer.read())
    except ImageRejected as error:
        print(error, file=sys.stderr)
        return EXIT_REJECTED
    sys.stdout.buffer.write(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
