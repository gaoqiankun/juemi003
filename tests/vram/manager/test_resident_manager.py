from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Mapping

import pytest

from cubie.vram.manager.backend import (
    AllocationKind,
    BackendAllocation,
    BackendDevice,
    BackendMemory,
    BackendOOMError,
)
from cubie.vram.manager.scheduler import (
    ActiveLeaseError,
    ResidentManager,
    ResidentManagerExecutionError,
)
from cubie.vram.manager.types import DecisionKind, ProviderDemand, ResidencyState


@dataclass(frozen=True, slots=True)
class _Demand:
    weight_mb: int
    inference_mb: int


class _DemandCatalog:
    def __init__(self, demands: Mapping[str, _Demand]) -> None:
        self.demands = {key.strip().lower(): value for key, value in demands.items()}
        self.calls: list[tuple[str, Mapping[str, object]]] = []

    def vram_demand(
        self,
        model_id: str,
        options: Mapping[str, object],
    ) -> ProviderDemand:
        model_key = model_id.strip().lower()
        self.calls.append((model_key, options))
        demand = self.demands[model_key]
        return ProviderDemand(model_key, demand.weight_mb, demand.inference_mb)


class _FakeBackend:
    def __init__(self, total_mb: int, *, external_mb: int = 0) -> None:
        self.total_mb = total_mb
        self.external_mb = external_mb
        self.weights: dict[str, tuple[str, int, object | None]] = {}
        self.inference: dict[str, tuple[str, str, int]] = {}
        self.calls: list[str] = []
        self.fail_inference_for: set[str] = set()
        self.sleep_seconds = 0.0
        self._next_inference_id = 0
        self._active_backend_writes = 0
        self.max_active_backend_writes = 0
        self._counter_lock = threading.Lock()

    def list_devices(self) -> tuple[BackendDevice, ...]:
        return (BackendDevice("0", self.total_mb, "fake"),)

    def memory_info(self, device_id: str) -> BackendMemory:
        used = self.external_mb
        used += sum(
            mb
            for current_device, mb, _ in self.weights.values()
            if current_device == device_id
        )
        used += sum(
            mb
            for _, current_device, mb in self.inference.values()
            if current_device == device_id
        )
        return BackendMemory(device_id, max(self.total_mb - used, 0), self.total_mb)

    def load_weight(
        self,
        model_id: str,
        device_id: str,
        weight_mb: int,
        payload: object | None = None,
    ) -> BackendAllocation:
        self._enter_backend_write()
        try:
            self.calls.append(f"load:{model_id}:{device_id}:{weight_mb}")
            if weight_mb > self.memory_info(device_id).free_mb:
                raise BackendOOMError(f"fake weight OOM for {model_id}")
            self.weights[model_id] = (device_id, weight_mb, payload)
            return BackendAllocation(
                f"weight:{model_id}",
                model_id,
                device_id,
                AllocationKind.WEIGHT,
                weight_mb,
            )
        finally:
            self._leave_backend_write()

    def allocate_inference(
        self,
        model_id: str,
        device_id: str,
        inference_mb: int,
        payload: object | None = None,  # noqa: ARG002
    ) -> BackendAllocation:
        self._enter_backend_write()
        try:
            self.calls.append(f"inference:{model_id}:{device_id}:{inference_mb}")
            if model_id in self.fail_inference_for:
                raise BackendOOMError(f"fake inference OOM for {model_id}")
            if inference_mb > self.memory_info(device_id).free_mb:
                raise BackendOOMError(f"fake inference OOM for {model_id}")
            self._next_inference_id += 1
            allocation_id = f"inference:{model_id}:{self._next_inference_id}"
            self.inference[allocation_id] = (model_id, device_id, inference_mb)
            return BackendAllocation(
                allocation_id,
                model_id,
                device_id,
                AllocationKind.INFERENCE,
                inference_mb,
            )
        finally:
            self._leave_backend_write()

    def release_weight(self, model_id: str) -> None:
        self.calls.append(f"release-weight:{model_id}")
        self.weights.pop(model_id, None)

    def release_inference(self, allocation_id: str) -> None:
        self.calls.append(f"release-inference:{allocation_id}")
        self.inference.pop(allocation_id, None)

    def empty_cache(self, device_id: str) -> None:
        self.calls.append(f"empty-cache:{device_id}")

    def _enter_backend_write(self) -> None:
        with self._counter_lock:
            self._active_backend_writes += 1
            self.max_active_backend_writes = max(
                self.max_active_backend_writes,
                self._active_backend_writes,
            )
        if self.sleep_seconds:
            time.sleep(self.sleep_seconds)

    def _leave_backend_write(self) -> None:
        with self._counter_lock:
            self._active_backend_writes -= 1


