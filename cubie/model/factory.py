from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from cubie.core import ServingConfig, resolve_device_ids
from cubie.model.base import ModelProviderConfigurationError
from cubie.model.dep_paths import resolve_dep_paths
from cubie.model.dep_store import DepInstanceStore, ModelDepRequirementsStore
from cubie.model.gpu import GPUSlotScheduler, build_gpu_workers
from cubie.model.manifest import ResolvedManifest, manifest_from_json
from cubie.model.providers.hunyuan3d.provider import (
    Hunyuan3DProvider,
    MockHunyuan3DProvider,
)
from cubie.model.providers.manifest import (
    load_builtin_provider_manifest,
    manifest_with_runtime_paths,
)
from cubie.model.providers.mock_vram import (
    mock_vram_env_overrides,
    normalize_mock_provider_key,
    resolve_mock_vram_mb,
)
from cubie.model.providers.step1x3d.provider import (
    MockStep1X3DProvider,
    Step1X3DProvider,
)
from cubie.model.providers.trellis2.provider import (
    MockTrellis2Provider,
    Trellis2Provider,
)
from cubie.model.store import ModelStore
from cubie.model.types import ModelRuntime


def build_provider(
    provider_name: str,
    provider_mode: str,
    model_path: str,
    mock_delay_ms: int = 60,
    manifest: ResolvedManifest | None = None,
):
    provider_name = str(provider_name).strip().lower()
    provider_mode = str(provider_mode).strip().lower()
    model_path = str(model_path).strip()

    provider_classes = _provider_classes(provider_name)
    if provider_classes is None:
        raise ModelProviderConfigurationError(
            f"unsupported MODEL_PROVIDER: {provider_name}"
        )
    mock_provider_cls, real_provider_cls = provider_classes

    if provider_mode == "mock":
        return _build_mock_provider(mock_provider_cls, manifest, mock_delay_ms)
    if provider_mode == "real":
        return _build_real_provider(real_provider_cls, manifest)
    raise ModelProviderConfigurationError(f"unsupported PROVIDER_MODE: {provider_mode}")


def _provider_classes(provider_name: str):
    return {
        "trellis2": (MockTrellis2Provider, Trellis2Provider),
        "hunyuan3d": (MockHunyuan3DProvider, Hunyuan3DProvider),
        "step1x3d": (MockStep1X3DProvider, Step1X3DProvider),
    }.get(provider_name)


def _build_mock_provider(
    provider_cls,
    manifest: ResolvedManifest | None,
    mock_delay_ms: int,
):
    provider_key = _mock_provider_key(provider_cls)
    weight_mb, inference_mb = _mock_provider_factory_overrides(
        provider_key,
        manifest,
    )
    if manifest is not None:
        return provider_cls.from_manifest(
            manifest,
            stage_delay_ms=mock_delay_ms,
            weight_mb=weight_mb,
            inference_mb=inference_mb,
        )
    return provider_cls(
        stage_delay_ms=mock_delay_ms,
        weight_mb=weight_mb,
        inference_mb=inference_mb,
    )


def _mock_provider_key(provider_cls) -> str:
    provider_type = getattr(provider_cls, "_PROVIDER_TYPE", None)
    if provider_type is not None:
        return normalize_mock_provider_key(provider_type)
    class_name = provider_cls.__name__.removeprefix("Mock").removesuffix("Provider")
    return normalize_mock_provider_key(class_name)


def _mock_provider_factory_overrides(
    provider_key: str,
    manifest: ResolvedManifest | None,
) -> tuple[int | None, int | None]:
    env_weight_mb, env_inference_mb = mock_vram_env_overrides(provider_key)
    if (
        manifest is not None
        and normalize_mock_provider_key(manifest.id) != provider_key
    ):
        return env_weight_mb, env_inference_mb

    mock_manifest = load_builtin_provider_manifest(provider_key, mock=True)
    return resolve_mock_vram_mb(
        provider_key,
        inference=mock_manifest.inference,
        weight_mb=env_weight_mb,
        inference_mb=env_inference_mb,
    )


def _build_real_provider(
    provider_cls,
    manifest: ResolvedManifest | None,
):
    if manifest is None:
        raise ModelProviderConfigurationError(
            "real provider mode requires a resolved manifest"
        )
    return provider_cls.metadata_only_from_manifest(manifest)


async def resolve_model_definition_for_runtime(
    model_store: ModelStore,
    normalized_model_name: str,
) -> dict[str, Any]:
    model_definition = await model_store.get_model(normalized_model_name)
    if model_definition is None and normalized_model_name == "trellis":
        # Backward compatibility: legacy tasks that still send "trellis"
        # resolve to the current default model in model_definitions.
        model_definition = await model_store.get_default_model()
    if model_definition is None:
        raise ModelProviderConfigurationError(
            f"model definition not found: {normalized_model_name}"
        )
    return model_definition


