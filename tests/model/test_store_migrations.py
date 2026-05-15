from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from cubie.model import ModelStore
from cubie.model.manifest import (
    legacy_model_row_to_manifest_json,
    manifest_from_json,
)


@pytest.mark.anyio
async def test_migration_backfills_manifest_and_drops_legacy_vram_columns(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "legacy-split.db"
    _create_legacy_split_db(db_path, weight_mb=12_345, inference_mb=2_345)

    store = ModelStore(db_path)
    await store.initialize()
    try:
        model = await store.get_model("legacy-model")
    finally:
        await store.close()

    assert model is not None
    assert _dropped_legacy_columns().isdisjoint(_table_columns(db_path))
    manifest = manifest_from_json(model["manifest_json"])
    assert manifest.components[0].source.kind == "hf_repo"
    assert manifest.components[0].source.repo == "owner/repo"
    assert manifest.inference.weight_vram_mb == 12_345
    assert manifest.inference.inference_vram_mb == 2_345
    assert "weight_source" not in model
    assert "hf_repo_id" not in model
    assert "weight_vram_mb" not in model
    assert "inference_vram_mb" not in model


@pytest.mark.anyio
async def test_migration_synthesizes_manifest_when_split_columns_never_existed(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "legacy-minimal.db"
    _create_legacy_minimal_db(db_path)

    store = ModelStore(db_path)
    await store.initialize()
    try:
        model = await store.get_model("legacy-model")
    finally:
        await store.close()

    assert model is not None
    assert "manifest_json" in _table_columns(db_path)
    assert _dropped_legacy_columns().isdisjoint(_table_columns(db_path))
    manifest = manifest_from_json(model["manifest_json"])
    assert manifest.inference.vram_mb == 24000
    assert manifest.inference.weight_vram_mb == 18000
    assert manifest.inference.inference_vram_mb == 6000


@pytest.mark.anyio
async def test_migration_preserves_existing_manifest_json_before_dropping_columns(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "legacy-existing-manifest.db"
    existing_manifest = legacy_model_row_to_manifest_json(
        _legacy_row(weight_mb=7_000, inference_mb=3_000)
    )
    _create_legacy_split_db(
        db_path,
        weight_mb=12_345,
        inference_mb=2_345,
        manifest_json=existing_manifest,
    )

    store = ModelStore(db_path)
    await store.initialize()
    try:
        model = await store.get_model("legacy-model")
    finally:
        await store.close()

    assert model is not None
    assert _dropped_legacy_columns().isdisjoint(_table_columns(db_path))
    manifest = manifest_from_json(model["manifest_json"])
    assert manifest.inference.weight_vram_mb == 7_000
    assert manifest.inference.inference_vram_mb == 3_000


@pytest.mark.anyio
async def test_initialize_seeds_manifest_json_without_legacy_vram_columns(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "fresh.db"
    store = ModelStore(db_path)
    await store.initialize()
    try:
        models = await store.list_models(extra_statuses=frozenset({"pending"}))
    finally:
        await store.close()

    assert len(models) == 3
    assert _dropped_legacy_columns().isdisjoint(_table_columns(db_path))
    assert all(model["manifest_json"] for model in models)
    trellis = next(model for model in models if model["id"] == "trellis2")
    manifest = manifest_from_json(trellis["manifest_json"])
    assert manifest.inference.weight_vram_mb == 16000
    assert manifest.inference.inference_vram_mb == 8000


def _create_legacy_split_db(
    db_path: Path,
    *,
    weight_mb: int,
    inference_mb: int,
    manifest_json: str | None = None,
) -> None:
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(_LEGACY_SPLIT_SCHEMA)
        row = _legacy_row(weight_mb=weight_mb, inference_mb=inference_mb)
        conn.execute(
            _LEGACY_SPLIT_INSERT,
            (*row.values(), manifest_json),
        )
        conn.commit()
    finally:
        conn.close()


def _create_legacy_minimal_db(db_path: Path) -> None:
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(_LEGACY_MINIMAL_SCHEMA)
        conn.execute(
            _LEGACY_MINIMAL_INSERT,
            (
                "legacy-model",
                "trellis2",
                "Legacy Model",
                "owner/repo",
                1,
                1,
                24000,
                "{}",
                _CREATED_AT,
                _CREATED_AT,
            ),
        )
        conn.commit()
    finally:
        conn.close()


def _legacy_row(*, weight_mb: int, inference_mb: int) -> dict[str, object]:
    return {
        "id": "legacy-model",
        "provider_type": "trellis2",
        "display_name": "Legacy Model",
        "model_path": "owner/repo",
        "hf_repo_id": "owner/repo",
        "weight_source": "huggingface",
        "download_status": "done",
        "download_progress": 100,
        "download_speed_bps": 0,
        "download_error": None,
        "resolved_path": None,
        "is_enabled": 1,
        "is_default": 1,
        "min_vram_mb": 24000,
        "vram_gb": 24.0,
        "weight_vram_mb": weight_mb,
        "inference_vram_mb": inference_mb,
        "config_json": "{}",
        "created_at": _CREATED_AT,
        "updated_at": _CREATED_AT,
    }


def _table_columns(db_path: Path) -> set[str]:
    conn = sqlite3.connect(db_path)
    try:
        return {row[1] for row in conn.execute("PRAGMA table_info(model_definitions)")}
    finally:
        conn.close()


def _dropped_legacy_columns() -> set[str]:
    return {"weight_source", "hf_repo_id", "weight_vram_mb", "inference_vram_mb"}


_CREATED_AT = "2026-05-08T00:00:00+00:00"

_LEGACY_SPLIT_SCHEMA = """
CREATE TABLE model_definitions (
    id TEXT PRIMARY KEY,
    provider_type TEXT NOT NULL,
    display_name TEXT NOT NULL,
    model_path TEXT NOT NULL,
    hf_repo_id TEXT,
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
    weight_vram_mb INTEGER,
    inference_vram_mb INTEGER,
    config_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    manifest_json TEXT
)
"""

_LEGACY_SPLIT_INSERT = """
INSERT INTO model_definitions
    (id, provider_type, display_name, model_path, hf_repo_id, weight_source,
     download_status, download_progress, download_speed_bps, download_error,
     resolved_path, is_enabled, is_default, min_vram_mb, vram_gb,
     weight_vram_mb, inference_vram_mb, config_json, created_at, updated_at,
     manifest_json)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""

_LEGACY_MINIMAL_SCHEMA = """
CREATE TABLE model_definitions (
    id TEXT PRIMARY KEY,
    provider_type TEXT NOT NULL,
    display_name TEXT NOT NULL,
    model_path TEXT NOT NULL,
    is_enabled INTEGER NOT NULL DEFAULT 1,
    is_default INTEGER NOT NULL DEFAULT 0,
    min_vram_mb INTEGER NOT NULL DEFAULT 24000,
    config_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
)
"""

_LEGACY_MINIMAL_INSERT = """
INSERT INTO model_definitions
    (id, provider_type, display_name, model_path, is_enabled, is_default,
     min_vram_mb, config_json, created_at, updated_at)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""
