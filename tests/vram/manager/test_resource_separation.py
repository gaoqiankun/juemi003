from __future__ import annotations

import copy
import dataclasses

from cubie.vram.manager import (
    AllocationRequest,
    DecisionKind,
    DeviceState,
    ModelResidency,
    ResidencyState,
    plan_placement,
)

from .constants import (
    SCALED_TRELLIS2_INFERENCE_MB,
    SCALED_TRELLIS2_TOTAL_MB,
    SCALED_TRELLIS2_WEIGHT_MB,
)


def test_resident_model_only_needs_inference_room_not_full_total() -> None:
    """Weight and inference are accounted separately.

    Device capacity holds the resident weight already; a re-run of the same
    model must only find room for the inference working set, not weight again.
    """
    device = DeviceState(device_id="0", total_mb=1_000)
    residencies = [
        ModelResidency(
            model_id="m",
            device_id="0",
            weight_mb=600,
            state=ResidencyState.RESIDENT_IDLE,
        )
    ]
    # free = 400. weight(600)+inference(300)=900 would NOT fit if collapsed,
    # but only inference(300) is needed for the already-resident model.
    request = AllocationRequest(model_id="m", weight_mb=600, inference_mb=300)

    decision = plan_placement(
        devices=[device], residencies=residencies, request=request
    )

    assert decision.kind is DecisionKind.RUN_IN_PLACE
    assert decision.evict_model_ids == ()


def test_new_model_needs_weight_plus_inference_so_must_evict() -> None:
    """Same device/free, but a *different* model needs weight + inference.

    This proves the kernel does not collapse the two resources: the resident
    case fit without eviction, this case cannot and must evict.
    """
    device = DeviceState(device_id="0", total_mb=1_000)
    residencies = [
        ModelResidency(
            model_id="m",
            device_id="0",
            weight_mb=600,
            state=ResidencyState.RESIDENT_IDLE,
        )
    ]
    request = AllocationRequest(model_id="other", weight_mb=600, inference_mb=300)

    decision = plan_placement(
        devices=[device], residencies=residencies, request=request
    )

    assert decision.kind is DecisionKind.PLACE
    assert decision.evict_model_ids == ("m",)


def test_inference_leases_consume_room_independently_of_weight() -> None:
    # No resident weight, but active inference leases already pin 700 MB.
    device = DeviceState(device_id="0", total_mb=1_000, inference_mb=700)
    request_fits = AllocationRequest(model_id="m", weight_mb=200, inference_mb=100)
    decision = plan_placement(devices=[device], residencies=[], request=request_fits)
    assert decision.kind is DecisionKind.PLACE

    request_too_big = AllocationRequest(model_id="m", weight_mb=200, inference_mb=200)
    decision2 = plan_placement(
        devices=[device], residencies=[], request=request_too_big
    )
    # 200+200 > free 300 → no idle residency to evict → reject.
    assert decision2.kind is DecisionKind.REJECT


def test_plan_placement_does_not_mutate_inputs() -> None:
    devices = [
        DeviceState(device_id="0", total_mb=24_000),
        DeviceState(device_id="1", total_mb=SCALED_TRELLIS2_TOTAL_MB - 1_000),
    ]
    residencies = [
        ModelResidency(
            model_id="hunyuan3d",
            device_id="0",
            weight_mb=SCALED_TRELLIS2_WEIGHT_MB,
            state=ResidencyState.RESIDENT_IDLE,
        )
    ]
    request = AllocationRequest(
        model_id="trellis2",
        weight_mb=SCALED_TRELLIS2_WEIGHT_MB,
        inference_mb=SCALED_TRELLIS2_INFERENCE_MB,
    )

    devices_before = copy.deepcopy(devices)
    residencies_before = copy.deepcopy(residencies)
    request_before = dataclasses.replace(request)

    plan_placement(devices=devices, residencies=residencies, request=request)

    assert devices == devices_before
    assert residencies == residencies_before
    assert request == request_before


def test_decision_is_pure_and_repeatable() -> None:
    devices = [
        DeviceState(device_id="0", total_mb=24_000),
        DeviceState(device_id="1", total_mb=24_000),
    ]
    residencies = [
        ModelResidency(
            model_id="a",
            device_id="0",
            weight_mb=10_000,
            state=ResidencyState.RESIDENT_IDLE,
            last_used_tick=2,
        ),
        ModelResidency(
            model_id="b",
            device_id="1",
            weight_mb=10_000,
            state=ResidencyState.RESIDENT_IDLE,
            last_used_tick=1,
        ),
    ]
    request = AllocationRequest(
        model_id="c", weight_mb=12_000, inference_mb=SCALED_TRELLIS2_INFERENCE_MB
    )

    first = plan_placement(devices=devices, residencies=residencies, request=request)
    second = plan_placement(devices=devices, residencies=residencies, request=request)
    assert first == second
