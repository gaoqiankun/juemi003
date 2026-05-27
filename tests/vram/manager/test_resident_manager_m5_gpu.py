from __future__ import annotations

import sys
import threading
from pathlib import Path

import pytest

from cubie.vram.manager.model import GenericModelDemandCalculator
from cubie.vram.manager.planner import plan_placement
from cubie.vram.manager.scheduler import ResidentManagerExecutionError
from cubie.vram.manager.types import (
    AllocationRequest,
    DecisionKind,
    RejectionReason,
    ResidencyState,
)

from ._live_cuda_harness import (
    FORWARD_TOLERANCE_MB,
    Demand,
    LogicalCapacityBackend,
    StaticDemandCalculator,
    assert_reconciled,
    cleanup,
    clear_cuda,
    make_manager,
    record_observation,
    run_real_forward,
)


def _running_in_gpu_venv() -> bool:
    return ".venv-gpu" in Path(sys.executable).parts


pytestmark = pytest.mark.skipif(
    not _running_in_gpu_venv(),
    reason="M5 live CUDA tests run through .venv-gpu/bin/python",
)


class _NoPayloadFactory:
    def create(self, model_id: str) -> None:  # noqa: ARG002
        return None


def test_run_in_place_reuses_resident_weight_and_real_forward_reconciles() -> None:
    calculator = GenericModelDemandCalculator()
    manager, backend, _ = make_manager(capacity_mb=180, calculator=calculator)
    try:
        first = manager.acquire("fixed-footprint", {})
        assert first.accepted
        assert first.decision.kind is DecisionKind.PLACE
        assert_reconciled(manager, "run_in_place.initial_acquire")

        assert manager.release("fixed-footprint") is True
        assert_reconciled(manager, "run_in_place.release")

        second = manager.acquire("fixed-footprint", {})
        assert second.accepted
        assert second.decision.kind is DecisionKind.RUN_IN_PLACE
        assert [c for c in backend.calls if c.startswith("load:fixed-footprint")] == [
            "load:fixed-footprint:0:64"
        ]

        demand = calculator.vram_demand("fixed-footprint", {})
        peak_mb, after_mb = run_real_forward(manager, "fixed-footprint", {})
        assert peak_mb >= demand.inference_mb - FORWARD_TOLERANCE_MB
        assert after_mb <= FORWARD_TOLERANCE_MB
        assert_reconciled(manager, "run_in_place.after_real_forward")
        record_observation(
            scenario="run_in_place.real_forward_peak",
            lease_inference_mb=demand.inference_mb,
            forward_peak_delta_mb=peak_mb,
            forward_after_delta_mb=after_mb,
            tolerance_mb=FORWARD_TOLERANCE_MB,
        )
    finally:
        cleanup(manager, backend)


def test_idle_lru_eviction_unloads_weight_and_reconciles() -> None:
    manager, backend, _ = make_manager(capacity_mb=170)
    try:
        assert manager.acquire("fixed-footprint", {}).accepted
        assert manager.release("fixed-footprint") is True

        result = manager.acquire("variant-large", {})
        assert result.accepted
        assert result.decision.kind is DecisionKind.PLACE
        assert result.decision.evict_model_ids == ("fixed-footprint",)
        assert backend.loaded_weights == {"variant-large"}
        assert [r.model_id for r in manager.residencies] == ["variant-large"]
        assert backend.calls.index("release-weight:fixed-footprint") < backend.calls.index(
            "load:variant-large:0:96"
        )
        assert_reconciled(manager, "idle_lru_eviction.after_variant_large")
    finally:
        cleanup(manager, backend)


def test_busy_resident_is_rejected_not_evicted() -> None:
    manager, backend, _ = make_manager(capacity_mb=170)
    try:
        assert manager.acquire("fixed-footprint", {}).accepted

        result = manager.acquire("variant-large", {})
        assert not result.accepted
        assert result.decision.kind is DecisionKind.REJECT
        assert (
            result.decision.rejection_reason
            is RejectionReason.NO_PLACEMENT_AFTER_EVICTION
        )
        assert "release-weight:fixed-footprint" not in backend.calls
        assert backend.loaded_weights == {"fixed-footprint"}
        assert manager.active_model_ids == ("fixed-footprint",)
        assert manager.residencies[0].state is ResidencyState.RESIDENT_BUSY
        assert_reconciled(manager, "busy_never_evicted.rejected_peer")
    finally:
        cleanup(manager, backend)


