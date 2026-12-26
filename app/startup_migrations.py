"""Small one-off startup migrations for existing installs.

Fresh databases are still created from database/init.sql. This module only
handles safe, idempotent cleanup needed when an existing volume is upgraded.

The compose files run this module once in the short-lived "migrate" container,
which is the only app container that receives the database admin password. The
web container calls run_startup_migrations() too, but without admin credentials
it only checks the schema and logs what is missing.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from typing import Optional

from loguru import logger
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine, URL, make_url
from sqlalchemy.exc import SQLAlchemyError

from config import settings, with_psycopg2_driver
from database import engine as app_engine


MIN_RELEASE_FOR_MEMORY_CACHE_CLEANUP = (1, 0, 6)
DROP_MEMORY_CACHE_PREFS_ID = "20260429_drop_memory_cache_preferences"
CREATE_RECIPE_URL_DISCOVERY_CACHE_ID = "20260429_create_recipe_url_discovery_cache"
ADD_CACHE_LAST_OPERATION_ID = "20260430_add_cache_last_operation"
ADD_CACHE_OPERATION_HISTORY_ID = "20260430_add_cache_operation_history"
ADD_COMPILED_OFFER_BASELINE_COMMITTED_ID = "20260501_add_compiled_offer_baseline_committed"
ADD_RECIPE_TERM_FOUND_RECIPE_INDEX_ID = "20260430_add_recipe_term_found_recipe_index"
ADD_RECIPE_TERM_FOUND_RECIPE_FK_ID = "20260430_add_recipe_term_found_recipe_fk"
CREATE_RECIPE_SEARCH_TERM_INDEX_ID = "20260430_create_recipe_search_term_index"
CREATE_RECIPE_OFFER_CANDIDATES_ID = "20260507_create_recipe_offer_candidates"
ADD_CANDIDATE_JOIN_TERM_INDEXES_ID = "20260507_add_candidate_join_term_indexes"
ADD_SCRAPER_RUN_HISTORY_SCHEDULED_MODE_ID = "20260514_add_scraper_run_history_scheduled_mode"
ADD_SCRAPER_RUN_HISTORY_HEALTH_COLUMNS_ID = "20260521_add_scraper_run_history_health_columns"
FORGET_ARLA_PARSE_ERRORS_ID = "20261226_forget_arla_parse_errors"
FORGET_ARLA_PARSE_ERRORS_SQL = """
DELETE FROM recipe_url_discovery_cache
WHERE source_name = 'Arla.se' AND reason = 'parse_error'
"""
ALLOW_MANUAL_SCRAPER_RUN_HISTORY_MODE_ID = "20260605_allow_manual_scraper_run_history_mode"
MIGRATION_TABLE = "deal_meals_schema_migrations"

DROP_MEMORY_CACHE_PREFS_SQL = """
ALTER TABLE matching_preferences
DROP COLUMN IF EXISTS cache_use_memory,
DROP COLUMN IF EXISTS cache_max_memory_mb;
""".strip()

CREATE_RECIPE_URL_DISCOVERY_CACHE_SQL = """
CREATE TABLE IF NOT EXISTS recipe_url_discovery_cache (
    id SERIAL PRIMARY KEY,
    source_name VARCHAR(100) NOT NULL,
    url TEXT NOT NULL,
    normalized_url TEXT NOT NULL,
    status VARCHAR(32) NOT NULL,
    reason VARCHAR(64),
    first_seen_at TIMESTAMPTZ DEFAULT NOW(),
    last_checked_at TIMESTAMPTZ DEFAULT NOW(),
    next_retry_at TIMESTAMPTZ,
    retry_count INTEGER DEFAULT 0,
    last_http_status INTEGER,
    last_error TEXT,
    created_at TIMESTAMPTZ DEFAULT NOW(),
    updated_at TIMESTAMPTZ DEFAULT NOW(),
    CONSTRAINT uq_recipe_url_discovery_source_url UNIQUE (source_name, normalized_url),
    CONSTRAINT chk_recipe_url_discovery_status CHECK (status IN ('known_non_recipe', 'temporary_failed', 'permanently_skipped')),
    CONSTRAINT chk_recipe_url_discovery_retry_count CHECK (retry_count >= 0)
);

CREATE INDEX IF NOT EXISTS idx_recipe_url_discovery_source_status
    ON recipe_url_discovery_cache(source_name, status);
CREATE INDEX IF NOT EXISTS idx_recipe_url_discovery_retry
    ON recipe_url_discovery_cache(next_retry_at);
""".strip()

ADD_CACHE_LAST_OPERATION_SQL = """
ALTER TABLE cache_metadata
ADD COLUMN IF NOT EXISTS last_operation JSONB DEFAULT '{}'::jsonb;

COMMENT ON COLUMN cache_metadata.last_operation
    IS 'Small structured summary of the latest cache operation for diagnostics';
""".strip()

ADD_CACHE_OPERATION_HISTORY_SQL = """
ALTER TABLE cache_metadata
ADD COLUMN IF NOT EXISTS operation_history JSONB DEFAULT '[]'::jsonb;

COMMENT ON COLUMN cache_metadata.operation_history
    IS 'Rolling compact history of recent cache operations for fallback diagnostics';
""".strip()

ADD_COMPILED_OFFER_BASELINE_COMMITTED_SQL = """
ALTER TABLE cache_metadata
ADD COLUMN IF NOT EXISTS compiled_offer_baseline_committed BOOLEAN NOT NULL DEFAULT TRUE;

COMMENT ON COLUMN cache_metadata.compiled_offer_baseline_committed
    IS 'False while compiled offer IR may be newer than the persisted recipe-offer cache';
