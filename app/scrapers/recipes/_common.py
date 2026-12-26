"""Shared recipe scraper utilities.

Optional helpers that recipe scrapers can import to avoid duplication.
Scrapers are NOT required to use these — they're convenience functions.
"""

import html
import asyncio
import ctypes
import gc
import os
import re
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional, Dict, List, Any, Union, Set

import httpx
from sqlalchemy import bindparam, text
from sqlalchemy.exc import IntegrityError
from loguru import logger

from utils.security import ssrf_safe_event_hook


def _int_env(name: str, default: int, *, min_value: int = 1) -> int:
    try:
        return max(min_value, int(os.getenv(name, str(default))))
    except (TypeError, ValueError):
        return default


DEFAULT_INCREMENTAL_ATTEMPT_MIN_CAP = _int_env("RECIPE_INCREMENTAL_ATTEMPT_MIN_CAP", 300)


# Q80-5: Recipe names containing these terms are beauty/cosmetic DIY recipes
# (body scrubs, face masks, hair treatments) that should not appear in food
# matching. Keywords are deliberately specific (compound Swedish words) to avoid
# false positives on real food recipes — e.g. plain "mask" isn't included because
# food recipes can use it; "ansiktsmask" / "hårmask" are specific to cosmetics.
BEAUTY_RECIPE_NAME_KEYWORDS: Set[str] = {
    'kroppsskrubb',
    'ansiktsskrubb',
    'fotskrubb',
    'ansiktsmask',
    'hårmask',
    'harmask',
    'hårinpackning',
    'harinpackning',
    'bodyolja',
    'kroppsolja',
    'läppbalsam',
    'lappbalsam',
    'läppglans',
    'lappglans',
    'duschkräm',
    'duschkram',
    'badbomb',
    'badsalt',
}


def is_beauty_recipe_name(name: Optional[str]) -> bool:
    """Return True if the recipe name signals a DIY beauty/cosmetic recipe.

    Used at recipe ingest time to auto-mark such recipes excluded so they do
    not pollute the batch review queue or the matching pipeline.
    """
    if not name:
        return False
    name_lower = name.lower()
    return any(keyword in name_lower for keyword in BEAUTY_RECIPE_NAME_KEYWORDS)
DEFAULT_INCREMENTAL_ATTEMPT_TARGET_MULTIPLIER = _int_env(
    "RECIPE_INCREMENTAL_ATTEMPT_TARGET_MULTIPLIER",
    50,
)
DEFAULT_INCREMENTAL_ATTEMPT_HARD_CAP = _int_env("RECIPE_INCREMENTAL_ATTEMPT_HARD_CAP", 2000)


@dataclass
class RecipeScrapeResult:
    """
    Standard result returned by recipe scraper plugins.

    Status values:
    - success: recipes were fetched
    - success_empty: the scraper completed but found no recipes
    - no_new_recipes: incremental scrape found nothing new
    - partial: some recipes were fetched, but the result may be incomplete
    - failed: scraping did not produce trustworthy data
    - cancelled: the user cancelled the scrape

    The class is intentionally list-like so older CLI code can still use
    len(result), result[:5], and for recipe in result.
    """
    status: str
    recipes: List[Dict] = field(default_factory=list)
    reason: Optional[str] = None
    message_key: Optional[str] = None
    message_params: Dict[str, Any] = field(default_factory=dict)
    diagnostics: Dict[str, Any] = field(default_factory=dict)

    def __len__(self) -> int:
        return len(self.recipes)

    def __bool__(self) -> bool:
        return bool(self.recipes)

    def __iter__(self):
        return iter(self.recipes)

    def __getitem__(self, item):
        return self.recipes[item]

    @property
    def should_save(self) -> bool:
        return self.status in {"success", "partial"} and bool(self.recipes)

    @property
    def is_empty(self) -> bool:
        return not self.recipes

    @property
    def is_failure(self) -> bool:
        return self.status in {"failed", "cancelled"}

    @classmethod
    def success(
        cls,
        recipes: List[Dict],
        *,
        reason: Optional[str] = None,
        diagnostics: Optional[Dict[str, Any]] = None,
    ) -> "RecipeScrapeResult":
        return cls(
            status="success",
            recipes=recipes or [],
            reason=reason,
            diagnostics=diagnostics or {},
        )

    @classmethod
    def success_empty(
        cls,
        *,
        reason: Optional[str] = None,
        message_key: Optional[str] = None,
        diagnostics: Optional[Dict[str, Any]] = None,
    ) -> "RecipeScrapeResult":
        return cls(
            status="success_empty",
            recipes=[],
            reason=reason or "empty_result",
            message_key=message_key,
            diagnostics=diagnostics or {},
        )

    @classmethod
    def no_new_recipes(
        cls,
        *,
        reason: Optional[str] = None,
        diagnostics: Optional[Dict[str, Any]] = None,
    ) -> "RecipeScrapeResult":
        return cls(
            status="no_new_recipes",
            recipes=[],
            reason=reason or "no_new_recipes",
            message_key="recipes.no_new_recipes",
            diagnostics=diagnostics or {},
        )

    @classmethod
    def partial(
        cls,
        recipes: List[Dict],
        *,
        reason: Optional[str] = None,
        diagnostics: Optional[Dict[str, Any]] = None,
    ) -> "RecipeScrapeResult":
        return cls(
            status="partial",
            recipes=recipes or [],
            reason=reason,
            diagnostics=diagnostics or {},
        )

    @classmethod
    def failed(
        cls,
        *,
        reason: Optional[str] = None,
        message_key: Optional[str] = None,
        message_params: Optional[Dict[str, Any]] = None,
        diagnostics: Optional[Dict[str, Any]] = None,
    ) -> "RecipeScrapeResult":
        return cls(
            status="failed",
            reason=reason,
            message_key=message_key or "recipes.fetch_failed",
            message_params=message_params or {},
            diagnostics=diagnostics or {},
        )

    @classmethod
    def cancelled(
        cls,
        *,
        reason: Optional[str] = None,
        diagnostics: Optional[Dict[str, Any]] = None,
    ) -> "RecipeScrapeResult":
        return cls(
            status="cancelled",
            reason=reason or "cancelled",
            message_key="recipes.fetch_cancelled",
            diagnostics=diagnostics or {},
        )


