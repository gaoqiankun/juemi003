from __future__ import annotations

from typing import Mapping

import pytest

from cubie.vram.manager import (
    AllocationRequest,
    ModelDemandCalculator,
    ProviderDemand,
    resolve_demand,
)

from .constants import SCALED_TRELLIS2_WEIGHT_MB


class _FaceCountModel:
    """A model adapter that owns its option semantics.

    The kernel never sees ``face_count``; only this calculator parses it.
    """

    def vram_demand(
        self, model_id: str, options: Mapping[str, object]
    ) -> ProviderDemand:
        face_count = int(options.get("face_count", 0))
        return ProviderDemand(
            model_id=model_id,
            weight_mb=SCALED_TRELLIS2_WEIGHT_MB,
            inference_mb=2_000 + face_count // 1_000,
        )


def test_calculator_satisfies_protocol() -> None:
    assert isinstance(_FaceCountModel(), ModelDemandCalculator)


def test_resolve_demand_maps_model_and_options_to_split_demand() -> None:
    demand = resolve_demand(
        _FaceCountModel(),
        model_id="Trellis2",
        options={"face_count": 50_000},
    )
    assert isinstance(demand, ProviderDemand)
    assert demand.model_id == "trellis2"  # normalized
    assert demand.weight_mb == SCALED_TRELLIS2_WEIGHT_MB
    assert demand.inference_mb == 2_050


def test_resolve_demand_defaults_options_to_empty() -> None:
    demand = resolve_demand(_FaceCountModel(), model_id="m")
    assert demand.inference_mb == 2_000


def test_resolve_demand_is_deterministic_for_same_inputs() -> None:
    first = resolve_demand(_FaceCountModel(), "m", {"face_count": 10_000})
    second = resolve_demand(_FaceCountModel(), "m", {"face_count": 10_000})
    assert first == second


def test_changing_options_changes_only_inference() -> None:
    low = resolve_demand(_FaceCountModel(), "m", {"face_count": 0})
    high = resolve_demand(_FaceCountModel(), "m", {"face_count": 100_000})
    assert low.weight_mb == high.weight_mb
    assert high.inference_mb > low.inference_mb


def test_resolve_demand_rejects_mismatched_model_id() -> None:
    class _Wrong:
        def vram_demand(self, model_id, options):  # noqa: ARG002
            return ProviderDemand(model_id="other", weight_mb=1, inference_mb=1)

    with pytest.raises(ValueError, match="model_id"):
        resolve_demand(_Wrong(), model_id="asked")


def test_allocation_request_from_demand_preserves_split() -> None:
    demand = resolve_demand(_FaceCountModel(), "m", {"face_count": 10_000})
    request = AllocationRequest.from_demand(demand, preferred_device_id="1")
    assert request.weight_mb == demand.weight_mb
    assert request.inference_mb == demand.inference_mb
    assert request.total_mb == demand.weight_mb + demand.inference_mb
    assert request.preferred_device_id == "1"