""".strip()

ADD_RECIPE_TERM_FOUND_RECIPE_INDEX_SQL = """
CREATE INDEX IF NOT EXISTS idx_compiled_recipe_term_found_recipe
    ON compiled_recipe_term_index(found_recipe_id);
""".strip()

ADD_RECIPE_TERM_FOUND_RECIPE_FK_SQL = """
DELETE FROM compiled_recipe_term_index t
WHERE NOT EXISTS (
    SELECT 1
    FROM found_recipes r
    WHERE r.id = t.found_recipe_id
);

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint
        WHERE conname = 'fk_compiled_recipe_term_found_recipe'
          AND conrelid = 'compiled_recipe_term_index'::regclass
    ) THEN
        ALTER TABLE compiled_recipe_term_index
        ADD CONSTRAINT fk_compiled_recipe_term_found_recipe
        FOREIGN KEY (found_recipe_id)
        REFERENCES found_recipes(id)
        ON DELETE CASCADE;
    END IF;
END $$;
""".strip()

CREATE_RECIPE_SEARCH_TERM_INDEX_SQL = """
CREATE TABLE IF NOT EXISTS compiled_recipe_search_term_index (
    id UUID PRIMARY KEY DEFAULT uuidv7(),
    found_recipe_id UUID NOT NULL,
    recipe_identity_key VARCHAR(64) NOT NULL,
    recipe_source_hash VARCHAR(64) NOT NULL,
    matcher_version VARCHAR(64) NOT NULL,
    recipe_compiler_version VARCHAR(64) NOT NULL,
    index_version_hash VARCHAR(64) NOT NULL,
    term VARCHAR(255) NOT NULL,
    term_type VARCHAR(40) NOT NULL,
    indexed_at TIMESTAMPTZ DEFAULT NOW(),
    CONSTRAINT uq_compiled_recipe_search_term_entry UNIQUE (
        recipe_identity_key,
        matcher_version,
        recipe_compiler_version,
        index_version_hash,
        term,
        term_type
    )
);

CREATE INDEX IF NOT EXISTS idx_compiled_recipe_search_term_lookup
    ON compiled_recipe_search_term_index(matcher_version, recipe_compiler_version, index_version_hash, term);
CREATE INDEX IF NOT EXISTS idx_compiled_recipe_search_term_found_recipe
    ON compiled_recipe_search_term_index(found_recipe_id);
CREATE INDEX IF NOT EXISTS idx_compiled_recipe_search_term_scoring
    ON compiled_recipe_search_term_index(matcher_version, recipe_compiler_version, index_version_hash, found_recipe_id, term_type, term);
CREATE INDEX IF NOT EXISTS idx_compiled_recipe_search_term_recipe
    ON compiled_recipe_search_term_index(matcher_version, recipe_compiler_version, recipe_identity_key);
CREATE INDEX IF NOT EXISTS idx_compiled_recipe_search_term_hash
    ON compiled_recipe_search_term_index(index_version_hash);

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint
        WHERE conname = 'fk_compiled_recipe_search_term_found_recipe'
          AND conrelid = 'compiled_recipe_search_term_index'::regclass
    ) THEN
        ALTER TABLE compiled_recipe_search_term_index
        ADD CONSTRAINT fk_compiled_recipe_search_term_found_recipe
        FOREIGN KEY (found_recipe_id)
        REFERENCES found_recipes(id)
        ON DELETE CASCADE;
    END IF;
END $$;

CREATE TABLE IF NOT EXISTS compiled_recipe_search_term_index_status (
    status_key VARCHAR(50) PRIMARY KEY DEFAULT 'pantry_search',
    status VARCHAR(20) NOT NULL DEFAULT 'degraded',
    matcher_version VARCHAR(64),
    recipe_compiler_version VARCHAR(64),
    index_version_hash VARCHAR(64),
    active_scope_count INTEGER NOT NULL DEFAULT 0,
    indexed_recipe_count INTEGER NOT NULL DEFAULT 0,
    empty_term_recipe_count INTEGER NOT NULL DEFAULT 0,
    last_full_refresh_at TIMESTAMPTZ,
    last_incremental_refresh_at TIMESTAMPTZ,
    last_error TEXT DEFAULT 'never refreshed',
    updated_at TIMESTAMPTZ DEFAULT NOW(),
    CONSTRAINT chk_compiled_recipe_search_term_status
        CHECK (status IN ('ready', 'refreshing', 'degraded'))
);

INSERT INTO compiled_recipe_search_term_index_status (status_key, status, last_error)
VALUES ('pantry_search', 'degraded', 'never refreshed')
ON CONFLICT (status_key) DO NOTHING;
""".strip()

CREATE_RECIPE_OFFER_CANDIDATES_SQL = """
CREATE TABLE IF NOT EXISTS compiled_recipe_offer_candidates (
    id UUID PRIMARY KEY DEFAULT uuidv7(),
    found_recipe_id UUID NOT NULL,
    recipe_identity_key VARCHAR(64) NOT NULL,
    offer_identity_key VARCHAR(64) NOT NULL,
    store_id UUID NOT NULL REFERENCES stores(id) ON DELETE CASCADE,
    matcher_version VARCHAR(64) NOT NULL,
    recipe_compiler_version VARCHAR(64) NOT NULL,
    offer_compiler_version VARCHAR(64) NOT NULL,
    term_manifest_hash VARCHAR(64) NOT NULL,
    matched_terms TEXT[] NOT NULL DEFAULT '{}'::text[],
    candidate_reason VARCHAR(40) NOT NULL DEFAULT 'term_overlap',
    indexed_at TIMESTAMPTZ DEFAULT NOW(),
    CONSTRAINT uq_compiled_recipe_offer_candidate UNIQUE (
        matcher_version,
        recipe_compiler_version,
        offer_compiler_version,
        term_manifest_hash,
        found_recipe_id,
        offer_identity_key
    )
);

