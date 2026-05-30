# ruff: noqa: E402

from __future__ import annotations

import asyncio

import pytest

from cubie.vram import CancelSignal, OperationCancelled, VRAMAllocator, WeightAllocation


class _SlowEvictWorker:
    def __init__(
        self,
        *,
        allocator: VRAMAllocator,
        model_id: str,
        weight_allocation: WeightAllocation,
    ) -> None:
        self._allocator = allocator
        self._model_id = model_id
        self._weight_allocation = weight_allocation
        self.device_id = weight_allocation.device_id
        self.weight_allocated = True
        self.inference_busy = False
        self.evicting = False
        self.last_used_tick = 0
        self.evict_calls = 0
        self.evict_started = asyncio.Event()
        self.allow_evict = asyncio.Event()
        self.evict_finished = asyncio.Event()

    async def evict(self) -> None:
        self.evict_calls += 1
        self.evicting = True
        self.evict_started.set()
        await self.allow_evict.wait()
        self.weight_allocated = False
        self._allocator.release_weight(self._weight_allocation.allocation_id)
        self._allocator.unregister_worker(self._model_id)
        self.evicting = False
        self.evict_finished.set()


def test_request_inference_cancel_during_wait_raises_and_releases_lock() -> None:
    async def scenario() -> None:
        allocator = VRAMAllocator(device_totals_mb={"0": 24_000})
        allocator._INFERENCE_WAIT_SECONDS = 0.01
        allocator._MIGRATION_WAIT_SECONDS = 1.0
        weight = await allocator.request_weight("model-a", 10_000)
        signal = CancelSignal()

        task = asyncio.create_task(
            allocator.request_inference(
                model_id="model-a",
                device_id=weight.device_id,
                inference_mb=20_000,
                weight_mb=10_000,
                cancel_signal=signal,
            )
        )
        await asyncio.sleep(allocator._INFERENCE_WAIT_SECONDS / 2)

        loop = asyncio.get_running_loop()
        cancelled_at = loop.time()
        signal.cancel()

        with pytest.raises(OperationCancelled):
            await asyncio.wait_for(task, timeout=0.25)

        assert loop.time() - cancelled_at <= allocator._INFERENCE_WAIT_SECONDS + 0.1
        snapshot = allocator.snapshot()["0"]
        assert snapshot["used_inference_vram_mb"] == 0
        assert snapshot["inference_allocations"] == {}

        follow_up = await asyncio.wait_for(
            allocator.request_weight("lock-check", 1_000),
            timeout=0.25,
        )
        assert follow_up.device_id == "0"

    asyncio.run(scenario())


def test_request_inference_cancel_during_evict_waits_for_evict_then_cleans_booking() -> None:
    async def scenario() -> None:
        allocator = VRAMAllocator(device_totals_mb={"0": 12_000})
        allocator._INFERENCE_WAIT_SECONDS = 0.01
        allocator._MIGRATION_WAIT_SECONDS = 1.0
        requester_weight = await allocator.request_weight("requester", 6_000)
        victim_weight = await allocator.request_weight("victim", 4_000)
        victim_worker = _SlowEvictWorker(
            allocator=allocator,
            model_id="victim",
            weight_allocation=victim_weight,
        )
        allocator.register_worker("victim", victim_worker)
        signal = CancelSignal()

        task = asyncio.create_task(
            allocator.request_inference(
                model_id="requester",
                device_id=requester_weight.device_id,
                inference_mb=2_000,
                weight_mb=6_000,
                cancel_signal=signal,
            )
        )
        await asyncio.wait_for(victim_worker.evict_started.wait(), timeout=0.25)

        signal.cancel()
        await asyncio.sleep(0)
        assert task.done() is False

        victim_worker.allow_evict.set()
        with pytest.raises(OperationCancelled):
            await asyncio.wait_for(task, timeout=0.25)

        assert victim_worker.evict_calls == 1
        assert victim_worker.evict_finished.is_set()
        snapshot = allocator.snapshot()["0"]
        assert snapshot["used_inference_vram_mb"] == 0
        assert snapshot["inference_allocations"] == {}
        assert snapshot["allocations"] == {"requester": 6_000}

    asyncio.run(scenario())
