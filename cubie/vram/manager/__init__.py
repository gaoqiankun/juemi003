"""Generic VRAM allocation + model-scheduling kernel.

Treats Cubie GPU memory as a model-level virtual memory system: a provider/model
adapter declares deterministic demand via a single seam
(``model_id + options -> ProviderDemand``), and a pure placement kernel maps
logical allocations onto physical devices before CUDA execution. Runtime OOM is
a fault path, not the capacity planner.

This kernel is standalone; it does not replace the legacy
:mod:`cubie.vram.allocator` in this step.
"""

from __future__ import annotations

from cubie.vram.manager.demand import ModelDemandCalculator, resolve_demand
from cubie.vram.manager.planner import plan_placement
from cubie.vram.manager.simulation import (
    apply_decision,
    device_used_mb,
    release_lease,
)
from cubie.vram.manager.types import (
    AllocationRequest,
    DecisionKind,
    DeviceState,
    ModelResidency,
    PlacementDecision,
    ProviderDemand,
    RejectionReason,
    ResidencyState,
    normalize_device_id,
    normalize_mb,
    normalize_model_id,
)

__all__ = (
    "AllocationRequest",
    "DecisionKind",
    "DeviceState",
    "ModelDemandCalculator",
    "ModelResidency",
    "PlacementDecision",
    "ProviderDemand",
    "RejectionReason",
    "ResidencyState",
    "apply_decision",
    "device_used_mb",
    "normalize_device_id",
    "normalize_mb",
    "normalize_model_id",
    "plan_placement",
    "release_lease",
    "resolve_demand",
)
