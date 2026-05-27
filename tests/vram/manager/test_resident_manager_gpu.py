from __future__ import annotations

import gc
import sys
from pathlib import Path

import pytest

from cubie.vram.manager.cuda_backend import CudaBackend
from cubie.vram.manager.model import GenericModelDemandCalculator
from cubie.vram.manager.scheduler import ResidentManager
from cubie.vram.manager.types import DecisionKind, ResidencyState

_TOLERANCE_MB = 24


def _running_in_gpu_venv() -> bool:
    return ".venv-gpu" in Path(sys.executable).parts


pytestmark = pytest.mark.skipif(
    not _running_in_gpu_venv(),
    reason="ResidentManager GPU tests run through .venv-gpu/bin/python",
)


def _clear_cuda() -> None:
    import torch

    gc.collect()
    torch.cuda.empty_cache()
    torch.cuda.synchronize("cuda:0")


def _manager() -> tuple[ResidentManager, CudaBackend, str]:
    backend = CudaBackend()
    devices = backend.list_devices()
    if not devices:
        pytest.skip("CUDA is not available")
    calculator = GenericModelDemandCalculator()
    return (
        ResidentManager(backend, calculator, model_factory=calculator),
        backend,
        devices[0].device_id,
    )


def test_resident_manager_acquire_release_drives_real_cuda_memory() -> None:
    manager, backend, device_id = _manager()
    calculator = GenericModelDemandCalculator()
    demand = calculator.vram_demand("fixed-footprint", {})
    result = None
    try:
        _clear_cuda()
        before = backend.memory_info(device_id)
        result = manager.acquire("fixed-footprint", {})
        after_acquire = backend.memory_info(device_id)

        assert result.accepted
        assert result.decision.kind is DecisionKind.PLACE
        assert result.inference_allocation_id is not None
        assert manager.devices[0].inference_mb == demand.inference_mb
        assert manager.residencies[0].state is ResidencyState.RESIDENT_BUSY
        assert before.free_mb - after_acquire.free_mb >= (
            demand.weight_mb + demand.inference_mb - _TOLERANCE_MB
        )

        assert manager.release("fixed-footprint") is True
        after_release = backend.memory_info(device_id)
        assert manager.devices[0].inference_mb == 0
        assert manager.residencies[0].state is ResidencyState.RESIDENT_IDLE
        assert after_release.free_mb - after_acquire.free_mb >= (
            demand.inference_mb - _TOLERANCE_MB
        )
    finally:
        if result is not None and "fixed-footprint" in manager.active_model_ids:
            manager.release("fixed-footprint")
        backend.release_weight("fixed-footprint")
        _clear_cuda()
