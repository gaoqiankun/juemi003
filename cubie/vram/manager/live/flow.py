from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from cubie.vram.cancel import CancelSignal
from cubie.vram.manager.cuda_backend import CudaBackend
from cubie.vram.manager.scheduler import AcquireResult, ResidentManager
from cubie.vram.manager.types import ResidencyState, normalize_model_id

from .catalog import LiveProviderDemandCalculator
from .providers import LiveScaledProviderBase
from .telemetry import (
    LiveLogger,
    acquire_snapshot,
    flush_cuda,
    log_snapshot,
    reset_peak_memory,
)
from .tracing_backend import TracingCudaBackend


class LiveFlowHarness:
    def __init__(
        self,
        *,
        log_dir: Path,
        device_id: str = "0",
        reserved_mb: int = 0,
        backend_sleep_seconds: float = 0.0,
    ) -> None:
        self.log_dir = log_dir
        self.device_id = device_id
        self.reserved_mb = reserved_mb
        self.backend_sleep_seconds = backend_sleep_seconds
        self.logger = LiveLogger(log_dir)
        self.calculator = LiveProviderDemandCalculator()
        self.backend: TracingCudaBackend | None = None
        self.manager: ResidentManager | None = None
        self.output_dir = log_dir / "live-real-outputs"
        self.output_dir.mkdir(parents=True, exist_ok=True)

    def new_manager(
        self, label: str, *, backend_sleep_seconds: float | None = None
    ) -> None:
        self.cleanup()
        flush_cuda()
        self.backend = TracingCudaBackend(
            CudaBackend(device_ids=(self.device_id,)),
            sleep_seconds=self.backend_sleep_seconds
            if backend_sleep_seconds is None
            else backend_sleep_seconds,
        )
        self.manager = ResidentManager(
            self.backend,
            self.calculator,
            model_factory=self.calculator,
            reserved_mb=self.reserved_mb,
        )
        log_snapshot(self.logger, f"{label}.manager_ready", self.manager, self.backend)

    def run_task(
        self,
        model_id: str,
        options: dict[str, Any],
        label: str,
        *,
        cancel_signal: CancelSignal | None = None,
        progress_cb: object | None = None,
        images: list[object] | None = None,
    ) -> AcquireResult:
        result = self.acquire(model_id, options, f"{label}.acquire")
        if not result.accepted:
            return result
        provider = self.provider(model_id)
        try:
            reset_peak_memory()
            results = asyncio.run(
                provider.run_batch(
                    images or [object()],
                    dict(options),
                    progress_cb=progress_cb,
                    cancel_signal=cancel_signal,
                )
            )
            log_snapshot(
                self.logger,
                f"{label}.after_run_batch_before_export",
                self.manager,
                self.backend,
                stage_stats=provider.last_run_stats,
                mesh_is_cuda=getattr(results[0].mesh, "is_cuda", None),
            )
            provider.export_glb(
                results[0],
                self.output_dir / f"{label.replace('.', '-')}.glb",
                dict(options),
            )
            log_snapshot(
                self.logger,
                f"{label}.after_export_before_release",
                self.manager,
                self.backend,
                mesh_is_cuda=getattr(results[0].mesh, "is_cuda", None),
            )
            return result
        except BaseException:
            release_mesh = getattr(provider, "release_export_mesh", None)
            if callable(release_mesh):
                release_mesh()
            raise
        finally:
            self.release(model_id, f"{label}.release")

    def acquire(
        self, model_id: str, options: dict[str, Any], label: str
    ) -> AcquireResult:
        manager = self.require_manager()
        backend = self.require_backend()
        self.logger.event("worker.claim_next_task", task=label, model_id=model_id)
        result = manager.acquire(model_id, options)
        snapshot = acquire_snapshot(result)
        snapshot.pop("probes", None)
        log_snapshot(
            self.logger,
            "worker.load_model_for_task_and_reserve_for_task",
            manager,
            backend,
            task=label,
            options=options,
            **snapshot,
        )
        return result

    def release(self, model_id: str, label: str) -> None:
        manager = self.require_manager()
        backend = self.require_backend()
        released = manager.release(model_id)
        log_snapshot(
            self.logger,
            "lease.release_inference",
            manager,
            backend,
            task=label,
            model_id=model_id,
            released=released,
        )

    def provider(self, model_id: str) -> LiveScaledProviderBase:
        manager = self.require_manager()
        return manager._models[normalize_model_id(model_id)]  # noqa: SLF001

    def evict_oldest_idle_peer(self, requester_model_id: str) -> str | None:
        manager = self.require_manager()
        backend = self.require_backend()
        requester = normalize_model_id(requester_model_id)
        idle = [
            residency
            for residency in manager.residencies
            if residency.state is ResidencyState.RESIDENT_IDLE
            and residency.model_id != requester
        ]
        if not idle:
            return None
        idle.sort(key=lambda residency: (residency.last_used_tick, residency.model_id))
        peer = idle[0]
        backend.release_weight(peer.model_id)
        with manager._lock:  # noqa: SLF001
            manager._residencies = [  # noqa: SLF001
                item for item in manager._residencies if item.model_id != peer.model_id  # noqa: SLF001
            ]
            manager.refresh_probes()
        return peer.model_id

    def cleanup(self) -> None:
        if self.manager is None or self.backend is None:
            return
        for model_id in list(self.manager.active_model_ids):
            self.manager.release(model_id)
        for provider in list(self.manager._models.values()):  # noqa: SLF001
            release_mesh = getattr(provider, "release_export_mesh", None)
            if callable(release_mesh):
                release_mesh()
        for model_id in list(self.backend.loaded_weights):
            self.backend.release_weight(model_id)
        with self.manager._lock:  # noqa: SLF001
            self.manager._residencies = []  # noqa: SLF001
            self.manager._active = {}  # noqa: SLF001
            self.manager._models = {}  # noqa: SLF001
            self.manager.refresh_probes()
        flush_cuda()

    def require_manager(self) -> ResidentManager:
        if self.manager is None:
            raise RuntimeError("live manager has not been initialized")
        return self.manager

    def require_backend(self) -> TracingCudaBackend:
        if self.backend is None:
            raise RuntimeError("live backend has not been initialized")
        return self.backend


def looks_like_oom(exc: BaseException) -> bool:
    return "out of memory" in str(exc).lower() or exc.__class__.__name__.endswith(
        "OutOfMemoryError"
    )
