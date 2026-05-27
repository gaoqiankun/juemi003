from __future__ import annotations

import gc
import sys
from pathlib import Path

import pytest

from cubie.vram.manager.demand import ModelDemandCalculator, resolve_demand
from cubie.vram.manager.model import GenericModelDemandCalculator

_BYTES_PER_MB = 1024 * 1024
_TOLERANCE_MB = 8


def _running_in_gpu_venv() -> bool:
    return ".venv-gpu" in Path(sys.executable).parts


pytestmark = pytest.mark.skipif(
    not _running_in_gpu_venv(),
    reason="GenericModel GPU tests run through .venv-gpu/bin/python",
)


def _torch():
    import torch

    if not torch.cuda.is_available():
        pytest.skip("CUDA is not available")
    return torch


def _clear_cuda(torch, device) -> None:  # noqa: ANN001
    gc.collect()
    torch.cuda.empty_cache()
    torch.cuda.synchronize(device)


def _allocated_mb(torch, device) -> int:  # noqa: ANN001
    return int(torch.cuda.memory_allocated(device) // _BYTES_PER_MB)


def test_generic_model_demand_is_deterministic_across_profiles() -> None:
    calculator = GenericModelDemandCalculator()

    assert isinstance(calculator, ModelDemandCalculator)
    assert resolve_demand(calculator, "fixed-footprint", {}) == resolve_demand(
        calculator,
        "fixed-footprint",
        {"ignored": "option"},
    )

    low = resolve_demand(calculator, "option-driven", {"tile_count": 1})
    high = resolve_demand(calculator, "option-driven", {"tile_count": 4})
    assert low.weight_mb == high.weight_mb
    assert high.inference_mb > low.inference_mb

    small = resolve_demand(calculator, "variant-small", {})
    large = resolve_demand(calculator, "variant-large", {})
    assert large.weight_mb > small.weight_mb
    assert large.inference_mb == small.inference_mb


def test_generic_model_load_run_unload_allocates_real_cuda_memory() -> None:
    torch = _torch()
    device = torch.device("cuda:0")
    _clear_cuda(torch, device)

    calculator = GenericModelDemandCalculator()
    demand = resolve_demand(calculator, "fixed-footprint", {})
    model = calculator.create("fixed-footprint")
    output = None
    before_load_mb = _allocated_mb(torch, device)

    try:
        model.load(device)
        torch.cuda.synchronize(device)
        after_load_mb = _allocated_mb(torch, device)

        assert isinstance(model, torch.nn.Module)
        assert after_load_mb - before_load_mb >= demand.weight_mb - _TOLERANCE_MB

        torch.cuda.reset_peak_memory_stats(device)
        before_run_mb = _allocated_mb(torch, device)
        output = model.run({})
        torch.cuda.synchronize(device)
        peak_run_mb = int(torch.cuda.max_memory_allocated(device) // _BYTES_PER_MB)
        after_run_mb = _allocated_mb(torch, device)

        assert output.device.type == "cuda"
        assert peak_run_mb - before_run_mb >= demand.inference_mb - _TOLERANCE_MB
        assert after_run_mb - before_run_mb <= _TOLERANCE_MB
    finally:
        output = None
        model.unload()
        del model
        _clear_cuda(torch, device)

    after_unload_mb = _allocated_mb(torch, device)
    assert after_unload_mb - before_load_mb <= _TOLERANCE_MB


def test_option_driven_model_forward_peak_tracks_inference_demand() -> None:
    torch = _torch()
    device = torch.device("cuda:0")
    _clear_cuda(torch, device)

    calculator = GenericModelDemandCalculator()
    model = calculator.create("option-driven")
    model.load(device)

    try:
        low_options = {"tile_count": 1}
        high_options = {"tile_count": 4}
        low_demand = resolve_demand(calculator, "option-driven", low_options)
        high_demand = resolve_demand(calculator, "option-driven", high_options)

        low_peak_mb, low_after_mb = _run_peak_delta_mb(torch, device, model, low_options)
        high_peak_mb, high_after_mb = _run_peak_delta_mb(
            torch,
            device,
            model,
            high_options,
        )

        assert low_peak_mb >= low_demand.inference_mb - _TOLERANCE_MB
        assert high_peak_mb >= high_demand.inference_mb - _TOLERANCE_MB
        assert high_peak_mb - low_peak_mb >= (
            high_demand.inference_mb - low_demand.inference_mb - _TOLERANCE_MB
        )
        assert low_after_mb <= _TOLERANCE_MB
        assert high_after_mb <= _TOLERANCE_MB
    finally:
        model.unload()
        del model
        _clear_cuda(torch, device)


def _run_peak_delta_mb(torch, device, model, options) -> tuple[int, int]:  # noqa: ANN001
    _clear_cuda(torch, device)
    torch.cuda.reset_peak_memory_stats(device)
    before_mb = _allocated_mb(torch, device)
    output = model.run(options)
    torch.cuda.synchronize(device)
    peak_mb = int(torch.cuda.max_memory_allocated(device) // _BYTES_PER_MB)
    after_mb = _allocated_mb(torch, device)
    assert output.device.type == "cuda"
    del output
    _clear_cuda(torch, device)
    return peak_mb - before_mb, after_mb - before_mb
