from __future__ import annotations

from typing import TYPE_CHECKING

from cubie.model.manifest import legacy_model_row_to_manifest_json
from cubie.model.providers.manifest import provider_manifest_json_for_row
from cubie.model.store.normalize import utcnow_iso

if TYPE_CHECKING:
    from cubie.model.store import ModelStore


class MigrationsMixin:
    def __init__(self, store: ModelStore) -> None:
        self._store = store

    async def ensure_vram_gb_column(self) -> None:
        db = self._store.require_db()
        columns = await self._columns()
        if "vram_gb" not in columns:
            await db.execute("ALTER TABLE model_definitions ADD COLUMN vram_gb REAL")
            await db.execute(
                """
                UPDATE model_definitions
                SET vram_gb = ROUND(CAST(min_vram_mb AS REAL) / 1024.0, 3)
                WHERE vram_gb IS NULL AND min_vram_mb > 0
                """
            )

    async def ensure_vram_split_columns(self) -> None:
        await self.ensure_manifest_json_migration()

    async def ensure_manifest_json_migration(self) -> None:
        db = self._store.require_db()
        columns = await self._columns()
        if "manifest_json" not in columns:
            await db.execute("ALTER TABLE model_definitions ADD COLUMN manifest_json TEXT")
            columns.add("manifest_json")
        await self._backfill_manifest_json()
        columns = await self._columns()
        if {"weight_vram_mb", "inference_vram_mb"} & columns:
            await self._rebuild_without_vram_split_columns()
        columns = await self._columns()
        if {"weight_source", "hf_repo_id"} & columns:
            await self._rebuild_without_legacy_source_columns()

    async def ensure_download_columns(self) -> None:
        db = self._store.require_db()
        columns = await self._columns()
        for column_name, alter_sql in _DOWNLOAD_COLUMN_ALTERS.items():
            if column_name not in columns:
                await db.execute(alter_sql)
        for update_sql in _DOWNLOAD_DEFAULT_UPDATES:
            await db.execute(update_sql)

    async def migrate_trellis2_weight_vram(self) -> None:
        """Fix Trellis2 weight_vram_mb=0 written by the short-lived low_vram seed."""
        if "weight_vram_mb" not in await self._columns():
            return
        db = self._store.require_db()
        await db.execute(
            """
            UPDATE model_definitions
            SET weight_vram_mb = 16000
            WHERE id = 'trellis2' AND weight_vram_mb = 0
            """
        )

    async def _backfill_manifest_json(self) -> None:
        db = self._store.require_db()
        async with db.execute(
            """
            SELECT * FROM model_definitions
            WHERE manifest_json IS NULL OR TRIM(manifest_json) = ''
            """
        ) as cursor:
            rows = await cursor.fetchall()
        now = utcnow_iso()
        for row in rows:
            row_dict = dict(row)
            manifest_json = (
                provider_manifest_json_for_row(row_dict)
                or legacy_model_row_to_manifest_json(row_dict)
            )
            await db.execute(
                """
                UPDATE model_definitions
                SET manifest_json = ?, updated_at = ?
                WHERE id = ?
                """,
                (manifest_json, now, row["id"]),
            )

    async def _rebuild_without_vram_split_columns(self) -> None:
        db = self._store.require_db()
        await db.execute("DROP TABLE IF EXISTS model_definitions_m4")
        await db.execute(_CREATE_MODEL_DEFINITIONS_M4)
        await db.execute(_COPY_MODEL_DEFINITIONS_M4)
        await db.execute("DROP TABLE model_definitions")
        await db.execute(
            "ALTER TABLE model_definitions_m4 RENAME TO model_definitions"
        )

    async def _rebuild_without_legacy_source_columns(self) -> None:
        db = self._store.require_db()
        await db.execute("DROP TABLE IF EXISTS model_definitions_m5")
        await db.execute(_CREATE_MODEL_DEFINITIONS_M5)
        await db.execute(_COPY_MODEL_DEFINITIONS_M5)
        await db.execute("DROP TABLE model_definitions")
        await db.execute(
            "ALTER TABLE model_definitions_m5 RENAME TO model_definitions"
        )

    async def _columns(self) -> set[str]:
        db = self._store.require_db()
        async with db.execute("PRAGMA table_info(model_definitions)") as cursor:
            return {str(row["name"]) for row in await cursor.fetchall()}


