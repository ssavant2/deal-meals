#!/usr/bin/env python3
"""Compare current cache scoring with ingredient-routing hint_first scoring.

This is a standalone probe, not part of the standard support-check suite. It
runs cache previews with persist=False, so recipe_offer_cache is not rewritten.
The normal compiled helper tables may still be refreshed if they are stale,
matching the existing preview/rebuild behavior.

Examples:
    python support_checks/run_term_aware_scorer_probe.py --limit 500 --max-workers 1
    python support_checks/run_term_aware_scorer_probe.py --full --max-workers 3
"""

from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime
from decimal import Decimal
import json
import os
from pathlib import Path
import sys
from typing import Any
from uuid import UUID

sys.path.insert(0, "/app" if os.path.exists("/app") else os.path.join(os.path.dirname(__file__), ".."))

from cache_manager import CacheManager  # noqa: E402
from config import settings  # noqa: E402
from database import get_db_session  # noqa: E402
from models import FoundRecipe  # noqa: E402
from recipe_matcher import get_enabled_recipe_sources  # noqa: E402


ENTRY_FIELDS = (
    "found_recipe_id",
    "recipe_category",
    "budget_score",
    "total_savings",
    "coverage_pct",
    "num_matches",
    "is_starred",
    "match_data",
)
VERSION_FIELDS = (
    "matcher_version",
    "recipe_compiler_version",
    "offer_compiler_version",
)
MODE_ORDER_CHOICES = ("off,hint_first", "hint_first,off")
REPORT_SUMMARY_KEYS = (
    "time_ms",
    "cached",
    "total_recipes",
    "selected_recipe_count",
    "recipe_selection_mode",
    "recipe_selection_scope_count",
    "candidate_data_source",
    "offer_data_source",
    "recipe_data_source",
    "offer_recipe_pair_count",
    "candidate_table_rows",
    "route_keyword_count",
    "phase_timings_ms",
    "cache_rebuild_worker_count",
    "cache_rebuild_chunked_candidate_scoring",
    "cache_rebuild_chunked_hint_first",
    "cache_rebuild_chunked_worker_transport",
    "ingredient_routing_mode",
    "ingredient_routing_effective_mode",
    "ingredient_routing_fallback_reason",
    "ingredient_routing_hint_map_ms",
    "ingredient_term_map_ms",
    "ingredient_term_map_recipe_count",
    "estimated_fullscan_ingredient_checks",
    "estimated_hinted_ingredient_checks",
    "estimated_hint_or_fullscan_if_no_hint_checks",
    "estimated_hinted_ingredient_reduction_pct",
    "no_hint_pair_count",
    "ingredient_check_count",
    "hinted_check_count",
    "hinted_no_match_count",
    "fullscan_fallback_count",
    "fullscan_fallback_reason_counts",
    "actual_ingredient_check_reduction_pct",
)


def _normalize_alternative_string(value: str) -> str:
    parts = [part.strip() for part in value.split(" / ") if part.strip()]
    if len(parts) <= 1:
        return value
    return " / ".join(sorted(parts))


def _normalize_number(value: Any) -> str:
    decimal = Decimal(str(value))
    normalized = decimal.normalize()
    if normalized == normalized.to_integral():
        return str(normalized.quantize(Decimal("1")))
    return format(normalized, "f")


