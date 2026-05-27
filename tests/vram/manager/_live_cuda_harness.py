from __future__ import annotations

import gc
import json
import os
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from cubie.vram.manager.backend import (
    BackendAllocation,
    BackendDevice,
    BackendMemory,
    BackendOOMError,
)
from cubie.vram.manager.cuda_backend import CudaBackend
from cubie.vram.manager.model import GenericModelDemandCalculator
from cubie.vram.manager.scheduler import ResidentManager
from cubie.vram.manager.types import ProviderDemand, normalize_model_id

BYTES_PER_MB = 1024 * 1024
RECONCILE_TOLERANCE_MB = 160
FORWARD_TOLERANCE_MB = 64


@dataclass(frozen=True, slots=True)
class Demand:
    weight_mb: int
    inference_mb: int


class StaticDemandCalculator:
    def __init__(self, demands: Mapping[str, Demand]) -> None:
        self._demands = {
            normalize_model_id(model_id): demand
            for model_id, demand in demands.items()
        }

    def vram_demand(
        self,
        model_id: str,
        options: Mapping[str, object],
    ) -> ProviderDemand:
        demand = self._demands[normalize_model_id(model_id)]
        return ProviderDemand(model_id, demand.weight_mb, demand.inference_mb)


class CountingCudaBackend:
    def __init__(
        self,
        delegate: CudaBackend | None = None,
        *,
        fail_inference_for: set[str] | None = None,
        sleep_seconds: float = 0.0,
    ) -> None:
        self.delegate = delegate or CudaBackend()
        self.calls: list[str] = []
        self.loaded_weights: set[str] = set()
        self.active_inference: set[str] = set()
        self.fail_inference_for = {
            normalize_model_id(model_id) for model_id in (fail_inference_for or set())
        }
        self.sleep_seconds = sleep_seconds
        self._active_backend_writes = 0
        self.max_active_backend_writes = 0
        self._lock = threading.Lock()

    def list_devices(self) -> tuple[BackendDevice, ...]:
        return self.delegate.list_devices()

    def memory_info(self, device_id: str) -> BackendMemory:
        return self.delegate.memory_info(device_id)

    def load_weight(
        self,
        model_id: str,
        device_id: str,
        weight_mb: int,
        payload: object | None = None,
    ) -> BackendAllocation:
        model_key = normalize_model_id(model_id)
        self._enter_write()
        try:
            self.calls.append(f"load:{model_key}:{device_id}:{weight_mb}")
            allocation = self.delegate.load_weight(
                model_key,
                device_id,
                weight_mb,
                payload=payload,
            )
            self.loaded_weights.add(model_key)
            return allocation
        finally:
            self._leave_write()

    def allocate_inference(
        self,
        model_id: str,
        device_id: str,
        inference_mb: int,
        payload: object | None = None,
    ) -> BackendAllocation:
        model_key = normalize_model_id(model_id)
        self._enter_write()
        try:
            self.calls.append(f"inference:{model_key}:{device_id}:{inference_mb}")
            if model_key in self.fail_inference_for:
                raise BackendOOMError(f"forced inference failure for {model_key}")
            allocation = self.delegate.allocate_inference(
                model_key,
                device_id,
                inference_mb,
                payload=payload,
            )
            self.active_inference.add(allocation.allocation_id)
            return allocation
        finally:
            self._leave_write()

    def release_weight(self, model_id: str) -> None:
        model_key = normalize_model_id(model_id)
        self.calls.append(f"release-weight:{model_key}")
        self.delegate.release_weight(model_key)
        self.loaded_weights.discard(model_key)

    def release_inference(self, allocation_id: str) -> None:
        self.calls.append(f"release-inference:{allocation_id}")
        self.delegate.release_inference(allocation_id)
        self.active_inference.discard(allocation_id)

    def _enter_write(self) -> None:
        with self._lock:
            self._active_backend_writes += 1
            self.max_active_backend_writes = max(
                self.max_active_backend_writes,
                self._active_backend_writes,
            )
        if self.sleep_seconds:
            time.sleep(self.sleep_seconds)

    def _leave_write(self) -> None:
        with self._lock:
            self._active_backend_writes -= 1


