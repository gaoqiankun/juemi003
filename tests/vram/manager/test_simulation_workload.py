"""Independent simulation proof for the VRAM scheduling kernel.

Uses fake model demand calculators (no CUDA, no real 3D models) and the pure
``apply_decision`` / ``release_lease`` reducers to prove the kernel's behavior
through simulated workloads. Option parsing happens only inside the fake
calculators; the placement kernel stays option-agnostic.
"""

from __future__ import annotations

import copy
import dataclasses
from typing import Mapping

from cubie.vram.manager import (
    AllocationRequest,
    DecisionKind,
    DeviceState,
    ModelResidency,
    RejectionReason,
    ResidencyState,
    apply_decision,
    device_used_mb,
    plan_placement,
    release_lease,
    resolve_demand,
)
from cubie.vram.manager.types import ProviderDemand

from .constants import (
    SCALED_TRELLIS2_INFERENCE_MB,
    SCALED_TRELLIS2_TOTAL_MB,
    SCALED_TRELLIS2_WEIGHT_MB,
)

# --- fake model demand calculators -----------------------------------------


class FixedFootprintModel:
    """Weight and inference are independent of options."""

    def __init__(self, weight_mb: int, inference_mb: int) -> None:
        self._weight_mb = weight_mb
        self._inference_mb = inference_mb

    def vram_demand(
        self, model_id: str, options: Mapping[str, object]
    ) -> ProviderDemand:  # noqa: ARG002 - fixed model ignores options on purpose
        return ProviderDemand(
            model_id=model_id,
            weight_mb=self._weight_mb,
            inference_mb=self._inference_mb,
        )


class FaceScaledModel:
    """Inference scales with a provider-specific ``face_count`` option."""

    def __init__(self, weight_mb: int, base_inference_mb: int) -> None:
        self._weight_mb = weight_mb
        self._base_inference_mb = base_inference_mb

    def vram_demand(
        self, model_id: str, options: Mapping[str, object]
    ) -> ProviderDemand:
        face_count = int(options.get("face_count", 0))
        return ProviderDemand(
            model_id=model_id,
            weight_mb=self._weight_mb,
            inference_mb=self._base_inference_mb + face_count // 1_000,
        )


class FakeModelRegistry:
    """Routes ``model_id`` to the owning calculator.

    Itself a ``ModelDemandCalculator``, proving the seam composes.
    """

    def __init__(self, calculators: Mapping[str, object]) -> None:
        self._calculators = {
            key.strip().lower(): value for key, value in calculators.items()
        }

    def vram_demand(
        self, model_id: str, options: Mapping[str, object]
    ) -> ProviderDemand:
        calculator = self._calculators[model_id.strip().lower()]
        return calculator.vram_demand(model_id, options)


def _registry() -> FakeModelRegistry:
    return FakeModelRegistry(
        {
            "small": FixedFootprintModel(weight_mb=4_000, inference_mb=1_000),
            "big": FixedFootprintModel(
                weight_mb=SCALED_TRELLIS2_WEIGHT_MB,
                inference_mb=SCALED_TRELLIS2_INFERENCE_MB,
            ),
            "mesh": FaceScaledModel(weight_mb=10_000, base_inference_mb=2_000),
        }
    )


def _two_gpus(total_mb: int = 24_000) -> list[DeviceState]:
    return [
        DeviceState(device_id="0", total_mb=total_mb),
        DeviceState(device_id="1", total_mb=total_mb),
    ]


# --- determinism: same inputs -> same demand + same placement --------------


def test_same_model_same_options_yield_identical_demand_and_placement() -> None:
    registry = _registry()
    options = {"face_count": 30_000}

    demand_a = resolve_demand(registry, "mesh", options)
    demand_b = resolve_demand(registry, "mesh", options)
    assert demand_a == demand_b

    devices = _two_gpus()
    request = AllocationRequest.from_demand(demand_a)
    first = plan_placement(devices=devices, residencies=[], request=request)
    second = plan_placement(devices=devices, residencies=[], request=request)
    assert first == second
    assert first.kind is DecisionKind.PLACE


def test_options_change_inference_through_demand_not_scheduler() -> None:
    registry = _registry()

    low = resolve_demand(registry, "mesh", {"face_count": 0})
    high = resolve_demand(registry, "mesh", {"face_count": 200_000})
    assert low.weight_mb == high.weight_mb
    assert high.inference_mb > low.inference_mb

    # The scheduler input carries no options at all — option semantics live
    # only inside the calculator. Lock that contract structurally.
    request_fields = {field.name for field in dataclasses.fields(AllocationRequest)}
    assert "options" not in request_fields
    assert "face_count" not in request_fields