CREATE INDEX IF NOT EXISTS idx_compiled_recipe_offer_candidate_chunk
    ON compiled_recipe_offer_candidates(
        matcher_version,
        recipe_compiler_version,
        offer_compiler_version,
        term_manifest_hash,
        found_recipe_id
    );
CREATE INDEX IF NOT EXISTS idx_compiled_recipe_offer_candidate_offer
    ON compiled_recipe_offer_candidates(
        matcher_version,
        offer_compiler_version,
        term_manifest_hash,
        offer_identity_key
    );
CREATE INDEX IF NOT EXISTS idx_compiled_recipe_offer_candidate_recipe
    ON compiled_recipe_offer_candidates(found_recipe_id);

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint
        WHERE conname = 'fk_compiled_recipe_offer_candidate_recipe'
          AND conrelid = 'compiled_recipe_offer_candidates'::regclass
    ) THEN
        ALTER TABLE compiled_recipe_offer_candidates
        ADD CONSTRAINT fk_compiled_recipe_offer_candidate_recipe
        FOREIGN KEY (found_recipe_id)
        REFERENCES found_recipes(id)
        ON DELETE CASCADE;
    END IF;
END $$;
""".strip()

ADD_CANDIDATE_JOIN_TERM_INDEXES_SQL = """
CREATE INDEX IF NOT EXISTS idx_compiled_offer_term_candidate_join
    ON compiled_offer_term_index(matcher_version, offer_compiler_version, term_manifest_hash, term);

CREATE INDEX IF NOT EXISTS idx_compiled_recipe_term_candidate_join
    ON compiled_recipe_term_index(matcher_version, recipe_compiler_version, term_manifest_hash, term);
""".strip()

ADD_SCRAPER_RUN_HISTORY_SCHEDULED_MODE_SQL = """
ALTER TABLE scraper_run_history
DROP CONSTRAINT IF EXISTS scraper_run_history_mode_check;

ALTER TABLE scraper_run_history
DROP CONSTRAINT IF EXISTS chk_run_history_mode;

ALTER TABLE scraper_run_history
ADD CONSTRAINT scraper_run_history_mode_check
CHECK (mode IN ('test', 'incremental', 'full', 'scheduled', 'manual'));
""".strip()

ADD_SCRAPER_RUN_HISTORY_HEALTH_COLUMNS_SQL = """
ALTER TABLE scraper_run_history
ADD COLUMN IF NOT EXISTS source_kind VARCHAR(20),
ADD COLUMN IF NOT EXISTS status VARCHAR(32),
ADD COLUMN IF NOT EXISTS reason_code VARCHAR(80),
ADD COLUMN IF NOT EXISTS candidate_count INTEGER,
ADD COLUMN IF NOT EXISTS selected_count INTEGER,
ADD COLUMN IF NOT EXISTS parsed_count INTEGER,
ADD COLUMN IF NOT EXISTS filtered_count INTEGER,
ADD COLUMN IF NOT EXISTS parse_rate NUMERIC(6,4),
ADD COLUMN IF NOT EXISTS data_path VARCHAR(80),
ADD COLUMN IF NOT EXISTS diagnostics JSONB DEFAULT '{}'::jsonb;

ALTER TABLE scraper_run_history
DROP CONSTRAINT IF EXISTS scraper_run_history_mode_check;

ALTER TABLE scraper_run_history
DROP CONSTRAINT IF EXISTS chk_run_history_mode;

ALTER TABLE scraper_run_history
ADD CONSTRAINT scraper_run_history_mode_check
CHECK (mode IN ('test', 'preflight', 'incremental', 'full', 'scheduled', 'diagnostic', 'manual'));

CREATE INDEX IF NOT EXISTS idx_scraper_run_history_status
    ON scraper_run_history(scraper_id, mode, status, run_at);

COMMENT ON COLUMN scraper_run_history.status
    IS 'Stable machine-readable scrape status for diagnostics';
COMMENT ON COLUMN scraper_run_history.reason_code
    IS 'Stable machine-readable reason code for diagnostics/UI mapping';
COMMENT ON COLUMN scraper_run_history.diagnostics
    IS 'Compact JSON counters and scraper diagnostics; never raw HTML payloads';
""".strip()

ALLOW_MANUAL_SCRAPER_RUN_HISTORY_MODE_SQL = """
ALTER TABLE scraper_run_history
DROP CONSTRAINT IF EXISTS scraper_run_history_mode_check;

ALTER TABLE scraper_run_history
DROP CONSTRAINT IF EXISTS chk_run_history_mode;

