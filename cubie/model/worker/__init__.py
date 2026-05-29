from __future__ import annotations

import asyncio
import time
from typing import Any, Awaitable, Callable, Protocol, cast

import structlog

from cubie.model import GenerationResult, StageProgress
from cubie.model.gpu import GPUSlotScheduler, GPUWorkerHandle
from cubie.vram import CancelSignal, VRAMAllocator, WeightAllocation


class _ModelStoreProtocol(Protocol):
    async def get_model(self, model_id: str) -> dict[str, Any] | None:
        ...


class _ModelRuntimeProtocol(Protocol):
    model_name: str
    provider: Any
    workers: list[GPUWorkerHandle]
    scheduler: GPUSlotScheduler
    assigned_device_id: str | None
    weight_vram_mb: int | None


GPUWorkerFactory = Callable[
    ..., _ModelRuntimeProtocol | Awaitable[_ModelRuntimeProtocol]
]


def normalize_model_name(model_id: str) -> str:
    return str(model_id).strip().lower()


def normalize_optional_vram_mb(value: object) -> int | None:
    if value is None:
        return None
    try:
        normalized = int(float(value))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if normalized < 0:
        return None
    return normalized


def resolve_total_vram_mb(model_definition: dict[str, Any]) -> int | None:
    raw_vram_gb = model_definition.get("vram_gb")
    if raw_vram_gb is not None:
        try:
            parsed = float(raw_vram_gb)
        except (TypeError, ValueError):
            parsed = 0.0
        if parsed > 0:
            return int(round(parsed * 1024.0))
    min_vram = normalize_optional_vram_mb(model_definition.get("min_vram_mb"))
    return min_vram


def looks_like_worker_crash(error: BaseException) -> bool:
    message = str(error).lower()
    return (
        "exited unexpectedly" in message
        or "worker process" in message
        and "exit" in message
    )


def maybe_empty_cuda_cache() -> None:
    try:
        import torch  # type: ignore[import-not-found]
    except Exception:
        return
    try:
        if torch.cuda.is_available():
            torch.cuda.empty_cache()
    except Exception:
        return


def _normalize_cuda_device(device_id: object | None) -> object | None:
    if device_id is None:
        return None
    raw_device = str(device_id).strip()
    if not raw_device:
        return None
    if raw_device.isdigit():
        return int(raw_device)
    return raw_device


def _call_cuda_memory_fn(func: Any, device: object | None) -> Any:
    if device is None:
        return func()
    try:
        return func(device)
    except TypeError:
        return func()


def cuda_memory_snapshot(device_id: object | None = None) -> dict[str, object]:
    snapshot: dict[str, object] = {
        "cuda_available": False,
        "cuda_device": str(device_id) if device_id is not None else None,
        "cuda_memory_allocated_bytes": None,
        "cuda_memory_reserved_bytes": None,
        "cuda_mem_free_bytes": None,
        "cuda_mem_total_bytes": None,
    }
    try:
        import torch  # type: ignore[import-not-found]
    except Exception as exc:
        snapshot["cuda_error"] = f"torch_unavailable:{type(exc).__name__}"
        return snapshot

    cuda = getattr(torch, "cuda", None)
    if cuda is None:
        snapshot["cuda_error"] = "torch_cuda_unavailable"
        return snapshot
    try:
        if not cuda.is_available():
            return snapshot
    except Exception as exc:
        snapshot["cuda_error"] = f"cuda_available_error:{type(exc).__name__}"
        return snapshot

    device = _normalize_cuda_device(device_id)
    snapshot["cuda_available"] = True
    snapshot["cuda_device"] = str(device) if device is not None else None
    try:
        snapshot["cuda_memory_allocated_bytes"] = int(
            _call_cuda_memory_fn(cuda.memory_allocated, device)
        )
        snapshot["cuda_memory_reserved_bytes"] = int(
            _call_cuda_memory_fn(cuda.memory_reserved, device)
        )
        free_bytes, total_bytes = _call_cuda_memory_fn(cuda.mem_get_info, device)
        snapshot["cuda_mem_free_bytes"] = int(free_bytes)
        snapshot["cuda_mem_total_bytes"] = int(total_bytes)
    except Exception as exc:
        snapshot["cuda_error"] = f"cuda_memory_error:{type(exc).__name__}"
    return snapshot


