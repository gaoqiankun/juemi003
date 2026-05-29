from __future__ import annotations

import sqlite3
from dataclasses import replace
from pathlib import Path

import pytest

from cubie.model import ModelProviderConfigurationError, ModelStore
from cubie.model.factory import build_provider, resolve_runtime_manifest
from cubie.model.gpu.worker_main import WorkerProcessConfig, build_process_provider
from cubie.model.manifest import manifest_from_json, manifest_to_json
from cubie.model.providers.hunyuan3d.provider import (
    Hunyuan3DProvider,
    MockHunyuan3DProvider,
)
from cubie.model.providers.manifest import (
    builtin_provider_manifest_path,
    load_builtin_provider_manifest,
    manifest_component_ids,
)
from cubie.model.providers.step1x3d.provider import (
    MockStep1X3DProvider,
    Step1X3DProvider,
)
from cubie.model.providers.trellis2.provider import (
    MockTrellis2Provider,
    Trellis2Provider,
)

PROVIDER_CLASSES = {
    "trellis2": Trellis2Provider,
    "hunyuan3d": Hunyuan3DProvider,
    "step1x3d": Step1X3DProvider,
}

MOCK_PROVIDER_CLASSES = {
    "trellis2": MockTrellis2Provider,
    "hunyuan3d": MockHunyuan3DProvider,
    "step1x3d": MockStep1X3DProvider,
}

MOCK_PROVIDER_EXPECTED_VRAM = {
    "trellis2": (5_000, 3_000),
    "hunyuan3d": (3_500, 2_000),
    "step1x3d": (4_000, 2_500),
}


@pytest.mark.parametrize("provider_type", sorted(PROVIDER_CLASSES))
def test_builtin_provider_manifests_parse_and_expand(provider_type: str) -> None:
    manifest = load_builtin_provider_manifest(provider_type)

    assert manifest.manifest_version == 1
    assert manifest.id == provider_type
    assert manifest.provider_type == provider_type
    assert manifest.inference.weight_vram_mb is not None
    assert manifest.inference.inference_vram_mb is not None
    assert all(component.local_path is None for component in manifest.components)


@pytest.mark.parametrize("provider_type", sorted(PROVIDER_CLASSES))
def test_declared_components_match_builtin_manifest(provider_type: str) -> None:
    provider_cls = PROVIDER_CLASSES[provider_type]
    manifest = load_builtin_provider_manifest(provider_type)

    assert provider_cls.declared_components() == manifest_component_ids(manifest)


def test_from_manifest_rejects_provider_manifest_drift() -> None:
    manifest = load_builtin_provider_manifest("trellis2")
    drifted = replace(
        manifest,
        components=tuple(
            component for component in manifest.components if component.id != "rmbg-2.0"
        ),
    )

    with pytest.raises(ModelProviderConfigurationError, match="rmbg-2.0"):
        Trellis2Provider.metadata_only_from_manifest(drifted)


@pytest.mark.parametrize("provider_type", sorted(MOCK_PROVIDER_CLASSES))
def test_mock_provider_loads_scaled_mock_manifest(provider_type: str) -> None:
    manifest = load_builtin_provider_manifest(provider_type, mock=True)
    provider_cls = MOCK_PROVIDER_CLASSES[provider_type]
    expected_weight_mb, expected_inference_mb = MOCK_PROVIDER_EXPECTED_VRAM[
        provider_type
    ]

    provider = provider_cls.from_manifest(manifest, stage_delay_ms=0)

    assert isinstance(provider, provider_cls)
    assert manifest_component_ids(manifest) == provider_cls.declared_components()
    assert provider.estimate_weight_vram_mb({}) == expected_weight_mb
    assert provider.estimate_inference_vram_mb(1, {}) == expected_inference_mb


def test_mock_trellis2_provider_constructor_overrides_vram() -> None:
    provider = MockTrellis2Provider(
        stage_delay_ms=0,
        weight_mb=12_345,
        inference_mb=2_345,
    )

    assert provider.estimate_weight_vram_mb({}) == 12_345
    assert provider.estimate_inference_vram_mb(1, {}) == 2_345


def test_mock_provider_from_manifest_kwargs_override_manifest() -> None:
    manifest = load_builtin_provider_manifest("trellis2", mock=True)
    provider = MockTrellis2Provider.from_manifest(
        manifest,
        stage_delay_ms=0,
        weight_mb=6_000,
        inference_mb=4_000,
    )

    assert provider.estimate_weight_vram_mb({}) == 6_000
    assert provider.estimate_inference_vram_mb(1, {}) == 4_000


def test_build_provider_mock_mode_uses_scaled_builtin_default() -> None:
    manifest = load_builtin_provider_manifest("trellis2")

    provider = build_provider(
        "trellis2",
        "mock",
        "/unused",
        mock_delay_ms=0,
        manifest=manifest,
    )

    assert isinstance(provider, MockTrellis2Provider)
    assert provider.estimate_weight_vram_mb({}) == 5_000
    assert provider.estimate_inference_vram_mb(1, {}) == 3_000


