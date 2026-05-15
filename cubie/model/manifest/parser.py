from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError
from yaml import YAMLError

from cubie.model.manifest.schema import (
    SUPPORTED_MANIFEST_VERSION,
    ManifestDocument,
    ManifestInheritanceError,
    ManifestPathError,
    ManifestSchemaError,
    ManifestVersionError,
)


def load_manifest(
    path: str | Path,
    *,
    working_dir: str | Path | None = None,
) -> ManifestDocument:
    manifest_path = Path(path)
    root = manifest_path.parent if working_dir is None else Path(working_dir)
    return parse_manifest(
        manifest_path.read_text(encoding="utf-8"),
        working_dir=root,
    )


def parse_manifest(
    raw_manifest: str | Mapping[str, Any],
    *,
    working_dir: str | Path,
) -> ManifestDocument:
    payload = _load_manifest_payload(raw_manifest)
    _validate_manifest_version(payload)
    manifest = _validate_manifest_schema(payload)
    _validate_post_schema_requirements(manifest)
    validate_manifest_targets(manifest, working_dir)
    return manifest


def validate_manifest_targets(
    manifest: ManifestDocument,
    working_dir: str | Path,
) -> None:
    for component in manifest.components or ():
        validate_target_path(component.target, working_dir)


def validate_target_path(target: str, working_dir: str | Path) -> Path:
    raw_target = Path(target)
    if raw_target.is_absolute():
        raise ManifestPathError(f"component target must be relative: {target}")
    if ".." in raw_target.parts:
        raise ManifestPathError(f"component target must not contain '..': {target}")

    root = Path(working_dir).resolve(strict=False)
    resolved = (root / raw_target).resolve(strict=False)
    try:
        resolved.relative_to(root)
    except ValueError as exc:
        raise ManifestPathError(
            f"component target escapes working_dir: {target}",
        ) from exc
    return resolved


def _load_manifest_payload(raw_manifest: str | Mapping[str, Any]) -> Mapping[str, Any]:
    if isinstance(raw_manifest, str):
        try:
            payload = yaml.safe_load(raw_manifest)
        except YAMLError as exc:
            raise ManifestSchemaError("manifest YAML is invalid") from exc
    else:
        payload = raw_manifest

    if not isinstance(payload, Mapping):
        raise ManifestSchemaError("manifest must be a mapping")
    return payload


def _validate_manifest_version(payload: Mapping[str, Any]) -> None:
    if "manifest_version" not in payload:
        raise ManifestVersionError("manifest_version is required")

    version = payload["manifest_version"]
    if isinstance(version, bool) or not isinstance(version, int):
        raise ManifestVersionError("manifest_version must be an integer")
    if version != SUPPORTED_MANIFEST_VERSION:
        raise ManifestVersionError(
            f"unsupported manifest_version {version}; expected {SUPPORTED_MANIFEST_VERSION}",
        )


def _validate_manifest_schema(payload: Mapping[str, Any]) -> ManifestDocument:
    try:
        return ManifestDocument.model_validate(payload)
    except ValidationError as exc:
        raise ManifestSchemaError(str(exc)) from exc


def _validate_post_schema_requirements(manifest: ManifestDocument) -> None:
    if manifest.extends is not None:
        if manifest.extends == manifest.id:
            raise ManifestInheritanceError("manifest cannot extend itself")
        return

    missing_fields: list[str] = []
    if manifest.provider_type is None:
        missing_fields.append("provider_type")
    if not manifest.components:
        missing_fields.append("components")
    if manifest.inference is None:
        missing_fields.append("inference")
    if missing_fields:
        missing = ", ".join(missing_fields)
        raise ManifestSchemaError(f"base manifest missing required field(s): {missing}")