def _manager(
    backend: _FakeBackend,
    demands: Mapping[str, _Demand],
) -> tuple[ResidentManager, _DemandCatalog]:
    catalog = _DemandCatalog(demands)
    return ResidentManager(backend, catalog), catalog


def test_acquire_and_release_drive_backend_and_ledger() -> None:
    backend = _FakeBackend(total_mb=100)
    manager, _ = _manager(backend, {"a": _Demand(30, 20)})

    result = manager.acquire("a", {"opaque": "value"})
    assert result.accepted
    assert result.decision.kind is DecisionKind.PLACE
    assert "a" in backend.weights
    assert len(backend.inference) == 1
    assert manager.active_model_ids == ("a",)
    assert manager.devices[0].inference_mb == 20
    assert manager.residencies[0].state is ResidencyState.RESIDENT_BUSY

    assert manager.release("a") is True
    assert backend.inference == {}
    assert manager.active_model_ids == ()
    assert manager.devices[0].inference_mb == 0
    assert manager.residencies[0].state is ResidencyState.RESIDENT_IDLE
    assert "a" in backend.weights


def test_resident_weight_is_reused_and_options_stay_in_demand_calculator() -> None:
    backend = _FakeBackend(total_mb=100)
    manager, catalog = _manager(backend, {"a": _Demand(30, 10)})

    assert manager.acquire("a", {"tiles": 1}).accepted
    assert manager.release("a") is True
    second = manager.acquire("a", {"tiles": 8})

    assert second.decision.kind is DecisionKind.RUN_IN_PLACE
    assert [call for call in backend.calls if call.startswith("load:a")] == [
        "load:a:0:30"
    ]
    assert catalog.calls == [("a", {"tiles": 1}), ("a", {"tiles": 8})]


def test_idle_lru_eviction_unloads_weight_before_loading_new_model() -> None:
    backend = _FakeBackend(total_mb=100)
    manager, _ = _manager(backend, {"a": _Demand(40, 10), "b": _Demand(70, 20)})

    assert manager.acquire("a", {}).accepted
    assert manager.release("a") is True
    result = manager.acquire("b", {})

    assert result.accepted
    assert result.decision.evict_model_ids == ("a",)
    assert "a" not in backend.weights
    assert "b" in backend.weights
    assert [residency.model_id for residency in manager.residencies] == ["b"]
    assert backend.calls.index("release-weight:a") < backend.calls.index("load:b:0:70")


def test_rejected_acquire_has_no_backend_side_effects() -> None:
    backend = _FakeBackend(total_mb=100)
    manager, _ = _manager(backend, {"huge": _Demand(120, 10)})

    result = manager.acquire("huge", {})

    assert not result.accepted
    assert result.decision.kind is DecisionKind.REJECT
    assert backend.weights == {}
    assert backend.inference == {}
    assert manager.residencies == ()


def test_backend_oom_does_not_apply_decision_and_rolls_back_physical_work() -> None:
    backend = _FakeBackend(total_mb=100)
    manager, _ = _manager(backend, {"a": _Demand(40, 10), "b": _Demand(70, 20)})
    assert manager.acquire("a", {}).accepted
    assert manager.release("a") is True
    backend.fail_inference_for.add("b")

    with pytest.raises(ResidentManagerExecutionError):
        manager.acquire("b", {})

    assert "a" in backend.weights
    assert "b" not in backend.weights
    assert backend.inference == {}
    assert [(r.model_id, r.state) for r in manager.residencies] == [
        ("a", ResidencyState.RESIDENT_IDLE)
    ]


