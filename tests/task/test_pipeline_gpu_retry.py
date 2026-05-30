# ruff: noqa: E402

from __future__ import annotations

import asyncio
import inspect
from types import SimpleNamespace
from typing import Any, cast

from prometheus_client.parser import text_string_to_metric_families

from cubie.core.observability.metrics import render_metrics
from cubie.model import (
    BaseModelProvider,
    GenerationResult,
    ModelRegistry,
    ModelRuntime,
    StageProgress,
)
from cubie.model.gpu import GPUSlot, GPUSlotScheduler, GPUWorkerHandle
from cubie.stage import BaseStage, GPUStage, StageUpdateHandler
from cubie.task import PipelineCoordinator, RequestSequence, TaskStatus


class _RetryingWorker:
    worker_id = "worker-0"
    device_id = "0"
    startup_weight_mb = 8_000
    weight_vram_mb = 8_000
    inference_vram_mb = 1_000

    def __init__(
        self, *, calls: list[str] | None = None, always_oom: bool = False
    ) -> None:
        self._calls = calls
        self._always_oom = always_oom
        self.run_calls = 0
        self.begin_calls = 0
        self.end_calls = 0
        self.empty_cache_calls = 0
        self.applied_allocations: list[str] = []
        self.applied_oom_bump_targets: list[int] = []
        self.successful_measurements = 0

    def estimate_inference_mb(self, options: dict[str, Any]) -> int:
        _ = options
        return self.inference_vram_mb

    def begin_task_inference(self) -> None:
        self.begin_calls += 1

    def end_task_inference(self) -> None:
        self.end_calls += 1

    async def apply_inference_allocation(self, allocation) -> None:
        self.applied_allocations.append(str(allocation.device_id))

    def resolve_oom_bump_target_mb(self) -> int:
        return 1_500

    def apply_oom_bump_target_mb(self, target_mb: int) -> None:
        self.applied_oom_bump_targets.append(target_mb)
        self.inference_vram_mb = target_mb
        if self._calls is not None:
            self._calls.append("apply_hint")

    def empty_cuda_cache(self) -> None:
        self.empty_cache_calls += 1

    async def apply_successful_inference_measurement(self) -> None:
        self.successful_measurements += 1

    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        return None

    async def run_batch(
        self,
        prepared_inputs: list[object],
        options: dict[str, Any],
        progress_cb=None,
        cancel_signal=None,
    ) -> list[GenerationResult]:
        _ = prepared_inputs
        _ = options
        _ = cancel_signal
        self.run_calls += 1
        if self.run_calls == 1 or self._always_oom:
            await self._emit(progress_cb, "ss")
            await self._emit(progress_cb, "shape")
            raise RuntimeError("CUDA out of memory during shape")

        await self._emit(progress_cb, "ss")
        await self._emit(progress_cb, "shape")
        await self._emit(progress_cb, "material")
        return [GenerationResult(mesh={"ok": True})]

    async def _emit(self, progress_cb, stage_name: str) -> None:
        if progress_cb is None:
            return
        result = progress_cb(
            StageProgress(stage_name=stage_name, step=1, total_steps=1)
        )
        if inspect.isawaitable(result):
            await result

    def consume_latest_inference_peak_mb(self) -> int | None:
        return None


class _SingleSlotScheduler:
    def __init__(self, worker: _RetryingWorker) -> None:
        self._slot = GPUSlot(
            device_id=worker.device_id, worker=cast(GPUWorkerHandle, worker)
        )
        self.acquire_calls = 0
        self.release_calls: list[str] = []

    async def acquire(
        self,
        *,
        batch_size: int = 1,
        options: dict[str, Any] | None = None,
    ) -> GPUSlot:
        _ = batch_size
        _ = options
        self.acquire_calls += 1
        if self.acquire_calls > 1:
            raise AssertionError("retry must not acquire a second GPU slot")
        return self._slot

    async def release(self, device_id: str) -> None:
        self.release_calls.append(device_id)

    def slot_count(self) -> int:
        return 1


class _Registry:
    def __init__(self, *, worker: _RetryingWorker, runtime: ModelRuntime) -> None:
        self._worker = worker
        self._runtime = runtime

    def get_worker(self, model_name: str):
        if model_name == self._runtime.model_name:
            return self._worker
        return None

    def get_runtime(self, model_name: str) -> ModelRuntime:
        if model_name != self._runtime.model_name:
            raise RuntimeError(f"unknown model: {model_name}")
        return self._runtime

    def ready_models(self) -> tuple[str, ...]:
        return (self._runtime.model_name,)


