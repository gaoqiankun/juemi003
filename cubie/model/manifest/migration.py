from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import asdict, replace
from typing import Any

from cubie.model.manifest.types import (
    InferenceHints,
    ResolvedComponent,
    ResolvedDependency,
    ResolvedManifest,
    ResolvedSource,
)

_DEFAULT_WEIGHT_RATIO = 0.75
_MAIN_COMPONENT_ID = "main_weights"
_MAIN_COMPONENT_TARGET = "weights/"
_INFERENCE_FIELDS = frozenset(
    {"vram_mb", "weight_vram_mb", "inference_vram_mb"},
)


def legacy_model_row_to_manifest_json(row: Mapping[str, Any]) -> str:
    return manifest_to_json(legacy_model_row_to_manifest(row))


def legacy_model_row_to_manifest(row: Mapping[str, Any]) -> ResolvedManifest:
    return ResolvedManifest(
        manifest_version=1,
        id=_required_text(row.get("id"), "id"),
        provider_type=_required_text(row.get("provider_type"), "provider_type"),
        display_name=_optional_text(row.get("display_name")),
        version=None,
        description=None,
        default_enabled=_bool_value(row.get("is_enabled"), default=True),
        default_default=_bool_value(row.get("is_default"), default=False),
        components=(_legacy_main_component(row),),
        inference=_legacy_inference_hints(row),
        dependencies=(),
    )


def manifest_to_json(manifest: ResolvedManifest) -> str:
    return json.dumps(
        asdict(manifest),
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
    )


def manifest_from_json(raw_manifest_json: object) -> ResolvedManifest:
    if raw_manifest_json is None:
        raise ValueError("manifest_json is required")
    try:
        payload = json.loads(str(raw_manifest_json))
    except json.JSONDecodeError as exc:
        raise ValueError("manifest_json is not valid JSON") from exc
    if not isinstance(payload, Mapping):
        raise ValueError("manifest_json must decode to an object")
    return manifest_from_mapping(payload)


def manifest_from_mapping(payload: Mapping[str, Any]) -> ResolvedManifest:
    return ResolvedManifest(
        manifest_version=1,
        id=_required_text(payload.get("id"), "id"),
        provider_type=_required_text(payload.get("provider_type"), "provider_type"),
        display_name=_optional_text(payload.get("display_name")),
        version=_optional_text(payload.get("version")),
        description=_optional_text(payload.get("description")),
        default_enabled=_bool_value(payload.get("default_enabled"), default=True),
        default_default=_bool_value(payload.get("default_default"), default=False),
        components=_components_from_payload(payload.get("components")),
        inference=_inference_from_payload(payload.get("inference")),
        dependencies=_dependencies_from_payload(payload.get("dependencies")),
    )


def resolve_manifest_inference(model_definition: Mapping[str, Any]) -> InferenceHints:
    raw_manifest_json = _optional_text(model_definition.get("manifest_json"))
    if raw_manifest_json is None:
        return legacy_model_row_to_manifest(model_definition).inference
    return manifest_from_json(raw_manifest_json).inference


def update_manifest_inference_hint(
    raw_manifest_json: object,
    field_name: str,
    value: object,
) -> str:
    normalized_field = str(field_name).strip()
    if normalized_field not in _INFERENCE_FIELDS:
        raise ValueError(f"unsupported inference hint field: {field_name}")
    manifest = manifest_from_json(raw_manifest_json)
    next_inference = replace(
        manifest.inference,
        **{normalized_field: _optional_int(value)},
    )
    return manifest_to_json(replace(manifest, inference=next_inference))


def _legacy_main_component(row: Mapping[str, Any]) -> ResolvedComponent:
    return ResolvedComponent(
        id=_MAIN_COMPONENT_ID,
        source=_legacy_source(row),
        target=_MAIN_COMPONENT_TARGET,
        extract=False,
        optional=False,
    )


def _legacy_source(row: Mapping[str, Any]) -> ResolvedSource:
    source = str(row.get("weight_source") or "huggingface").strip().lower()
    model_path = _required_text(row.get("model_path"), "model_path")
    if source == "local":
        return ResolvedSource(kind="local", path=model_path)
    if source == "url":
        return ResolvedSource(kind="url", url=model_path)
    return ResolvedSource(kind="hf_repo", repo=model_path)


def _legacy_inference_hints(row: Mapping[str, Any]) -> InferenceHints:
    total_vram_mb = _legacy_total_vram_mb(row)
    weight_vram_mb = _legacy_weight_vram_mb(row, total_vram_mb)
    inference_vram_mb = _legacy_inference_vram_mb(
        row,
        total_vram_mb,
        weight_vram_mb,
    )
    return InferenceHints(
        vram_mb=total_vram_mb,
        weight_vram_mb=weight_vram_mb,
        inference_vram_mb=inference_vram_mb,
    )


