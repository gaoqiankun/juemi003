from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING, Any

from fastapi import HTTPException

from cubie.model import friendly_model_error_message
from cubie.model.errors import ModelProviderConfigurationError
from cubie.model.fetcher import FetchError
from cubie.model.manifest import (
    ManifestDocument,
    ManifestError,
    ManifestInheritanceError,
    ManifestSchemaError,
    ResolvedComponent,
    ResolvedManifest,
    expand_manifest,
    manifest_from_json,
    manifest_to_json,
    parse_manifest,
)
from cubie.model.providers.manifest import (
    assert_declared_components_available,
    builtin_provider_manifest_json,
)
from cubie.model.store.normalize import utcnow_iso
from cubie.model.weight import get_provider_class

from .downloads import (
    cancel_model_download_task,
    run_model_manifest_download,
)

if TYPE_CHECKING:
    from cubie.api.server import AppContainer
    from cubie.model.store import ModelStore


async def handle_get_provider_manifest(
    provider_type: str,
) -> dict[str, Any]:
    provider_cls = get_provider_class(provider_type)
    if provider_cls is None:
        raise HTTPException(status_code=404, detail="provider not found")
    try:
        return json.loads(builtin_provider_manifest_json(provider_type))
    except (ModelProviderConfigurationError, ValueError) as exc:
        raise HTTPException(status_code=404, detail="provider manifest not found") from exc


async def handle_create_model_from_manifest(
    container: AppContainer,
    *,
    payload: Mapping[str, Any],
) -> dict:
    try:
        manifest = await resolve_uploaded_manifest(container, payload)
        validate_provider_contract(container, manifest)
        model = await create_manifest_model_row(container, manifest)
    except HTTPException:
        raise
    except ManifestError as exc:
        raise HTTPException(
            status_code=422,
            detail=friendly_model_error_message(exc),
        ) from exc
    except FetchError as exc:
        raise HTTPException(
            status_code=422,
            detail=friendly_model_error_message(exc),
        ) from exc
    except ModelProviderConfigurationError as exc:
        raise HTTPException(
            status_code=422,
            detail=friendly_model_error_message(exc),
        ) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    await start_manifest_download(container, manifest)
    refreshed_model = await container.model_store.get_model(manifest.id)
    return refreshed_model or model


async def resolve_uploaded_manifest(
    container: AppContainer,
    payload: Mapping[str, Any],
) -> ResolvedManifest:
    working_dir = container.config.model_cache_dir
    document = parse_manifest_payload(payload, working_dir=working_dir)
    parents = await load_parent_documents(container, document, working_dir=working_dir)
    return expand_manifest(document, parents, working_dir=working_dir)


def parse_manifest_payload(
    payload: Mapping[str, Any],
    *,
    working_dir: str | Path,
) -> ManifestDocument:
    raw_format = str(payload.get("format") or "yaml").strip().lower()
    if raw_format not in {"yaml", "json"}:
        raise ManifestSchemaError("format must be one of: yaml, json")
    if "content" not in payload:
        raise ManifestSchemaError("content is required")

    content = payload["content"]
    if raw_format == "json":
        content = parse_json_content(content)
    return parse_manifest(content, working_dir=working_dir)


def parse_json_content(content: object) -> Mapping[str, Any]:
    if isinstance(content, Mapping):
        return content
    if isinstance(content, str):
        try:
            payload = json.loads(content)
        except json.JSONDecodeError as exc:
            raise ManifestSchemaError("manifest JSON is invalid") from exc
        if isinstance(payload, Mapping):
            return payload
    raise ManifestSchemaError("json content must be an object or JSON object string")


async def load_parent_documents(
    container: AppContainer,
    document: ManifestDocument,
    *,
    working_dir: str | Path,
) -> dict[str, ManifestDocument] | None:
    if document.extends is None:
        return None
    parent_row = await container.model_store.get_model(document.extends)
    if parent_row is None:
        raise ManifestInheritanceError(f"parent manifest not found: {document.extends}")
    parent_document = parent_document_from_row(parent_row, working_dir=working_dir)
    if parent_document.extends is not None:
        raise ManifestInheritanceError(
            f"parent manifest {parent_document.id!r} must not declare extends",
        )
    return {parent_document.id: parent_document}


