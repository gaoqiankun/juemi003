from __future__ import annotations

from cubie.vram.manager import (
    AllocationRequest,
    DecisionKind,
    DeviceState,
    ModelResidency,
    RejectionReason,
    ResidencyState,
    plan_placement,
)

from .constants import (
    SCALED_TRELLIS2_INFERENCE_MB,
    SCALED_TRELLIS2_TOTAL_MB,
    SCALED_TRELLIS2_WEIGHT_MB,
)


def _two_empty_gpus(total_mb: int = 24_000) -> list[DeviceState]:
    return [
        DeviceState(device_id="0", total_mb=total_mb),
        DeviceState(device_id="1", total_mb=total_mb),
    ]


def _idle(
    model_id: str,
    device_id: str,
    weight_mb: int,
    last_used_tick: int = 0,
) -> ModelResidency:
    return ModelResidency(
        model_id=model_id,
        device_id=device_id,
        weight_mb=weight_mb,
        state=ResidencyState.RESIDENT_IDLE,
        last_used_tick=last_used_tick,
    )


def test_empty_two_gpu_places_large_model() -> None:
    request = AllocationRequest(
        model_id="trellis2",
        weight_mb=SCALED_TRELLIS2_WEIGHT_MB,
        inference_mb=SCALED_TRELLIS2_INFERENCE_MB,
    )
    decision = plan_placement(
        devices=_two_empty_gpus(),
        residencies=[],
        request=request,
    )
    assert decision.kind is DecisionKind.PLACE
    assert decision.target_device_id in {"0", "1"}
    assert decision.evict_model_ids == ()


def test_new_model_picks_empty_gpu_without_unnecessary_eviction() -> None:
    devices = _two_empty_gpus()
    residencies = [_idle("hunyuan3d", "0", 8_000)]
    request = AllocationRequest(
        model_id="trellis2", weight_mb=10_000, inference_mb=SCALED_TRELLIS2_INFERENCE_MB
    )

    decision = plan_placement(devices=devices, residencies=residencies, request=request)

    assert decision.kind is DecisionKind.PLACE
    assert decision.target_device_id == "1"  # empty GPU preferred
    assert decision.evict_model_ids == ()


def test_evicts_idle_residency_when_only_option() -> None:
    # GPU1 too small to hold the request; GPU0 must evict its idle resident.
    devices = [
        DeviceState(device_id="0", total_mb=SCALED_TRELLIS2_TOTAL_MB),
        DeviceState(device_id="1", total_mb=SCALED_TRELLIS2_TOTAL_MB - 1_000),
    ]
    residencies = [_idle("hunyuan3d", "0", SCALED_TRELLIS2_WEIGHT_MB)]
    request = AllocationRequest(
        model_id="trellis2",
        weight_mb=SCALED_TRELLIS2_WEIGHT_MB,
        inference_mb=SCALED_TRELLIS2_INFERENCE_MB,
    )

    decision = plan_placement(devices=devices, residencies=residencies, request=request)

    assert decision.kind is DecisionKind.PLACE
    assert decision.target_device_id == "0"
    assert decision.evict_model_ids == ("hunyuan3d",)


def test_busy_resident_is_never_evicted() -> None:
    devices = [
        DeviceState(device_id="0", total_mb=SCALED_TRELLIS2_TOTAL_MB),
        DeviceState(device_id="1", total_mb=SCALED_TRELLIS2_TOTAL_MB - 1_000),
    ]
    residencies = [
        ModelResidency(
            model_id="hunyuan3d",
            device_id="0",
            weight_mb=SCALED_TRELLIS2_WEIGHT_MB,
            state=ResidencyState.RESIDENT_BUSY,
        )
    ]
    request = AllocationRequest(
        model_id="trellis2",
        weight_mb=SCALED_TRELLIS2_WEIGHT_MB,
        inference_mb=SCALED_TRELLIS2_INFERENCE_MB,
    )

    decision = plan_placement(devices=devices, residencies=residencies, request=request)

    assert decision.kind is DecisionKind.REJECT
    assert decision.rejection_reason is RejectionReason.NO_PLACEMENT_AFTER_EVICTION


def test_existing_resident_runs_in_place_when_inference_fits() -> None:
    devices = _two_empty_gpus()
    residencies = [_idle("trellis2", "1", SCALED_TRELLIS2_WEIGHT_MB)]
    request = AllocationRequest(
        model_id="trellis2",
        weight_mb=SCALED_TRELLIS2_WEIGHT_MB,
        inference_mb=SCALED_TRELLIS2_INFERENCE_MB,
    )

    decision = plan_placement(devices=devices, residencies=residencies, request=request)

    assert decision.kind is DecisionKind.RUN_IN_PLACE
    assert decision.target_device_id == "1"
    assert decision.evict_model_ids == ()
    assert decision.migrated_from_device_id is None


