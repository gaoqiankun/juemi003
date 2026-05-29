from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path

from cubie.model.base import ModelProviderConfigurationError, ProviderDependency
from cubie.model.manifest import (
    ResolvedComponent,
    ResolvedManifest,
    expand_manifest,
    load_manifest,
    manifest_to_json,
)

_PROVIDER_ROOT = Path(__file__).parent
_MAIN_COMPONENT_ID = "main_weights"

_BUILTIN_MANIFEST_PATHS = {
    "trellis2": _PROVIDER_ROOT / "trellis2" / "manifest.yaml",
    "hunyuan3d": _PROVIDER_ROOT / "hunyuan3d" / "manifest.yaml",
    "step1x3d": _PROVIDER_ROOT / "step1x3d" / "manifest.yaml",
}
_MOCK_MANIFEST_PATHS = {
    "trellis2": _PROVIDER_ROOT / "trellis2" / "mock_manifest.yaml",
    "hunyuan3d": _PROVIDER_ROOT / "hunyuan3d" / "mock_manifest.yaml",
    "step1x3d": _PROVIDER_ROOT / "step1x3d" / "mock_manifest.yaml",
}


def builtin_provider_manifest_path(
    provider_type: str,
    *,
    mock: bool = False,
) -> Path | None:
    provider_key = _provider_key(provider_type)
    if mock and provider_key in _MOCK_MANIFEST_PATHS:
        return _MOCK_MANIFEST_PATHS[provider_key]
    return _BUILTIN_MANIFEST_PATHS.get(provider_key)


def load_builtin_provider_manifest(
    provider_type: str,
    *,
    mock: bool = False,
) -> ResolvedManifest:
    path = builtin_provider_manifest_path(provider_type, mock=mock)
    if path is None:
        raise ModelProviderConfigurationError(
            f"provider manifest not found for provider_type={provider_type!r}"
        )
    return load_provider_manifest(path)


def load_provider_manifest(path: str | Path) -> ResolvedManifest:
    manifest_path = Path(path)
    document = load_manifest(manifest_path)
    return expand_manifest(document, working_dir=manifest_path.parent)


def builtin_provider_manifest_json(provider_type: str) -> str:
    return manifest_to_json(load_builtin_provider_manifest(provider_type))


def provider_manifest_json_for_row(row: Mapping[str, object]) -> str | None:
    manifest_id = str(row.get("id") or "").strip().lower()
    path = _BUILTIN_MANIFEST_PATHS.get(manifest_id)
    if path is None:
        return None
    return manifest_to_json(load_provider_manifest(path))


def manifest_component_ids(manifest: ResolvedManifest) -> frozenset[str]:
    return frozenset(component.id for component in manifest.components)


def assert_declared_components_available(
    provider_cls: type,
    manifest: ResolvedManifest,
) -> None:
    missing = sorted(provider_cls.declared_components() - manifest_component_ids(manifest))
    if not missing:
        return
    missing_text = ", ".join(missing)
    raise ModelProviderConfigurationError(
        f"{provider_cls.__name__} manifest {manifest.id!r} is missing declared "
        f"component(s): {missing_text}"
    )


def require_component_local_path(
    manifest: ResolvedManifest,
    component_id: str,
) -> str:
    component = _component_by_id(manifest).get(component_id)
    if component is None:
        raise ModelProviderConfigurationError(
            f"manifest {manifest.id!r} is missing component {component_id!r}"
        )
    local_path = _component_local_path(component)
    if local_path is None:
        raise ModelProviderConfigurationError(
            f"manifest {manifest.id!r} component {component_id!r} has no local_path"
        )
    return local_path


def dependency_local_paths(
    manifest: ResolvedManifest,
    dependencies: list[ProviderDependency],
) -> dict[str, str]:
    components = _component_by_dependency_id(manifest)
    paths: dict[str, str] = {}
    for dependency in dependencies:
        component = components.get(dependency.dep_id)
        if component is None:
            continue
        local_path = _component_local_path(component)
        if local_path is not None:
            paths[dependency.dep_id] = local_path
    return paths


def manifest_with_runtime_paths(
    manifest: ResolvedManifest,
    *,
    main_path: str | None,
    dep_paths: dict[str, str] | None = None,
) -> ResolvedManifest:
    runtime_paths = _runtime_path_map(manifest, main_path, dep_paths or {})
    components = tuple(
        replace(component, local_path=runtime_paths.get(component.id, component.local_path))
        for component in manifest.components
    )
    return replace(manifest, components=components)


def _runtime_path_map(
    manifest: ResolvedManifest,
    main_path: str | None,
    dep_paths: dict[str, str],
) -> dict[str, str]:
    paths: dict[str, str] = {}
    if main_path:
        paths[_MAIN_COMPONENT_ID] = main_path
    for component in manifest.components:
        if component.id in dep_paths:
            paths[component.id] = dep_paths[component.id]
        elif component.source.dep_id in dep_paths:
            paths[component.id] = dep_paths[component.source.dep_id]
        elif component.source.kind == "local" and component.source.path:
            paths.setdefault(component.id, component.source.path)
    return paths


def _component_by_id(manifest: ResolvedManifest) -> dict[str, ResolvedComponent]:
    return {component.id: component for component in manifest.components}


def _component_by_dependency_id(
    manifest: ResolvedManifest,
) -> dict[str, ResolvedComponent]:
    components: dict[str, ResolvedComponent] = {}
    for component in manifest.components:
        components[component.id] = component
        if component.source.dep_id:
            components[component.source.dep_id] = component
    return components


def _component_local_path(component: ResolvedComponent) -> str | None:
    if component.local_path:
        return component.local_path
    if component.source.kind == "local" and component.source.path:
        return component.source.path
    return None


def _provider_key(provider_type: str) -> str:
    return str(provider_type or "").strip().lower()