class _TaskStore:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []
        self.stage_stats: list[tuple[str, str, float]] = []

    async def update_task(
        self,
        sequence: RequestSequence,
        *,
        event: str,
        metadata: dict[str, Any],
    ) -> None:
        _ = sequence
        self.events.append((event, dict(metadata)))

    async def get_task(self, task_id: str):
        _ = task_id
        return None

    async def update_stage_stats(
        self, *, model: str, stage: str, duration_seconds: float
    ) -> None:
        self.stage_stats.append((model, stage, duration_seconds))


class _Lease:
    def __init__(self, *, calls: list[str] | None = None) -> None:
        self._calls = calls
        self.allocation = SimpleNamespace(
            device_id="0", inference_allocation_id="inf-1"
        )
        self.bump_calls: list[int] = []
        self.entered = False
        self.exited = False

    async def __aenter__(self):
        self.entered = True
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        _ = exc_type
        _ = exc
        _ = tb
        self.exited = True

    async def bump_and_retry_once(self, new_estimate_mb: int) -> None:
        if self._calls is not None:
            self._calls.append("bump")
        self.bump_calls.append(new_estimate_mb)
        self.allocation = SimpleNamespace(
            device_id="0", inference_allocation_id="inf-2"
        )


class _Allocator:
    def __init__(
        self,
        lease: _Lease,
        *,
        calls: list[str] | None = None,
        evicted: list[str] | None = None,
    ) -> None:
        self._lease = lease
        self._calls = calls
        self._evicted = list(evicted or [])
        self.evict_calls: list[tuple[str, str]] = []

    def reserve_for_task(
        self,
        *,
        model_id: str,
        estimate_mb: int,
        weight_mb: int,
        cancel_signal=None,
    ) -> _Lease:
        _ = model_id
        _ = estimate_mb
        _ = weight_mb
        _ = cancel_signal
        return self._lease

    async def evict_idle_peers_on(
        self,
        *,
        device_id: str,
        requester_model_id: str,
    ) -> list[str]:
        if self._calls is not None:
            self._calls.append("evict")
        self.evict_calls.append((device_id, requester_model_id))
        return list(self._evicted)


class _ExportStage(BaseStage):
    name = "export"

    async def run(
        self,
        sequence: RequestSequence,
        on_update: StageUpdateHandler | None = None,
    ) -> RequestSequence:
        sequence.transition_to(
            TaskStatus.EXPORTING, current_stage=TaskStatus.EXPORTING.value
        )
        await self._emit_update(sequence, on_update)
        sequence.transition_to(
            TaskStatus.SUCCEEDED, current_stage=TaskStatus.EXPORTING.value
        )
        await self._emit_update(
            sequence,
            on_update,
            event="succeeded",
            metadata={
                "status": sequence.status.value,
                "stage": TaskStatus.EXPORTING.value,
            },
        )
        return sequence


def _build_sequence() -> RequestSequence:
    sequence = RequestSequence.new_task(
        model="trellis2",
        input_url="https://example.com/demo.png",
        options={},
    )
    sequence.transition_to(TaskStatus.PREPROCESSING)
    sequence.prepared_input = {"image_url": sequence.input_url}
    return sequence


def _metric_value(
    payload: str,
    sample_name: str,
    labels: dict[str, str],
) -> float:
    for family in text_string_to_metric_families(payload):
        for sample in family.samples:
            if sample.name == sample_name and dict(sample.labels) == labels:
                return float(sample.value)
    return 0.0