def _legacy_total_vram_mb(row: Mapping[str, Any]) -> int | None:
    min_vram_mb = _optional_int(row.get("min_vram_mb"))
    if min_vram_mb is not None and min_vram_mb > 0:
        return min_vram_mb
    vram_gb = _optional_float(row.get("vram_gb"))
    if vram_gb is not None and vram_gb > 0:
        return int(round(vram_gb * 1024.0))
    return None


def _legacy_weight_vram_mb(
    row: Mapping[str, Any],
    total_vram_mb: int | None,
) -> int:
    explicit_weight = _optional_int(row.get("weight_vram_mb"))
    if explicit_weight is not None:
        return explicit_weight
    if total_vram_mb is None:
        return 0
    return int(round(total_vram_mb * _DEFAULT_WEIGHT_RATIO))


def _legacy_inference_vram_mb(
    row: Mapping[str, Any],
    total_vram_mb: int | None,
    weight_vram_mb: int,
) -> int:
    explicit_inference = _optional_int(row.get("inference_vram_mb"))
    if explicit_inference is not None:
        return explicit_inference
    total = total_vram_mb or 0
    return max(total - weight_vram_mb, 1)


def _components_from_payload(value: object) -> tuple[ResolvedComponent, ...]:
    if not isinstance(value, list):
        raise ValueError("manifest components must be a list")
    return tuple(_component_from_payload(item) for item in value)


def _component_from_payload(value: object) -> ResolvedComponent:
    if not isinstance(value, Mapping):
        raise ValueError("manifest component must be an object")
    return ResolvedComponent(
        id=_required_text(value.get("id"), "component.id"),
        source=_source_from_payload(value.get("source")),
        target=_required_text(value.get("target"), "component.target"),
        extract=bool(value.get("extract", False)),
        optional=bool(value.get("optional", False)),
        local_path=_optional_text(value.get("local_path")),
    )


def _source_from_payload(value: object) -> ResolvedSource:
    if not isinstance(value, Mapping):
        raise ValueError("manifest component source must be an object")
    paths = value.get("paths")
    return ResolvedSource(
        kind=str(value.get("kind") or "hf_repo"),  # type: ignore[arg-type]
        repo=_optional_text(value.get("repo")),
        revision=_optional_text(value.get("revision")),
        paths=tuple(str(item) for item in paths) if isinstance(paths, list) else None,
        url=_optional_text(value.get("url")),
        sha256=_optional_text(value.get("sha256")),
        dep_id=_optional_text(value.get("dep_id")),
        path=_optional_text(value.get("path")),
        tag=_optional_text(value.get("tag")),
        asset=_optional_text(value.get("asset")),
    )


def _inference_from_payload(value: object) -> InferenceHints:
    if not isinstance(value, Mapping):
        raise ValueError("manifest inference must be an object")
    return InferenceHints(
        vram_mb=_optional_int(value.get("vram_mb")),
        weight_vram_mb=_optional_int(value.get("weight_vram_mb")),
        inference_vram_mb=_optional_int(value.get("inference_vram_mb")),
    )


def _dependencies_from_payload(value: object) -> tuple[ResolvedDependency, ...]:
    if value is None:
        return ()
    if not isinstance(value, list):
        raise ValueError("manifest dependencies must be a list")
    return tuple(_dependency_from_payload(item) for item in value)


def _dependency_from_payload(value: object) -> ResolvedDependency:
    if not isinstance(value, Mapping):
        raise ValueError("manifest dependency must be an object")
    return ResolvedDependency(
        dep_id=_required_text(value.get("dep_id"), "dependency.dep_id"),
        role=_required_text(value.get("role"), "dependency.role"),
    )


def _required_text(value: object, field_name: str) -> str:
    normalized = _optional_text(value)
    if normalized is None:
        raise ValueError(f"{field_name} is required")
    return normalized


def _optional_text(value: object) -> str | None:
    if value is None:
        return None
    normalized = str(value).strip()
    return normalized or None


def _optional_int(value: object) -> int | None:
    if value is None:
        return None
    try:
        normalized = int(float(value))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return normalized if normalized >= 0 else None


def _optional_float(value: object) -> float | None:
    if value is None:
        return None
    try:
        normalized = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return normalized if normalized > 0 else None


def _bool_value(value: object, *, default: bool) -> bool:
    if value is None:
        return default
    return bool(value)