class LogicalCapacityBackend(CountingCudaBackend):
    def __init__(
        self,
        *,
        capacity_mb: int,
        fail_inference_for: set[str] | None = None,
        sleep_seconds: float = 0.0,
    ) -> None:
        super().__init__(
            fail_inference_for=fail_inference_for,
            sleep_seconds=sleep_seconds,
        )
        self.capacity_mb = capacity_mb
        self._baseline_used_mb: dict[str, int] = {}

    def list_devices(self) -> tuple[BackendDevice, ...]:
        return tuple(
            BackendDevice(device.device_id, self.capacity_mb, device.name)
            for device in super().list_devices()
        )

    def memory_info(self, device_id: str) -> BackendMemory:
        memory = super().memory_info(device_id)
        baseline = self._baseline_used_mb.setdefault(device_id, memory.used_mb)
        logical_used = max(memory.used_mb - baseline, 0)
        return BackendMemory(
            memory.device_id,
            max(self.capacity_mb - logical_used, 0),
            self.capacity_mb,
        )


def torch_and_device() -> tuple[Any, Any]:
    import torch

    if not torch.cuda.is_available():
        pytest.skip("CUDA is not available")
    return torch, torch.device("cuda:0")


def clear_cuda() -> None:
    torch, device = torch_and_device()
    gc.collect()
    torch.cuda.empty_cache()
    torch.cuda.synchronize(device)


def make_manager(
    *,
    capacity_mb: int,
    backend: CountingCudaBackend | None = None,
    calculator: object | None = None,
    model_factory: object | None = None,
) -> tuple[ResidentManager, CountingCudaBackend, str]:
    clear_cuda()
    live_backend = backend or LogicalCapacityBackend(capacity_mb=capacity_mb)
    devices = live_backend.list_devices()
    if not devices:
        pytest.skip("CUDA is not available")
    demand_calculator = calculator or GenericModelDemandCalculator()
    factory = model_factory if model_factory is not None else demand_calculator
    manager = ResidentManager(live_backend, demand_calculator, model_factory=factory)
    return manager, live_backend, devices[0].device_id


def assert_reconciled(
    manager: ResidentManager,
    scenario: str,
    *,
    tolerance_mb: int = RECONCILE_TOLERANCE_MB,
) -> dict[str, int | str]:
    probe = manager.refresh_probes()[0]
    assert abs(probe.drift_mb) <= tolerance_mb
    values: dict[str, int | str] = {
        "scenario": scenario,
        "ledger_mb": probe.ledger_used_mb,
        "observed_used_mb": probe.observed_used_mb,
        "free_mb": probe.free_mb,
        "external_mb": probe.external_mb,
        "drift_mb": probe.drift_mb,
        "tolerance_mb": tolerance_mb,
    }
    record_observation(**values)
    return values


def run_real_forward(
    manager: ResidentManager,
    model_id: str,
    options: Mapping[str, object],
) -> tuple[int, int]:
    torch, device = torch_and_device()
    clear_cuda()
    torch.cuda.reset_peak_memory_stats(device)
    before_mb = int(torch.cuda.memory_allocated(device) // BYTES_PER_MB)
    model = manager._models[normalize_model_id(model_id)]  # noqa: SLF001
    output = model.run(options)
    torch.cuda.synchronize(device)
    peak_mb = int(torch.cuda.max_memory_allocated(device) // BYTES_PER_MB)
    after_mb = int(torch.cuda.memory_allocated(device) // BYTES_PER_MB)
    assert output.device.type == "cuda"
    del output
    clear_cuda()
    return peak_mb - before_mb, after_mb - before_mb


def cleanup(manager: ResidentManager, backend: CountingCudaBackend) -> None:
    for model_id in list(manager.active_model_ids):
        manager.release(model_id)
    for model_id in list(backend.loaded_weights):
        backend.release_weight(model_id)
    clear_cuda()


def record_observation(**values: int | str) -> None:
    path = os.environ.get("VRAM_M5_OBS_PATH")
    if not path:
        return
    output_path = Path(path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(values, sort_keys=True) + "\n")