def make_recipe_scrape_result(
    recipes: List[Dict],
    *,
    force_all: bool = False,
    max_recipes: Optional[int] = None,
    reason: Optional[str] = None,
    diagnostics: Optional[Dict[str, Any]] = None,
    failed: bool = False,
    cancelled: bool = False,
) -> RecipeScrapeResult:
    """Create a standardized recipe scrape result from a plugin's local context."""
    if cancelled:
        return RecipeScrapeResult.cancelled(reason=reason, diagnostics=diagnostics)
    if failed:
        return RecipeScrapeResult.failed(reason=reason, diagnostics=diagnostics)
    if max_recipes and recipes and len(recipes) > max_recipes:
        recipes = recipes[:max_recipes]
    if recipes:
        return RecipeScrapeResult.success(recipes, reason=reason, diagnostics=diagnostics)
    if reason in {"no_new_recipes", "no_pending_urls"}:
        return RecipeScrapeResult.no_new_recipes(reason=reason, diagnostics=diagnostics)
    return RecipeScrapeResult.success_empty(reason=reason, diagnostics=diagnostics)


def incremental_attempt_limit(
    *,
    max_recipes: Optional[int],
    available_count: int,
    default_limit: Optional[int] = None,
    hard_cap: int = DEFAULT_INCREMENTAL_ATTEMPT_HARD_CAP,
    min_cap: int = DEFAULT_INCREMENTAL_ATTEMPT_MIN_CAP,
    target_multiplier: int = DEFAULT_INCREMENTAL_ATTEMPT_TARGET_MULTIPLIER,
) -> int:
    """Return how many candidate URLs to try for an incremental target.

    ``max_recipes`` is a target for usable recipes, not a strict URL-attempt
    limit. Some sites expose articles/profiles in recipe-like sitemaps, so a
    hidden attempt budget keeps the UI target intuitive without surfacing noisy
    attempt counts. The budget scales with the target, but keeps an absolute cap
    so bad hit rates cannot make a run unbounded.
    """
    available_count = max(0, int(available_count or 0))
    if max_recipes:
        target = max(1, int(max_recipes))
        scaled_budget = target * max(1, int(target_multiplier or 1))
        buffered_budget = max(target, int(min_cap or 0), scaled_budget)
        capped_budget = min(buffered_budget, max(target, int(hard_cap or 0)))
        attempt_budget = max(target, capped_budget)
        return min(available_count, attempt_budget)
    if default_limit is None:
        return available_count
    return min(available_count, max(0, int(default_limit)))


def recipe_target_reached(
    *,
    max_recipes: Optional[int],
    recipes: Optional[List[Dict]] = None,
    stream_saver: Optional[Any] = None,
) -> bool:
    """Return True when a scrape has reached its usable-recipe target."""
    if not max_recipes:
        return False
    if stream_saver is not None:
        return int(getattr(stream_saver, "seen_count", 0) or 0) >= int(max_recipes)
    return len(recipes or []) >= int(max_recipes)


def normalize_recipe_scrape_result(
    raw_result: Union[RecipeScrapeResult, List[Dict], Dict, None],
    *,
    mode: Optional[str] = None,
    source_name: Optional[str] = None,
) -> RecipeScrapeResult:
    """Normalize legacy recipe plugin returns into RecipeScrapeResult."""
    if isinstance(raw_result, RecipeScrapeResult):
        return raw_result

    diagnostics = {"source": source_name} if source_name else {}

    if isinstance(raw_result, list):
        if raw_result:
            return RecipeScrapeResult.success(
                raw_result,
                reason="legacy_list_result",
                diagnostics=diagnostics,
            )
        if mode == "incremental":
            return RecipeScrapeResult.no_new_recipes(
                reason="legacy_empty_incremental",
                diagnostics=diagnostics,
            )
        return RecipeScrapeResult.success_empty(
            reason=f"legacy_empty_{mode or 'unknown'}",
            diagnostics=diagnostics,
        )

    if isinstance(raw_result, dict):
        recipes = raw_result.get("recipes") or []
        status = raw_result.get("status") or ("success" if recipes else "success_empty")
        return RecipeScrapeResult(
            status=status,
            recipes=recipes,
            reason=raw_result.get("reason"),
            message_key=raw_result.get("message_key"),
            message_params=raw_result.get("message_params") or {},
            diagnostics={**diagnostics, **(raw_result.get("diagnostics") or {})},
        )

    return RecipeScrapeResult.failed(
        reason=f"unexpected_result_type:{type(raw_result).__name__}",
        diagnostics=diagnostics,
    )


