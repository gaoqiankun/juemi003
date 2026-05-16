# ruff: noqa: E402

from __future__ import annotations

import asyncio

from cubie.vram import VRAMAllocator, WeightAllocation


class _FakeEvictableWorker:
    def __init__(
        self,
        *,
        allocator: VRAMAllocator,
        model_id: str,
        weight_allocation: WeightAllocation,
        inference_busy: bool = False,
        evicting: bool = False,
        last_used_tick: int = 0,
        fail: bool = False,
    ) -> None:
        self._allocator = allocator
        self._model_id = model_id
        self._weight_allocation = weight_allocation
        self._fail = fail
        self.device_id = weight_allocation.device_id
        self.weight_allocated = True
        self.inference_busy = inference_busy
        self.evicting = evicting
        self.last_used_tick = last_used_tick
        self.evict_calls = 0

    async def evict(self) -> None:
        self.evict_calls += 1
        if self._fail:
            raise RuntimeError("evict failed")
        self.evicting = True
        self.weight_allocated = False
        self._allocator.release_weight(self._weight_allocation.allocation_id)
        self._allocator.unregister_worker(self._model_id)
        self.evicting = False


async def _registered_worker(
    allocator: VRAMAllocator,
    model_id: str,
    *,
    device_id: str = "0",
    weight_mb: int = 1_000,
    inference_busy: bool = False,
    evicting: bool = False,
    last_used_tick: int = 0,
    fail: bool = False,
) -> _FakeEvictableWorker:
    allocation = allocator.try_book_weight(
        model_id=model_id,
        device_id=device_id,
        required_mb=weight_mb,
    )
    assert allocation is not None
    worker = _FakeEvictableWorker(
        allocator=allocator,
        model_id=model_id,
        weight_allocation=allocation,
        inference_busy=inference_busy,
        evicting=evicting,
        last_used_tick=last_used_tick,
        fail=fail,
    )
    allocator.register_worker(model_id, worker)
    return worker


def test_evict_idle_peers_on_evicts_only_same_device_idle_peers() -> None:
    async def scenario() -> None:
        allocator = VRAMAllocator(device_totals_mb={"0": 32_000, "1": 32_000})
        requester = await _registered_worker(
            allocator,
            "requester",
            last_used_tick=0,
        )
        victim_a = await _registered_worker(
            allocator,
            "victim-a",
            last_used_tick=2,
        )
        victim_b = await _registered_worker(
            allocator,
            "victim-b",
            last_used_tick=1,
        )
        busy = await _registered_worker(
            allocator,
            "busy",
            inference_busy=True,
            last_used_tick=3,
        )
        evicting = await _registered_worker(
            allocator,
            "evicting",
            evicting=True,
            last_used_tick=4,
        )
        other_device = await _registered_worker(
            allocator,
            "other-device",
            device_id="1",
            last_used_tick=5,
        )

        evicted = await allocator.evict_idle_peers_on(
            device_id="0",
            requester_model_id="REQUESTER",
        )

        assert evicted == ["victim-b", "victim-a"]
        assert requester.evict_calls == 0
        assert victim_a.evict_calls == 1
        assert victim_b.evict_calls == 1
        assert busy.evict_calls == 0
        assert evicting.evict_calls == 0
        assert other_device.evict_calls == 0
        assert victim_a.weight_allocated is False
        assert victim_b.weight_allocated is False
        assert allocator.snapshot()["0"]["allocations"] == {
            "requester": 1_000,
            "busy": 1_000,
            "evicting": 1_000,
        }

    asyncio.run(scenario())


def test_evict_idle_peers_on_returns_successful_evictions_only() -> None:
    async def scenario() -> None:
        allocator = VRAMAllocator(device_totals_mb={"0": 32_000})
        failing = await _registered_worker(
            allocator,
            "failing",
            last_used_tick=1,
            fail=True,
        )
        succeeding = await _registered_worker(
            allocator,
            "succeeding",
            last_used_tick=2,
        )

        evicted = await allocator.evict_idle_peers_on(
            device_id="0",
            requester_model_id="requester",
        )

        assert evicted == ["succeeding"]
        assert failing.evict_calls == 1
        assert failing.weight_allocated is True
        assert succeeding.evict_calls == 1
        assert succeeding.weight_allocated is False

    asyncio.run(scenario())


def test_evict_idle_peers_on_returns_empty_when_no_peer_exists() -> None:
    async def scenario() -> None:
        allocator = VRAMAllocator(device_totals_mb={"0": 32_000})
        requester = await _registered_worker(
            allocator,
            "requester",
            last_used_tick=1,
        )

        evicted = await allocator.evict_idle_peers_on(
            device_id="0",
            requester_model_id="requester",
        )

        assert evicted == []
        assert requester.evict_calls == 0

    asyncio.run(scenario())
