from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from cubie.model.manifest.parser import validate_target_path
from cubie.model.manifest.schema import (
    DependencyManifest,
    InferenceHintsSchema,
    ManifestComponent,
    ManifestDocument,
    ManifestInheritanceError,
    ManifestSchemaError,
    ManifestSource,
)
from cubie.model.manifest.types import (
    InferenceHints,
    ResolvedComponent,
    ResolvedDependency,
    ResolvedManifest,
    ResolvedSource,
)

_INHERITED_TOP_LEVEL_FIELDS = (
    "provider_type",
    "display_name",
    "version",
    "description",
    "default_enabled",
    "default_default",
    "inference",
    "dependencies",
)


def expand_manifest(
    manifest: ManifestDocument,
    parents: Mapping[str, ManifestDocument] | None = None,
    *,
    working_dir: str | Path | None = None,
) -> ResolvedManifest:
    if manifest.extends is None:
        components = tuple(manifest.components or ())
        _validate_components_in_working_dir(components, working_dir)
        return _build_resolved_manifest(manifest, components)

    parent_manifest = _find_parent_manifest(manifest, parents)
    if parent_manifest.extends is not None:
        raise ManifestInheritanceError(
            f"parent manifest {parent_manifest.id!r} must not declare extends",
        )

    components = _merge_components(
        parent_manifest.components or (),
        manifest.components or (),
    )
    _validate_components_in_working_dir(components, working_dir)
    inherited_values = _inherit_top_level_values(parent_manifest, manifest)
    return _build_resolved_manifest(manifest, components, inherited_values)


def _find_parent_manifest(
    manifest: ManifestDocument,
    parents: Mapping[str, ManifestDocument] | None,
) -> ManifestDocument:
    if parents is None or manifest.extends not in parents:
        raise ManifestInheritanceError(f"parent manifest not found: {manifest.extends}")
    return parents[manifest.extends]


def _merge_components(
    parent_components: tuple[ManifestComponent, ...],
    child_components: tuple[ManifestComponent, ...],
) -> tuple[ManifestComponent, ...]:
    merged: dict[str, ManifestComponent] = {
        component.id: component for component in parent_components
    }
    for component in child_components:
        merged[component.id] = component
    return tuple(merged.values())


def _inherit_top_level_values(
    parent: ManifestDocument,
    child: ManifestDocument,
) -> dict[str, Any]:
    inherited: dict[str, Any] = {}
    for field_name in _INHERITED_TOP_LEVEL_FIELDS:
        if field_name in child.model_fields_set:
            inherited[field_name] = getattr(child, field_name)
        else:
            inherited[field_name] = getattr(parent, field_name)
    return inherited


def _validate_components_in_working_dir(
    components: tuple[ManifestComponent, ...],
    working_dir: str | Path | None,
) -> None:
    if working_dir is None:
        return
    for component in components:
        validate_target_path(component.target, working_dir)


def _build_resolved_manifest(
    manifest: ManifestDocument,
    components: tuple[ManifestComponent, ...],
    inherited_values: Mapping[str, Any] | None = None,
) -> ResolvedManifest:
    values = _resolved_values(manifest, inherited_values)
    provider_type = _require_value(values["provider_type"], "provider_type")
    inference = _require_value(values["inference"], "inference")

    if not components:
        raise ManifestSchemaError("resolved manifest must contain at least one component")

    return ResolvedManifest(
        manifest_version=manifest.manifest_version,
        id=manifest.id,
        provider_type=provider_type,
        display_name=values["display_name"],
        version=values["version"],
        description=values["description"],
        default_enabled=values["default_enabled"],
        default_default=values["default_default"],
        components=tuple(_component_to_resolved(component) for component in components),
        inference=_inference_to_resolved(inference),
        dependencies=tuple(
            _dependency_to_resolved(dependency)
            for dependency in values["dependencies"]
        ),
    )


def _resolved_values(
    manifest: ManifestDocument,
    inherited_values: Mapping[str, Any] | None,
) -> dict[str, Any]:
    if inherited_values is not None:
        return dict(inherited_values)
    return {
        "provider_type": manifest.provider_type,
        "display_name": manifest.display_name,
        "version": manifest.version,
        "description": manifest.description,
        "default_enabled": manifest.default_enabled,
        "default_default": manifest.default_default,
        "inference": manifest.inference,
        "dependencies": manifest.dependencies,
    }


def _require_value(value: Any, field_name: str) -> Any:
    if value is None:
        raise ManifestSchemaError(f"resolved manifest missing required field: {field_name}")
    return value


def _component_to_resolved(component: ManifestComponent) -> ResolvedComponent:
    return ResolvedComponent(
        id=component.id,
        source=_source_to_resolved(component.source),
        target=component.target,
        extract=component.extract,
        optional=component.optional,
    )


def _source_to_resolved(source: ManifestSource) -> ResolvedSource:
    return ResolvedSource(
        kind=source.kind,
        repo=source.repo,
        revision=source.revision,
        paths=source.paths,
        url=source.url,
        sha256=source.sha256,
        dep_id=source.dep_id,
        path=source.path,
        tag=source.tag,
        asset=source.asset,
    )


def _inference_to_resolved(inference: InferenceHintsSchema) -> InferenceHints:
    return InferenceHints(
        vram_mb=inference.vram_mb,
        weight_vram_mb=inference.weight_vram_mb,
        inference_vram_mb=inference.inference_vram_mb,
    )


def _dependency_to_resolved(dependency: DependencyManifest) -> ResolvedDependency:
    return ResolvedDependency(dep_id=dependency.dep_id, role=dependency.role)
