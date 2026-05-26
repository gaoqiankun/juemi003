"""Provider-facing demand seam.

The single public contract for VRAM demand is:

    model_id + opaque user options -> ProviderDemand(weight_mb, inference_mb)

A provider/model adapter owns this calculation end to end. The placement kernel
consumes the resulting :class:`~cubie.vram.manager.types.ProviderDemand` and
never inspects option semantics (mesh face count, downsample face count,
resolution, quality, ...). Weight residency and inference working set stay
separate in the result.
"""

from __future__ import annotations

from typing import Mapping, Protocol, runtime_checkable

from cubie.vram.manager.types import ProviderDemand, normalize_model_id


@runtime_checkable
class ModelDemandCalculator(Protocol):
    """Maps a model id + opaque options to a deterministic ``ProviderDemand``.

    This is the first-class demand API: one call owns the whole mapping, so the
    allocator never needs to understand individual option keys. The same
    ``model_id`` and ``options`` must always yield the same demand, and the
    returned demand keeps ``weight_mb`` and ``inference_mb`` separate.
    """

    def vram_demand(
        self, model_id: str, options: Mapping[str, object]
    ) -> ProviderDemand: ...


def resolve_demand(
    calculator: ModelDemandCalculator,
    model_id: str,
    options: Mapping[str, object] | None = None,
) -> ProviderDemand:
    """Resolve deterministic demand for a model + task options.

    Thin, option-agnostic entry point: it defaults options to empty and
    delegates the whole calculation to ``calculator``. Options are passed
    through opaquely and never parsed here. The returned demand must be for the
    requested model; a mismatch is a contract violation.
    """

    demand = calculator.vram_demand(model_id, options or {})
    expected = normalize_model_id(model_id)
    if demand.model_id != expected:
        raise ValueError(
            f"demand calculator returned model_id {demand.model_id!r} "
            f"for requested {expected!r}"
        )
    return demand
