from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import structlog

if TYPE_CHECKING:
    from cubie.api.server import AppContainer
    from cubie.model.manifest import ResolvedManifest


_logger = structlog.get_logger(__name__)


async def run_model_manifest_download(
    container: AppContainer,
    *,
    model_id: str,
    manifest: ResolvedManifest,
) -> None:
    try:
        await container.weight_manager.download_from_manifest(
            manifest=manifest,
            model_id=model_id,
        )
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        _logger.warning(
            "model.manifest_download_failed",
            model_id=model_id,
            provider_type=manifest.provider_type,
            error=str(exc),
        )
    finally:
        current_task = asyncio.current_task()
        if (
            current_task is not None
            and container.model_download_tasks.get(model_id) is current_task
        ):
            container.model_download_tasks.pop(model_id, None)


async def cancel_model_download_task(
    container: AppContainer,
    model_id: str,
) -> None:
    task = container.model_download_tasks.pop(model_id, None)
    if task is None:
        return
    if not task.done():
        task.cancel()
    await asyncio.gather(task, return_exceptions=True)