def test_handle_inference_oom_evicts_idle_peers_and_rebooks_once() -> None:
    backend = _FakeBackend(total_mb=140)
    manager, _ = _manager(backend, {"a": _Demand(40, 10), "b": _Demand(50, 20)})
    assert manager.acquire("a", {}).accepted
    assert manager.release("a") is True
    result = manager.acquire("b", {})
    assert result.accepted

    recovery = manager.handle_inference_oom("b")

    assert recovery.previous_inference_mb == 20
    assert recovery.target_inference_mb == 30
    assert recovery.previous_allocation_id == result.inference_allocation_id
    assert recovery.inference_allocation_id != result.inference_allocation_id
    assert recovery.evicted_model_ids == ("a",)
    assert "a" not in backend.weights
    assert set(backend.inference) == {recovery.inference_allocation_id}
    assert manager.devices[0].inference_mb == 30
    assert manager.active_model_ids == ("b",)
    assert [(r.model_id, r.state) for r in manager.residencies] == [
        ("b", ResidencyState.RESIDENT_BUSY)
    ]
    assert backend.calls.index("empty-cache:0") < backend.calls.index(
        "release-weight:a"
    )
    assert backend.calls.index("release-weight:a") < backend.calls.index(
        f"release-inference:{result.inference_allocation_id}"
    )
    assert backend.calls.index(
        f"release-inference:{result.inference_allocation_id}"
    ) < backend.calls.index("inference:b:0:30")


def test_handle_inference_oom_failure_cleans_active_lease() -> None:
    backend = _FakeBackend(total_mb=100)
    manager, _ = _manager(backend, {"b": _Demand(30, 20)})
    assert manager.acquire("b", {}).accepted
    backend.fail_inference_for.add("b")

    with pytest.raises(ResidentManagerExecutionError) as exc_info:
        manager.handle_inference_oom("b")

    assert isinstance(exc_info.value.__cause__, BackendOOMError)
    assert manager.active_model_ids == ()
    assert backend.inference == {}
    assert manager.devices[0].inference_mb == 0
    assert [(r.model_id, r.state) for r in manager.residencies] == [
        ("b", ResidencyState.RESIDENT_IDLE)
    ]
    assert "b" in backend.weights
    assert manager.release("b") is False


def test_handle_inference_oom_rejects_second_retry_for_same_lease() -> None:
    backend = _FakeBackend(total_mb=100)
    manager, _ = _manager(backend, {"b": _Demand(30, 20)})
    assert manager.acquire("b", {}).accepted
    manager.handle_inference_oom("b", target_mb=25)

    with pytest.raises(ResidentManagerExecutionError, match="already used"):
        manager.handle_inference_oom("b", target_mb=30)


def test_probe_refresh_corrects_external_mb_and_exposes_drift() -> None:
    backend = _FakeBackend(total_mb=100, external_mb=10)
    manager, _ = _manager(backend, {"a": _Demand(30, 10)})

    backend.external_mb = 15
    probes = manager.refresh_probes()

    assert probes[0].previous_external_mb == 10
    assert probes[0].external_mb == 15
    assert probes[0].drift_mb == 5
    assert manager.devices[0].external_mb == 15


def test_concurrent_acquire_calls_are_serialized() -> None:
    backend = _FakeBackend(total_mb=500)
    backend.sleep_seconds = 0.02
    manager, _ = _manager(backend, {"a": _Demand(30, 10), "b": _Demand(30, 10)})
    barrier = threading.Barrier(3)
    errors: list[BaseException] = []

    def acquire(model_id: str) -> None:
        try:
            barrier.wait()
            manager.acquire(model_id, {})
        except BaseException as exc:  # pragma: no cover - assertion below reports
            errors.append(exc)

    threads = [
        threading.Thread(target=acquire, args=("a",)),
        threading.Thread(target=acquire, args=("b",)),
    ]
    for thread in threads:
        thread.start()
    barrier.wait()
    for thread in threads:
        thread.join()

    assert errors == []
    assert backend.max_active_backend_writes == 1
    assert set(manager.active_model_ids) == {"a", "b"}


def test_duplicate_active_model_lease_is_rejected() -> None:
    backend = _FakeBackend(total_mb=100)
    manager, _ = _manager(backend, {"a": _Demand(30, 10)})
    assert manager.acquire("a", {}).accepted

    with pytest.raises(ActiveLeaseError):
        manager.acquire("a", {})
