from __future__ import annotations

import sys
from pathlib import Path

import pytest

from cubie.vram.manager.backend import AllocationKind
from cubie.vram.manager.cuda_backend import CudaBackend


def _running_in_gpu_venv() -> bool:
    return ".venv-gpu" in Path(sys.executable).parts


pytestmark = pytest.mark.skipif(
    not _running_in_gpu_venv(),
    reason="CudaBackend GPU tests run through .venv-gpu/bin/python",
)


def _cuda_backend() -> tuple[CudaBackend, str]:
    backend = CudaBackend()
    devices = backend.list_devices()
    if not devices:
        pytest.skip("CUDA is not available")
    return backend, devices[0].device_id


def test_cuda_backend_reports_real_memory_from_cuda() -> None:
    backend, device_id = _cuda_backend()
    device = backend.list_devices()[0]
    memory = backend.memory_info(device_id)

    assert device.device_id == device_id
    assert device.total_mb == memory.total_mb
    assert memory.total_mb > 0
    assert 0 < memory.free_mb <= memory.total_mb


def test_cuda_backend_allocates_and_releases_real_vram() -> None:
    backend, device_id = _cuda_backend()
    weight = None
    inference = None

    before = backend.memory_info(device_id)
    try:
        weight = backend.load_weight("m2-probe", device_id, weight_mb=64)
        after_weight = backend.memory_info(device_id)

        inference = backend.allocate_inference("m2-probe", device_id, inference_mb=32)
        after_inference = backend.memory_info(device_id)

        assert weight.kind is AllocationKind.WEIGHT
        assert inference.kind is AllocationKind.INFERENCE
        assert before.free_mb - after_weight.free_mb >= 48
        assert after_weight.free_mb - after_inference.free_mb >= 24

        backend.release_inference(inference.allocation_id)
        inference = None
        after_inference_release = backend.memory_info(device_id)
        assert after_inference_release.free_mb - after_inference.free_mb >= 24

        backend.release_weight("m2-probe")
        weight = None
        after_weight_release = backend.memory_info(device_id)
        assert after_weight_release.free_mb >= after_inference_release.free_mb
        assert before.free_mb - after_weight_release.free_mb <= 128
    finally:
        if inference is not None:
            backend.release_inference(inference.allocation_id)
        if weight is not None:
            backend.release_weight("m2-probe")
