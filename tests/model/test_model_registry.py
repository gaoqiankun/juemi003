# ruff: noqa: E402

from __future__ import annotations

import asyncio
import time
from typing import cast

import pytest

from cubie.model import (
    BaseModelProvider,
    GenerationResult,
    ModelRegistry,
    ModelRegistryLoadError,
    ModelRuntime,
)
from cubie.model.gpu import GPUSlotScheduler, GPUWorkerHandle
from cubie.model.manifest import legacy_model_row_to_manifest_json
from cubie.vram import VRAMAllocator


class FakeGPUWorker:
    def __init__(self, device_id: str = "0") -> None:
        self.device_id = device_id
        self.worker_id = f"gpu-worker-{device_id}"
        self.start_calls = 0
        self.stop_calls = 0

    @property
    def startup_weight_mb(self) -> int | None:
        return None

    async def start(self) -> None:
        self.start_calls += 1

    async def stop(self) -> None:
        self.stop_calls += 1

    async def run_batch(
        self,
        prepared_inputs: list[object],
        options: dict,
        progress_cb=None,
        cancel_signal=None,
    ) -> list[GenerationResult]:
        _ = prepared_inputs
        _ = options
        _ = progress_cb
        _ = cancel_signal
        return []


class BlockingStopWorker(FakeGPUWorker):
    def __init__(self, device_id: str = "0") -> None:
        super().__init__(device_id)
        self.stop_started = asyncio.Event()
        self.allow_stop = asyncio.Event()

    async def stop(self) -> None:
        self.stop_calls += 1
        self.stop_started.set()
        await self.allow_stop.wait()


class ExternallyEvictedWorker:
    def __init__(self) -> None:
        self.evict_calls = 0
        self.weight_allocated = True

    async def evict(self) -> None:
        self.evict_calls += 1
        self.weight_allocated = False


def _build_runtime(model_name: str, worker: FakeGPUWorker) -> ModelRuntime:
    return ModelRuntime(
        model_name=model_name,
        provider=cast(BaseModelProvider, object()),
        workers=[cast(GPUWorkerHandle, worker)],
        scheduler=GPUSlotScheduler([cast(GPUWorkerHandle, worker)]),
        assigned_device_id=worker.device_id,
    )


def _model_row(model_id: str, weight_mb: int, inference_mb: int) -> dict[str, object]:
    return {
        "id": model_id,
        "manifest_json": legacy_model_row_to_manifest_json(
            {
                "id": model_id,
                "provider_type": "trellis2",
                "display_name": model_id,
                "model_path": "owner/repo",
                "weight_source": "huggingface",
                "min_vram_mb": weight_mb + inference_mb,
                "weight_vram_mb": weight_mb,
                "inference_vram_mb": inference_mb,
            }
        ),
    }


async def wait_until(predicate, *, timeout_seconds: float = 1.0) -> None:
    deadline = time.time() + timeout_seconds
    while time.time() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition was not met before timeout")


def test_model_registry_retry_after_error() -> None:
    async def scenario() -> None:
        attempts = 0

        def runtime_loader(model_name: str) -> ModelRuntime:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise RuntimeError("simulated load failure")
            return _build_runtime(model_name, FakeGPUWorker("0"))

        registry = ModelRegistry(runtime_loader)
        registry.load("trellis2")
        await wait_until(lambda: registry.get_state("trellis2") == "error")

        registry.load("trellis2")
        runtime = await registry.wait_ready("trellis2")
        assert runtime.model_name == "trellis2"
        assert registry.get_state("trellis2") == "ready"
        assert attempts == 2
        await registry.close()

    asyncio.run(scenario())


def test_model_registry_unload() -> None:
    async def scenario() -> None:
        worker = FakeGPUWorker("0")

        def runtime_loader(model_name: str) -> ModelRuntime:
            return _build_runtime(model_name, worker)

        registry = ModelRegistry(runtime_loader)
        registry.load("trellis2")
        await registry.wait_ready("trellis2")
        assert registry.get_state("trellis2") == "ready"

        await registry.unload("trellis2")
        assert registry.get_state("trellis2") == "not_loaded"
        assert registry.get_error("trellis2") is None
        assert worker.stop_calls == 1
        with pytest.raises(RuntimeError):
            registry.get_runtime("trellis2")
        await registry.close()

    asyncio.run(scenario())


def test_unload_sets_intermediate_state() -> None:
    async def scenario() -> None:
        worker = BlockingStopWorker()

        def runtime_loader(model_name: str) -> ModelRuntime:
            return _build_runtime(model_name, worker)

        registry = ModelRegistry(runtime_loader)
        registry.load("trellis2")
        await registry.wait_ready("trellis2")

        unload_task = asyncio.create_task(registry.unload("trellis2"))
        await asyncio.wait_for(worker.stop_started.wait(), timeout=0.5)
        assert registry.get_state("trellis2") == "unloading"

        worker.allow_stop.set()
        await asyncio.wait_for(unload_task, timeout=0.5)
        assert registry.get_state("trellis2") == "not_loaded"

    asyncio.run(scenario())