def parse_iso8601_duration(duration: str) -> Optional[int]:
    """Parse ISO 8601 duration string to minutes.

    Handles: PT30M, PT1H, PT1H30M, P1DT2H30M, P0DT00H30M00S, etc.

    Returns:
        Minutes as int, or None if unparseable/zero.
    """
    if not duration:
        return None

    total_mins = 0

    days = re.search(r'(\d+)D', duration)
    if days:
        total_mins += int(days.group(1)) * 24 * 60

    hours = re.search(r'(\d+)H', duration)
    if hours:
        total_mins += int(hours.group(1)) * 60

    minutes = re.search(r'(\d+)M', duration)
    if minutes:
        total_mins += int(minutes.group(1))

    return total_mins if total_mins > 0 else None


def unescape_html(text: str) -> str:
    """Decode HTML entities in text (e.g., &amp; -> &, &lt; -> <).

    Safe to call on already-clean text — returns it unchanged.
    """
    if not text:
        return text
    return html.unescape(text)


# Script tags with schema.org data. Some sites (Arla) write the plus sign in
# "application/ld+json" as an HTML code.
JSON_LD_SCRIPT_PATTERN = (
    r'<script[^>]*type="application/ld(?:\+|&#x2B;|&#43;)json"[^>]*>(.*?)</script>'
)


def _is_type(data: Dict, type_name: str) -> bool:
    """Check if a JSON-LD object has the given @type (handles both string and list)."""
    t = data.get('@type')
    if isinstance(t, list):
        return type_name in t
    return t == type_name


_QUANTITY_RE = re.compile(r'(\d+)\.(\d{3,})')

def _round_quantity(match):
    """Round floating-point precision errors in ingredient quantities.
    E.g. 0.499998 -> 0.5, 1.000002 -> 1, 2.333333 -> 2.3
    """
    num = float(match.group(0))
    rounded_int = round(num)
    if abs(num - rounded_int) < 0.01:
        return str(rounded_int)
    # Round to 1 decimal
    result = f"{num:.1f}".rstrip('0').rstrip('.')
    return result

def clean_ingredient_quantities(ingredients: Optional[List]) -> Optional[List]:
    """Fix floating-point precision errors in ingredient quantity strings."""
    if not ingredients:
        return ingredients
    cleaned = []
    for ing in ingredients:
        if isinstance(ing, str):
            cleaned.append(_QUANTITY_RE.sub(_round_quantity, ing))
        else:
            cleaned.append(ing)
    return cleaned


_SERVING_LIST_RE = re.compile(
    r'^([A-ZÅÄÖ]?[a-zåäöéèü]+(?:\s+[a-zåäöéèü]+)*)'  # first item (no quantity)
    r',\s*'                                               # comma separator
    r'([a-zåäöéèü]+(?:\s+[a-zåäöéèü]+)*)'                # second item
    r'\s+och\s+'                                           # " och "
    r'([a-zåäöéèü]+(?:\s+[a-zåäöéèü]+)*)$'               # third item
)


def split_serving_lists(ingredients: Optional[List]) -> Optional[List]:
    """Split comma-separated serving/topping lists into individual ingredients.

    Recipe sources sometimes combine serving suggestions into one line:
      "skivade jordgubbar, pistagenötter och växtbaserad dryck"
    This should be 3 separate ingredients.

    Only splits lines that:
    - Start WITHOUT a quantity (no leading digits)
    - Match pattern "X, Y och Z" (exactly 3 items)
    - Don't contain parentheses (those are usually descriptions, not lists)

    Safe: "1 dl grädde, vispat och kylt" is NOT split (starts with quantity).
    """
    if not ingredients:
        return ingredients
    result = []
    for ing in ingredients:
        if not isinstance(ing, str):
            result.append(ing)
            continue
        stripped = ing.strip()
        # Skip if starts with digit (has quantity) or contains parentheses
        if not stripped or stripped[0].isdigit() or '(' in stripped:
            result.append(ing)
            continue
        m = _SERVING_LIST_RE.match(stripped)
        if m:
            parts = [m.group(1).strip(), m.group(2).strip(), m.group(3).strip()]
            # Require each split part to be a real food item (>= 8 chars),
            # not a cooking method like "rostade" or "hackade"
            if all(len(p) >= 8 for p in parts[1:]):
                result.extend(parts)
            else:
                result.append(ing)
        else:
            result.append(ing)
    return result


def validate_image_url(url: Optional[str]) -> Optional[str]:
    """Validate and normalize a recipe image URL from JSON-LD.

    Returns the URL if it's a valid absolute http(s) URL, otherwise None.
    Filters out relative paths (e.g. /static/img/placeholder.png) that some
    sites return for recipes without a real image.
    """
    if not url or not isinstance(url, str):
        return None
    url = url.strip()
    if not url.startswith(("http://", "https://")):
        return None
    return url


def extract_json_ld_recipe(html_content: str) -> Optional[Dict]:
    """Extract Recipe schema from JSON-LD script tags in HTML.

    Handles three common structures:
    - Direct Recipe object: {"@type": "Recipe", ...}
    - @graph array: {"@graph": [{"@type": "Recipe", ...}, ...]}
    - List of schemas: [{"@type": "Recipe", ...}, ...]

    Returns:
        The raw Recipe dict from JSON-LD, or None if not found.
    """
    json_ld_matches = re.findall(
        JSON_LD_SCRIPT_PATTERN,
        html_content,
        re.DOTALL
    )

    for match in json_ld_matches:
        try:
            data = json.loads(match)

            # Handle @graph array
            if isinstance(data, dict) and '@graph' in data:
                for item in data['@graph']:
                    if isinstance(item, dict) and _is_type(item, 'Recipe'):
                        return item

            # Handle direct Recipe object
            if isinstance(data, dict) and _is_type(data, 'Recipe'):
                return data

            # Handle array of schemas
            if isinstance(data, list):
                for item in data:
                    if isinstance(item, dict) and _is_type(item, 'Recipe'):
                        return item

        except json.JSONDecodeError:
            continue

    return None