def test_build_provider_mock_mode_env_overrides_vram(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CUBIE_MOCK_TRELLIS2_WEIGHT_MB", "20000")
    monkeypatch.setenv("CUBIE_MOCK_TRELLIS2_INFERENCE_MB", "1000")
    manifest = load_builtin_provider_manifest("trellis2")

    provider = build_provider(
        "trellis2",
        "mock",
        "/unused",
        mock_delay_ms=0,
        manifest=manifest,
    )

    assert isinstance(provider, MockTrellis2Provider)
    assert provider.estimate_weight_vram_mb({}) == 20_000
    assert provider.estimate_inference_vram_mb(1, {}) == 1_000


def test_build_provider_uses_manifest_for_mock_mode() -> None:
    manifest = load_builtin_provider_manifest("trellis2", mock=True)

    provider = build_provider(
        "trellis2",
        "mock",
        "/unused",
        mock_delay_ms=0,
        manifest=manifest,
    )

    assert isinstance(provider, MockTrellis2Provider)


def test_build_provider_real_mode_requires_manifest() -> None:
    with pytest.raises(
        ModelProviderConfigurationError, match="requires a resolved manifest"
    ):
        build_provider(
            "trellis2",
            "real",
            "/unused",
            mock_delay_ms=0,
        )


def test_build_process_provider_requires_manifest() -> None:
    with pytest.raises(
        ModelProviderConfigurationError, match="requires a resolved manifest"
    ):
        build_process_provider(
            WorkerProcessConfig(
                provider_name="trellis2",
                model_path="/unused",
            )
        )


@pytest.mark.parametrize("provider_type", sorted(PROVIDER_CLASSES))
def test_metadata_only_resolves_model_path_directly(
    provider_type: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider_cls = PROVIDER_CLASSES[provider_type]
    captured: dict[str, str] = {}

    def fake_resolve_model_reference(model_path: str) -> tuple[str, str]:
        captured["model_path"] = model_path
        return "local", f"/resolved/{provider_type}"

    monkeypatch.setattr(
        provider_cls,
        "resolve_model_reference",
        staticmethod(fake_resolve_model_reference),
    )

    provider = provider_cls.metadata_only(f"/models/{provider_type}")

    assert captured["model_path"] == f"/models/{provider_type}"
    assert provider._model_path == f"/resolved/{provider_type}"


@pytest.mark.parametrize("provider_type", sorted(PROVIDER_CLASSES))
def test_metadata_only_rejects_blank_model_path(provider_type: str) -> None:
    provider_cls = PROVIDER_CLASSES[provider_type]

    with pytest.raises(ModelProviderConfigurationError, match="model_path is required"):
        provider_cls.metadata_only("  ")


def test_runtime_manifest_overlays_main_and_dependency_paths() -> None:
    manifest = load_builtin_provider_manifest("step1x3d")
    runtime_manifest = resolve_runtime_manifest(
        {"manifest_json": manifest_to_json(manifest)},
        provider_name="step1x3d",
        main_path="/models/step1x3d",
        dep_paths={"birefnet": "/deps/birefnet"},
    )

    local_paths = {
        component.id: component.local_path for component in runtime_manifest.components
    }
    assert local_paths["main_weights"] == "/models/step1x3d"
    assert local_paths["birefnet"] == "/deps/birefnet"
    assert local_paths["sdxl-base-1.0"] is None


@pytest.mark.anyio
async def test_model_store_seed_uses_provider_manifest(tmp_path: Path) -> None:
    store = ModelStore(tmp_path / "models.db")
    await store.initialize()
    try:
        trellis = await store.get_model("trellis2")
    finally:
        await store.close()

    assert trellis is not None
    manifest = manifest_from_json(trellis["manifest_json"])
    builtin = load_builtin_provider_manifest("trellis2")
    assert manifest_component_ids(manifest) == manifest_component_ids(builtin)
    assert manifest.components[0].source.repo == "microsoft/TRELLIS.2-4B"


@pytest.mark.anyio
async def test_builtin_backfill_prefers_provider_manifest(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy-builtin.db"
    _create_builtin_row_without_manifest(db_path)

    store = ModelStore(db_path)
    await store.initialize()
    try:
        model = await store.get_model("trellis2")
    finally:
        await store.close()

    assert model is not None
    manifest = manifest_from_json(model["manifest_json"])
    assert manifest.components[0].source.kind == "hf_repo"
    assert manifest.components[0].source.repo == "microsoft/TRELLIS.2-4B"
    assert manifest_component_ids(manifest) == Trellis2Provider.declared_components()


def test_builtin_manifest_files_exist() -> None:
    for provider_type in PROVIDER_CLASSES:
        path = builtin_provider_manifest_path(provider_type)
        assert path is not None
        assert path.name == "manifest.yaml"
        assert path.exists()


def _create_builtin_row_without_manifest(db_path: Path) -> None:
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(_CURRENT_SCHEMA)
        conn.execute(
            _CURRENT_INSERT,
            (
                "trellis2",
                "trellis2",
                "TRELLIS2",
                "/tmp/ignored-local-model",
                "done",
                100,
                0,
                None,
                None,
                1,
                1,
                24000,
                24.0,
                None,
                "{}",
                "2026-05-08T00:00:00+00:00",
                "2026-05-08T00:00:00+00:00",
            ),
        )
        conn.commit()
    finally:
        conn.close()


_CURRENT_SCHEMA = """
CREATE TABLE model_definitions (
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

_CURRENT_INSERT = """
INSERT INTO model_definitions
    (id, provider_type, display_name, model_path,
     download_status, download_progress, download_speed_bps, download_error,
     resolved_path, is_enabled, is_default, min_vram_mb, vram_gb,
     manifest_json, config_json, created_at, updated_at)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""
