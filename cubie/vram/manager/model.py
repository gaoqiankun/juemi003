"""Generic PyTorch models for live VRAM manager experiments.

These models are deliberately provider-agnostic, but they behave like real
PyTorch inference models: resident weight is held as ``nn.Parameter`` storage,
and each forward pass builds a temporary activation working set.
"""

from __future__ import annotations

import gc
from collections.abc import Mapping
from typing import Any

from cubie.vram.manager.backend import BackendUnavailableError
from cubie.vram.manager.types import (
    ProviderDemand,
    normalize_mb,
    normalize_model_id,
)

try:
    import torch
    from torch import nn
except ModuleNotFoundError:
    torch = None

    class _ModuleBase:  # type: ignore[no-redef]
        pass

    nn = None  # type: ignore[assignment]
else:
    _ModuleBase = nn.Module


_BYTES_PER_MB = 1024 * 1024
_FEATURE_WIDTH = 64


class GenericModel(_ModuleBase):  # type: ignore[misc, valid-type]
    """Base real ``nn.Module`` used by the live CUDA harness."""

    def __init__(self, model_id: str, weight_mb: int, inference_mb: int) -> None:
        torch_module = _require_torch()
        super().__init__()
        self.model_id = normalize_model_id(model_id)
        self.weight_mb = normalize_mb(weight_mb, minimum=1)
        self.base_inference_mb = normalize_mb(inference_mb)
        self._dtype = torch_module.float16

        element_count = _elements_for_mb(self.weight_mb, self._dtype)
        weight = torch_module.empty(element_count, dtype=self._dtype)
        weight.fill_(0.125)
        self.resident_weight = nn.Parameter(weight, requires_grad=False)
        self.proj_in = nn.Linear(
            _FEATURE_WIDTH,
            _FEATURE_WIDTH,
            bias=False,
            dtype=self._dtype,
        )
        self.proj_out = nn.Linear(
            _FEATURE_WIDTH,
            _FEATURE_WIDTH,
            bias=False,
            dtype=self._dtype,
        )
        for parameter in self.parameters():
            parameter.requires_grad_(False)
        self.eval()

    @property
    def device(self) -> Any:
        return self.resident_weight.device

    def load(self, device: str | object) -> "GenericModel":
        """Move resident parameters to a CUDA device."""

        return self.to(device)  # type: ignore[no-any-return]

    def unload(self) -> "GenericModel":
        """Move resident parameters back to CPU and release CUDA cache."""

        torch_module = _require_torch()
        previous_device = self.device
        self.to("cpu")
        if getattr(previous_device, "type", None) == "cuda":
            _flush_cuda(torch_module, previous_device)
        return self

    def vram_demand(
        self, model_id: str, options: Mapping[str, object]
    ) -> ProviderDemand:
        return GenericModelDemandCalculator().vram_demand(model_id, options)

    def run(self, options: Mapping[str, object] | None = None) -> object:
        """Run one inference pass using deterministic demand for ``options``."""

        torch_module = _require_torch()
        demand = self.vram_demand(self.model_id, options or {})
        with torch_module.inference_mode():
            return self.forward(demand.inference_mb)

    def forward(self, inference_mb: int) -> object:
        torch_module = _require_torch()
        requested_mb = normalize_mb(inference_mb)
        activation = _activation_tensor(
            torch_module,
            requested_mb,
            device=self.device,
            dtype=self._dtype,
        )

        feature = activation[:_FEATURE_WIDTH].reshape(1, _FEATURE_WIDTH)
        weight_scale = self.resident_weight[:_FEATURE_WIDTH].mean()
        for _ in range(3):
            feature = self.proj_out(torch_module.relu(self.proj_in(feature)))
            activation.mul_(1.0001).add_(weight_scale)

        return feature.float().mean() + activation[:_FEATURE_WIDTH].float().mean()


class FixedFootprintModel(GenericModel):
    """Fixed weight and fixed inference working set."""

    MODEL_ID = "fixed-footprint"
    WEIGHT_MB = 64
    INFERENCE_MB = 32

    def __init__(self) -> None:
        super().__init__(self.MODEL_ID, self.WEIGHT_MB, self.INFERENCE_MB)

    @classmethod
    def demand(
        cls, model_id: str, options: Mapping[str, object]
    ) -> ProviderDemand:  # noqa: ARG003
        return ProviderDemand(
            model_id=model_id,
            weight_mb=cls.WEIGHT_MB,
            inference_mb=cls.INFERENCE_MB,
        )