def test_gpu_stage_oom_retry_state_machine() -> None:
    async def scenario() -> None:
        calls: list[str] = []
        worker = _RetryingWorker(calls=calls)
        scheduler = _SingleSlotScheduler(worker)
        runtime = ModelRuntime(
            model_name="trellis2",
            provider=cast(BaseModelProvider, object()),
            workers=[cast(GPUWorkerHandle, worker)],
            scheduler=cast(GPUSlotScheduler, scheduler),
            assigned_device_id="0",
        )
        registry = _Registry(worker=worker, runtime=runtime)
        task_store = _TaskStore()
        lease = _Lease(calls=calls)
        allocator = _Allocator(lease, calls=calls, evicted=["hunyuan3d"])
        pipeline = PipelineCoordinator(
            task_store=task_store,
            stages=[
                GPUStage(
                    delay_ms=0,
                    model_registry=cast(ModelRegistry, registry),
                    task_store=task_store,
                ),
                _ExportStage(),
            ],
            inference_allocator=cast(Any, allocator),
            model_registry=cast(ModelRegistry, registry),
        )

        result = await pipeline.run_sequence(_build_sequence())

        assert result.status == TaskStatus.SUCCEEDED
        assert worker.run_calls == 2
        assert worker.begin_calls == 1
        assert worker.end_calls == 1
        assert worker.empty_cache_calls == 2
        assert worker.applied_oom_bump_targets == [1_500]
        assert worker.successful_measurements == 1
        assert lease.entered is True
        assert lease.exited is True
        assert lease.bump_calls == [1_500]
        assert allocator.evict_calls == [("0", "trellis2")]
        assert calls == ["evict", "apply_hint", "bump"]
        assert scheduler.acquire_calls == 1
        assert scheduler.release_calls == ["0"]

        events = [(event, metadata["status"]) for event, metadata in task_store.events]
        assert events == [
            ("status_changed", TaskStatus.GPU_QUEUED.value),
            ("status_changed", TaskStatus.GPU_SS.value),
            ("status_changed", TaskStatus.GPU_SHAPE.value),
            ("oom_retry", TaskStatus.GPU_SHAPE.value),
            ("status_changed", TaskStatus.GPU_MATERIAL.value),
            ("status_changed", TaskStatus.EXPORTING.value),
            ("succeeded", TaskStatus.SUCCEEDED.value),
        ]
        assert [stage for _, stage, _ in task_store.stage_stats] == [
            TaskStatus.GPU_SS.value,
            TaskStatus.GPU_SHAPE.value,
            TaskStatus.GPU_MATERIAL.value,
        ]

    asyncio.run(scenario())


def test_gpu_stage_oom_retry_no_peer_metric_then_success() -> None:
    async def scenario() -> None:
        before = _metric_value(
            render_metrics(ready=True),
            "cubie_oom_retry_total",
            {"outcome": "no_peer"},
        )
        worker = _RetryingWorker()
        scheduler = _SingleSlotScheduler(worker)
        runtime = ModelRuntime(
            model_name="trellis2",
            provider=cast(BaseModelProvider, object()),
            workers=[cast(GPUWorkerHandle, worker)],
            scheduler=cast(GPUSlotScheduler, scheduler),
            assigned_device_id="0",
        )
        registry = _Registry(worker=worker, runtime=runtime)
        task_store = _TaskStore()
        lease = _Lease()
        pipeline = PipelineCoordinator(
            task_store=task_store,
            stages=[
                GPUStage(
                    delay_ms=0,
                    model_registry=cast(ModelRegistry, registry),
                    task_store=task_store,
                ),
                _ExportStage(),
            ],
            inference_allocator=cast(Any, _Allocator(lease, evicted=[])),
            model_registry=cast(ModelRegistry, registry),
        )

        result = await pipeline.run_sequence(_build_sequence())

        after = _metric_value(
            render_metrics(ready=True),
            "cubie_oom_retry_total",
            {"outcome": "no_peer"},
        )
        assert result.status == TaskStatus.SUCCEEDED
        assert after == before + 1.0

    asyncio.run(scenario())


def test_gpu_stage_oom_retry_second_oom_metric_fail() -> None:
    async def scenario() -> None:
        before = _metric_value(
            render_metrics(ready=True),
            "cubie_oom_retry_total",
            {"outcome": "fail"},
        )
        worker = _RetryingWorker(always_oom=True)
        scheduler = _SingleSlotScheduler(worker)
        runtime = ModelRuntime(
            model_name="trellis2",
            provider=cast(BaseModelProvider, object()),
            workers=[cast(GPUWorkerHandle, worker)],
            scheduler=cast(GPUSlotScheduler, scheduler),
            assigned_device_id="0",
        )
        registry = _Registry(worker=worker, runtime=runtime)
        task_store = _TaskStore()
        lease = _Lease()
        pipeline = PipelineCoordinator(
            task_store=task_store,
            stages=[
                GPUStage(
                    delay_ms=0,
                    model_registry=cast(ModelRegistry, registry),
                    task_store=task_store,
                ),
                _ExportStage(),
            ],
            inference_allocator=cast(Any, _Allocator(lease, evicted=["hunyuan3d"])),
            model_registry=cast(ModelRegistry, registry),
        )

        result = await pipeline.run_sequence(_build_sequence())

        after = _metric_value(
            render_metrics(ready=True),
            "cubie_oom_retry_total",
            {"outcome": "fail"},
        )
        assert result.status == TaskStatus.FAILED
        assert worker.run_calls == 2
        assert after == before + 1.0
        assert lease.exited is True

    asyncio.run(scenario())