def test_over_capacity_rejects_before_cuda_side_effects() -> None:
    manager, backend, _ = make_manager(capacity_mb=95)
    try:
        result = manager.acquire("fixed-footprint", {})
        assert not result.accepted
        assert result.decision.kind is DecisionKind.REJECT
        assert (
            result.decision.rejection_reason
            is RejectionReason.EXCEEDS_ANY_DEVICE_CAPACITY
        )
        assert backend.calls == []
        assert manager.active_model_ids == ()
        assert manager.residencies == ()
        assert_reconciled(manager, "over_capacity.precuda_reject")
    finally:
        cleanup(manager, backend)


def test_real_cuda_oom_fault_rolls_back_and_recovers() -> None:
    clear_cuda()
    probe_backend = LogicalCapacityBackend(capacity_mb=1)
    actual_total_mb = probe_backend.delegate.list_devices()[0].total_mb
    fake_capacity_mb = actual_total_mb + 4096
    backend = LogicalCapacityBackend(capacity_mb=fake_capacity_mb)
    demand = Demand(weight_mb=64, inference_mb=actual_total_mb + 512)
    calculator = StaticDemandCalculator(
        {
            "oom-probe": demand,
            "small-after-oom": Demand(weight_mb=64, inference_mb=32),
        }
    )
    manager, backend, _ = make_manager(
        capacity_mb=fake_capacity_mb,
        backend=backend,
        calculator=calculator,
        model_factory=_NoPayloadFactory(),
    )
    try:
        with pytest.raises(ResidentManagerExecutionError):
            manager.acquire("oom-probe", {})

        assert backend.loaded_weights == set()
        assert backend.active_inference == set()
        assert manager.active_model_ids == ()
        assert manager.residencies == ()
        assert_reconciled(manager, "real_oom.rollback_clean")

        recovery = manager.acquire("small-after-oom", {})
        assert recovery.accepted
        assert_reconciled(manager, "real_oom.recovery_acquire")
        record_observation(
            scenario="real_oom.observed",
            actual_total_mb=actual_total_mb,
            fake_capacity_mb=fake_capacity_mb,
            requested_inference_mb=demand.inference_mb,
        )
    finally:
        cleanup(manager, backend)


def test_demand_and_decision_are_deterministic() -> None:
    calculator = GenericModelDemandCalculator()
    manager, backend, _ = make_manager(capacity_mb=220, calculator=calculator)
    try:
        options = {"tile_count": 4}
        first_demand = calculator.vram_demand("option-driven", options)
        second_demand = calculator.vram_demand("option-driven", options)
        assert first_demand == second_demand

        request = AllocationRequest.from_demand(first_demand)
        first_decision = plan_placement(
            devices=manager.devices,
            residencies=manager.residencies,
            request=request,
        )
        second_decision = plan_placement(
            devices=manager.devices,
            residencies=manager.residencies,
            request=request,
        )
        assert first_decision == second_decision
        assert first_decision.kind is DecisionKind.PLACE
        assert_reconciled(manager, "determinism.empty_state")
        record_observation(
            scenario="determinism.demand_decision",
            weight_mb=first_demand.weight_mb,
            inference_mb=first_demand.inference_mb,
            decision=first_decision.kind.value,
        )
    finally:
        cleanup(manager, backend)


def test_concurrent_acquires_are_serialized_and_stay_under_capacity() -> None:
    backend = LogicalCapacityBackend(capacity_mb=220, sleep_seconds=0.02)
    manager, backend, _ = make_manager(capacity_mb=220, backend=backend)
    barrier = threading.Barrier(3)
    errors: list[BaseException] = []

    def acquire(model_id: str) -> None:
        try:
            barrier.wait()
            manager.acquire(model_id, {})
        except BaseException as exc:  # pragma: no cover - asserted below
            errors.append(exc)

    threads = [
        threading.Thread(target=acquire, args=("fixed-footprint",)),
        threading.Thread(target=acquire, args=("variant-small",)),
    ]
    try:
        for thread in threads:
            thread.start()
        barrier.wait()
        for thread in threads:
            thread.join()

        assert errors == []
        assert backend.max_active_backend_writes == 1
        assert set(manager.active_model_ids) == {"fixed-footprint", "variant-small"}
        assert manager.devices[0].inference_mb == 56
        assert sum(r.weight_mb for r in manager.residencies) == 112
        assert manager.devices[0].inference_mb + sum(
            r.weight_mb for r in manager.residencies
        ) <= manager.devices[0].capacity_mb
        assert_reconciled(manager, "concurrent_serialization.two_active")
    finally:
        for thread in threads:
            thread.join(timeout=1)
        cleanup(manager, backend)

