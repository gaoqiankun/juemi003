# ruff: noqa: E402

from __future__ import annotations

import asyncio
import inspect
from typing import Any, cast

import pytest

from cubie.model import GenerationResult, StageProgress
from cubie.model.worker import ModelWorker
from cubie.stage import GPUStage
from cubie.task import PipelineCoordinator, TaskStatus
from cubie.vram import CancelSignal
from tests.inference_lease_test_utils import (
    FakeModelStore,
    FakeRegistry,
    FakeTaskStore,
    LeaseExportStage,
    LeaseGPUStage,
    TrackingVRAMAllocator,
    build_loaded_worker,
    build_sequence,
    model_row,
    runtime_with_worker,
)

_GPU_PROGRESS_STAGES: tuple[tuple[TaskStatus, str], ...] = (
    (TaskStatus.GPU_SS, "ss"),
    (TaskStatus.GPU_SHAPE, "shape"),
    (TaskStatus.GPU_MATERIAL, "material"),
)


class _PipelineTaskStore(FakeTaskStore):
    def __init__(self) -> None:
        super().__init__()
        self.sequences: dict[str, Any] = {}
        self.stage_stats: list[tuple[str, str, float]] = []

    def seed(self, sequence) -> None:
        self.sequences[sequence.task_id] = sequence

    async def update_task(
        self,
        sequence,
        *,
        event: str,
        metadata: dict[str, Any],
    ) -> None:
        await super().update_task(sequence, event=event, metadata=metadata)
        self.sequences[sequence.task_id] = sequence

    async def get_task(self, task_id: str):
        return self.sequences.get(task_id)

    async def update_stage_stats(
        self,
        *,
        model: str,
        stage: str,
        duration_seconds: float,
    ) -> None:
        self.stage_stats.append((model, stage, duration_seconds))


class _CooperativeCancelWorker:
    worker_id = "gpu-0"
    device_id = "0"
    startup_weight_mb = 8_000

    def __init__(self, *, cancel_at: TaskStatus) -> None:
        self.cancel_at = cancel_at
        self.reached_target = asyncio.Event()
        self.run_calls = 0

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
        _ = prepared_inputs
        _ = options
        self.run_calls += 1
        for status, stage_name in _GPU_PROGRESS_STAGES:
            if progress_cb is not None:
                maybe_awaitable = progress_cb(
                    StageProgress(stage_name=stage_name, step=1, total_steps=1)
                )
                if inspect.isawaitable(maybe_awaitable):
                    await maybe_awaitable
            if status != self.cancel_at:
                continue
            self.reached_target.set()
            loop = asyncio.get_running_loop()
            deadline = loop.time() + 3.0
            while loop.time() < deadline:
                if cancel_signal is not None:
                    cancel_signal.raise_if_cancelled()
                await asyncio.sleep(0.01)
            raise AssertionError("cancel signal was not delivered to worker")
        return [GenerationResult(mesh={"ok": True})]

    def consume_latest_inference_peak_mb(self) -> int | None:
        return None


async def _build_cooperative_worker(
    *,
    allocator: TrackingVRAMAllocator,
    cancel_at: TaskStatus,
) -> tuple[ModelWorker, _CooperativeCancelWorker]:
    store = FakeModelStore({"trellis2": model_row("trellis2", 8_000, 1_000)})
    created_workers: list[_CooperativeCancelWorker] = []

    async def factory(model_name: str, *, device_id: str):
        _ = device_id
        worker = _CooperativeCancelWorker(cancel_at=cancel_at)
        created_workers.append(worker)
        return runtime_with_worker(model_name, worker)

    worker = ModelWorker("trellis2", allocator, factory, store)
    await worker.load()
    return worker, created_workers[0]


def test_pipeline_lease_spans_gpu_and_export() -> None:
    async def scenario() -> None:
        allocator = TrackingVRAMAllocator(device_totals_mb={"0": 24_000})
        worker, scripted_worker = await build_loaded_worker(
            allocator=allocator,
            outcomes=[[GenerationResult(mesh={"ok": True})]],
        )
        export_stage = LeaseExportStage(allocator)
        pipeline = PipelineCoordinator(
            task_store=FakeTaskStore(),
            stages=[LeaseGPUStage(worker), export_stage],
            inference_allocator=allocator,
            model_registry=cast(Any, FakeRegistry(worker)),
        )

        result = await pipeline.run_sequence(build_sequence())

        assert result.status == TaskStatus.SUCCEEDED
        assert scripted_worker.run_calls == 1
        assert export_stage.observed_inference_mb
        assert export_stage.observed_inference_mb[0] > 0
        assert allocator.snapshot()["0"]["used_inference_vram_mb"] == 0
        assert worker.inference_busy is False

    asyncio.run(scenario())


