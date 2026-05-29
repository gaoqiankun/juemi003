# ruff: noqa: E402

from __future__ import annotations

import asyncio
import json
import os
import sys
import types
from pathlib import Path
from typing import Any, cast

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from cubie.model import BaseModelProvider, GenerationResult, ModelRuntime
from cubie.model.gpu import GPUSlotScheduler, GPUWorkerHandle
from cubie.model.providers.step1x3d.provider import Step1X3DProvider
from cubie.model.worker import ModelWorker
from cubie.task import PipelineCoordinator, TaskStatus
from tests.inference_lease_test_utils import (
    FakeModelStore,
    FakeRegistry,
    FakeTaskStore,
    LeaseExportStage,
    LeaseGPUStage,
    TrackingVRAMAllocator,
    build_sequence,
    model_row,
)


class _FakeOutOfMemoryError(RuntimeError):
    pass


class _FakeCuda:
    OutOfMemoryError = _FakeOutOfMemoryError

    def __init__(self) -> None:
        self._snapshots = [
            (100, 120, 900, 1000),
            (130, 160, 870, 1000),
            (130, 160, 870, 1000),
            (80, 120, 920, 1000),
            (85, 125, 915, 1000),
            (90, 130, 910, 1000),
            (95, 135, 905, 1000),
        ]
        self._cursor = 0
        self._current = self._snapshots[0]
        self.empty_cache_calls = 0

    def is_available(self) -> bool:
        return True

    def empty_cache(self) -> None:
        self.empty_cache_calls += 1

    def memory_allocated(self, device: object | None = None) -> int:
        _ = device
        if self._cursor < len(self._snapshots):
            self._current = self._snapshots[self._cursor]
            self._cursor += 1
        return self._current[0]

    def memory_reserved(self, device: object | None = None) -> int:
        _ = device
        return self._current[1]

    def mem_get_info(self, device: object | None = None) -> tuple[int, int]:
        _ = device
        return self._current[2], self._current[3]


class _ListLogger:
    def __init__(self) -> None:
        self.records: list[tuple[str, str, dict[str, object]]] = []

    def info(self, event: str, **fields: object) -> None:
        self.records.append(("info", event, dict(fields)))

    def warning(self, event: str, **fields: object) -> None:
        self.records.append(("warning", event, dict(fields)))

    def exception(self, event: str, **fields: object) -> None:
        self.records.append(("exception", event, dict(fields)))


class _FakeGeometryOutput:
    mesh = [{"mesh": True}]


class _FakeGeometryPipeline:
    def __call__(self, image: object, **kwargs: object) -> _FakeGeometryOutput:
        _ = image
        _ = kwargs
        return _FakeGeometryOutput()


class _Step1ProviderGPUWorker:
    def __init__(self, *, worker_id: str, device_id: str) -> None:
        self.worker_id = worker_id
        self.device_id = device_id
        self.startup_weight_mb = 8_000
        self.provider = Step1X3DProvider(
            geometry_pipeline=_FakeGeometryPipeline(),
            texture_pipeline=None,
            model_path="fake-step1x3d",
        )
        self.run_calls = 0
        self.start_calls = 0
        self.stop_calls = 0
        self._last_inference_peak_mb: int | None = None

    async def start(self) -> None:
        self.start_calls += 1

    async def stop(self) -> None:
        self.stop_calls += 1

    async def run_batch(
        self,
        prepared_inputs: list[object],
        options: dict[str, Any],
        progress_cb=None,
        cancel_signal=None,
    ) -> list[GenerationResult]:
        self.run_calls += 1
        try:
            results = await self.provider.run_batch(
                prepared_inputs,
                options,
                progress_cb,
                cancel_signal=cancel_signal,
            )
        except Exception:
            os.environ.pop("CUBIE_FAKE_OOM", None)
            raise
        self._last_inference_peak_mb = 1_000
        return results

    def consume_latest_inference_peak_mb(self) -> int | None:
        peak_mb = self._last_inference_peak_mb
        self._last_inference_peak_mb = None
        return peak_mb


def _runtime_with_worker(model_name: str, worker: _Step1ProviderGPUWorker) -> ModelRuntime:
    return ModelRuntime(
        model_name=model_name,
        provider=cast(BaseModelProvider, worker.provider),
        workers=[cast(GPUWorkerHandle, worker)],
        scheduler=GPUSlotScheduler([cast(GPUWorkerHandle, worker)]),
        assigned_device_id=worker.device_id,
    )


def _install_fake_torch(fake_cuda: _FakeCuda) -> types.ModuleType:
    fake_torch = types.ModuleType("torch")
    fake_torch.cuda = fake_cuda
    sys.modules["torch"] = fake_torch
    return fake_torch