async def _load_provider_paths_for_runtime(
    model_definition: dict[str, Any],
    config: ServingConfig,
    normalized_model_name: str,
) -> tuple[str, str, dict[str, str]]:
    provider_name = str(model_definition.get("provider_type") or "").strip().lower()
    if not provider_name:
        raise ModelProviderConfigurationError(
            f"model definition is missing provider_type: {normalized_model_name}"
        )

    download_status = (
        str(model_definition.get("download_status") or "done").strip().lower()
    )
    if download_status != "done" and not config.is_mock_provider:
        raise ModelProviderConfigurationError(
            f"model {normalized_model_name} weights are {download_status}; download must complete first"
        )

    model_path = str(model_definition.get("model_path") or "").strip()
    resolved_path = str(model_definition.get("resolved_path") or "").strip()
    if resolved_path:
        resolved_candidate = Path(resolved_path).expanduser()
        if not resolved_candidate.exists():
            raise ModelProviderConfigurationError(
                f"resolved model path does not exist: {resolved_path}. Download weights first."
            )
        provider_model_path = str(resolved_candidate.resolve())
    else:
        # Backward compatibility for legacy rows: resolved_path may be null.
        provider_model_path = model_path

    if not provider_model_path:
        raise ModelProviderConfigurationError(
            f"model definition is missing model_path: {normalized_model_name}"
        )

    model_id = str(model_definition.get("id") or normalized_model_name).strip()
    dep_instance_store = DepInstanceStore(config.database_path)
    model_dep_store = ModelDepRequirementsStore(config.database_path)
    await dep_instance_store.initialize()
    await model_dep_store.initialize()
    try:
        dep_paths = await resolve_dep_paths(
            model_id=model_id,
            dep_instance_store=dep_instance_store,
            model_dep_store=model_dep_store,
        )
    finally:
        await dep_instance_store.close()
        await model_dep_store.close()
    return provider_name, provider_model_path, dep_paths


async def build_model_runtime(
    model_store: ModelStore,
    config: ServingConfig,
    model_name: str,
    device_ids: tuple[str, ...] | None = None,
    disabled_devices: set[str] | None = None,
) -> ModelRuntime:
    normalized_model_name = str(model_name).strip().lower()
    model_definition = await resolve_model_definition_for_runtime(
        model_store,
        normalized_model_name,
    )

    (
        provider_name,
        provider_model_path,
        dep_paths,
    ) = await _load_provider_paths_for_runtime(
        model_definition,
        config,
        normalized_model_name,
    )
    runtime_manifest, provider = await _build_provider_for_runtime(
        model_definition=model_definition,
        provider_name=provider_name,
        config=config,
        provider_model_path=provider_model_path,
        dep_paths=dep_paths,
    )
    resolved_device_ids, scheduler_disabled_devices = _resolve_runtime_devices(
        device_ids, disabled_devices, config
    )
    workers = build_gpu_workers(
        provider=provider,
        provider_mode=config.provider_mode,
        provider_name=provider_name,
        model_path=provider_model_path,
        manifest=runtime_manifest,
        device_ids=resolved_device_ids,
        dep_paths=dep_paths,
        model_name=normalized_model_name,
    )
    return ModelRuntime(
        model_name=normalized_model_name,
        provider=provider,
        workers=workers,
        scheduler=GPUSlotScheduler(
            workers,
            disabled_device_ids=scheduler_disabled_devices,
        ),
    )


def _resolve_runtime_devices(
    device_ids: tuple[str, ...] | None,
    disabled_devices: set[str] | None,
    config: ServingConfig,
) -> tuple[tuple[str, ...], set[str]]:
    resolved_device_ids = (
        tuple(device_ids) if device_ids is not None else resolve_device_ids(config)
    )
    if not resolved_device_ids:
        resolved_device_ids = ("0",)
    resolved_device_id_set = set(resolved_device_ids)
    scheduler_disabled_devices = {
        device_id
        for device_id in (disabled_devices or set())
        if device_id in resolved_device_id_set
    }
    return resolved_device_ids, scheduler_disabled_devices


async def _build_provider_for_runtime(
    *,
    model_definition: dict[str, Any],
    provider_name: str,
    config: ServingConfig,
    provider_model_path: str,
    dep_paths: dict[str, str],
) -> tuple[ResolvedManifest, Any]:
    runtime_manifest = resolve_runtime_manifest(
        model_definition,
        provider_name=provider_name,
        main_path=provider_model_path,
        dep_paths=dep_paths,
    )
    provider = await asyncio.to_thread(
        build_provider,
        provider_name=provider_name,
        provider_mode=config.provider_mode,
        model_path=provider_model_path,
        mock_delay_ms=config.mock_gpu_stage_delay_ms,
        manifest=runtime_manifest,
    )
    return runtime_manifest, provider


def resolve_runtime_manifest(
    model_definition: dict[str, Any],
    *,
    provider_name: str,
    main_path: str,
    dep_paths: dict[str, str],
) -> ResolvedManifest:
    raw_manifest_json = model_definition.get("manifest_json")
    if raw_manifest_json:
        manifest = manifest_from_json(raw_manifest_json)
    else:
        manifest = load_builtin_provider_manifest(provider_name)
    return manifest_with_runtime_paths(
        manifest,
        main_path=main_path,
        dep_paths=dep_paths,
    )