def log_cuda_memory_snapshot(
    logger: Any,
    event: str,
    *,
    checkpoint: str,
    model_id: str | None = None,
    device_id: object | None = None,
) -> None:
    logger.info(
        event,
        checkpoint=checkpoint,
        model_id=model_id,
        device_id=str(device_id) if device_id is not None else None,
        **cuda_memory_snapshot(device_id),
    )


class _ModelWorkerSchedulerAdapter:
    def __init__(self, owner: "ModelWorker") -> None:
        self._owner = owner

    @property
    def worker_id(self) -> str:
        return self._owner.worker_id

    @property
    def device_id(self) -> str:
        return self._owner.device_id or ""

    @property
    def startup_weight_mb(self) -> int | None:
        return None

    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        return None

    async def run_batch(
        self,
        prepared_inputs: list[object],
        options: dict,
        progress_cb=None,
        cancel_signal: CancelSignal | None = None,
    ) -> list[GenerationResult]:
        callback = cast(
            Callable[[StageProgress], Awaitable[None] | None] | None, progress_cb
        )
        log_cuda_memory_snapshot(
            self._owner._logger,
            "model_worker.adapter_run_batch.cuda_memory",
            checkpoint="entry",
            model_id=self._owner.model_id,
            device_id=self._owner.device_id,
        )
        try:
            return await self._owner.run_batch(
                batch=prepared_inputs,
                options=options,
                progress_cb=callback,
                cancel_signal=cancel_signal,
            )
        finally:
            log_cuda_memory_snapshot(
                self._owner._logger,
                "model_worker.adapter_run_batch.cuda_memory",
                checkpoint="finally",
                model_id=self._owner.model_id,
                device_id=self._owner.device_id,
            )


# Public types above are imported by submodules during package initialization.
from .inference import InferenceMixin  # noqa: E402
from .lifecycle import LifecycleMixin  # noqa: E402
from .vram_estimate import VRAMEstimateMixin  # noqa: E402

__all__ = (
    "GPUWorkerFactory",
    "ModelWorker",
    "looks_like_worker_crash",
    "cuda_memory_snapshot",
    "log_cuda_memory_snapshot",
    "maybe_empty_cuda_cache",
    "normalize_model_name",
    "normalize_optional_vram_mb",
    "resolve_total_vram_mb",
)


class ModelWorker(LifecycleMixin, InferenceMixin, VRAMEstimateMixin):
    _EVICT_POLL_SECONDS = 0.05

    def __init__(
        self,
        model_id: str,
        allocator: VRAMAllocator,
        gpu_worker_factory: GPUWorkerFactory,
        db_store: _ModelStoreProtocol,
        *,
        mock_provider_mode: bool = False,
    ) -> None:
        self.model_id = normalize_model_name(model_id)
        self._allocator = allocator
        self._gpu_worker_factory = gpu_worker_factory
        self._db_store = db_store
        self._mock_provider_mode = bool(mock_provider_mode)
        self._logger = structlog.get_logger(__name__)
        self._weight_allocated = False
        self._inference_busy_holds = 0
        self._evicting = False
        self.weight_vram_mb = 1
        self.inference_vram_mb = 1
        self._inference_vram_hint_mb: int | None = None
        self._weight_allocation: WeightAllocation | None = None
        self._device_id: str | None = None
        self._gpu_worker: GPUWorkerHandle | None = None
        self._runtime: _ModelRuntimeProtocol | None = None
        self._runtime_adapter = _ModelWorkerSchedulerAdapter(self)
        self._load_lock = asyncio.Lock()
        self._last_used_tick = time.monotonic_ns()

    @property
    def worker_id(self) -> str:
        if self._gpu_worker is not None:
            return str(self._gpu_worker.worker_id)
        return f"model-worker-{self.model_id}"

    @property
    def device_id(self) -> str | None:
        return self._device_id

    @property
    def runtime(self) -> _ModelRuntimeProtocol:
        if self._runtime is None:
            raise RuntimeError(f"model {self.model_id} is not loaded")
        return self._runtime

    @property
    def weight_allocated(self) -> bool:
        return self._weight_allocated

    @property
    def inference_busy(self) -> bool:
        return self._inference_busy_holds > 0

    @property
    def evicting(self) -> bool:
        return self._evicting

    @property
    def last_used_tick(self) -> int:
        return self._last_used_tick