# --- weight vs inference accounting through the demand seam -----------------


def test_resident_model_only_needs_inference_room() -> None:
    registry = _registry()
    demand = resolve_demand(registry, "big", {})
    # GPU0 exactly holds big's weight + one inference working set.
    devices = [
        DeviceState(device_id="0", total_mb=demand.weight_mb + demand.inference_mb)
    ]
    residencies = [
        ModelResidency(
            model_id="big",
            device_id="0",
            weight_mb=demand.weight_mb,
            state=ResidencyState.RESIDENT_IDLE,
        )
    ]
    request = AllocationRequest.from_demand(demand)
    decision = plan_placement(devices=devices, residencies=residencies, request=request)
    assert decision.kind is DecisionKind.RUN_IN_PLACE
    assert decision.evict_model_ids == ()


def test_new_model_needs_weight_plus_inference_and_evicts_idle() -> None:
    registry = _registry()
    big = resolve_demand(registry, "big", {})
    devices = [DeviceState(device_id="0", total_mb=big.weight_mb + big.inference_mb)]
    residencies = [
        ModelResidency(
            model_id="big",
            device_id="0",
            weight_mb=big.weight_mb,
            state=ResidencyState.RESIDENT_IDLE,
        )
    ]
    # A different model needs weight + inference, so the idle resident must go.
    other = resolve_demand(registry, "small", {})
    request = AllocationRequest.from_demand(other)
    decision = plan_placement(devices=devices, residencies=residencies, request=request)
    assert decision.kind is DecisionKind.PLACE
    assert decision.evict_model_ids == ("big",)


# --- residency protection ---------------------------------------------------


def test_idle_residency_is_evicted_by_lru_order() -> None:
    devices = [DeviceState(device_id="0", total_mb=30_000)]
    residencies = [
        ModelResidency(
            "old", "0", 8_000, ResidencyState.RESIDENT_IDLE, last_used_tick=1
        ),
        ModelResidency(
            "mid", "0", 8_000, ResidencyState.RESIDENT_IDLE, last_used_tick=5
        ),
        ModelResidency(
            "new0", "0", 8_000, ResidencyState.RESIDENT_IDLE, last_used_tick=9
        ),
    ]
    request = AllocationRequest(
        model_id="incoming", weight_mb=12_000, inference_mb=2_000
    )
    decision = plan_placement(devices=devices, residencies=residencies, request=request)
    assert decision.kind is DecisionKind.PLACE
    assert decision.evict_model_ids == ("old",)


def _protected_state(state: ResidencyState) -> ModelResidency:
    return ModelResidency(
        model_id="occupant",
        device_id="0",
        weight_mb=SCALED_TRELLIS2_WEIGHT_MB,
        state=state,
    )


def test_non_idle_residency_is_never_evicted() -> None:
    # Only GPU0 can physically fit the request, but its occupant is protected.
    for state in (
        ResidencyState.RESIDENT_BUSY,
        ResidencyState.LOADING,
        ResidencyState.EVICTING,
    ):
        devices = [
            DeviceState(device_id="0", total_mb=SCALED_TRELLIS2_TOTAL_MB),
            DeviceState(device_id="1", total_mb=SCALED_TRELLIS2_TOTAL_MB - 1_000),
        ]
        request = AllocationRequest(
            model_id="incoming",
            weight_mb=SCALED_TRELLIS2_WEIGHT_MB,
            inference_mb=SCALED_TRELLIS2_INFERENCE_MB,
        )
        decision = plan_placement(
            devices=devices,
            residencies=[_protected_state(state)],
            request=request,
        )
        assert decision.kind is DecisionKind.REJECT, state
        assert decision.rejection_reason is RejectionReason.NO_PLACEMENT_AFTER_EVICTION


def test_requesting_model_is_never_evicted_to_make_room_for_itself() -> None:
    # Resident idle "mesh" re-runs; it must not appear in its own eviction set.
    registry = _registry()
    demand = resolve_demand(registry, "mesh", {"face_count": 0})
    devices = [
        DeviceState(device_id="0", total_mb=demand.weight_mb + demand.inference_mb)
    ]
    residencies = [
        ModelResidency(
            model_id="mesh",
            device_id="0",
            weight_mb=demand.weight_mb,
            state=ResidencyState.RESIDENT_IDLE,
        )
    ]
    request = AllocationRequest.from_demand(demand)
    decision = plan_placement(devices=devices, residencies=residencies, request=request)
    assert decision.kind is DecisionKind.RUN_IN_PLACE
    assert "mesh" not in decision.evict_model_ids


