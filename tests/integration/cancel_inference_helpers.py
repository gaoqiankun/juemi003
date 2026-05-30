from __future__ import annotations

import asyncio
import inspect
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from cubie.artifact import ArtifactStore
from cubie.model import GenerationResult, ModelRegistry, ModelRuntime, StageProgress
from cubie.model.worker import ModelWorker
from cubie.stage import BaseStage, GPUStage, PreprocessStage, StageUpdateHandler
from cubie.task import (
    AsyncGen3DEngine,
    PipelineCoordinator,
    TaskStatus,
    TaskStore,
    TaskType,
)
from cubie.vram import CancelSignal, OperationCancelled
from tests.inference_lease_test_utils import (
    FakeModelStore,
    TrackingVRAMAllocator,
    model_row,
    runtime_with_worker,
)

SAMPLE_IMAGE_DATA_URL = (
    "data:image/png;base64,"
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADUlEQVR42mP8z/C/HwAF/gL+Q6UkWQAAAABJRU5ErkJggg=="
)

GPU_PROGRESS_STAGES: tuple[tuple[TaskStatus, str], ...] = (
    (TaskStatus.GPU_SS, "ss"),
    (TaskStatus.GPU_SHAPE, "shape"),
    (TaskStatus.GPU_MATERIAL, "material"),
)


class UnexpectedExportStage(BaseStage):
    name = "export"

    async def run(
        self,
        sequence,
        on_update: StageUpdateHandler | None = None,
    ):
        _ = on_update
        raise AssertionError(f"export should not run for cancelled task {sequence.task_id}")


class CancelResponsiveGPUWorker:
    worker_id = "gpu-0"
    device_id = "0"
    startup_weight_mb = 8_000

    def __init__(self, *, cancel_at: TaskStatus | None) -> None:
        self.cancel_at = cancel_at
        self.reached_statuses = {
            status: asyncio.Event() for status, _ in GPU_PROGRESS_STAGES
        }
        self.run_calls = 0
        self.cancel_signal_received = False
        self.cancelled_at_status: TaskStatus | None = None
        self._last_inference_peak_mb: int | None = None

    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        return None

    async def run_batch(
        self,
        prepared_inputs: list[object],
        options: dict[str, Any],
        progress_cb=None,
        cancel_signal: CancelSignal | None = None,
    ) -> list[GenerationResult]:
        _ = prepared_inputs
        _ = options
        self.run_calls += 1
        self.cancel_signal_received = cancel_signal is not None
        for status, stage_name in GPU_PROGRESS_STAGES:
            if progress_cb is not None:
                maybe_awaitable = progress_cb(
                    StageProgress(stage_name=stage_name, step=1, total_steps=1)
                )
                if inspect.isawaitable(maybe_awaitable):
                    await maybe_awaitable
            self.reached_statuses[status].set()
            if status == self.cancel_at:
                await self._wait_for_cancel(status, cancel_signal)
        self._last_inference_peak_mb = 1_000
        return [GenerationResult(mesh={"ok": True})]

    async def _wait_for_cancel(
        self,
        status: TaskStatus,
        cancel_signal: CancelSignal | None,
    ) -> None:
        if cancel_signal is None:
            raise AssertionError("cancel_signal was not passed to GPU worker")
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 3.0
        while loop.time() < deadline:
            try:
                cancel_signal.raise_if_cancelled()
            except OperationCancelled:
                self.cancelled_at_status = status
                raise
            await asyncio.sleep(0.01)
        raise AssertionError("cancel_signal was not delivered to GPU worker")

    def consume_latest_inference_peak_mb(self) -> int | None:
        peak_mb = self._last_inference_peak_mb
        self._last_inference_peak_mb = None
        return peak_mb


@dataclass(slots=True)
class EngineHarness:
    task_store: TaskStore
    artifact_store: ArtifactStore
    engine: AsyncGen3DEngine
    allocator: TrackingVRAMAllocator
    gpu_worker: CancelResponsiveGPUWorker


