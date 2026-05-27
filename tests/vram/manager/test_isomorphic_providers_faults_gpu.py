from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

from cubie.vram.manager.backend import BackendAllocation, BackendOOMError
from cubie.vram.manager.scheduler import ResidentManagerExecutionError
from cubie.vram.manager.types import (
    DecisionKind,
    RejectionReason,
    ResidencyState,
    normalize_model_id,
)

from ._isomorphic_provider_catalog import ScaledProviderDemandCalculator
from ._isomorphic_providers import ScaledProviderStageError
from ._live_cuda_harness import (
    LogicalCapacityBackend,
    assert_reconciled,
    cleanup,
    make_manager,
)


def _running_in_gpu_venv() -> bool:
    return ".venv-gpu" in Path(sys.executable).parts


pytestmark = pytest.mark.skipif(
    not _running_in_gpu_venv(),
    reason="isomorphic provider fault tests run through .venv-gpu/bin/python",
)


class TransientOOMBackend(LogicalCapacityBackend):
    def __init__(self, *, capacity_mb: int, failures: dict[str, int]) -> None:
        super().__init__(capacity_mb=capacity_mb)
        self.failures = {normalize_model_id(k): v for k, v in failures.items()}
        self.oom_events: list[str] = []

    def allocate_inference(
        self,
        model_id: str,
        device_id: str,
        inference_mb: int,
        payload: object | None = None,
    ) -> BackendAllocation:
        model_key = normalize_model_id(model_id)
        self._enter_write()  # noqa: SLF001
        try:
            self.calls.append(f"inference:{model_key}:{device_id}:{inference_mb}")
            remaining = self.failures.get(model_key, 0)
            if remaining > 0:
                self.failures[model_key] = remaining - 1
                self.oom_events.append(model_key)
                raise BackendOOMError(f"forced transient OOM for {model_key}")
            allocation = self.delegate.allocate_inference(
                model_key, device_id, inference_mb, payload=payload
            )
            self.active_inference.add(allocation.allocation_id)
            return allocation
        finally:
            self._leave_write()  # noqa: SLF001


def _manager(capacity_mb: int, backend: LogicalCapacityBackend | None = None):
    calculator = ScaledProviderDemandCalculator()
    return make_manager(
        capacity_mb=capacity_mb,
        backend=backend,
        calculator=calculator,
        model_factory=calculator,
    )


def _acquire_with_retry(manager, backend, model_id: str, options: dict[str, object]):  # noqa: ANN001
    evicted: list[str] = []
    for attempt in range(2):
        try:
            return manager.acquire(model_id, options), tuple(evicted)
        except ResidentManagerExecutionError as exc:
            if not isinstance(exc.__cause__, BackendOOMError) or attempt == 1:
                raise
            peer = _evict_oldest_idle_peer(manager, backend, model_id)
            if peer is not None:
                evicted.append(peer)
    raise AssertionError("unreachable retry state")


def _evict_oldest_idle_peer(manager, backend, model_id: str) -> str | None:  # noqa: ANN001
    requester = normalize_model_id(model_id)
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
            residency
            for residency in manager._residencies  # noqa: SLF001
            if residency.model_id != peer.model_id
        ]
        manager.refresh_probes()
    return peer.model_id


def test_scenario_9_over_capacity_rejects_before_cuda_side_effects() -> None:
    manager, backend, _ = _manager(capacity_mb=900)
    try:
        result = manager.acquire("scaled-step1x3d", {"batch_size": 3})
        assert not result.accepted
        assert result.decision.kind is DecisionKind.REJECT
        assert result.decision.rejection_reason is RejectionReason.EXCEEDS_ANY_DEVICE_CAPACITY
        assert backend.calls == []
        assert manager.active_model_ids == ()
        assert manager.residencies == ()
        assert_reconciled(manager, "s9.precuda_over_capacity_reject")
    finally:
        cleanup(manager, backend)


