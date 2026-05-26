"""Core value types for the generic VRAM placement kernel.

These types describe the model-level virtual memory system: provider demand,
physical device state, model residency, an allocation request, and a pure
placement decision. They carry no behaviour and never touch CUDA.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum


def normalize_model_id(model_id: str) -> str:
    return str(model_id).strip().lower()


def normalize_device_id(device_id: str) -> str:
    return str(device_id).strip()


def normalize_mb(value: object, *, minimum: int = 0) -> int:
    try:
        normalized = int(float(value))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        normalized = minimum
    return max(normalized, minimum)


class ResidencyState(str, Enum):
    """Lifecycle of a model's weight residency on a device.

    Only ``RESIDENT_IDLE`` models are eviction candidates. Loading, busy,
    evicting, and the active requester are protected.
    """

    UNLOADED = "unloaded"
    LOADING = "loading"
    RESIDENT_IDLE = "resident_idle"
    RESIDENT_BUSY = "resident_busy"
    EVICTING = "evicting"

    @property
    def is_evictable(self) -> bool:
        return self is ResidencyState.RESIDENT_IDLE

    @property
    def is_resident(self) -> bool:
        return self in (ResidencyState.RESIDENT_IDLE, ResidencyState.RESIDENT_BUSY)


class DecisionKind(str, Enum):
    RUN_IN_PLACE = "run_in_place"
    PLACE = "place"
    MIGRATE = "migrate"
    REJECT = "reject"


class RejectionReason(str, Enum):
    EXCEEDS_ANY_DEVICE_CAPACITY = "exceeds_any_device_capacity"
    NO_PLACEMENT_AFTER_EVICTION = "no_placement_after_eviction"
    NO_DEVICES = "no_devices"


@dataclass(frozen=True, slots=True)
class ProviderDemand:
    """Deterministic, provider-owned VRAM demand for a model + task.

    ``weight_mb`` is the resident model footprint; ``inference_mb`` is the
    per-task working set. The kernel keeps them separate and never inspects
    model-specific options to derive them.
    """

    model_id: str
    weight_mb: int
    inference_mb: int

    def __post_init__(self) -> None:
        object.__setattr__(self, "model_id", normalize_model_id(self.model_id))
        object.__setattr__(self, "weight_mb", normalize_mb(self.weight_mb, minimum=1))
        object.__setattr__(
            self, "inference_mb", normalize_mb(self.inference_mb, minimum=0)
        )


@dataclass(frozen=True, slots=True)
class ModelResidency:
    """A model's weight residency on a specific device."""

    model_id: str
    device_id: str
    weight_mb: int
    state: ResidencyState
    last_used_tick: int = 0

    def __post_init__(self) -> None:
        object.__setattr__(self, "model_id", normalize_model_id(self.model_id))
        object.__setattr__(self, "device_id", normalize_device_id(self.device_id))
        object.__setattr__(self, "weight_mb", normalize_mb(self.weight_mb, minimum=0))


@dataclass(frozen=True, slots=True)
class DeviceState:
    """Physical GPU budget snapshot.

    ``inference_mb`` is the sum of active inference leases on this device.
    Resident weight is supplied separately via :class:`ModelResidency` records
    so that residency is the single source of truth for weight occupancy.
    """

    device_id: str
    total_mb: int
    reserved_mb: int = 0
    external_mb: int = 0
    inference_mb: int = 0

    def __post_init__(self) -> None:
        object.__setattr__(self, "device_id", normalize_device_id(self.device_id))
        object.__setattr__(self, "total_mb", normalize_mb(self.total_mb, minimum=1))
        object.__setattr__(self, "reserved_mb", normalize_mb(self.reserved_mb))
        object.__setattr__(self, "external_mb", normalize_mb(self.external_mb))
        object.__setattr__(self, "inference_mb", normalize_mb(self.inference_mb))

    @property
    def capacity_mb(self) -> int:
        """VRAM physically available to Cubie weight + inference."""
        return max(self.total_mb - self.reserved_mb - self.external_mb, 0)


@dataclass(frozen=True, slots=True)
class AllocationRequest:
    """A request to place a model and reserve its inference working set."""

    model_id: str
    weight_mb: int
    inference_mb: int
    preferred_device_id: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "model_id", normalize_model_id(self.model_id))
        object.__setattr__(self, "weight_mb", normalize_mb(self.weight_mb, minimum=1))
        object.__setattr__(
            self, "inference_mb", normalize_mb(self.inference_mb, minimum=0)
        )
        if self.preferred_device_id is not None:
            object.__setattr__(
                self,
                "preferred_device_id",
                normalize_device_id(self.preferred_device_id),
            )

    @classmethod
    def from_demand(
        cls,
        demand: ProviderDemand,
        *,
        preferred_device_id: str | None = None,
    ) -> "AllocationRequest":
        return cls(
            model_id=demand.model_id,
            weight_mb=demand.weight_mb,
            inference_mb=demand.inference_mb,
            preferred_device_id=preferred_device_id,
        )

    @property
    def total_mb(self) -> int:
        return self.weight_mb + self.inference_mb


@dataclass(frozen=True, slots=True)
class PlacementDecision:
    """Pure placement result. Performs no physical load/unload itself."""

    kind: DecisionKind
    model_id: str
    target_device_id: str | None = None
    evict_model_ids: tuple[str, ...] = field(default_factory=tuple)
    migrated_from_device_id: str | None = None
    rejection_reason: RejectionReason | None = None
    detail: str = ""

    @property
    def is_rejected(self) -> bool:
        return self.kind is DecisionKind.REJECT

    @property
    def requires_eviction(self) -> bool:
        return bool(self.evict_model_ids)