def touch_source_scraped_at(source_name: str) -> int:
    """Update scraped_at for all recipes of a source to mark it as recently synced.

    Called after every sync (including incremental with 0 new recipes) so that
    the 'synced last month' status metric stays accurate.

    Returns number of recipes touched.
    """
    from database import get_db_session
    with get_db_session() as db:
        result = db.execute(
            text("UPDATE found_recipes SET scraped_at = NOW() WHERE source_name = :src"),
            {"src": source_name}
        )
        db.commit()
        return result.rowcount


def _extend_unique_id_list(target: List[str], values: List[Any]) -> None:
    """Append stringified IDs to target, preserving order and uniqueness."""
    seen = set(target)
    for value in values or []:
        if value is None:
            continue
        str_value = str(value)
        if str_value in seen:
            continue
        target.append(str_value)
        seen.add(str_value)


def delete_stale_source_recipes_with_ids(source_name: str, keep_urls: Set[str]) -> Dict[str, Any]:
    """Delete non-excluded recipes for a source that were not seen in a full sync."""
    result = {"deleted": 0, "removed_recipe_ids": []}
    if not keep_urls:
        return result

    from database import get_db_session
    from models import FoundRecipe

    with get_db_session() as db:
        stale_rows = db.query(FoundRecipe.id).filter(
            FoundRecipe.source_name == source_name,
            (FoundRecipe.excluded == False) | (FoundRecipe.excluded.is_(None)),  # noqa: E712
            ~FoundRecipe.url.in_(list(keep_urls)),
        ).all()
        removed_ids = [str(row[0]) for row in stale_rows]
        deleted = db.query(FoundRecipe).filter(
            FoundRecipe.source_name == source_name,
            (FoundRecipe.excluded == False) | (FoundRecipe.excluded.is_(None)),  # noqa: E712
            ~FoundRecipe.url.in_(list(keep_urls)),
        ).delete(synchronize_session=False)
        db.commit()

    result["deleted"] = deleted
    result["removed_recipe_ids"] = removed_ids
    return result


def delete_stale_source_recipes(source_name: str, keep_urls: Set[str]) -> int:
    """Delete non-excluded recipes for a source that were not seen in a full sync."""
    return int(delete_stale_source_recipes_with_ids(source_name, keep_urls)["deleted"])


_MALLOC_TRIM = None
_MALLOC_TRIM_CHECKED = False


def _get_malloc_trim():
    """Return glibc malloc_trim when available."""
    global _MALLOC_TRIM, _MALLOC_TRIM_CHECKED
    if _MALLOC_TRIM_CHECKED:
        return _MALLOC_TRIM

    _MALLOC_TRIM_CHECKED = True
    if os.name != "posix":
        return None

    try:
        libc = ctypes.CDLL("libc.so.6")
        trim = libc.malloc_trim
        trim.argtypes = [ctypes.c_size_t]
        trim.restype = ctypes.c_int
        _MALLOC_TRIM = trim
    except Exception:
        _MALLOC_TRIM = None
    return _MALLOC_TRIM


def release_recipe_batch_memory() -> None:
    """Encourage freed batch/session memory to return to the container."""
    gc.collect()
    trim = _get_malloc_trim()
    if trim:
        try:
            trim(0)
        except Exception:
            pass


def get_source_recipe_urls(source_name: str) -> Set[str]:
    """Return the addresses of a source's saved recipes, except hidden ones."""
    from database import get_db_session
    from models import FoundRecipe

    with get_db_session() as db:
        rows = db.query(FoundRecipe.url).filter(
            FoundRecipe.source_name == source_name,
            (FoundRecipe.excluded == False) | (FoundRecipe.excluded.is_(None)),  # noqa: E712
        ).all()
    return {row[0] for row in rows if row[0]}


# How the last request for a recipe page ended.
PAGE_LOADED = "loaded"    # the site answered with a page
PAGE_GONE = "gone"        # the site says the page no longer exists (404/410)
PAGE_REFUSED = "refused"  # the site turned us away (401/403/429)
PAGE_FAILED = "failed"    # timeout, lost connection or server error

# Key on an httpx request that tells which recipe page the request belongs to.
RECIPE_PAGE_EXTENSION = "recipe_page_url"

# A full fetch removes nothing at all when at least this many pages failed AND
# they are more than this share of the pages that were tried.
MIN_FAILED_PAGES = 3
MAX_FAILED_PAGE_SHARE = 0.10
# The same, but for already saved recipes that could not be read again. A larger
# share is accepted here, since recipes can disappear for good reasons.
MIN_LOST_RECIPES = 5
MAX_LOST_RECIPE_SHARE = 0.25


def _page_key(url: str) -> str:
    """Compare addresses the same way with and without a trailing slash."""
    return str(url).strip().rstrip("/")


