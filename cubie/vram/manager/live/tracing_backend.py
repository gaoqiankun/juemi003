from __future__ import annotations

import threading
import time

from cubie.vram.manager.backend import BackendAllocation, BackendDevice, BackendMemory
from cubie.vram.manager.cuda_backend import CudaBackend
from cubie.vram.manager.types import normalize_device_id, normalize_model_id


class TracingCudaBackend:
    """Small logging wrapper that delegates all physical work to CudaBackend."""

    def __init__(
        self,
        delegate: CudaBackend | None = None,
        *,
        sleep_seconds: float = 0.0,
    ) -> None:
        self.delegate = delegate or CudaBackend()
        self.sleep_seconds = max(float(sleep_seconds), 0.0)
        self.calls: list[str] = []
        self.loaded_weights: set[str] = set()
        self.active_inference: set[str] = set()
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

    def empty_cache(self, device_id: str) -> None:
        normalized_device = normalize_device_id(device_id)
        self.calls.append(f"empty-cache:{normalized_device}")
        self.delegate.empty_cache(normalized_device)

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