def test_scenario_11_transient_oom_evicts_idle_peer_then_retry_succeeds() -> None:
    backend = TransientOOMBackend(capacity_mb=1120, failures={"scaled-step1x3d": 1})
    manager, backend, _ = _manager(capacity_mb=1120, backend=backend)
    try:
        assert manager.acquire("scaled-trellis2", {}).accepted
        assert manager.release("scaled-trellis2") is True
        result, evicted = _acquire_with_retry(manager, backend, "scaled-step1x3d", {})
        assert result.accepted
        assert evicted == ("scaled-trellis2",)
        assert backend.oom_events == ["scaled-step1x3d"]
        assert "release-weight:scaled-trellis2" in backend.calls
        assert manager.active_model_ids == ("scaled-step1x3d",)
        assert_reconciled(manager, "s11.oom_retry_peer_evicted_success")
    finally:
        cleanup(manager, backend)


def test_scenario_12_no_peer_second_oom_fails_cleanly() -> None:
    backend = TransientOOMBackend(capacity_mb=900, failures={"scaled-hunyuan3d": 2})
    manager, backend, _ = _manager(capacity_mb=900, backend=backend)
    try:
        with pytest.raises(ResidentManagerExecutionError):
            _acquire_with_retry(manager, backend, "scaled-hunyuan3d", {})
        assert backend.oom_events == ["scaled-hunyuan3d", "scaled-hunyuan3d"]
        assert backend.loaded_weights == set()
        assert backend.active_inference == set()
        assert manager.active_model_ids == ()
        assert manager.residencies == ()
        assert_reconciled(manager, "s12.no_peer_second_oom_clean_failure")
    finally:
        cleanup(manager, backend)


def test_scenario_13_self_expanding_oom_retry_fails_after_peer_eviction() -> None:
    backend = TransientOOMBackend(capacity_mb=1120, failures={"scaled-step1x3d": 2})
    manager, backend, _ = _manager(capacity_mb=1120, backend=backend)
    try:
        assert manager.acquire("scaled-trellis2", {}).accepted
        assert manager.release("scaled-trellis2") is True
        with pytest.raises(ResidentManagerExecutionError):
            _acquire_with_retry(manager, backend, "scaled-step1x3d", {})
        assert backend.oom_events == ["scaled-step1x3d", "scaled-step1x3d"]
        assert "release-weight:scaled-trellis2" in backend.calls
        assert backend.loaded_weights == set()
        assert manager.active_model_ids == ()
        assert manager.residencies == ()
        assert_reconciled(manager, "s13.self_expanding_retry_failed_cleanly")
    finally:
        cleanup(manager, backend)


@pytest.mark.parametrize("stage_name", ["ss", "shape", "material"])
def test_scenario_14_stage_failure_releases_lease_and_reconciles(stage_name: str) -> None:
    manager, backend, _ = _manager(capacity_mb=900)
    try:
        assert manager.acquire("scaled-step1x3d", {}).accepted
        provider = manager._models["scaled-step1x3d"]  # noqa: SLF001
        with pytest.raises(ScaledProviderStageError) as exc_info:
            try:
                asyncio.run(provider.run_batch([object()], {"failure_stage": stage_name}))
            finally:
                manager.release("scaled-step1x3d")
        assert exc_info.value.stage_name == f"gpu_{stage_name}"
        assert manager.active_model_ids == ()
        assert manager.residencies[0].state is ResidencyState.RESIDENT_IDLE
        assert manager.devices[0].inference_mb == 0
        assert_reconciled(manager, f"s14.stage_failure_{stage_name}_rollback")
    finally:
        cleanup(manager, backend)


def test_provider_fake_oom_stage_injection_releases_lease() -> None:
    manager, backend, _ = _manager(capacity_mb=900)
    try:
        assert manager.acquire("scaled-hunyuan3d", {}).accepted
        provider = manager._models["scaled-hunyuan3d"]  # noqa: SLF001
        with pytest.raises(RuntimeError, match="out of memory"):
            try:
                asyncio.run(provider.run_batch([object()], {"fake_oom_stage": "shape"}))
            finally:
                manager.release("scaled-hunyuan3d")
        assert manager.active_model_ids == ()
        assert manager.devices[0].inference_mb == 0
        assert_reconciled(manager, "s14.provider_fake_oom_stage_rollback")
    finally:
        cleanup(manager, backend)