def test_existing_resident_migrates_when_current_device_cannot_fit() -> None:
    # Current device (0) has external pressure leaving no room for inference.
    devices = [
        DeviceState(
            device_id="0", total_mb=SCALED_TRELLIS2_TOTAL_MB, external_mb=1_000
        ),
        DeviceState(device_id="1", total_mb=24_000),
    ]
    residencies = [_idle("trellis2", "0", SCALED_TRELLIS2_WEIGHT_MB)]
    request = AllocationRequest(
        model_id="trellis2",
        weight_mb=SCALED_TRELLIS2_WEIGHT_MB,
        inference_mb=SCALED_TRELLIS2_INFERENCE_MB,
    )

    decision = plan_placement(devices=devices, residencies=residencies, request=request)

    assert decision.kind is DecisionKind.MIGRATE
    assert decision.target_device_id == "1"
    assert decision.migrated_from_device_id == "0"


def test_existing_resident_rejects_when_no_device_can_fit() -> None:
    # Both devices can physically hold the request (capacity gate passes), but
    # the current device has no inference room and the other is pinned by a busy
    # resident that cannot be evicted.
    devices = [
        DeviceState(
            device_id="0", total_mb=SCALED_TRELLIS2_TOTAL_MB, external_mb=1_000
        ),
        DeviceState(device_id="1", total_mb=SCALED_TRELLIS2_TOTAL_MB),
    ]
    residencies = [
        _idle("trellis2", "0", SCALED_TRELLIS2_WEIGHT_MB),
        ModelResidency(
            model_id="busy_peer",
            device_id="1",
            weight_mb=SCALED_TRELLIS2_TOTAL_MB - 1_000,
            state=ResidencyState.RESIDENT_BUSY,
        ),
    ]
    request = AllocationRequest(
        model_id="trellis2",
        weight_mb=SCALED_TRELLIS2_WEIGHT_MB,
        inference_mb=SCALED_TRELLIS2_INFERENCE_MB,
    )

    decision = plan_placement(devices=devices, residencies=residencies, request=request)

    assert decision.kind is DecisionKind.REJECT
    assert decision.rejection_reason is RejectionReason.NO_PLACEMENT_AFTER_EVICTION


def test_request_larger_than_any_gpu_rejects_before_cuda() -> None:
    request = AllocationRequest(model_id="huge", weight_mb=40_000, inference_mb=8_000)
    decision = plan_placement(
        devices=_two_empty_gpus(total_mb=24_000),
        residencies=[],
        request=request,
    )
    assert decision.kind is DecisionKind.REJECT
    assert decision.rejection_reason is RejectionReason.EXCEEDS_ANY_DEVICE_CAPACITY


def test_no_devices_rejects() -> None:
    request = AllocationRequest(model_id="x", weight_mb=1_000, inference_mb=100)
    decision = plan_placement(devices=[], residencies=[], request=request)
    assert decision.kind is DecisionKind.REJECT
    assert decision.rejection_reason is RejectionReason.NO_DEVICES


def test_lru_eviction_order_is_stable_and_deterministic() -> None:
    # Single device; three idle peers with distinct LRU ticks. The request needs
    # to reclaim enough room that exactly the two oldest are evicted, in order.
    devices = [DeviceState(device_id="0", total_mb=30_000)]
    residencies = [
        _idle("old", "0", 8_000, last_used_tick=1),
        _idle("mid", "0", 8_000, last_used_tick=5),
        _idle("recent", "0", 8_000, last_used_tick=9),
    ]
    # Used = 24_000; free = 6_000. Need weight 12_000 + inference 2_000 = 14_000.
    # Must reclaim >= 8_000 → evict "old" (8_000) gives free 14_000 → exactly fits.
    request = AllocationRequest(model_id="new", weight_mb=12_000, inference_mb=2_000)

    decision = plan_placement(devices=devices, residencies=residencies, request=request)

    assert decision.kind is DecisionKind.PLACE
    assert decision.evict_model_ids == ("old",)

    # A bigger request forces evicting the two oldest, still in LRU order.
    bigger = AllocationRequest(model_id="new", weight_mb=18_000, inference_mb=2_000)
    decision2 = plan_placement(devices=devices, residencies=residencies, request=bigger)
    assert decision2.evict_model_ids == ("old", "mid")


def test_lru_tiebreak_uses_model_id_when_ticks_equal() -> None:
    devices = [DeviceState(device_id="0", total_mb=20_000)]
    residencies = [
        _idle("bbb", "0", 8_000, last_used_tick=3),
        _idle("aaa", "0", 8_000, last_used_tick=3),
    ]
    # free = 4_000; need 10_000 + 1_000 = 11_000 → reclaim >= 7_000 → one eviction.
    request = AllocationRequest(model_id="new", weight_mb=10_000, inference_mb=1_000)
    decision = plan_placement(devices=devices, residencies=residencies, request=request)
    assert decision.evict_model_ids == ("aaa",)  # alphabetical tiebreak
