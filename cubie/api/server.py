from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING

import httpx
from fastapi import FastAPI, HTTPException, Request, status

from cubie.api.app_components import build_app_components
from cubie.api.app_lifecycle import close_app_container, initialize_app_container
from cubie.api.dev_proxy import (
    forward_dev_proxy_request,
    rewrite_legacy_api_path,
    should_proxy_dev_request,
)
from cubie.api.preflight import run_real_mode_preflight  # noqa: F401
from cubie.api.routers import include_api_routers
from cubie.artifact import ArtifactStore
from cubie.core import ServingConfig
from cubie.model import ModelStore, build_model_runtime
from cubie.stage import PreviewRendererServiceProtocol
from cubie.vram import (
    clamp_inference_estimate_mb,  # noqa: F401 — re-exported for tests
)

if TYPE_CHECKING:
    from cubie.auth import ApiKeyStore
    from cubie.core import TokenRateLimiter
    from cubie.model import (
        DepInstanceStore,
        ModelDepRequirementsStore,
        ModelRegistry,
        ModelScheduler,
        WeightManager,
    )
    from cubie.settings.store import SettingsStore
    from cubie.task import AsyncGen3DEngine, PipelineCoordinator, TaskStore
    from cubie.vram import VRAMAllocator


@dataclass(slots=True)
class AppContainer:
    config: ServingConfig
    all_device_ids: tuple[str, ...]
    disabled_devices: set[str]
    task_store: TaskStore
    api_key_store: ApiKeyStore
    rate_limiter: TokenRateLimiter
    artifact_store: ArtifactStore
    preview_renderer_service: PreviewRendererServiceProtocol
    model_registry: ModelRegistry
    pipeline: PipelineCoordinator
    engine: AsyncGen3DEngine
    model_store: ModelStore
    dep_instance_store: DepInstanceStore
    model_dep_requirements_store: ModelDepRequirementsStore
    settings_store: SettingsStore
    vram_allocator: VRAMAllocator
    model_scheduler: ModelScheduler
    weight_manager: WeightManager
    model_download_tasks: dict[str, asyncio.Task[None]]


def create_app(
    config: ServingConfig | None = None,
    webhook_sender=None,
    preview_renderer_service: PreviewRendererServiceProtocol | None = None,
) -> FastAPI:
    config = config or ServingConfig()
    container = AppContainer(
        **build_app_components(
            config=config,
            webhook_sender=webhook_sender,
            preview_renderer_service=preview_renderer_service,
            runtime_builder=build_model_runtime,
        )
    )
    proxy_client: httpx.AsyncClient | None = None

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        nonlocal proxy_client
        app.state.container = container
        await initialize_app_container(container)
        if config.dev_proxy_target is not None:
            proxy_client = httpx.AsyncClient(
                follow_redirects=False,
                timeout=httpx.Timeout(connect=10.0, read=None, write=30.0, pool=30.0),
            )
        await container.engine.start()
        yield
        await container.engine.stop()
        await container.preview_renderer_service.stop()
        if proxy_client is not None:
            await proxy_client.aclose()
        await close_app_container(container)

    app = FastAPI(title=config.service_name, lifespan=lifespan)

    @app.middleware("http")
    async def maybe_proxy_dev_requests(request: Request, call_next):
        rewrite_legacy_api_path(request.scope)
        if not should_proxy_dev_request(request, config):
            return await call_next(request)
        if proxy_client is None:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="dev proxy client is not ready",
            )
        return await forward_dev_proxy_request(
            request=request,
            proxy_client=proxy_client,
            proxy_target=config.dev_proxy_target,
        )

    include_api_routers(app, container)

    return app