async def build_cancel_engine(
    tmp_path: Path,
    *,
    cancel_at: TaskStatus | None,
    queue_delay_ms: int = 0,
) -> EngineHarness:
    task_store = TaskStore(tmp_path / "cancel-inference.sqlite3")
    artifact_store = ArtifactStore(tmp_path / "artifacts")
    allocator = TrackingVRAMAllocator(device_totals_mb={"0": 24_000})
    gpu_worker = CancelResponsiveGPUWorker(cancel_at=cancel_at)
    model_store = FakeModelStore({"trellis2": model_row("trellis2", 8_000, 1_000)})

    async def gpu_worker_factory(model_name: str, *, device_id: str) -> ModelRuntime:
        _ = device_id
        return runtime_with_worker(model_name, gpu_worker)

    def model_worker_factory(model_name: str, **kwargs: object) -> ModelWorker:
        _ = kwargs
        return ModelWorker(model_name, allocator, gpu_worker_factory, model_store)

    model_registry = ModelRegistry(model_worker_factory)
    gpu_stage = GPUStage(
        delay_ms=queue_delay_ms,
        model_registry=model_registry,
        task_store=task_store,
    )
    pipeline = PipelineCoordinator(
        task_store=task_store,
        stages=[
            PreprocessStage(
                delay_ms=0,
                artifact_store=artifact_store,
                task_store=task_store,
            ),
            gpu_stage,
            UnexpectedExportStage(),
        ],
        inference_allocator=allocator,
        model_registry=model_registry,
        worker_count=1,
    )
    engine = AsyncGen3DEngine(
        task_store=task_store,
        pipeline=pipeline,
        model_registry=model_registry,
        artifact_store=artifact_store,
        parallel_slots=1,
        worker_poll_interval_seconds=0.01,
    )
    return EngineHarness(
        task_store=task_store,
        artifact_store=artifact_store,
        engine=engine,
        allocator=allocator,
        gpu_worker=gpu_worker,
    )


async def start_harness(harness: EngineHarness) -> None:
    await harness.task_store.initialize()
    await harness.artifact_store.initialize()
    await harness.engine.start()


async def stop_harness(harness: EngineHarness) -> None:
    try:
        await harness.engine.stop()
    finally:
        await harness.task_store.close()


async def submit_test_task(engine: AsyncGen3DEngine):
    sequence, created = await engine.submit_task(
        task_type=TaskType.IMAGE_TO_3D,
        image_url=SAMPLE_IMAGE_DATA_URL,
        options={"resolution": 1024},
        model="trellis2",
    )
    assert created is True
    return sequence


async def wait_for_engine_status(
    engine: AsyncGen3DEngine,
    task_id: str,
    status: TaskStatus,
    *,
    timeout_seconds: float = 3.0,
):
    deadline = time.time() + timeout_seconds
    while time.time() < deadline:
        current = await engine.get_task(task_id)
        if current is not None and current.status == status:
            return current
        await asyncio.sleep(0.01)
    raise AssertionError(f"task {task_id} did not reach {status.value} in time")


async def wait_for_cancel_cleanup(
    harness: EngineHarness,
    task_id: str,
    *,
    timeout_seconds: float = 3.0,
):
    deadline = time.time() + timeout_seconds
    while time.time() < deadline:
        current = await harness.engine.get_task(task_id)
        snapshot = harness.allocator.snapshot()["0"]
        cancel_signals = harness.engine._pipeline._cancel_signals  # noqa: SLF001
        if (
            current is not None
            and current.status == TaskStatus.CANCELLED
            and snapshot["used_inference_vram_mb"] == 0
            and snapshot["inference_allocations"] == {}
            and task_id not in cancel_signals
        ):
            return current
        await asyncio.sleep(0.01)
    current = await harness.engine.get_task(task_id)
    snapshot = harness.allocator.snapshot()["0"]
    raise AssertionError(
        f"cancel cleanup did not complete for {task_id}: "
        f"status={None if current is None else current.status.value}, "
        f"snapshot={snapshot}, "
        f"cancel_signals={list(harness.engine._pipeline._cancel_signals)}"  # noqa: SLF001
    )


async def assert_no_oom_retry_or_success(
    task_store: TaskStore,
    task_id: str,
) -> None:
    events = await task_store.list_task_events(task_id)
    event_names = [str(event["event"]) for event in events]
    assert "oom_retry" not in event_names
    assert "succeeded" not in event_names
    assert event_names[-1] == "cancelled"


def assert_inference_ledger_clean(allocator: TrackingVRAMAllocator) -> None:
    snapshot = allocator.snapshot()["0"]
    assert snapshot["used_inference_vram_mb"] == 0
    assert snapshot["inference_allocations"] == {}