class RecipePageLog:
    """Remembers how every page request in one run ended.

    A full fetch ends by deleting saved recipes that were not seen. Without this
    log, a page that timed out looks exactly like a recipe that was removed.
    """

    def __init__(self) -> None:
        self._result_by_page: Dict[str, str] = {}
        # A page can redirect. Every address on the way points to the first one.
        self._first_address: Dict[str, str] = {}

    async def on_request(self, request: httpx.Request) -> None:
        """Count the page as failed until an answer proves otherwise."""
        page = _page_key(request.extensions.setdefault(RECIPE_PAGE_EXTENSION, str(request.url)))
        self._first_address[_page_key(str(request.url))] = page
        self._result_by_page[page] = PAGE_FAILED

    async def on_response(self, response: httpx.Response) -> None:
        """Note how the site answered. A redirect is settled by the next answer."""
        if response.has_redirect_location:
            return
        status = response.status_code
        if status in (404, 410):
            result = PAGE_GONE
        elif status in (401, 403, 429):
            result = PAGE_REFUSED
        elif status >= 400:
            result = PAGE_FAILED
        else:
            result = PAGE_LOADED
        page = _page_key(response.request.extensions[RECIPE_PAGE_EXTENSION])
        self._result_by_page[page] = result

    def note_failure(self, url: str) -> None:
        """Record a failure that httpx did not see, such as a browser timeout."""
        key = _page_key(url)
        self._result_by_page[self._first_address.get(key, key)] = PAGE_FAILED

    def result_of(self, url: str) -> Optional[str]:
        """Return how the page request ended, or None if it was never tried."""
        key = _page_key(url)
        return self._result_by_page.get(self._first_address.get(key, key))

    def count(self, *results: str) -> int:
        """Count pages with any of the given results, or all pages."""
        if not results:
            return len(self._result_by_page)
        return sum(1 for result in self._result_by_page.values() if result in results)


def recipe_page_hooks(stream_saver: Optional["StreamingRecipeSaver"]) -> Dict[str, List[Any]]:
    """Return httpx event hooks for a client that reads recipe pages.

    Always blocks internal addresses. When recipes are being saved, it also logs
    how each page request ended, so that a full fetch knows what it may delete.
    """
    if stream_saver is None:
        return {"request": [ssrf_safe_event_hook]}
    return {
        # The log goes first, so that a request stopped by the address check is
        # also counted as failed.
        "request": [stream_saver.page_log.on_request, ssrf_safe_event_hook],
        "response": [stream_saver.page_log.on_response],
    }