# --- migration & hard rejection --------------------------------------------


def test_resident_migrates_when_current_gpu_lacks_inference_room() -> None:
    registry = _registry()
    demand = resolve_demand(registry, "big", {})
    # GPU0 holds big's weight but its remaining room is consumed by an external
    # inference lease, leaving no room for big's own inference. GPU1 is free.
    devices = [
        DeviceState(
            device_id="0",
            total_mb=demand.weight_mb + demand.inference_mb,
            inference_mb=demand.inference_mb,  # pinned by another task
        ),
        DeviceState(device_id="1", total_mb=demand.weight_mb + demand.inference_mb),
    ]
    residencies = [
        ModelResidency(
            model_id="big",
            device_id="0",
            weight_mb=demand.weight_mb,
            state=ResidencyState.RESIDENT_IDLE,
        )
    ]
    request = AllocationRequest.from_demand(demand)
    decision = plan_placement(devices=devices, residencies=residencies, request=request)
    assert decision.kind is DecisionKind.MIGRATE
    assert decision.target_device_id == "1"
    assert decision.migrated_from_device_id == "0"


def test_request_larger_than_any_gpu_rejects_before_cuda() -> None:
    registry = _registry()
    demand = resolve_demand(registry, "big", {})
    devices = _two_gpus(total_mb=demand.weight_mb)  # no room for inference anywhere
    request = AllocationRequest.from_demand(demand)
    decision = plan_placement(devices=devices, residencies=[], request=request)
    assert decision.kind is DecisionKind.REJECT
    assert decision.rejection_reason is RejectionReason.EXCEEDS_ANY_DEVICE_CAPACITY


# --- multi-step workload over fake state ------------------------------------


def _assert_within_capacity(devices, residencies) -> None:
    for device in devices:
        assert device_used_mb(device, residencies) <= device.capacity_mb, device


def test_simulated_workload_never_exceeds_device_capacity() -> None:
    registry = _registry()
    devices = _two_gpus(total_mb=24_000)
    residencies: list[ModelResidency] = []

    # A scripted sequence: (model_id, options) requests interleaved with task
    # completions. After every committed decision, no device may exceed budget.
    workload = [
        ("big", {}),
        ("small", {}),
        ("mesh", {"face_count": 50_000}),
        ("big", {}),  # re-run resident big
        ("mesh", {"face_count": 500_000}),  # heavier inference
    ]

    tick = 0
    for model_id, options in workload:
        tick += 1
        demand = resolve_demand(registry, model_id, options)
        request = AllocationRequest.from_demand(demand)
        decision = plan_placement(
            devices=devices, residencies=residencies, request=request
        )
        devices, residencies = apply_decision(
            devices=devices,
            residencies=residencies,
            request=request,
            decision=decision,
            tick=tick,
        )
        _assert_within_capacity(devices, residencies)

        if not decision.is_rejected:
            # Task finishes: release its inference lease, model goes idle.
            tick += 1
            devices, residencies = release_lease(
                devices=devices,
                residencies=residencies,
                model_id=model_id,
                inference_mb=demand.inference_mb,
                tick=tick,
            )
            _assert_within_capacity(devices, residencies)

    # End state: all leases released, every device idle-capacity-clean.
    assert all(device.inference_mb == 0 for device in devices)


def test_rejected_decision_does_not_mutate_state() -> None:
    registry = _registry()
    # Single small GPU that cannot fit "big" at all -> reject.
    devices = [DeviceState(device_id="0", total_mb=SCALED_TRELLIS2_TOTAL_MB - 1_000)]
    residencies = [
        ModelResidency(
            model_id="small",
            device_id="0",
            weight_mb=4_000,
            state=ResidencyState.RESIDENT_IDLE,
        )
    ]
    demand = resolve_demand(registry, "big", {})
    request = AllocationRequest.from_demand(demand)
    decision = plan_placement(devices=devices, residencies=residencies, request=request)
    assert decision.is_rejected

    devices_before = copy.deepcopy(devices)
    residencies_before = copy.deepcopy(residencies)
    new_devices, new_residencies = apply_decision(
        devices=devices,
        residencies=residencies,
        request=request,
        decision=decision,
        tick=99,
    )
    assert new_devices == devices_before
    assert new_residencies == residencies_before
    # Inputs themselves are untouched.
    assert devices == devices_before
    assert residencies == residencies_before