def test_wait_ready_waits_for_scheduler_to_load() -> None:
    async def scenario() -> None:
        load_started = asyncio.Event()
        allow_finish = asyncio.Event()

        async def runtime_loader(model_name: str) -> ModelRuntime:
            load_started.set()
            await allow_finish.wait()
            return _build_runtime(model_name, FakeGPUWorker("0"))

        registry = ModelRegistry(runtime_loader)
        wait_task = asyncio.create_task(registry.wait_ready("trellis2", timeout_seconds=1.0))
        await asyncio.sleep(0.05)
        assert not wait_task.done()
        assert registry.get_state("trellis2") == "not_loaded"

        registry.load("trellis2")
        await asyncio.wait_for(load_started.wait(), timeout=0.5)
        assert registry.get_state("trellis2") == "loading"

        allow_finish.set()
        runtime = await asyncio.wait_for(wait_task, timeout=0.5)
        assert runtime.model_name == "trellis2"
        assert registry.get_state("trellis2") == "ready"
        await registry.close()

    asyncio.run(scenario())


def test_wait_ready_recovers_after_external_eviction() -> None:
    async def scenario() -> None:
        attempts = 0

        def runtime_loader(model_name: str) -> ModelRuntime:
            nonlocal attempts
            attempts += 1
            return _build_runtime(model_name, FakeGPUWorker(str(attempts)))

        registry = ModelRegistry(runtime_loader)
        registry.load("trellis2")
        first_runtime = await registry.wait_ready("trellis2")

        entry = registry._entries["trellis2"]
        assert entry.worker is not None
        entry.worker._loaded = False

        second_runtime = await asyncio.wait_for(
            registry.wait_ready("trellis2", timeout_seconds=1.0),
            timeout=1.0,
        )

        assert second_runtime is not first_runtime
        assert second_runtime.assigned_device_id == "2"
        assert registry.get_state("trellis2") == "ready"
        assert attempts == 2
        await registry.close()

    asyncio.run(scenario())


def test_evict_worker_notifies_registry() -> None:
    async def scenario() -> None:
        unloaded_events: list[str] = []

        def runtime_loader(model_name: str) -> ModelRuntime:
            return _build_runtime(model_name, FakeGPUWorker("0"))

        allocator = VRAMAllocator(device_totals_mb={"0": 24_000})
        registry = ModelRegistry(runtime_loader)
        allocator.add_eviction_listener(registry.on_external_eviction)
        registry.add_model_unloaded_listener(unloaded_events.append)
        registry.load("trellis2")
        await registry.wait_ready("trellis2")
        old_event = registry._entries["trellis2"].event

        candidate_worker = ExternallyEvictedWorker()
        evicted = await allocator.evict_worker(
            device_id="0",
            requester_model_name="hunyuan3d",
            candidate_model_name="trellis2",
            candidate_worker=candidate_worker,
        )

        entry = registry._entries["trellis2"]
        assert evicted is True
        assert candidate_worker.evict_calls == 1
        assert registry.get_state("trellis2") == "not_loaded"
        assert entry.worker is None
        assert entry.event is not old_event
        assert unloaded_events == ["trellis2"]
        await registry.close()

    asyncio.run(scenario())


def test_model_registry_reload_replaces_runtime() -> None:
    async def scenario() -> None:
        call_index = 0

        def runtime_loader(model_name: str) -> ModelRuntime:
            nonlocal call_index
            device_id = str(call_index)
            call_index += 1
            return _build_runtime(model_name, FakeGPUWorker(device_id))

        registry = ModelRegistry(runtime_loader)
        registry.load("trellis2")
        first_runtime = await registry.wait_ready("trellis2")

        second_runtime = await registry.reload("trellis2", exclude_device_ids=("0",))

        assert first_runtime is not second_runtime
        assert registry.get_state("trellis2") == "ready"
        await registry.close()

    asyncio.run(scenario())


def test_model_registry_wait_ready_surfaces_error_state() -> None:
    async def scenario() -> None:
        def runtime_loader(_model_name: str) -> ModelRuntime:
            raise RuntimeError("boom")

        registry = ModelRegistry(runtime_loader)
        registry.load("trellis2")

        with pytest.raises(ModelRegistryLoadError):
            await registry.wait_ready("trellis2")
        assert registry.get_state("trellis2") == "error"

    asyncio.run(scenario())


def test_model_registry_normalize_name_keeps_empty_string() -> None:
    assert ModelRegistry.normalize_name("") == ""


def test_model_registry_does_not_expose_weight_measurement_listener() -> None:
    registry = ModelRegistry(
        lambda model_name: _build_runtime(model_name, FakeGPUWorker("0"))
    )
    listener_name = "add_" + "weight_measured_listener"

    assert not hasattr(registry, listener_name)
