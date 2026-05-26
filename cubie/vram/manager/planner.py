"""Deterministic placement kernel.

:func:`plan_placement` maps a logical allocation request onto physical devices
*before* CUDA execution. It is a pure function: given device state, current
residencies, and a request, it returns a :class:`PlacementDecision` without
mutating any input or invoking provider/worker code.

Policy baseline (correctness over cleverness):
  - Existing resident model: run on its current device if inference fits
    (evicting idle peers there only if needed).
  - Otherwise pick another device that fits ``weight + inference``, evicting
    idle residency where required (this is a MIGRATE for resident models, a
    PLACE for new ones).
  - Eviction candidates are idle resident models only, ordered by LRU.
  - If no valid placement exists, reject with a structured reason before CUDA.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence

from cubie.vram.manager.types import (
    AllocationRequest,
    DecisionKind,
    DeviceState,
    ModelResidency,
    PlacementDecision,
    RejectionReason,
    normalize_device_id,
)


@dataclass(frozen=True, slots=True)
class _Candidate:
    device_id: str
    evict_model_ids: tuple[str, ...]
    free_after_mb: int
    is_current: bool


def plan_placement(
    *,
    devices: Sequence[DeviceState],
    residencies: Sequence[ModelResidency],
    request: AllocationRequest,
) -> PlacementDecision:
    if not devices:
        return _reject(
            request, RejectionReason.NO_DEVICES, "no devices registered"
        )

    device_by_id = {device.device_id: device for device in devices}
    residencies_by_device = _group_residencies(device_by_id, residencies)
    current = _current_residency(residencies, request.model_id)

    # Capacity gate: weight + inference must physically fit on some device,
    # independent of what is currently resident. Reject before CUDA otherwise.
    max_capacity = max(device.capacity_mb for device in devices)
    if request.total_mb > max_capacity:
        return _reject(
            request,
            RejectionReason.EXCEEDS_ANY_DEVICE_CAPACITY,
            f"weight {request.weight_mb} + inference {request.inference_mb} "
            f"= {request.total_mb} MB exceeds max device capacity "
            f"{max_capacity} MB",
        )

    # Existing resident model: prefer its current device.
    in_place = _try_run_in_place(
        device_by_id=device_by_id,
        residencies_by_device=residencies_by_device,
        current=current,
        request=request,
    )
    if in_place is not None:
        return in_place

    # New/unloaded model, or resident model whose current device cannot fit:
    # search all devices for the best placement of weight + inference.
    best = _select_placement(
        devices=devices,
        residencies_by_device=residencies_by_device,
        request=request,
        current_device_id=current.device_id if current is not None else None,
    )
    if best is None:
        return _reject(
            request,
            RejectionReason.NO_PLACEMENT_AFTER_EVICTION,
            f"no device can fit weight {request.weight_mb} + inference "
            f"{request.inference_mb} MB even after evicting idle residency",
        )

    return _placement_decision(best=best, current=current, request=request)


def _reject(
    request: AllocationRequest,
    reason: RejectionReason,
    detail: str,
) -> PlacementDecision:
    return PlacementDecision(
        kind=DecisionKind.REJECT,
        model_id=request.model_id,
        rejection_reason=reason,
        detail=detail,
    )


def _group_residencies(
    device_by_id: dict[str, DeviceState],
    residencies: Sequence[ModelResidency],
) -> dict[str, list[ModelResidency]]:
    grouped: dict[str, list[ModelResidency]] = {
        device_id: [] for device_id in device_by_id
    }
    for residency in residencies:
        if residency.device_id in grouped:
            grouped[residency.device_id].append(residency)
    return grouped


def _try_run_in_place(
    *,
    device_by_id: dict[str, DeviceState],
    residencies_by_device: dict[str, list[ModelResidency]],
    current: ModelResidency | None,
    request: AllocationRequest,
) -> PlacementDecision | None:
    if current is None or not current.state.is_resident:
        return None
    device = device_by_id.get(current.device_id)
    if device is None:
        return None
    candidate = _evaluate_device(
        device=device,
        residencies_on_device=residencies_by_device[device.device_id],
        request=request,
        model_already_resident_here=True,
    )
    if candidate is None:
        return None
    return PlacementDecision(
        kind=DecisionKind.RUN_IN_PLACE,
        model_id=request.model_id,
        target_device_id=device.device_id,
        evict_model_ids=candidate.evict_model_ids,
        detail=_run_in_place_detail(candidate, request),
    )


def _placement_decision(
    *,
    best: _Candidate,
    current: ModelResidency | None,
    request: AllocationRequest,
) -> PlacementDecision:
    if current is not None and current.state.is_resident:
        return PlacementDecision(
            kind=DecisionKind.MIGRATE,
            model_id=request.model_id,
            target_device_id=best.device_id,
            evict_model_ids=best.evict_model_ids,
            migrated_from_device_id=current.device_id,
            detail=(
                f"migrate {request.model_id} from {current.device_id} to "
                f"{best.device_id}; evict {list(best.evict_model_ids)}"
            ),
        )

    return PlacementDecision(
        kind=DecisionKind.PLACE,
        model_id=request.model_id,
        target_device_id=best.device_id,
        evict_model_ids=best.evict_model_ids,
        detail=(
            f"place {request.model_id} on {best.device_id}; "
            f"evict {list(best.evict_model_ids)}"
        ),
    )


def _current_residency(
    residencies: Sequence[ModelResidency],
    model_id: str,
) -> ModelResidency | None:
    for residency in residencies:
        if residency.model_id == model_id and residency.state.is_resident:
            return residency
    return None


def _used_mb(device: DeviceState, residencies_on_device: Sequence[ModelResidency]) -> int:
    weight_used = sum(residency.weight_mb for residency in residencies_on_device)
    return weight_used + device.inference_mb


def _evaluate_device(
    *,
    device: DeviceState,
    residencies_on_device: Sequence[ModelResidency],
    request: AllocationRequest,
    model_already_resident_here: bool,
) -> _Candidate | None:
    """Return the minimal-eviction candidate for placing on ``device``.

    ``None`` means the device cannot fit the request even after evicting all
    idle peers. Weight and inference are accounted separately: when the model
    is already resident here only the inference working set must be found.
    """

    capacity = device.capacity_mb
    free_mb = capacity - _used_mb(device, residencies_on_device)

    needed_mb = (
        request.inference_mb
        if model_already_resident_here
        else request.weight_mb + request.inference_mb
    )

    if free_mb >= needed_mb:
        return _Candidate(
            device_id=device.device_id,
            evict_model_ids=(),
            free_after_mb=free_mb - needed_mb,
            is_current=model_already_resident_here,
        )

    # Free more room by evicting idle peers in LRU order. The requesting model
    # and any non-idle residency are protected.
    idle_peers = _idle_eviction_order(
        residencies_on_device=residencies_on_device,
        requester_model_id=request.model_id,
    )
    evicted: list[str] = []
    reclaimed = 0
    for peer in idle_peers:
        if free_mb + reclaimed >= needed_mb:
            break
        reclaimed += peer.weight_mb
        evicted.append(peer.model_id)

    if free_mb + reclaimed < needed_mb:
        return None

    return _Candidate(
        device_id=device.device_id,
        evict_model_ids=tuple(evicted),
        free_after_mb=free_mb + reclaimed - needed_mb,
        is_current=model_already_resident_here,
    )


def _idle_eviction_order(
    *,
    residencies_on_device: Sequence[ModelResidency],
    requester_model_id: str,
) -> list[ModelResidency]:
    idle = [
        residency
        for residency in residencies_on_device
        if residency.state.is_evictable and residency.model_id != requester_model_id
    ]
    # Deterministic LRU: oldest tick first, then model_id for stable ties.
    idle.sort(key=lambda residency: (residency.last_used_tick, residency.model_id))
    return idle


def _select_placement(
    *,
    devices: Sequence[DeviceState],
    residencies_by_device: dict[str, list[ModelResidency]],
    request: AllocationRequest,
    current_device_id: str | None,
) -> _Candidate | None:
    candidates: list[_Candidate] = []
    for device in devices:
        candidate = _evaluate_device(
            device=device,
            residencies_on_device=residencies_by_device[device.device_id],
            request=request,
            model_already_resident_here=False,
        )
        if candidate is not None:
            candidates.append(candidate)

    if not candidates:
        return None

    preferred = (
        normalize_device_id(request.preferred_device_id)
        if request.preferred_device_id is not None
        else None
    )

    def sort_key(candidate: _Candidate) -> tuple:
        return (
            len(candidate.evict_model_ids),  # fewest evictions first
            0 if candidate.device_id == preferred else 1,  # honor preference
            -candidate.free_after_mb,  # then most headroom (empty device wins)
            candidate.device_id,  # stable deterministic tiebreak
        )

    candidates.sort(key=sort_key)
    return candidates[0]


def _run_in_place_detail(candidate: _Candidate, request: AllocationRequest) -> str:
    if candidate.evict_model_ids:
        return (
            f"run {request.model_id} in place on {candidate.device_id}; "
            f"evict idle peers {list(candidate.evict_model_ids)}"
        )
    return (
        f"run {request.model_id} in place on {candidate.device_id}; "
        f"inference {request.inference_mb} MB fits"
    )