async def _run_repro() -> tuple[
    _ListLogger,
    _ListLogger,
    _Step1ProviderGPUWorker,
    ModelWorker,
    _Step1ProviderGPUWorker,
    TaskStatus,
]:
    allocator = TrackingVRAMAllocator(device_totals_mb={"0": 24_000})
    store = FakeModelStore(
        {
            "step1x3d": model_row("step1x3d", 8_000, 1_000),
            "trellis2": model_row("trellis2", 8_000, 1_000),
        }
    )
    created_workers: dict[str, _Step1ProviderGPUWorker] = {}

    async def factory(model_name: str, *, device_id: str) -> ModelRuntime:
        gpu_worker = _Step1ProviderGPUWorker(
            worker_id=f"gpu-{device_id}",
            device_id=device_id,
        )
        created_workers[model_name] = gpu_worker
        return _runtime_with_worker(model_name, gpu_worker)

    peer_worker = ModelWorker("trellis2", allocator, factory, store)
    await peer_worker.load()
    worker = ModelWorker("step1x3d", allocator, factory, store)
    await worker.load()
    worker_logger = _ListLogger()
    pipeline_logger = _ListLogger()
    worker._logger = worker_logger
    export_stage = LeaseExportStage(allocator)
    pipeline = PipelineCoordinator(
        task_store=FakeTaskStore(),
        stages=[LeaseGPUStage(worker), export_stage],
        inference_allocator=allocator,
        model_registry=cast(Any, FakeRegistry(worker)),
    )
    pipeline._logger = pipeline_logger

    result = await pipeline.run_sequence(build_sequence("step1x3d"))

    return (
        pipeline_logger,
        worker_logger,
        created_workers["step1x3d"],
        peer_worker,
        created_workers["trellis2"],
        result.status,
    )


def run_repro_once() -> dict[str, object]:
    fake_cuda = _FakeCuda()
    old_torch = sys.modules.get("torch")
    had_torch = "torch" in sys.modules
    old_fake_oom = os.environ.get("CUBIE_FAKE_OOM")
    _install_fake_torch(fake_cuda)
    os.environ["CUBIE_FAKE_OOM"] = "shape"
    try:
        (
            pipeline_logger,
            worker_logger,
            gpu_worker,
            peer_worker,
            peer_gpu_worker,
            status,
        ) = asyncio.run(_run_repro())
    finally:
        if had_torch:
            sys.modules["torch"] = old_torch
        else:
            sys.modules.pop("torch", None)
        if old_fake_oom is None:
            os.environ.pop("CUBIE_FAKE_OOM", None)
        else:
            os.environ["CUBIE_FAKE_OOM"] = old_fake_oom

    oom_records = [
        fields
        for _, event, fields in pipeline_logger.records
        if event == "oom_retry.cuda_memory"
    ]
    worker_records = [
        fields
        for _, event, fields in worker_logger.records
        if event == "model_worker.run_batch.cuda_memory"
    ]
    evicted_peer_records = [
        fields
        for _, event, fields in pipeline_logger.records
        if event == "oom_retry.evicted_peers"
    ]
    return {
        "status": status.value,
        "gpu_worker_run_calls": gpu_worker.run_calls,
        "empty_cache_calls": fake_cuda.empty_cache_calls,
        "peer_weight_allocated": peer_worker.weight_allocated,
        "peer_gpu_worker_stop_calls": peer_gpu_worker.stop_calls,
        "evicted_peer_records": evicted_peer_records,
        "oom_retry_checkpoints": oom_records,
        "worker_run_batch_checkpoints": worker_records,
    }


def test_step1x3d_fake_oom_repro_collects_retry_memory_data() -> None:
    data = run_repro_once()
    oom_records = cast(list[dict[str, object]], data["oom_retry_checkpoints"])
    worker_records = cast(list[dict[str, object]], data["worker_run_batch_checkpoints"])

    assert data["status"] == TaskStatus.SUCCEEDED.value
    assert data["gpu_worker_run_calls"] == 2
    assert data["empty_cache_calls"] >= 1
    assert data["peer_weight_allocated"] is False
    assert data["peer_gpu_worker_stop_calls"] == 1
    assert data["evicted_peer_records"] == [
        {"evicted": ["trellis2"], "requester": "step1x3d"}
    ]
    assert [record["checkpoint"] for record in oom_records] == [
        "caught",
        "after_empty_cache",
        "before_retry",
    ]
    assert [record["cuda_mem_free_bytes"] for record in oom_records] == [870, 920, 915]
    assert [record["cuda_memory_allocated_bytes"] for record in oom_records] == [
        130,
        80,
        85,
    ]
    assert [fields["checkpoint"] for fields in worker_records] == [
        "entry",
        "finally",
        "entry",
        "finally",
    ]


if __name__ == "__main__":
    print(json.dumps(run_repro_once(), indent=2, sort_keys=True))