def _normalize_value(value: Any, *, sort_lists: bool = False) -> Any:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except (json.JSONDecodeError, TypeError, ValueError):
            return value
        return _normalize_value(parsed, sort_lists=sort_lists)
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, (int, float, Decimal)):
        return _normalize_number(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        normalized_dict = {}
        has_stable_offer_identity = isinstance(value.get("offer_identity_key"), str)
        for key in sorted(value):
            if has_stable_offer_identity and key == "id":
                continue
            item = value[key]
            if key == "matched_keyword" and isinstance(item, str):
                normalized_dict[key] = _normalize_alternative_string(item)
            else:
                normalized_dict[key] = _normalize_value(item, sort_lists=sort_lists)
        return normalized_dict
    if isinstance(value, list):
        normalized = [_normalize_value(item, sort_lists=sort_lists) for item in value]
        if not sort_lists:
            return normalized
        return sorted(
            normalized,
            key=lambda item: json.dumps(item, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
        )
    return value


def _canonicalize_cache_entry(entry: dict[str, Any], *, sort_lists: bool = False) -> dict[str, Any]:
    canonical = {}
    for field in ENTRY_FIELDS:
        if field in entry:
            canonical[field] = _normalize_value(entry[field], sort_lists=sort_lists)
    if isinstance(canonical.get("match_data"), dict):
        canonical["match_data"] = {
            key: value
            for key, value in canonical["match_data"].items()
            if key not in VERSION_FIELDS
        }
    if "found_recipe_id" in canonical:
        canonical["found_recipe_id"] = str(canonical["found_recipe_id"])
    return canonical


def snapshot_from_entries(
    entries: list[dict[str, Any]],
    *,
    sort_lists: bool = False,
) -> dict[str, dict[str, Any]]:
    snapshot = {}
    for raw_entry in entries:
        entry = _canonicalize_cache_entry(raw_entry, sort_lists=sort_lists)
        recipe_id = entry.get("found_recipe_id")
        if not recipe_id:
            raise ValueError(f"Cache entry missing found_recipe_id: {raw_entry}")
        snapshot[str(recipe_id)] = entry
    return snapshot


def _field_diffs(
    baseline_entry: dict[str, Any] | None,
    candidate_entry: dict[str, Any] | None,
) -> list[str]:
    if baseline_entry is None or candidate_entry is None:
        return []
    return [
        field
        for field in sorted(set(baseline_entry) | set(candidate_entry))
        if baseline_entry.get(field) != candidate_entry.get(field)
    ]


def _matched_offer_preview(entry: dict[str, Any] | None, *, limit: int = 5) -> list[dict[str, Any]]:
    if not entry:
        return []
    match_data = entry.get("match_data")
    if not isinstance(match_data, dict):
        return []
    matched_offers = match_data.get("matched_offers")
    if not isinstance(matched_offers, list):
        return []
    preview = []
    for offer in matched_offers[:limit]:
        if not isinstance(offer, dict):
            continue
        preview.append({
            "name": offer.get("name"),
            "matched_keyword": offer.get("matched_keyword"),
            "matched_ingredient_index": offer.get("matched_ingredient_index"),
            "offer_identity_key": offer.get("offer_identity_key"),
        })
    return preview


def _entry_summary(entry: dict[str, Any] | None) -> dict[str, Any] | None:
    if not entry:
        return None
    return {
        "recipe_category": entry.get("recipe_category"),
        "budget_score": entry.get("budget_score"),
        "total_savings": entry.get("total_savings"),
        "coverage_pct": entry.get("coverage_pct"),
        "num_matches": entry.get("num_matches"),
        "is_starred": entry.get("is_starred"),
        "matched_offer_preview": _matched_offer_preview(entry),
    }


def _matched_offers_by_key(entry: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    if not entry:
        return {}
    match_data = entry.get("match_data")
    if not isinstance(match_data, dict):
        return {}
    matched_offers = match_data.get("matched_offers")
    if not isinstance(matched_offers, list):
        return {}

    offers = {}
    for index, offer in enumerate(matched_offers):
        if not isinstance(offer, dict):
            continue
        key = offer.get("offer_identity_key") or f"{offer.get('name')}#{index}"
        offers[str(key)] = offer
    return offers


def _matched_offer_delta(
    baseline_entry: dict[str, Any] | None,
    candidate_entry: dict[str, Any] | None,
    *,
    limit: int = 8,
) -> dict[str, Any]:
    baseline_offers = _matched_offers_by_key(baseline_entry)
    candidate_offers = _matched_offers_by_key(candidate_entry)
    baseline_keys = set(baseline_offers)
    candidate_keys = set(candidate_offers)
    removed_keys = sorted(baseline_keys - candidate_keys)
    added_keys = sorted(candidate_keys - baseline_keys)
    changed = []
    for key in sorted(baseline_keys & candidate_keys):
        baseline_offer = baseline_offers[key]
        candidate_offer = candidate_offers[key]
        changed_fields = [
            field
            for field in sorted(set(baseline_offer) | set(candidate_offer))
            if baseline_offer.get(field) != candidate_offer.get(field)
        ]
        if changed_fields:
            changed.append({
                "offer_identity_key": key,
                "name": baseline_offer.get("name") or candidate_offer.get("name"),
                "field_diffs": changed_fields,
                "baseline": {
                    "matched_keyword": baseline_offer.get("matched_keyword"),
                    "matched_ingredient": baseline_offer.get("matched_ingredient"),
                    "matched_ingredient_index": baseline_offer.get("matched_ingredient_index"),
                },
                "candidate": {
                    "matched_keyword": candidate_offer.get("matched_keyword"),
                    "matched_ingredient": candidate_offer.get("matched_ingredient"),
                    "matched_ingredient_index": candidate_offer.get("matched_ingredient_index"),
                },
            })

    def _compact_offer(offer: dict[str, Any]) -> dict[str, Any]:
        return {
            "name": offer.get("name"),
            "matched_keyword": offer.get("matched_keyword"),
            "matched_ingredient": offer.get("matched_ingredient"),
            "matched_ingredient_index": offer.get("matched_ingredient_index"),
        }

    return {
        "removed_count": len(removed_keys),
        "added_count": len(added_keys),
        "changed_count": len(changed),
        "removed": [
            {
                "offer_identity_key": key,
                **_compact_offer(baseline_offers[key]),
            }
            for key in removed_keys[:limit]
        ],
        "added": [
            {
                "offer_identity_key": key,
                **_compact_offer(candidate_offers[key]),
            }
            for key in added_keys[:limit]
        ],
        "changed": changed[:limit],
    }


def _recipe_metadata(recipe_ids: list[str]) -> dict[str, dict[str, Any]]:
    if not recipe_ids:
        return {}
    with get_db_session() as db:
        rows = (
            db.query(FoundRecipe)
            .filter(FoundRecipe.id.in_(recipe_ids))
            .order_by(FoundRecipe.id)
            .all()
        )
    return {
        str(recipe.id): {
            "name": recipe.name,
            "source_name": recipe.source_name,
            "url": recipe.url,
        }
        for recipe in rows
    }


def _sample_details(
    recipe_ids: list[str],
    *,
    baseline: dict[str, dict[str, Any]],
    candidate: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    metadata = _recipe_metadata(recipe_ids)
    details = []
    for recipe_id in recipe_ids:
        baseline_entry = baseline.get(recipe_id)
        candidate_entry = candidate.get(recipe_id)
        details.append({
            "recipe_id": recipe_id,
            "recipe": metadata.get(recipe_id, {}),
            "field_diffs": _field_diffs(baseline_entry, candidate_entry),
            "baseline": _entry_summary(baseline_entry),
            "candidate": _entry_summary(candidate_entry),
            "matched_offer_delta": _matched_offer_delta(
                baseline_entry,
                candidate_entry,
            ),
        })
    return details


def _diff_field_counts(
    baseline: dict[str, dict[str, Any]],
    candidate: dict[str, dict[str, Any]],
) -> dict[str, int]:
    counter: Counter[str] = Counter()
    for recipe_id in sorted(set(baseline) & set(candidate)):
        counter.update(_field_diffs(baseline[recipe_id], candidate[recipe_id]))
    return dict(sorted(counter.items()))


def compare_snapshots(
    baseline: dict[str, dict[str, Any]],
    candidate: dict[str, dict[str, Any]],
    *,
    sample_limit: int,
) -> dict[str, Any]:
    baseline_ids = set(baseline)
    candidate_ids = set(candidate)
    baseline_only = sorted(baseline_ids - candidate_ids)
    candidate_only = sorted(candidate_ids - baseline_ids)
    mismatched = [
        recipe_id
        for recipe_id in sorted(baseline_ids & candidate_ids)
        if baseline[recipe_id] != candidate[recipe_id]
    ]
    return {
        "baseline_count": len(baseline),
        "candidate_count": len(candidate),
        "baseline_only_count": len(baseline_only),
        "candidate_only_count": len(candidate_only),
        "mismatched_count": len(mismatched),
        "parity_ok": not baseline_only and not candidate_only and not mismatched,
        "baseline_only_sample": baseline_only[:sample_limit],
        "candidate_only_sample": candidate_only[:sample_limit],
        "mismatched_sample": mismatched[:sample_limit],
    }


def _active_recipe_ids(limit: int) -> list[str]:
    enabled_sources = get_enabled_recipe_sources()
    with get_db_session() as db:
        base_filter = (FoundRecipe.excluded == False) | (FoundRecipe.excluded.is_(None))  # noqa: E712
        query = db.query(FoundRecipe.id).filter(base_filter)
        if enabled_sources:
            query = query.filter(FoundRecipe.source_name.in_(enabled_sources))
        query = query.order_by(FoundRecipe.id)
        if limit > 0:
            query = query.limit(limit)
        return [str(row[0]) for row in query.all()]


def _settings_snapshot() -> dict[str, Any]:
    return {
        "cache_ingredient_routing_mode": settings.cache_ingredient_routing_mode,
        "cache_rebuild_candidate_data_source": settings.cache_rebuild_candidate_data_source,
        "cache_rebuild_process_pool_enabled": settings.cache_rebuild_process_pool_enabled,
    }


def _restore_settings(snapshot: dict[str, Any]) -> None:
    settings.cache_ingredient_routing_mode = snapshot["cache_ingredient_routing_mode"]
    settings.cache_rebuild_candidate_data_source = snapshot["cache_rebuild_candidate_data_source"]
    settings.cache_rebuild_process_pool_enabled = snapshot["cache_rebuild_process_pool_enabled"]


def _run_preview(
    *,
    mode: str,
    candidate_source: str,
    recipe_ids: list[str] | None,
    max_workers: int | None,
) -> dict[str, Any]:
    settings.cache_ingredient_routing_mode = mode
    settings.cache_rebuild_candidate_data_source = candidate_source
    preview = CacheManager().compute_cache(
        persist=False,
        return_entries=True,
        recipe_ids=recipe_ids,
        run_kind=f"term_aware_scorer_probe_{mode}",
        input_scope="live",
        max_workers=max_workers,
        source="term_aware_scorer_probe",
    )
    entries = preview.pop("entries")
    return {
        "summary": preview,
        "snapshot": snapshot_from_entries(entries),
        "order_insensitive_snapshot": snapshot_from_entries(entries, sort_lists=True),
    }


def _compact_summary(summary: dict[str, Any]) -> dict[str, Any]:
    return {
        key: summary.get(key)
        for key in REPORT_SUMMARY_KEYS
        if key in summary
    }


def _pct_delta(baseline: int | float | None, candidate: int | float | None) -> float | None:
    if baseline in (None, 0) or candidate is None:
        return None
    return round((1 - (float(candidate) / float(baseline))) * 100, 2)


def _mode_delta(off_summary: dict[str, Any], hint_summary: dict[str, Any]) -> dict[str, Any]:
    off_phase = off_summary.get("phase_timings_ms") or {}
    hint_phase = hint_summary.get("phase_timings_ms") or {}
    return {
        "total_time_delta_ms": int(hint_summary.get("time_ms") or 0) - int(off_summary.get("time_ms") or 0),
        "total_time_reduction_pct": _pct_delta(off_summary.get("time_ms"), hint_summary.get("time_ms")),
        "score_time_delta_ms": int(hint_phase.get("score_ms") or 0) - int(off_phase.get("score_ms") or 0),
        "score_time_reduction_pct": _pct_delta(off_phase.get("score_ms"), hint_phase.get("score_ms")),
        "route_time_delta_ms": int(hint_phase.get("route_ms") or 0) - int(off_phase.get("route_ms") or 0),
        "ingredient_routing_overhead_ms": int(hint_phase.get("ingredient_routing_ms") or 0),
        "estimated_ingredient_check_reduction_pct": hint_summary.get(
            "estimated_hinted_ingredient_reduction_pct"
        ),
        "actual_ingredient_check_reduction_pct": hint_summary.get(
            "actual_ingredient_check_reduction_pct"
        ),
        "fullscan_fallback_count": hint_summary.get("fullscan_fallback_count"),
        "fullscan_fallback_reason_counts": hint_summary.get("fullscan_fallback_reason_counts"),
        "hinted_no_match_count": hint_summary.get("hinted_no_match_count"),
    }


def _print_text_summary(report: dict[str, Any]) -> None:
    comparison = report["comparison"]
    relaxed = report["order_insensitive_comparison"]
    delta = report["mode_delta"]
    print("\n=== term-aware scorer probe ===", flush=True)
    print(
        "scope: "
        f"{report['scope']['description']} | "
        f"candidate_source={report['scope']['candidate_source']} | "
        f"order={', '.join(report['scope']['run_order'])}",
        flush=True,
    )
    print(
        "parity: "
        f"{'OK' if comparison['parity_ok'] else 'DIFF'} "
        f"(baseline_only={comparison['baseline_only_count']}, "
        f"hint_only={comparison['candidate_only_count']}, "
        f"mismatched={comparison['mismatched_count']})",
        flush=True,
    )
    print(
        "parity ignoring list order: "
        f"{'OK' if relaxed['parity_ok'] else 'DIFF'} "
        f"(mismatched={relaxed['mismatched_count']})",
        flush=True,
    )
    print(
        "timing: "
        f"total_delta={delta['total_time_delta_ms']}ms "
        f"({delta['total_time_reduction_pct']}%), "
        f"score_delta={delta['score_time_delta_ms']}ms "
        f"({delta['score_time_reduction_pct']}%), "
        f"hint_overhead={delta['ingredient_routing_overhead_ms']}ms",
        flush=True,
    )
    print(
        "ingredient checks: "
        f"estimated_reduction={delta['estimated_ingredient_check_reduction_pct']}%, "
        f"actual_reduction={delta['actual_ingredient_check_reduction_pct']}%, "
        f"fallbacks={delta['fullscan_fallback_count']}, "
        f"hinted_no_match={delta['hinted_no_match_count']}",
        flush=True,
    )
    if delta.get("fullscan_fallback_reason_counts"):
        print(
            "fallback reasons: "
            + json.dumps(delta["fullscan_fallback_reason_counts"], ensure_ascii=False, sort_keys=True),
            flush=True,
        )
    print("================================", flush=True)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument(
        "--full",
        action="store_true",
        help="Probe all active recipes. Default probes a limited stable sample.",
    )
    scope.add_argument(
        "--limit",
        type=int,
        default=500,
        help="Number of active recipes to probe when --full/--recipe-id is not used.",
    )
    scope.add_argument(
        "--recipe-id",
        action="append",
        default=None,
        help="Probe one recipe id. Can be passed more than once.",
    )
    parser.add_argument(
        "--candidate-source",
        choices=("db_candidates", "term_index"),
        default="db_candidates",
        help="Candidate source to compare. Defaults to the production rebuild path.",
    )
    parser.add_argument(
        "--max-workers",
        type=int,
        default=None,
        help="Optional worker cap passed to CacheManager.compute_cache.",
    )
    parser.add_argument(
        "--order",
        choices=MODE_ORDER_CHOICES,
        default="off,hint_first",
        help="Run order. Useful because the second preview may benefit from warm OS/DB caches.",
    )
    parser.add_argument("--sample-limit", type=int, default=10)
    parser.add_argument(
        "--write-report",
        type=Path,
        help="Optional path for the JSON report. The text summary is always printed.",
    )
    parser.add_argument(
        "--print-json",
        action="store_true",
        help="Print the full JSON report after the text summary.",
    )
    parser.add_argument(
        "--fail-on-diff",
        action="store_true",
        help="Exit non-zero if hint_first output differs from off output.",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    original_settings = _settings_snapshot()
    sample_limit = max(0, args.sample_limit)

    if args.full:
        recipe_ids = None
        scope_description = "all active recipes"
    elif args.recipe_id:
        recipe_ids = [str(recipe_id) for recipe_id in args.recipe_id]
        scope_description = f"{len(recipe_ids)} explicit recipe id(s)"
    else:
        limit = max(0, args.limit)
        recipe_ids = _active_recipe_ids(limit)
        scope_description = f"{len(recipe_ids)} active-recipe sample"

    try:
        run_order = args.order.split(",")
        results = {}
        for mode in run_order:
            print(f"\n=== preview mode={mode} candidate_source={args.candidate_source} ===", flush=True)
            results[mode] = _run_preview(
                mode=mode,
                candidate_source=args.candidate_source,
                recipe_ids=recipe_ids,
                max_workers=args.max_workers,
            )
    finally:
        _restore_settings(original_settings)

    off_snapshot = results["off"]["snapshot"]
    hint_snapshot = results["hint_first"]["snapshot"]
    comparison = compare_snapshots(
        off_snapshot,
        hint_snapshot,
        sample_limit=sample_limit,
    )
    order_insensitive_comparison = compare_snapshots(
        results["off"]["order_insensitive_snapshot"],
        results["hint_first"]["order_insensitive_snapshot"],
        sample_limit=sample_limit,
    )

    off_ids = set(off_snapshot)
    hint_ids = set(hint_snapshot)
    off_only = sorted(off_ids - hint_ids)
    hint_only = sorted(hint_ids - off_ids)
    mismatched = [
        recipe_id
        for recipe_id in sorted(off_ids & hint_ids)
        if off_snapshot[recipe_id] != hint_snapshot[recipe_id]
    ]

    report = {
        "scope": {
            "description": scope_description,
            "candidate_source": args.candidate_source,
            "run_order": run_order,
            "max_workers": args.max_workers,
            "note": (
                "Preview runs use persist=False and do not rewrite recipe_offer_cache. "
                "Compiled helper tables may refresh if stale, matching normal preview behavior."
            ),
        },
        "comparison": {
            **comparison,
            "field_diff_counts": _diff_field_counts(off_snapshot, hint_snapshot),
        },
        "order_insensitive_comparison": {
            **order_insensitive_comparison,
            "field_diff_counts": _diff_field_counts(
                results["off"]["order_insensitive_snapshot"],
                results["hint_first"]["order_insensitive_snapshot"],
            ),
        },
        "mode_delta": _mode_delta(
            results["off"]["summary"],
            results["hint_first"]["summary"],
        ),
        "modes": {
            "off": _compact_summary(results["off"]["summary"]),
            "hint_first": _compact_summary(results["hint_first"]["summary"]),
        },
        "samples": {
            "off_only": _sample_details(
                off_only[:sample_limit],
                baseline=off_snapshot,
                candidate=hint_snapshot,
            ),
            "hint_only": _sample_details(
                hint_only[:sample_limit],
                baseline=off_snapshot,
                candidate=hint_snapshot,
            ),
            "mismatched": _sample_details(
                mismatched[:sample_limit],
                baseline=off_snapshot,
                candidate=hint_snapshot,
            ),
        },
    }

    _print_text_summary(report)
    if args.write_report:
        args.write_report.parent.mkdir(parents=True, exist_ok=True)
        args.write_report.write_text(
            json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        print(f"wrote report: {args.write_report}", flush=True)
    if args.print_json:
        print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))

    return 1 if args.fail_on_diff and not comparison["parity_ok"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