_CREATE_MODEL_DEFINITIONS_M4 = """
CREATE TABLE model_definitions_m4 (
    id TEXT PRIMARY KEY,
    provider_type TEXT NOT NULL,
    display_name TEXT NOT NULL,
    model_path TEXT NOT NULL,
    weight_source TEXT NOT NULL DEFAULT 'huggingface',
    download_status TEXT NOT NULL DEFAULT 'done',
    download_progress INTEGER NOT NULL DEFAULT 100,
    download_speed_bps INTEGER NOT NULL DEFAULT 0,
    download_error TEXT,
    resolved_path TEXT,
    is_enabled INTEGER NOT NULL DEFAULT 1,
    is_default INTEGER NOT NULL DEFAULT 0,
    min_vram_mb INTEGER NOT NULL DEFAULT 24000,
    vram_gb REAL,
    manifest_json TEXT,
    config_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
)
"""

_COPY_MODEL_DEFINITIONS_M4 = """
INSERT INTO model_definitions_m4
    (id, provider_type, display_name, model_path, weight_source,
     download_status, download_progress, download_speed_bps, download_error,
     resolved_path, is_enabled, is_default, min_vram_mb, vram_gb,
     manifest_json, config_json, created_at, updated_at)
SELECT
    id, provider_type, display_name, model_path, weight_source,
    download_status, download_progress, download_speed_bps, download_error,
    resolved_path, is_enabled, is_default, min_vram_mb, vram_gb,
    manifest_json, config_json, created_at, updated_at
FROM model_definitions
"""

_CREATE_MODEL_DEFINITIONS_M5 = """
CREATE TABLE model_definitions_m5 (
    id TEXT PRIMARY KEY,
    provider_type TEXT NOT NULL,
    display_name TEXT NOT NULL,
    model_path TEXT NOT NULL,
    download_status TEXT NOT NULL DEFAULT 'done',
    download_progress INTEGER NOT NULL DEFAULT 100,
    download_speed_bps INTEGER NOT NULL DEFAULT 0,
    download_error TEXT,
    resolved_path TEXT,
    is_enabled INTEGER NOT NULL DEFAULT 1,
    is_default INTEGER NOT NULL DEFAULT 0,
    min_vram_mb INTEGER NOT NULL DEFAULT 24000,
    vram_gb REAL,
    manifest_json TEXT,
    config_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
)
"""

_COPY_MODEL_DEFINITIONS_M5 = """
INSERT INTO model_definitions_m5
    (id, provider_type, display_name, model_path,
     download_status, download_progress, download_speed_bps, download_error,
     resolved_path, is_enabled, is_default, min_vram_mb, vram_gb,
     manifest_json, config_json, created_at, updated_at)
SELECT
    id, provider_type, display_name, model_path,
    download_status, download_progress, download_speed_bps, download_error,
    resolved_path, is_enabled, is_default, min_vram_mb, vram_gb,
    manifest_json, config_json, created_at, updated_at
FROM model_definitions
"""

_DOWNLOAD_COLUMN_ALTERS = {
    "download_status": (
        "ALTER TABLE model_definitions "
        "ADD COLUMN download_status TEXT NOT NULL DEFAULT 'done'"
    ),
    "download_progress": (
        "ALTER TABLE model_definitions "
        "ADD COLUMN download_progress INTEGER NOT NULL DEFAULT 100"
    ),
    "download_speed_bps": (
        "ALTER TABLE model_definitions "
        "ADD COLUMN download_speed_bps INTEGER NOT NULL DEFAULT 0"
    ),
    "download_error": "ALTER TABLE model_definitions ADD COLUMN download_error TEXT",
    "resolved_path": "ALTER TABLE model_definitions ADD COLUMN resolved_path TEXT",
}

_DOWNLOAD_DEFAULT_UPDATES = (
    """
    UPDATE model_definitions
    SET download_status = 'done'
    WHERE download_status IS NULL OR TRIM(download_status) = ''
    """,
    """
    UPDATE model_definitions
    SET download_progress = 100
    WHERE download_progress IS NULL
    """,
    """
    UPDATE model_definitions
    SET download_speed_bps = 0
    WHERE download_speed_bps IS NULL
    """,
)