ALTER TABLE scraper_run_history
ADD CONSTRAINT scraper_run_history_mode_check
CHECK (mode IN ('test', 'preflight', 'incremental', 'full', 'scheduled', 'diagnostic', 'manual'));
""".strip()


@dataclass(frozen=True)
class _MigrationEngine:
    engine: Engine
    can_run_ddl: bool
    should_dispose: bool = False


def _parse_release_version(version: str) -> Optional[tuple[int, int, int]]:
    """Parse v1.0.6 or 1.0.5a into a comparable numeric tuple."""
    value = (version or "").strip().lower()
    if value.startswith("v"):
        value = value[1:]
    match = re.match(r"^(\d+)\.(\d+)\.(\d+)", value)
    if not match:
        return None
    return tuple(int(part) for part in match.groups())


def _version_can_run_startup_migrations(release_version: str) -> bool:
    parsed = _parse_release_version(release_version)
    # Unknown labels such as dev/latest are allowed because the code itself is
    # the migration carrier. Numbered releases below 1.0.6 skip defensively.
    return parsed is None or parsed >= MIN_RELEASE_FOR_MEMORY_CACHE_CLEANUP


def _build_admin_engine_from_env() -> Optional[Engine]:
    explicit_url = os.environ.get("DATABASE_MIGRATION_URL", "").strip()
    if explicit_url:
        return create_engine(with_psycopg2_driver(explicit_url), pool_pre_ping=True)

    db_user = os.environ.get("DB_USER", "").strip()
    db_password = os.environ.get("DB_PASSWORD", "")
    db_name = os.environ.get("DB_NAME", "").strip()
    if not db_user or not db_password:
        return None

    app_url = make_url(with_psycopg2_driver(str(settings.database_url)))
    admin_url = URL.create(
        drivername=app_url.drivername,
        username=db_user,
        password=db_password,
        host=app_url.host,
        port=app_url.port,
        database=db_name or app_url.database,
    )
    return create_engine(admin_url, pool_pre_ping=True)


def _get_migration_engine() -> _MigrationEngine:
    admin_engine = _build_admin_engine_from_env()
    if admin_engine is not None:
        return _MigrationEngine(admin_engine, can_run_ddl=True, should_dispose=True)

    return _MigrationEngine(app_engine, can_run_ddl=False, should_dispose=False)


def _memory_cache_pref_columns(conn) -> list[str]:
    rows = conn.execute(text("""
        SELECT column_name
        FROM information_schema.columns
        WHERE table_schema = 'public'
          AND table_name = 'matching_preferences'
          AND column_name IN ('cache_use_memory', 'cache_max_memory_mb')
        ORDER BY column_name
    """)).fetchall()
    return [row.column_name for row in rows]


def _ensure_migration_table(conn) -> None:
    conn.execute(text(f"""
        CREATE TABLE IF NOT EXISTS {MIGRATION_TABLE} (
            id TEXT PRIMARY KEY,
            applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            app_version TEXT,
            details JSONB NOT NULL DEFAULT '{{}}'::jsonb
        )
    """))


def _is_migration_recorded(conn, migration_id: str) -> bool:
    row = conn.execute(
        text(f"SELECT 1 FROM {MIGRATION_TABLE} WHERE id = :id"),
        {"id": migration_id},
    ).fetchone()
    return row is not None


def _record_migration(conn, migration_id: str, release_version: str, details: dict) -> None:
    conn.execute(
        text(f"""
            INSERT INTO {MIGRATION_TABLE} (id, app_version, details)
            VALUES (:id, :app_version, CAST(:details AS jsonb))
            ON CONFLICT (id) DO NOTHING
        """),
        {
            "id": migration_id,
            "app_version": release_version or None,
            "details": json.dumps(details, sort_keys=True),
        },
    )


def _warn_manual_memory_cache_cleanup(existing_columns: list[str]) -> None:
    if not existing_columns:
        return
    logger.warning(
        "Legacy memory-cache columns still exist in matching_preferences, but "
        "the app DB user cannot run DDL. Run this once with the DB admin user: {}",
        DROP_MEMORY_CACHE_PREFS_SQL,
    )


def _recipe_url_discovery_cache_exists(conn) -> bool:
    row = conn.execute(text("""
        SELECT 1
        FROM information_schema.tables
        WHERE table_schema = 'public'
          AND table_name = 'recipe_url_discovery_cache'
    """)).fetchone()
    return row is not None


def _warn_manual_recipe_url_discovery_cache_create() -> None:
    logger.warning(
        "recipe_url_discovery_cache table is missing, but the app DB user "
        "cannot run DDL. Run the startup migration with DB admin credentials "
        "or create the table from database/init.sql before enabling URL discovery."
    )


def _cache_last_operation_column_exists(conn) -> bool:
    row = conn.execute(text("""
        SELECT 1
        FROM information_schema.columns
        WHERE table_schema = 'public'
          AND table_name = 'cache_metadata'
          AND column_name = 'last_operation'
    """)).fetchone()
    return row is not None


def _cache_operation_history_column_exists(conn) -> bool:
    row = conn.execute(text("""
        SELECT 1
        FROM information_schema.columns
        WHERE table_schema = 'public'
          AND table_name = 'cache_metadata'
          AND column_name = 'operation_history'
    """)).fetchone()
    return row is not None


def _compiled_offer_baseline_committed_column_exists(conn) -> bool:
    row = conn.execute(text("""
        SELECT 1
        FROM information_schema.columns
        WHERE table_schema = 'public'
          AND table_name = 'cache_metadata'
          AND column_name = 'compiled_offer_baseline_committed'
    """)).fetchone()
    return row is not None


def _compiled_recipe_term_found_recipe_index_exists(conn) -> bool:
    row = conn.execute(text("""
        SELECT 1
        FROM pg_indexes
        WHERE schemaname = 'public'
          AND tablename = 'compiled_recipe_term_index'
          AND indexname = 'idx_compiled_recipe_term_found_recipe'
    """)).fetchone()
    return row is not None


def _compiled_recipe_term_found_recipe_fk_exists(conn) -> bool:
    row = conn.execute(text("""
        SELECT 1
        FROM pg_constraint
        WHERE conname = 'fk_compiled_recipe_term_found_recipe'
          AND conrelid = 'compiled_recipe_term_index'::regclass
    """)).fetchone()
    return row is not None


def _compiled_recipe_search_term_index_exists(conn) -> bool:
    row = conn.execute(text("""
        SELECT 1
        FROM information_schema.tables
        WHERE table_schema = 'public'
          AND table_name = 'compiled_recipe_search_term_index'
    """)).fetchone()
    return row is not None


def _compiled_recipe_search_term_status_exists(conn) -> bool:
    row = conn.execute(text("""
        SELECT 1
        FROM information_schema.tables
        WHERE table_schema = 'public'
          AND table_name = 'compiled_recipe_search_term_index_status'
    """)).fetchone()
    return row is not None


def _compiled_recipe_offer_candidates_exists(conn) -> bool:
    row = conn.execute(text("""
        SELECT 1
        FROM information_schema.tables
        WHERE table_schema = 'public'
          AND table_name = 'compiled_recipe_offer_candidates'
    """)).fetchone()
    return row is not None


def _scraper_run_history_allows_mode(conn, mode: str) -> bool:
    return bool(conn.execute(text("""
        WITH target_table AS (
            SELECT to_regclass('public.scraper_run_history') AS table_oid
        )
        SELECT EXISTS (
            SELECT 1
            FROM pg_constraint c
            JOIN target_table t ON t.table_oid = c.conrelid
            WHERE c.contype = 'c'
              AND pg_get_constraintdef(c.oid) LIKE :mode_pattern
        )
    """), {"mode_pattern": f"%{mode}%"}).scalar())


def _scraper_run_history_allows_scheduled_mode(conn) -> bool:
    return _scraper_run_history_allows_mode(conn, "scheduled")


def _scraper_run_history_allows_manual_mode(conn) -> bool:
    return _scraper_run_history_allows_mode(conn, "manual")


def _scraper_run_history_health_columns_exist(conn) -> bool:
    return bool(conn.execute(text("""
        SELECT EXISTS (
            SELECT 1
            FROM information_schema.columns
            WHERE table_schema = 'public'
              AND table_name = 'scraper_run_history'
              AND column_name = 'diagnostics'
        )
    """)).scalar())


def _warn_manual_cache_last_operation_add() -> None:
    logger.warning(
        "cache_metadata.last_operation is missing, but the app DB user cannot "
        "run DDL. Run the startup migration with DB admin credentials or add "
        "the column from database/init.sql before relying on cache diagnostics."
    )


def _warn_manual_cache_operation_history_add() -> None:
    logger.warning(
        "cache_metadata.operation_history is missing, but the app DB user "
        "cannot run DDL. Run the startup migration with DB admin credentials "
        "or add the column from database/init.sql before relying on cache "
        "fallback-frequency diagnostics."
    )


def _warn_manual_compiled_offer_baseline_committed_add() -> None:
    logger.warning(
        "cache_metadata.compiled_offer_baseline_committed is missing, but the "
        "app DB user cannot run DDL. Run the startup migration with DB admin "
        "credentials or add the column from database/init.sql before relying "
        "on stable offer-refresh decisions."
    )


def _warn_manual_recipe_term_index_add() -> None:
    logger.warning(
        "compiled_recipe_term_index(found_recipe_id) index is missing, but "
        "the app DB user cannot run DDL. Run the startup migration with DB "
        "admin credentials or create idx_compiled_recipe_term_found_recipe "
        "from database/init.sql."
    )


def _warn_manual_recipe_term_fk_add() -> None:
    logger.warning(
        "compiled_recipe_term_index.found_recipe_id foreign key is missing, "
        "but the app DB user cannot run DDL. Run the startup migration with "
        "DB admin credentials or apply the FK from database/init.sql after "
        "removing orphaned term-index rows."
    )


def _warn_manual_recipe_search_term_index_create() -> None:
    logger.warning(
        "compiled_recipe_search_term_index tables are missing, but the app DB "
        "user cannot run DDL. Run the startup migration with DB admin "
        "credentials or create the tables from database/init.sql before "
        "enabling pantry search-term indexing."
    )


def _warn_manual_recipe_offer_candidates_create() -> None:
    logger.warning(
        "compiled_recipe_offer_candidates is missing, but the app DB user "
        "cannot run DDL. Run the startup migration with DB admin credentials "
        "or create the table from database/init.sql before enabling "
        "database-backed cache candidate scoring."
    )


def _warn_manual_scraper_run_history_scheduled_mode_add() -> None:
    logger.warning(
        "scraper_run_history.mode does not allow 'scheduled', but the app DB "
        "user cannot run DDL. Run the startup migration with DB admin "
        "credentials or alter the scraper_run_history mode check constraint "
        "before relying on scheduled store run history."
    )


def _warn_manual_scraper_run_history_manual_mode_add() -> None:
    logger.warning(
        "scraper_run_history.mode does not allow 'manual', but the app DB "
        "user cannot run DDL. Run the startup migration with DB admin "
        "credentials or alter the scraper_run_history mode check constraint "
        "before relying on manual store run history."
    )


def _warn_manual_scraper_run_history_health_columns_add() -> None:
    logger.warning(
        "scraper_run_history health columns are missing, but the app DB user "
        "cannot run DDL. Run the startup migration with DB admin credentials "
        "or add the columns from database/init.sql before relying on scraper "
        "quality diagnostics."
    )


def _run_drop_memory_cache_preferences(engine_info: _MigrationEngine, release_version: str) -> None:
    if not engine_info.can_run_ddl:
        with engine_info.engine.connect() as conn:
            _warn_manual_memory_cache_cleanup(_memory_cache_pref_columns(conn))
        return

    with engine_info.engine.begin() as conn:
        _ensure_migration_table(conn)
        if _is_migration_recorded(conn, DROP_MEMORY_CACHE_PREFS_ID):
            return

        existing_columns = _memory_cache_pref_columns(conn)
        if existing_columns:
            conn.execute(text(DROP_MEMORY_CACHE_PREFS_SQL))
            logger.info(
                "Startup migration {} dropped legacy columns: {}",
                DROP_MEMORY_CACHE_PREFS_ID,
                ", ".join(existing_columns),
            )
        else:
            logger.info(
                "Startup migration {} recorded; legacy memory-cache columns were already absent",
                DROP_MEMORY_CACHE_PREFS_ID,
            )

        _record_migration(
            conn,
            DROP_MEMORY_CACHE_PREFS_ID,
            release_version,
            {"columns_dropped": existing_columns},
        )


def _run_create_recipe_url_discovery_cache(engine_info: _MigrationEngine, release_version: str) -> None:
    if not engine_info.can_run_ddl:
        with engine_info.engine.connect() as conn:
            if not _recipe_url_discovery_cache_exists(conn):
                _warn_manual_recipe_url_discovery_cache_create()
        return

    with engine_info.engine.begin() as conn:
        _ensure_migration_table(conn)
        if _is_migration_recorded(conn, CREATE_RECIPE_URL_DISCOVERY_CACHE_ID):
            return

        conn.execute(text(CREATE_RECIPE_URL_DISCOVERY_CACHE_SQL))
        logger.info(
            "Startup migration {} ensured recipe_url_discovery_cache exists",
            CREATE_RECIPE_URL_DISCOVERY_CACHE_ID,
        )
        _record_migration(
            conn,
            CREATE_RECIPE_URL_DISCOVERY_CACHE_ID,
            release_version,
            {"table": "recipe_url_discovery_cache"},
        )


def _run_add_cache_last_operation(engine_info: _MigrationEngine, release_version: str) -> None:
    if not engine_info.can_run_ddl:
        with engine_info.engine.connect() as conn:
            if not _cache_last_operation_column_exists(conn):
                _warn_manual_cache_last_operation_add()
        return

    with engine_info.engine.begin() as conn:
        _ensure_migration_table(conn)
        if _is_migration_recorded(conn, ADD_CACHE_LAST_OPERATION_ID):
            return

        conn.execute(text(ADD_CACHE_LAST_OPERATION_SQL))
        logger.info(
            "Startup migration {} ensured cache_metadata.last_operation exists",
            ADD_CACHE_LAST_OPERATION_ID,
        )
        _record_migration(
            conn,
            ADD_CACHE_LAST_OPERATION_ID,
            release_version,
            {"column": "cache_metadata.last_operation"},
        )


def _run_add_cache_operation_history(engine_info: _MigrationEngine, release_version: str) -> None:
    if not engine_info.can_run_ddl:
        with engine_info.engine.connect() as conn:
            if not _cache_operation_history_column_exists(conn):
                _warn_manual_cache_operation_history_add()
        return

    with engine_info.engine.begin() as conn:
        _ensure_migration_table(conn)
        if _is_migration_recorded(conn, ADD_CACHE_OPERATION_HISTORY_ID):
            return

        conn.execute(text(ADD_CACHE_OPERATION_HISTORY_SQL))
        logger.info(
            "Startup migration {} ensured cache_metadata.operation_history exists",
            ADD_CACHE_OPERATION_HISTORY_ID,
        )
        _record_migration(
            conn,
            ADD_CACHE_OPERATION_HISTORY_ID,
            release_version,
            {"column": "cache_metadata.operation_history"},
        )


def _run_add_compiled_offer_baseline_committed(
    engine_info: _MigrationEngine,
    release_version: str,
) -> None:
    if not engine_info.can_run_ddl:
        with engine_info.engine.connect() as conn:
            if not _compiled_offer_baseline_committed_column_exists(conn):
                _warn_manual_compiled_offer_baseline_committed_add()
        return

    with engine_info.engine.begin() as conn:
        _ensure_migration_table(conn)
        if _is_migration_recorded(conn, ADD_COMPILED_OFFER_BASELINE_COMMITTED_ID):
            return

        conn.execute(text(ADD_COMPILED_OFFER_BASELINE_COMMITTED_SQL))
        logger.info(
            "Startup migration {} ensured cache_metadata.compiled_offer_baseline_committed exists",
            ADD_COMPILED_OFFER_BASELINE_COMMITTED_ID,
        )
        _record_migration(
            conn,
            ADD_COMPILED_OFFER_BASELINE_COMMITTED_ID,
            release_version,
            {"column": "cache_metadata.compiled_offer_baseline_committed"},
        )


def _run_add_recipe_term_found_recipe_index(engine_info: _MigrationEngine, release_version: str) -> None:
    if not engine_info.can_run_ddl:
        with engine_info.engine.connect() as conn:
            if not _compiled_recipe_term_found_recipe_index_exists(conn):
                _warn_manual_recipe_term_index_add()
        return

    with engine_info.engine.begin() as conn:
        _ensure_migration_table(conn)
        if _is_migration_recorded(conn, ADD_RECIPE_TERM_FOUND_RECIPE_INDEX_ID):
            return

        conn.execute(text(ADD_RECIPE_TERM_FOUND_RECIPE_INDEX_SQL))
        logger.info(
            "Startup migration {} ensured compiled_recipe_term_index(found_recipe_id) index exists",
            ADD_RECIPE_TERM_FOUND_RECIPE_INDEX_ID,
        )
        _record_migration(
            conn,
            ADD_RECIPE_TERM_FOUND_RECIPE_INDEX_ID,
            release_version,
            {"index": "idx_compiled_recipe_term_found_recipe"},
        )


def _run_add_recipe_term_found_recipe_fk(engine_info: _MigrationEngine, release_version: str) -> None:
    if not engine_info.can_run_ddl:
        with engine_info.engine.connect() as conn:
            if not _compiled_recipe_term_found_recipe_fk_exists(conn):
                _warn_manual_recipe_term_fk_add()
        return

    with engine_info.engine.begin() as conn:
        _ensure_migration_table(conn)
        if _is_migration_recorded(conn, ADD_RECIPE_TERM_FOUND_RECIPE_FK_ID):
            return

        orphan_count = conn.execute(text("""
            SELECT COUNT(*)
            FROM compiled_recipe_term_index t
            LEFT JOIN found_recipes r ON r.id = t.found_recipe_id
            WHERE r.id IS NULL
        """)).scalar() or 0
        conn.execute(text(ADD_RECIPE_TERM_FOUND_RECIPE_FK_SQL))
        logger.info(
            "Startup migration {} ensured compiled_recipe_term_index.found_recipe_id FK exists "
            "(removed {} orphaned rows before adding constraint)",
            ADD_RECIPE_TERM_FOUND_RECIPE_FK_ID,
            orphan_count,
        )
        _record_migration(
            conn,
            ADD_RECIPE_TERM_FOUND_RECIPE_FK_ID,
            release_version,
            {
                "constraint": "fk_compiled_recipe_term_found_recipe",
                "orphan_rows_removed": int(orphan_count),
            },
        )


def _run_create_recipe_search_term_index(engine_info: _MigrationEngine, release_version: str) -> None:
    if not engine_info.can_run_ddl:
        with engine_info.engine.connect() as conn:
            if not (
                _compiled_recipe_search_term_index_exists(conn)
                and _compiled_recipe_search_term_status_exists(conn)
            ):
                _warn_manual_recipe_search_term_index_create()
        return

    with engine_info.engine.begin() as conn:
        _ensure_migration_table(conn)
        if _is_migration_recorded(conn, CREATE_RECIPE_SEARCH_TERM_INDEX_ID):
            return

        conn.execute(text(CREATE_RECIPE_SEARCH_TERM_INDEX_SQL))
        logger.info(
            "Startup migration {} ensured compiled_recipe_search_term_index tables exist",
            CREATE_RECIPE_SEARCH_TERM_INDEX_ID,
        )
        _record_migration(
            conn,
            CREATE_RECIPE_SEARCH_TERM_INDEX_ID,
            release_version,
            {
                "tables": [
                    "compiled_recipe_search_term_index",
                    "compiled_recipe_search_term_index_status",
                ],
            },
        )


def _run_create_recipe_offer_candidates(engine_info: _MigrationEngine, release_version: str) -> None:
    if not engine_info.can_run_ddl:
        with engine_info.engine.connect() as conn:
            if not _compiled_recipe_offer_candidates_exists(conn):
                _warn_manual_recipe_offer_candidates_create()
        return

    with engine_info.engine.begin() as conn:
        _ensure_migration_table(conn)
        if _is_migration_recorded(conn, CREATE_RECIPE_OFFER_CANDIDATES_ID):
            return

        conn.execute(text(CREATE_RECIPE_OFFER_CANDIDATES_SQL))
        logger.info(
            "Startup migration {} ensured compiled_recipe_offer_candidates exists",
            CREATE_RECIPE_OFFER_CANDIDATES_ID,
        )
        _record_migration(
            conn,
            CREATE_RECIPE_OFFER_CANDIDATES_ID,
            release_version,
            {"table": "compiled_recipe_offer_candidates"},
        )


def _run_add_candidate_join_term_indexes(engine_info: _MigrationEngine, release_version: str) -> None:
    if not engine_info.can_run_ddl:
        return

    with engine_info.engine.begin() as conn:
        _ensure_migration_table(conn)
        if _is_migration_recorded(conn, ADD_CANDIDATE_JOIN_TERM_INDEXES_ID):
            return

        conn.execute(text(ADD_CANDIDATE_JOIN_TERM_INDEXES_SQL))
        logger.info(
            "Startup migration {} ensured candidate-routing term join indexes exist",
            ADD_CANDIDATE_JOIN_TERM_INDEXES_ID,
        )
        _record_migration(
            conn,
            ADD_CANDIDATE_JOIN_TERM_INDEXES_ID,
            release_version,
            {
                "indexes": [
                    "idx_compiled_offer_term_candidate_join",
                    "idx_compiled_recipe_term_candidate_join",
                ],
            },
        )


def _run_add_scraper_run_history_scheduled_mode(
    engine_info: _MigrationEngine,
    release_version: str,
) -> None:
    if not engine_info.can_run_ddl:
        with engine_info.engine.connect() as conn:
            if not _scraper_run_history_allows_scheduled_mode(conn):
                _warn_manual_scraper_run_history_scheduled_mode_add()
        return

    with engine_info.engine.begin() as conn:
        _ensure_migration_table(conn)
        if _is_migration_recorded(conn, ADD_SCRAPER_RUN_HISTORY_SCHEDULED_MODE_ID):
            return

        already_allows_scheduled = _scraper_run_history_allows_scheduled_mode(conn)
        if not already_allows_scheduled:
            conn.execute(text(ADD_SCRAPER_RUN_HISTORY_SCHEDULED_MODE_SQL))
            logger.info(
                "Startup migration {} allowed scheduled scraper run history rows",
                ADD_SCRAPER_RUN_HISTORY_SCHEDULED_MODE_ID,
            )
        else:
            logger.info(
                "Startup migration {} recorded; scraper_run_history already allowed scheduled mode",
                ADD_SCRAPER_RUN_HISTORY_SCHEDULED_MODE_ID,
            )

        _record_migration(
            conn,
            ADD_SCRAPER_RUN_HISTORY_SCHEDULED_MODE_ID,
            release_version,
            {"mode": "scheduled", "already_allowed": already_allows_scheduled},
        )


def _run_add_scraper_run_history_health_columns(
    engine_info: _MigrationEngine,
    release_version: str,
) -> None:
    if not engine_info.can_run_ddl:
        with engine_info.engine.connect() as conn:
            if not _scraper_run_history_health_columns_exist(conn):
                _warn_manual_scraper_run_history_health_columns_add()
        return

    with engine_info.engine.begin() as conn:
        _ensure_migration_table(conn)
        if _is_migration_recorded(conn, ADD_SCRAPER_RUN_HISTORY_HEALTH_COLUMNS_ID):
            return

        already_has_columns = _scraper_run_history_health_columns_exist(conn)
        conn.execute(text(ADD_SCRAPER_RUN_HISTORY_HEALTH_COLUMNS_SQL))
        logger.info(
            "Startup migration {} ensured scraper run-health columns exist",
            ADD_SCRAPER_RUN_HISTORY_HEALTH_COLUMNS_ID,
        )
        _record_migration(
            conn,
            ADD_SCRAPER_RUN_HISTORY_HEALTH_COLUMNS_ID,
            release_version,
            {"already_had_columns": already_has_columns},
        )


def _run_allow_manual_scraper_run_history_mode(
    engine_info: _MigrationEngine,
    release_version: str,
) -> None:
    if not engine_info.can_run_ddl:
        with engine_info.engine.connect() as conn:
            if not _scraper_run_history_allows_manual_mode(conn):
                _warn_manual_scraper_run_history_manual_mode_add()
        return

    with engine_info.engine.begin() as conn:
        _ensure_migration_table(conn)
        if _is_migration_recorded(conn, ALLOW_MANUAL_SCRAPER_RUN_HISTORY_MODE_ID):
            return

        already_allows_manual = _scraper_run_history_allows_manual_mode(conn)
        if not already_allows_manual:
            conn.execute(text(ALLOW_MANUAL_SCRAPER_RUN_HISTORY_MODE_SQL))
            logger.info(
                "Startup migration {} allowed manual scraper run history rows",
                ALLOW_MANUAL_SCRAPER_RUN_HISTORY_MODE_ID,
            )
        else:
            logger.info(
                "Startup migration {} recorded; scraper_run_history already allowed manual mode",
                ALLOW_MANUAL_SCRAPER_RUN_HISTORY_MODE_ID,
            )

        _record_migration(
            conn,
            ALLOW_MANUAL_SCRAPER_RUN_HISTORY_MODE_ID,
            release_version,
            {"mode": "manual", "already_allowed": already_allows_manual},
        )


def _run_forget_arla_parse_errors(
    engine_info: _MigrationEngine,
    release_version: str,
) -> None:
    """Forget Arla pages that were wrongly remembered as "not a recipe".

    Arla changed how its pages are written, so earlier versions could not read
    any recipe there and remembered every page as a non-recipe. Those pages
    would otherwise be skipped for at least 30 days. Real non-recipe pages are
    simply remembered again at the next fetch.
    """
    # Only removes rows, so there is nothing to warn about without admin access
    if not engine_info.can_run_ddl:
        return

    with engine_info.engine.begin() as conn:
        _ensure_migration_table(conn)
        if _is_migration_recorded(conn, FORGET_ARLA_PARSE_ERRORS_ID):
            return

        removed = conn.execute(text(FORGET_ARLA_PARSE_ERRORS_SQL)).rowcount
        logger.info(
            "Startup migration {} removed {} remembered Arla pages",
            FORGET_ARLA_PARSE_ERRORS_ID,
            removed,
        )
        _record_migration(
            conn,
            FORGET_ARLA_PARSE_ERRORS_ID,
            release_version,
            {"removed_rows": removed},
        )


def run_startup_migrations(release_version: str) -> bool:
    """Run one-off migrations that are safe during app startup.

    Returns False when a database error stopped the migrations.
    """
    if not _version_can_run_startup_migrations(release_version):
        logger.debug(
            "Skipping startup migrations for release version {}",
            release_version or "<unknown>",
        )
        return True

    engine_info = _get_migration_engine()
    try:
        _run_drop_memory_cache_preferences(engine_info, release_version)
        _run_create_recipe_url_discovery_cache(engine_info, release_version)
        _run_add_cache_last_operation(engine_info, release_version)
        _run_add_cache_operation_history(engine_info, release_version)
        _run_add_compiled_offer_baseline_committed(engine_info, release_version)
        _run_add_recipe_term_found_recipe_index(engine_info, release_version)
        _run_add_recipe_term_found_recipe_fk(engine_info, release_version)
        _run_create_recipe_search_term_index(engine_info, release_version)
        _run_create_recipe_offer_candidates(engine_info, release_version)
        _run_add_candidate_join_term_indexes(engine_info, release_version)
        _run_add_scraper_run_history_scheduled_mode(engine_info, release_version)
        _run_add_scraper_run_history_health_columns(engine_info, release_version)
        _run_allow_manual_scraper_run_history_mode(engine_info, release_version)
        _run_forget_arla_parse_errors(engine_info, release_version)
    except SQLAlchemyError as e:
        logger.warning(f"Startup migrations skipped after database error: {e}")
        return False
    finally:
        if engine_info.should_dispose:
            engine_info.engine.dispose()

    return True


def _release_version_for_cli() -> str:
    """Return the configured release, or the version baked into the image."""
    configured = settings.deal_meals_version.strip()
    if configured and configured.lower() != "latest":
        return configured
    try:
        with open("/release_version") as version_file:
            return version_file.read().strip() or configured
    except FileNotFoundError:
        return configured


def main() -> int:
    """Entry point for the one-shot "migrate" container.

    Always exits with 0. The web container waits for this container to succeed,
    and a failed migration (for example a wrong DB_PASSWORD) should not take down
    an app that still works. The web container logs any missing schema itself.
    """
    try:
        succeeded = run_startup_migrations(_release_version_for_cli())
    except Exception as e:
        logger.warning(f"Startup migrations failed: {e}")
        succeeded = False

    if succeeded:
        logger.info("Database schema is up to date")
    else:
        logger.error(
            "Database schema could not be updated. Check DB_USER and DB_PASSWORD "
            "in .env, then run: docker compose up -d"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