class OptionDrivenInferenceModel(GenericModel):
    """Fixed weight with inference size driven by opaque model options."""

    MODEL_ID = "option-driven"
    WEIGHT_MB = 72
    BASE_INFERENCE_MB = 16
    PER_TILE_MB = 12

    def __init__(self) -> None:
        super().__init__(
            self.MODEL_ID,
            self.WEIGHT_MB,
            self.BASE_INFERENCE_MB + self.PER_TILE_MB,
        )

    @classmethod
    def demand(cls, model_id: str, options: Mapping[str, object]) -> ProviderDemand:
        tile_count = normalize_mb(options.get("tile_count", 1), minimum=1)
        return ProviderDemand(
            model_id=model_id,
            weight_mb=cls.WEIGHT_MB,
            inference_mb=cls.BASE_INFERENCE_MB + tile_count * cls.PER_TILE_MB,
        )


class VariantWeightModel(GenericModel):
    """Same behavior class with weight footprint selected by model id."""

    WEIGHT_BY_MODEL_ID = {
        "variant-small": 48,
        "variant-large": 96,
    }
    INFERENCE_MB = 24

    def __init__(self, model_id: str) -> None:
        model_key = normalize_model_id(model_id)
        super().__init__(model_key, self.WEIGHT_BY_MODEL_ID[model_key], self.INFERENCE_MB)

    @classmethod
    def demand(cls, model_id: str, options: Mapping[str, object]) -> ProviderDemand:
        model_key = normalize_model_id(model_id)
        weight_mb = cls.WEIGHT_BY_MODEL_ID[model_key]
        return ProviderDemand(
            model_id=model_key,
            weight_mb=weight_mb,
            inference_mb=cls.INFERENCE_MB,
        )


class GenericModelDemandCalculator:
    """ModelDemandCalculator implementation for the generic test models."""

    def vram_demand(
        self, model_id: str, options: Mapping[str, object]
    ) -> ProviderDemand:
        model_key = normalize_model_id(model_id)
        if model_key == FixedFootprintModel.MODEL_ID:
            return FixedFootprintModel.demand(model_key, options)
        if model_key == OptionDrivenInferenceModel.MODEL_ID:
            return OptionDrivenInferenceModel.demand(model_key, options)
        if model_key in VariantWeightModel.WEIGHT_BY_MODEL_ID:
            return VariantWeightModel.demand(model_key, options)
        raise KeyError(f"unknown generic model id {model_id!r}")

    def create(self, model_id: str) -> GenericModel:
        model_key = normalize_model_id(model_id)
        if model_key == FixedFootprintModel.MODEL_ID:
            return FixedFootprintModel()
        if model_key == OptionDrivenInferenceModel.MODEL_ID:
            return OptionDrivenInferenceModel()
        if model_key in VariantWeightModel.WEIGHT_BY_MODEL_ID:
            return VariantWeightModel(model_key)
        raise KeyError(f"unknown generic model id {model_id!r}")


def _require_torch() -> Any:
    if torch is None or nn is None:
        raise BackendUnavailableError(
            "GenericModel requires torch in the active Python environment"
        )
    return torch


def _elements_for_mb(mb: int, dtype: object) -> int:
    torch_module = _require_torch()
    byte_count = normalize_mb(mb) * _BYTES_PER_MB
    return max(byte_count // torch_module.empty((), dtype=dtype).element_size(), 1)


def _activation_tensor(
    torch_module: object,
    requested_mb: int,
    *,
    device: object,
    dtype: object,
) -> object:
    elements = max(_elements_for_mb(requested_mb, dtype), _FEATURE_WIDTH)
    activation = torch_module.empty(elements, dtype=dtype, device=device)
    activation.fill_(0.25)
    return activation


def _flush_cuda(torch_module: object, device: object) -> None:
    gc.collect()
    torch_module.cuda.empty_cache()
    torch_module.cuda.synchronize(device)