def parent_document_from_row(
    row: Mapping[str, Any],
    *,
    working_dir: str | Path,
) -> ManifestDocument:
    raw_manifest_json = row.get("manifest_json")
    if raw_manifest_json is None:
        raise ManifestInheritanceError(f"parent manifest not found: {row.get('id')}")
    payload = json_mapping_from_text(raw_manifest_json)
    if payload.get("extends") is not None:
        return parse_manifest(payload, working_dir=working_dir)
    try:
        return parse_manifest(
            strip_runtime_component_fields(payload),
            working_dir=working_dir,
        )
    except ManifestError:
        resolved = manifest_from_json(raw_manifest_json)
        return parse_manifest(
            payload_from_resolved_manifest(resolved),
            working_dir=working_dir,
        )


def json_mapping_from_text(value: object) -> Mapping[str, Any]:
    try:
        payload = json.loads(str(value))
    except json.JSONDecodeError as exc:
        raise ManifestSchemaError("parent manifest_json is not valid JSON") from exc
    if not isinstance(payload, Mapping):
        raise ManifestSchemaError("parent manifest_json must decode to an object")
    return payload


def strip_runtime_component_fields(payload: Mapping[str, Any]) -> dict[str, Any]:
    result = dict(payload)
    components = result.get("components")
    if isinstance(components, list):
        result["components"] = [
            {key: value for key, value in dict(component).items() if key != "local_path"}
            if isinstance(component, Mapping)
            else component
            for component in components
        ]
    return result


def payload_from_resolved_manifest(manifest: ResolvedManifest) -> dict[str, Any]:
    payload = asdict(manifest)
    payload["components"] = [
        {key: value for key, value in component.items() if key != "local_path"}
        for component in payload["components"]
    ]
    return payload


def validate_provider_contract(
    container: AppContainer,
    manifest: ResolvedManifest,
) -> None:
    provider_cls = get_provider_class(manifest.provider_type)
    if provider_cls is None:
        raise HTTPException(status_code=404, detail="provider not found")
    assert_declared_components_available(provider_cls, manifest)
    container.weight_manager.validate_manifest_sources(manifest)


async def create_manifest_model_row(
    container: AppContainer,
    manifest: ResolvedManifest,
) -> dict:
    main_component = require_main_component(manifest)
    model_path = model_path_from_component(main_component) or manifest.id
    try:
        model = await container.model_store.create_model(
            id=manifest.id,
            provider_type=manifest.provider_type,
            display_name=manifest.display_name or manifest.id,
            model_path=model_path,
            download_status="downloading",
            download_progress=0,
            download_speed_bps=0,
            resolved_path=None,
            min_vram_mb=manifest.inference.vram_mb or 24000,
            vram_gb=vram_gb_from_manifest(manifest),
            config=None,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    await persist_model_manifest_json(
        container.model_store,
        manifest.id,
        manifest_to_json(manifest),
    )
    refreshed = await container.model_store.get_model(manifest.id)
    return refreshed or model


def require_main_component(manifest: ResolvedManifest) -> ResolvedComponent:
    for component in manifest.components:
        if component.id == "main_weights":
            return component
    raise ManifestSchemaError("manifest is missing main_weights component")


def model_path_from_component(component: ResolvedComponent) -> str | None:
    source = component.source
    if source.kind in {"hf_repo", "hf_files", "github_release"}:
        return source.repo
    if source.kind in {"url", "git"}:
        return source.url
    if source.kind == "local":
        return source.path
    if source.kind == "dep_ref":
        return source.dep_id
    return None


def vram_gb_from_manifest(manifest: ResolvedManifest) -> float | None:
    if manifest.inference.vram_mb is None:
        return None
    return round(manifest.inference.vram_mb / 1024.0, 3)


async def persist_model_manifest_json(
    model_store: ModelStore,
    model_id: str,
    manifest_json: str,
) -> None:
    db = model_store.require_db()
    async with model_store._lock:
        async with db.execute(
            """
            UPDATE model_definitions
            SET manifest_json = ?, updated_at = ?
            WHERE id = ?
            """,
            (manifest_json, utcnow_iso(), model_id),
        ) as cursor:
            was_updated = cursor.rowcount > 0
        if not was_updated:
            await db.rollback()
            raise ValueError(f"model not found: {model_id}")
        await db.commit()


async def start_manifest_download(
    container: AppContainer,
    manifest: ResolvedManifest,
) -> None:
    existing_task = container.model_download_tasks.get(manifest.id)
    if existing_task is not None and not existing_task.done():
        await cancel_model_download_task(container, manifest.id)
    container.model_download_tasks[manifest.id] = asyncio.create_task(
        run_model_manifest_download(
            container,
            model_id=manifest.id,
            manifest=manifest,
        ),
        name=f"model-manifest-download-{manifest.id}",
    )