def test_pipeline_oom_retry_rebooks_lease_allocation_once() -> None:
    async def scenario() -> None:
        allocator = TrackingVRAMAllocator(device_totals_mb={"0": 24_000})
        worker, scripted_worker = await build_loaded_worker(
            allocator=allocator,
            outcomes=[
                RuntimeError("CUDA out of memory"),
                [GenerationResult(mesh={"ok": True})],
            ],
        )
        export_stage = LeaseExportStage(allocator)
        pipeline = PipelineCoordinator(
            task_store=FakeTaskStore(),
            stages=[LeaseGPUStage(worker), export_stage],
            inference_allocator=allocator,
            model_registry=cast(Any, FakeRegistry(worker)),
        )

        result = await pipeline.run_sequence(build_sequence())

        assert result.status == TaskStatus.SUCCEEDED
        assert scripted_worker.run_calls == 2
        assert len(allocator.requested_inference_ids) == 2
        assert (
            allocator.requested_inference_ids[0] != allocator.requested_inference_ids[1]
        )
        assert allocator.requested_inference_ids[0] in allocator.released_inference_ids
        assert allocator.snapshot()["0"]["used_inference_vram_mb"] == 0

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "running_status",
    [TaskStatus.GPU_SS, TaskStatus.GPU_SHAPE, TaskStatus.GPU_MATERIAL],
)
def test_pipeline_cancel_running_gpu_task_finishes_cancelled_and_releases_lease(
    running_status: TaskStatus,
) -> None:
    async def scenario() -> None:
        allocator = TrackingVRAMAllocator(device_totals_mb={"0": 24_000})
        model_worker, gpu_worker = await _build_cooperative_worker(
            allocator=allocator,
            cancel_at=running_status,
        )
        task_store = _PipelineTaskStore()
        pipeline = PipelineCoordinator(
            task_store=task_store,
            stages=[
                GPUStage(
                    delay_ms=0,
                    model_registry=cast(Any, FakeRegistry(model_worker)),
                    task_store=task_store,
                ),
                LeaseExportStage(allocator),
            ],
            inference_allocator=allocator,
            model_registry=cast(Any, FakeRegistry(model_worker)),
        )
        sequence = build_sequence()
        task_store.seed(sequence)

        run_task = asyncio.create_task(pipeline.run_sequence(sequence))
        await asyncio.wait_for(gpu_worker.reached_target.wait(), timeout=3.0)

        cancel_result = await pipeline.cancel_task(sequence.task_id)
        result = await asyncio.wait_for(run_task, timeout=3.0)

        assert cancel_result.outcome == "cancelling"
        assert result.status == TaskStatus.CANCELLED
        assert result.current_stage == TaskStatus.CANCELLED.value
        assert gpu_worker.run_calls == 1
        assert allocator.snapshot()["0"]["used_inference_vram_mb"] == 0
        assert model_worker.inference_busy is False
        assert sequence.task_id not in pipeline._cancel_signals  # noqa: SLF001

        event_names = [event for _, event, _ in task_store.events]
        assert "oom_retry" not in event_names
        assert "succeeded" not in event_names
        assert event_names[-1] == "cancelled"
        assert task_store.events[-1][2]["status"] == TaskStatus.CANCELLED.value
        assert task_store.events[-1][2]["stage"] == running_status.value

    asyncio.run(scenario())


def test_pipeline_releases_lease_on_export_failure() -> None:
    async def scenario() -> None:
        allocator = TrackingVRAMAllocator(device_totals_mb={"0": 24_000})
        worker, scripted_worker = await build_loaded_worker(
            allocator=allocator,
            outcomes=[[GenerationResult(mesh={"ok": True})]],
        )
        export_stage = LeaseExportStage(allocator, fail=True)
        pipeline = PipelineCoordinator(
            task_store=FakeTaskStore(),
            stages=[LeaseGPUStage(worker), export_stage],
            inference_allocator=allocator,
            model_registry=cast(Any, FakeRegistry(worker)),
        )

        result = await pipeline.run_sequence(build_sequence())

        assert result.status == TaskStatus.FAILED
        assert result.failed_stage == TaskStatus.EXPORTING.value
        assert scripted_worker.run_calls == 1
        assert allocator.snapshot()["0"]["used_inference_vram_mb"] == 0
        assert worker.inference_busy is False

    asyncio.run(scenario())