class StreamingRecipeSaver:
    """Save scraped recipes in small batches while keeping final-sync semantics."""

    def __init__(
        self,
        source_name: str,
        *,
        batch_size: int = 50,
        overwrite: bool = False,
        max_recipes: Optional[int] = None,
    ):
        self.source_name = source_name
        self.batch_size = batch_size
        self.overwrite = overwrite
        self.max_recipes = max_recipes
        self.pending: List[Dict] = []
        self.saved_urls: Set[str] = set()
        self.seen_count = 0
        # How each page request ended, and whether something made the run
        # incomplete. Both decide what a full fetch may delete at the end.
        self.page_log = RecipePageLog()
        self.incomplete_reason: Optional[str] = None
        # False for sources where recipes are only removed by the user.
        self.delete_unseen = True
        self.stats: Dict[str, Any] = {
            "cleared": 0,
            "created": 0,
            "updated": 0,
            "skipped": 0,
            "errors": 0,
            "spell_corrections": 0,
            "stale_deleted": 0,
            "saved": 0,
        }
        self.stats["created_recipe_ids"] = []
        self.stats["updated_recipe_ids"] = []
        self.stats["changed_recipe_ids"] = []
        self.stats["removed_recipe_ids"] = []

    def _add_stats(self, stats: Dict[str, Any]) -> None:
        for key in ("cleared", "created", "updated", "skipped", "errors", "spell_corrections"):
            self.stats[key] = self.stats.get(key, 0) + int(stats.get(key, 0) or 0)
        for key in ("created_recipe_ids", "updated_recipe_ids", "changed_recipe_ids", "removed_recipe_ids"):
            self.stats.setdefault(key, [])
            _extend_unique_id_list(self.stats[key], stats.get(key, []))
        self.stats["saved"] = self.stats.get("created", 0) + self.stats.get("updated", 0)

    def mark_incomplete(self, reason: str) -> None:
        """Note that the run missed recipes, so nothing old may be deleted."""
        if self.incomplete_reason is None:
            self.incomplete_reason = reason
            logger.warning(f"{self.source_name}: the fetch is not complete ({reason})")

    def miss_reason(self, url: str) -> str:
        """Tell why a page gave no recipe, for the list of non-recipe pages.

        A page that failed to load is tried again within days. A page that loaded
        without a recipe is left alone for much longer.
        """
        if self.page_log.result_of(url) in (PAGE_REFUSED, PAGE_FAILED):
            return "http_error"
        return "parse_error"

    def _reason_to_keep_everything(self, unseen: Set[str], seen_before: int) -> Optional[str]:
        """Return why a full fetch is too incomplete to delete anything at all."""
        if self.incomplete_reason:
            return self.incomplete_reason

        tried = self.page_log.count()
        failed = self.page_log.count(PAGE_REFUSED, PAGE_FAILED)
        if failed >= MIN_FAILED_PAGES and failed > tried * MAX_FAILED_PAGE_SHARE:
            return f"{failed} of {tried} pages could not be fetched"

        # Pages that load but suddenly contain no recipe: usually the site has
        # been rebuilt, or shows an "are you a robot" page instead.
        lost = sum(
            1 for url in unseen
            if self.page_log.result_of(url) in (PAGE_LOADED, PAGE_REFUSED, PAGE_FAILED)
        )
        known = lost + seen_before
        if lost >= MIN_LOST_RECIPES and lost > known * MAX_LOST_RECIPE_SHARE:
            return f"{lost} of {known} saved recipes could not be read again"
        return None

    async def _delete_unseen_recipes(self) -> None:
        """Remove recipes the source no longer has, after a full fetch.

        Recipes whose own page failed to load are always kept. When the run as a
        whole looks incomplete, nothing is deleted.
        """
        existing = await asyncio.to_thread(get_source_recipe_urls, self.source_name)
        unseen = existing - self.saved_urls
        # Recipes that were saved before this run and were read again in it.
        seen_before = max(
            0,
            len(existing) - len(unseen) - int(self.stats.get("created", 0) or 0),
        )

        reason = self._reason_to_keep_everything(unseen, seen_before)
        if reason:
            self.incomplete_reason = reason
            logger.warning(
                f"Full {self.source_name} scrape was not complete ({reason}); "
                f"keeping all {len(unseen)} recipes that were not seen"
            )
            return

        failed_pages = {
            url for url in unseen
            if self.page_log.result_of(url) in (PAGE_REFUSED, PAGE_FAILED)
        }
        if failed_pages:
            logger.info(
                f"Keeping {len(failed_pages)} {self.source_name} recipes "
                "whose pages could not be fetched this time"
            )

        stale_result = await asyncio.to_thread(
            delete_stale_source_recipes_with_ids,
            self.source_name,
            self.saved_urls | failed_pages,
        )
        stale_deleted = int(stale_result.get("deleted", 0) or 0)
        self.stats["stale_deleted"] = stale_deleted
        self.stats["cleared"] = self.stats.get("cleared", 0) + stale_deleted
        _extend_unique_id_list(
            self.stats["removed_recipe_ids"],
            stale_result.get("removed_recipe_ids", []),
        )
        logger.info(
            f"Deleted {stale_deleted} stale {self.source_name} recipes "
            "after completed full scrape"
        )

    async def add(self, recipe: Optional[Dict]) -> None:
        if not recipe:
            return
        if self.max_recipes and self.seen_count >= self.max_recipes:
            return

        self.pending.append(recipe)
        self.seen_count += 1
        url = recipe.get("url")
        if url:
            self.saved_urls.add(url)

        if len(self.pending) >= self.batch_size:
            await self.flush()

    async def flush(self) -> None:
        if not self.pending:
            return

        # Several workers can add recipes while a batch is being saved. Take the
        # batch out of the queue first, so that no recipe is saved twice, counted
        # twice, or thrown away together with the batch.
        batch, self.pending = self.pending, []

        result = make_recipe_scrape_result(
            batch,
            force_all=self.overwrite,
            max_recipes=self.max_recipes,
        )
        stats = await asyncio.to_thread(
            save_recipes_to_database,
            result,
            self.source_name,
            False,
            False,
        )
        self._add_stats(stats)
        logger.info(
            f"Saved {self.source_name} batch: {len(batch)} recipes "
            f"(created={stats.get('created', 0)}, updated={stats.get('updated', 0)})"
        )
        release_recipe_batch_memory()

    async def finish(
        self,
        *,
        cancelled: bool = False,
        diagnostics: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        if diagnostics:
            self.stats["diagnostics"] = diagnostics

        if cancelled:
            self.pending.clear()
            self.stats["scrape_status"] = "cancelled"
            self.stats["scrape_reason"] = "cancelled"
            return self.stats

        await self.flush()

        if self.overwrite and self.saved_urls:
            if self.delete_unseen:
                await self._delete_unseen_recipes()
        elif self.overwrite:
            logger.warning(
                f"Full {self.source_name} scrape produced no saveable recipes; "
                "keeping existing DB rows"
            )

        if self.saved_urls or not self.overwrite:
            touched = await asyncio.to_thread(touch_source_scraped_at, self.source_name)
            logger.info(f"Touched scraped_at for {touched} {self.source_name} recipes")

        self.stats["scrape_status"] = "success" if self.saved_urls else "success_empty"
        self.stats["scrape_reason"] = None if self.saved_urls else "empty_result"
        if self.overwrite and self.saved_urls and self.incomplete_reason:
            # Tells the user that the new recipes were saved but nothing removed.
            self.stats["scrape_status"] = "partial"
            self.stats["scrape_reason"] = "incomplete_full_fetch"
        elif self.overwrite and not self.saved_urls:
            refused = self.page_log.count(PAGE_REFUSED)
            if refused >= MIN_FAILED_PAGES and refused * 2 > self.page_log.count():
                self.stats["scrape_status"] = "failed"
                self.stats["scrape_reason"] = "source_rate_limited"
        self.stats["saved"] = self.stats.get("created", 0) + self.stats.get("updated", 0)
        release_recipe_batch_memory()
        return self.stats


def quality_gate_blocked_streaming_stats(
    saver: StreamingRecipeSaver,
    scrape_result: RecipeScrapeResult,
    quality_gate_callback=None,
) -> Optional[Dict[str, Any]]:
    """Return failed scrape stats when a caller-provided quality gate blocks finish().

    Streaming scrapers may have already saved batches by the time discovery
    diagnostics are known, but full-sync stale deletion happens in finish().
    Blocking here protects that destructive final step when enforcing is active.
    """
    if quality_gate_callback is None or scrape_result.status == "cancelled":
        return None

    decision = quality_gate_callback(scrape_result)
    if not isinstance(decision, dict) or not decision.get("should_block"):
        return None

    reason = decision.get("reason_code") or "recipe_quality_gate_blocked"
    logger.warning(
        "Recipe scraper quality gate blocked streaming finish for {}: {}",
        saver.source_name,
        decision,
    )
    saver.pending.clear()
    stats = saver.stats.copy()
    stats["scrape_status"] = "failed"
    stats["scrape_reason"] = reason
    stats["message_key"] = "recipes.quality_gate_blocked"
    stats["message_params"] = {"reason": reason}
    stats["diagnostics"] = scrape_result.diagnostics
    release_recipe_batch_memory()
    return stats


async def finish_streaming_recipe_scrape(
    saver: StreamingRecipeSaver,
    scrape_result: RecipeScrapeResult,
    *,
    quality_gate_callback=None,
) -> Dict[str, Any]:
    """Finish a streaming scrape with shared failure/cancel/gate handling."""
    if scrape_result.status == "failed":
        stats = saver.stats.copy()
        stats["scrape_status"] = "failed"
        stats["scrape_reason"] = scrape_result.reason
        stats["diagnostics"] = scrape_result.diagnostics
        return stats

    blocked_stats = quality_gate_blocked_streaming_stats(
        saver,
        scrape_result,
        quality_gate_callback,
    )
    if blocked_stats is not None:
        return blocked_stats

    stats = await saver.finish(
        cancelled=scrape_result.status == "cancelled",
        diagnostics=scrape_result.diagnostics,
    )
    if scrape_result.status == "no_new_recipes":
        stats["scrape_status"] = "no_new_recipes"
        stats["scrape_reason"] = scrape_result.reason
    return stats


def save_recipes_to_database(
    recipes: Union[RecipeScrapeResult, List[Dict]],
    source_name: str,
    clear_old: bool = False,
    touch_source: bool = True,
) -> Dict[str, Any]:
    """Save scraped recipes to database with upsert logic.

    Shared implementation used by all recipe scrapers. Handles:
    - Deduplication of input recipes by URL
    - Clearing old recipes (preserving user-excluded ones)
    - Updating existing recipes or inserting new ones
    - Per-recipe commits to prevent rollback cascades

    Args:
        recipes: List of recipe dicts. Each must have at minimum:
            url, name, source_name, scraped_at.
            Optional: image_url, ingredients, prep_time_minutes, servings.
        source_name: The DB source identifier (e.g. "ICA.se", "Coop.se").
        clear_old: If True, delete old recipes for this source first.
        touch_source: If True, update scraped_at for the whole source after saving.

    Returns:
        Stats dict with counters and affected recipe ID lists.
    """
    from database import get_db_session
    from models import FoundRecipe, SpellCorrection
    from utils.spell_check import apply_corrections_to_ingredients

    scrape_result = normalize_recipe_scrape_result(recipes, source_name=source_name)
    recipes = scrape_result.recipes

    stats: Dict[str, Any] = {
        "cleared": 0,
        "created": 0,
        "updated": 0,
        "skipped": 0,
        "errors": 0,
        "spell_corrections": 0,
        "created_recipe_ids": [],
        "updated_recipe_ids": [],
        "changed_recipe_ids": [],
        "removed_recipe_ids": [],
    }

    if not recipes:
        # Still touch scraped_at for successful empty/no-new runs so
        # 'synced last month' stays accurate. Failed/cancelled runs should
        # not look like a fresh sync.
        if not scrape_result.is_failure:
            if touch_source:
                touch_source_scraped_at(source_name)
        stats["scrape_status"] = scrape_result.status
        stats["scrape_reason"] = scrape_result.reason
        if scrape_result.diagnostics:
            stats["diagnostics"] = scrape_result.diagnostics
        return stats

    # Deduplicate by URL (keep first occurrence)
    seen_urls = set()
    unique_recipes = []
    for recipe in recipes:
        url = recipe.get("url")
        if url and url not in seen_urls:
            seen_urls.add(url)
            unique_recipes.append(recipe)

    dupes = len(recipes) - len(unique_recipes)
    if dupes > 0:
        logger.info(f"Deduplicated: {len(recipes)} -> {len(unique_recipes)} recipes")
        stats["skipped"] += dupes

    unique_urls = [recipe.get("url") for recipe in unique_recipes if recipe.get("url")]

    with get_db_session() as db:
        # Load permanently excluded URLs (deleted duplicates etc)
        if unique_urls:
            excluded_stmt = text(
                "SELECT url FROM excluded_recipe_urls WHERE url IN :urls"
            ).bindparams(bindparam("urls", expanding=True))
            excluded_urls = {
                row[0] for row in db.execute(excluded_stmt, {"urls": unique_urls}).fetchall()
            }
        else:
            excluded_urls = set()

        # Filter out excluded URLs
        before_excl = len(unique_recipes)
        unique_recipes = [r for r in unique_recipes if r.get("url") not in excluded_urls]
        excl_skipped = before_excl - len(unique_recipes)
        if excl_skipped > 0:
            logger.info(f"Skipped {excl_skipped} permanently excluded URLs")
            stats["skipped"] += excl_skipped

        # Clear old recipes if requested (preserve excluded)
        if clear_old:
            clear_rows = db.query(FoundRecipe.id).filter(
                FoundRecipe.source_name == source_name,
                (FoundRecipe.excluded == False) | (FoundRecipe.excluded.is_(None))  # noqa: E712
            ).all()
            cleared_ids = [str(row[0]) for row in clear_rows]
            deleted = db.query(FoundRecipe).filter(
                FoundRecipe.source_name == source_name,
                (FoundRecipe.excluded == False) | (FoundRecipe.excluded.is_(None))  # noqa: E712
            ).delete(synchronize_session=False)
            db.commit()
            stats["cleared"] = deleted
            _extend_unique_id_list(stats["removed_recipe_ids"], cleared_ids)
            logger.info(f"Cleared {deleted} old recipes (preserved excluded)")

        # Pre-load only the rows this save call can update. Streaming saves call
        # this many times, so source-wide ORM loads become expensive over time.
        if unique_urls:
            existing_rows = db.query(FoundRecipe).filter(
                FoundRecipe.source_name == source_name,
                FoundRecipe.url.in_(unique_urls),
            ).all()
        else:
            existing_rows = []
        existing_map = {r.url: r for r in existing_rows}

        # Pre-load per-recipe spell check exclusions (original_word only, index-independent)
        existing_ids = [r.id for r in existing_rows]
        if existing_ids:
            spell_exclusions_raw = db.query(
                SpellCorrection.recipe_id,
                SpellCorrection.original_word,
            ).filter(
                SpellCorrection.excluded == True,  # noqa: E712
                SpellCorrection.recipe_id.in_(existing_ids),
            ).all()
        else:
            spell_exclusions_raw = []
        spell_exclusions_by_recipe = {}
        for row in spell_exclusions_raw:
            rid = row[0]
            if rid not in spell_exclusions_by_recipe:
                spell_exclusions_by_recipe[rid] = set()
            spell_exclusions_by_recipe[rid].add(row[1])

        # Pre-load global spell check exclusions
        global_exclusions_raw = db.execute(
            text("SELECT original_word, corrected_word FROM spell_excluded_words")
        ).fetchall()
        global_exclusions = {(row[0], row[1]) for row in global_exclusions_raw}

        for i, recipe in enumerate(unique_recipes, 1):
            try:
                existing = existing_map.get(recipe["url"])

                cleaned_ingredients = clean_ingredient_quantities(recipe.get("ingredients"))

                # Apply spell corrections
                recipe_id = existing.id if existing else None
                excluded_per_recipe = spell_exclusions_by_recipe.get(recipe_id, set()) if recipe_id else set()
                corrected_ingredients, corrections = apply_corrections_to_ingredients(
                    cleaned_ingredients or [], excluded_per_recipe, global_exclusions
                )
                if corrections:
                    cleaned_ingredients = corrected_ingredients

                # Q80-5: auto-exclude DIY beauty/cosmetic recipes ("Kroppsskrubb...",
                # "Ansiktsmask...", etc.). These can otherwise pollute the batch review
                # queue and the matching pipeline with non-food ingredients.
                is_beauty = is_beauty_recipe_name(recipe.get("name"))

                if existing:
                    existing.name = recipe["name"]
                    existing.image_url = validate_image_url(recipe.get("image_url"))
                    existing.ingredients = cleaned_ingredients
                    existing.prep_time_minutes = recipe.get("prep_time_minutes")
                    existing.servings = recipe.get("servings")
                    existing.scraped_at = recipe.get("scraped_at", datetime.now(timezone.utc))
                    if is_beauty and not existing.excluded:
                        existing.excluded = True
                    stats["updated"] += 1
                    pending_change_kind = "updated"
                else:
                    db.add(FoundRecipe(
                        source_name=source_name,
                        url=recipe["url"],
                        name=recipe["name"],
                        image_url=validate_image_url(recipe.get("image_url")),
                        ingredients=cleaned_ingredients,
                        prep_time_minutes=recipe.get("prep_time_minutes"),
                        servings=recipe.get("servings"),
                        scraped_at=recipe.get("scraped_at", datetime.now(timezone.utc)),
                        excluded=True if is_beauty else None,
                    ))
                    stats["created"] += 1
                    pending_change_kind = "created"

                db.commit()
                saved_recipe_id = existing.id if existing else db.execute(
                    text("SELECT id FROM found_recipes WHERE url = :url"),
                    {"url": recipe["url"]}
                ).scalar()
                if saved_recipe_id:
                    if pending_change_kind == "updated":
                        _extend_unique_id_list(stats["updated_recipe_ids"], [saved_recipe_id])
                    else:
                        _extend_unique_id_list(stats["created_recipe_ids"], [saved_recipe_id])
                    _extend_unique_id_list(stats["changed_recipe_ids"], [saved_recipe_id])

                # Save spell corrections to DB (after commit so we have recipe_id)
                if corrections:
                    rid = saved_recipe_id
                    if rid:
                        # Remove old non-excluded corrections for this recipe
                        db.execute(
                            text("DELETE FROM spell_corrections WHERE recipe_id = :rid AND excluded = false"),
                            {"rid": rid}
                        )
                        for c in corrections:
                            db.add(SpellCorrection(
                                recipe_id=rid,
                                ingredient_index=c['ingredient_index'],
                                original_word=c['original_word'],
                                corrected_word=c['corrected_word'],
                            ))
                        db.commit()
                        stats["spell_corrections"] += len(corrections)

                if i % 100 == 0:
                    logger.debug(f"Progress: {i}/{len(unique_recipes)}")

            except IntegrityError:
                db.rollback()
                logger.debug(f"Duplicate recipe URL, skipping: {recipe.get('url', '?')}")
                stats["errors"] += 1
            except Exception as e:
                db.rollback()
                logger.warning(f"Error saving recipe: {e}")
                stats["errors"] += 1

    logger.info(
        f"Database: created={stats['created']}, updated={stats['updated']}, "
        f"spell_corrections={stats['spell_corrections']}, errors={stats['errors']}"
    )
    stats["scrape_status"] = scrape_result.status
    stats["scrape_reason"] = scrape_result.reason
    if scrape_result.diagnostics:
        stats["diagnostics"] = scrape_result.diagnostics

    if touch_source:
        # Touch all recipes for this source so 'synced last month' stays accurate
        touched = touch_source_scraped_at(source_name)
        logger.info(f"Touched scraped_at for {touched} {source_name} recipes")

    return stats
