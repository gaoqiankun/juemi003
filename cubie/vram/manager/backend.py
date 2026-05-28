"""Runtime backend seam for stateful VRAM execution.

The pure placement kernel decides *where* a model should run. A backend owns
the physical side effects: discovering devices, reading real memory, loading
resident weight, acquiring inference working sets, and releasing both.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Protocol, runtime_checkable

from cubie.vram.manager.types import (
    normalize_device_id,
    normalize_mb,
    normalize_model_id,
)


class AllocationKind(str, Enum):
    WEIGHT = "weight"
    INFERENCE = "inference"


@dataclass(frozen=True, slots=True)
class BackendDevice:
    """A CUDA device visible to the runtime backend."""

    device_id: str
    total_mb: int
    name: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "device_id", normalize_device_id(self.device_id))
        object.__setattr__(self, "total_mb", normalize_mb(self.total_mb, minimum=1))
        object.__setattr__(self, "name", str(self.name))


@dataclass(frozen=True, slots=True)
class BackendMemory:
    """Real memory snapshot from the backend."""

    device_id: str
    free_mb: int
    total_mb: int

    def __post_init__(self) -> None:
        object.__setattr__(self, "device_id", normalize_device_id(self.device_id))
        object.__setattr__(self, "free_mb", normalize_mb(self.free_mb))
        object.__setattr__(self, "total_mb", normalize_mb(self.total_mb, minimum=1))

    @property
    def used_mb(self) -> int:
        return max(self.total_mb - self.free_mb, 0)


@dataclass(frozen=True, slots=True)
class BackendAllocation:
    """Handle for a physical weight or inference allocation."""

    allocation_id: str
    model_id: str
    device_id: str
    kind: AllocationKind
    requested_mb: int

    def __post_init__(self) -> None:
        object.__setattr__(self, "allocation_id", str(self.allocation_id))
        object.__setattr__(self, "model_id", normalize_model_id(self.model_id))
        object.__setattr__(self, "device_id", normalize_device_id(self.device_id))
        object.__setattr__(self, "kind", AllocationKind(self.kind))
        object.__setattr__(self, "requested_mb", normalize_mb(self.requested_mb))


class BackendError(RuntimeError):
    """Base error for physical backend failures."""


class BackendUnavailableError(BackendError):
    """Raised when a backend dependency or CUDA device is unavailable."""


class BackendOOMError(BackendError):
    """Raised when the physical backend hits CUDA OOM despite planning."""


@runtime_checkable
class Backend(Protocol):
    """Physical runtime API used by the future resident manager.

    ``payload`` is intentionally opaque so M3 can pass a real ``nn.Module`` or
    activation object while M2 can use backend-owned placeholder allocations.
    """

    def list_devices(self) -> tuple[BackendDevice, ...]:
        """Return the backend-visible device set."""

    def memory_info(self, device_id: str) -> BackendMemory:
        """Return real free/total memory for ``device_id``."""

    def load_weight(
        self,
        model_id: str,
        device_id: str,
        weight_mb: int,
        payload: object | None = None,
    ) -> BackendAllocation:
        """Make model weight resident on ``device_id``."""

    def allocate_inference(
        self,
        model_id: str,
        device_id: str,
        inference_mb: int,
        payload: object | None = None,
    ) -> BackendAllocation:
        """Acquire a physical inference working set on ``device_id``."""

    def release_weight(self, model_id: str) -> None:
        """Release resident weight for ``model_id``."""

    def release_inference(self, allocation_id: str) -> None:
        """Release a physical inference working set."""

    def empty_cache(self, device_id: str) -> None:
        """Release backend-owned cached CUDA memory for ``device_id``."""
