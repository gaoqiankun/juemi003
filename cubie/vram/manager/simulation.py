"""Logical state evolution for the VRAM placement kernel.

A deterministic, CUDA-free reducer that applies a :class:`PlacementDecision` to
fake device + residency state. This is how a scheduler's *logical* model evolves
after the pure kernel returns a decision; it performs no physical load/unload
and never touches CUDA or provider code.

Two transitions are enough to drive a realistic workload:

  - :func:`apply_decision` — commit an accepted placement: drop evicted idle
    residency, (re)place the requesting model on its target device as
    ``RESIDENT_BUSY``, and acquire its inference lease.
  - :func:`release_lease` — task finished: release the inference lease and mark
    the model ``RESIDENT_IDLE`` again.

Rejected decisions are committed as no-ops, so a caller can apply every decision
uniformly and trust that rejections leave state untouched.
"""

from __future__ import annotations

import dataclasses
from typing import Sequence

from cubie.vram.manager.types import (
    AllocationRequest,
    DeviceState,
    ModelResidency,
    PlacementDecision,
    ResidencyState,
    normalize_model_id,
)


def device_used_mb(
    device: DeviceState,
    residencies: Sequence[ModelResidency],
) -> int:
    """Weight residency on ``device`` plus its active inference leases."""
    weight = sum(
        residency.weight_mb
        for residency in residencies
        if residency.device_id == device.device_id
    )
    return weight + device.inference_mb


def apply_decision(
    *,
    devices: Sequence[DeviceState],
    residencies: Sequence[ModelResidency],
    request: AllocationRequest,
    decision: PlacementDecision,
    tick: int,
) -> tuple[list[DeviceState], list[ModelResidency]]:
    """Commit ``decision`` for ``request`` against the given state.

    Returns fresh ``(devices, residencies)`` lists; the inputs are never
    mutated. A rejected decision returns equal copies (a no-op), so capacity is
    never affected by a placement the kernel refused.
    """

    if decision.is_rejected or decision.target_device_id is None:
        return list(devices), list(residencies)

    target = decision.target_device_id
    evicted = set(decision.evict_model_ids)

    next_residencies: list[ModelResidency] = []
    for residency in residencies:
        # Drop any prior residency of the requesting model (covers migrate-from
        # and re-placement); it is re-added on the target below.
        if residency.model_id == request.model_id:
            continue
        # Drop evicted idle peers on the target device.
        if residency.model_id in evicted and residency.device_id == target:
            continue
        next_residencies.append(residency)

    next_residencies.append(
        ModelResidency(
            model_id=request.model_id,
            device_id=target,
            weight_mb=request.weight_mb,
            state=ResidencyState.RESIDENT_BUSY,
            last_used_tick=tick,
        )
    )

    next_devices = [
        dataclasses.replace(
            device, inference_mb=device.inference_mb + request.inference_mb
        )
        if device.device_id == target
        else device
        for device in devices
    ]
    return next_devices, next_residencies


def release_lease(
    *,
    devices: Sequence[DeviceState],
    residencies: Sequence[ModelResidency],
    model_id: str,
    inference_mb: int,
    tick: int,
) -> tuple[list[DeviceState], list[ModelResidency]]:
    """Release a finished task's inference lease and idle its model.

    The model's weight stays resident (now ``RESIDENT_IDLE`` and eligible for
    LRU eviction); only the inference working set is freed on its device.
    """

    model_id = normalize_model_id(model_id)
    device_id = next(
        (
            residency.device_id
            for residency in residencies
            if residency.model_id == model_id and residency.state.is_resident
        ),
        None,
    )

    next_residencies = [
        dataclasses.replace(
            residency,
            state=ResidencyState.RESIDENT_IDLE,
            last_used_tick=tick,
        )
        if residency.model_id == model_id and residency.state.is_resident
        else residency
        for residency in residencies
    ]

    next_devices = [
        dataclasses.replace(
            device, inference_mb=max(device.inference_mb - inference_mb, 0)
        )
        if device_id is not None and device.device_id == device_id
        else device
        for device in devices
    ]
    return next_devices, next_residencies
