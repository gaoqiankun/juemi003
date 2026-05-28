"""CUDA backend implementation for the VRAM runtime seam.

This is the only manager module that imports torch, and it does so lazily
inside runtime methods. Importing this module in the main non-torch environment
must remain safe.
"""

from __future__ import annotations

import gc
from collections.abc import Sequence
from dataclasses import dataclass
from itertools import count

from cubie.vram.manager.backend import (
    AllocationKind,
    BackendAllocation,
    BackendDevice,
    BackendError,
    BackendMemory,
    BackendOOMError,
    BackendUnavailableError,
)
from cubie.vram.manager.types import (
    normalize_device_id,
    normalize_mb,
    normalize_model_id,
)

_BYTES_PER_MB = 1024 * 1024


@dataclass(slots=True)
class _HeldAllocation:
    handle: BackendAllocation
    payload: object | None


class CudaBackend:
    """Physical CUDA backend backed by real ``torch.cuda`` allocations."""

    def __init__(self, device_ids: Sequence[str | int] | None = None) -> None:
        self._device_ids = (
            tuple(_normalize_cuda_device_id(device_id) for device_id in device_ids)
            if device_ids is not None
            else None
        )
        self._weights: dict[str, _HeldAllocation] = {}
        self._inference: dict[str, _HeldAllocation] = {}
        self._next_inference_id = count(1)

    def list_devices(self) -> tuple[BackendDevice, ...]:
        if self._device_ids == ():
            return ()
        torch = _import_torch()
        if not torch.cuda.is_available():
            return ()

        devices = []
        for device_id in self._visible_device_ids(torch):
            memory = self.memory_info(device_id)
            index = self._device_index(device_id, torch)
            devices.append(
                BackendDevice(
                    device_id=device_id,
                    total_mb=memory.total_mb,
                    name=torch.cuda.get_device_name(index),
                )
            )
        return tuple(devices)

    def memory_info(self, device_id: str) -> BackendMemory:
        torch = _import_torch()
        index = self._device_index(device_id, torch)
        free_bytes, total_bytes = torch.cuda.mem_get_info(index)
        return BackendMemory(
            device_id=str(index),
            free_mb=free_bytes // _BYTES_PER_MB,
            total_mb=total_bytes // _BYTES_PER_MB,
        )

    def load_weight(
        self,
        model_id: str,
        device_id: str,
        weight_mb: int,
        payload: object | None = None,
    ) -> BackendAllocation:
        model_key = normalize_model_id(model_id)
        requested_mb = normalize_mb(weight_mb, minimum=1)
        if model_key in self._weights:
            raise BackendError(f"weight for model {model_key!r} is already loaded")

        handle = BackendAllocation(
            allocation_id=f"weight:{model_key}",
            model_id=model_key,
            device_id=device_id,
            kind=AllocationKind.WEIGHT,
            requested_mb=requested_mb,
        )
        held = self._allocate(handle, requested_mb, payload)
        self._weights[model_key] = held
        return handle

    def allocate_inference(
        self,
        model_id: str,
        device_id: str,
        inference_mb: int,
        payload: object | None = None,
    ) -> BackendAllocation:
        model_key = normalize_model_id(model_id)
        requested_mb = normalize_mb(inference_mb)
        allocation_id = f"inference:{model_key}:{next(self._next_inference_id)}"
        handle = BackendAllocation(
            allocation_id=allocation_id,
            model_id=model_key,
            device_id=device_id,
            kind=AllocationKind.INFERENCE,
            requested_mb=requested_mb,
        )
        held = self._allocate(handle, requested_mb, payload)
        self._inference[allocation_id] = held
        return handle

    def release_weight(self, model_id: str) -> None:
        held = self._weights.pop(normalize_model_id(model_id), None)
        if held is not None:
            self._release_held(held)

    def release_inference(self, allocation_id: str) -> None:
        held = self._inference.pop(str(allocation_id), None)
        if held is not None:
            self._release_held(held)

    def empty_cache(self, device_id: str) -> None:
        torch = _import_torch()
        index = self._device_index(device_id, torch)
        _flush_cuda_cache(torch, index)

    def _allocate(
        self,
        handle: BackendAllocation,
        requested_mb: int,
        payload: object | None,
    ) -> _HeldAllocation:
        torch = _import_torch()
        index = self._device_index(handle.device_id, torch)
        try:
            with torch.cuda.device(index):
                if payload is None:
                    resident = _allocate_placeholder(torch, requested_mb)
                else:
                    resident = _move_payload_to_cuda(torch, payload, index)
                torch.cuda.synchronize(index)
        except RuntimeError as exc:
            if "out of memory" in str(exc).lower():
                _flush_cuda_cache(torch, index)
                raise BackendOOMError(
                    f"CUDA OOM while allocating {handle.kind.value} "
                    f"{handle.requested_mb} MB for {handle.model_id!r} "
                    f"on device {index}"
                ) from exc
            raise
        return _HeldAllocation(handle, resident)

    def _release_held(self, held: _HeldAllocation) -> None:
        # Real provider eviction destroys the model object (pipelines dropped,
        # gc + empty_cache; next acquire re-runs from_pretrained → safetensors
        # mmap → reclaimable page cache). The previous .to("cpu") fall-back
        # promoted GPU weight into host RAM, and with the scheduler retaining
        # references in _models the host RSS grew without bound on each evict
        # — that triggered the kernel global OOM that took down the agent.
        # Drop the payload reference and let CUDA reclaim immediately.
        torch = _import_torch()
        index = self._device_index(held.handle.device_id, torch)
        held.payload = None
        _flush_cuda_cache(torch, index)

    def _visible_device_ids(self, torch: object) -> tuple[str, ...]:
        if self._device_ids is not None:
            return self._device_ids
        return tuple(str(index) for index in range(torch.cuda.device_count()))

    def _device_index(self, device_id: str, torch: object) -> int:
        if not torch.cuda.is_available():
            raise BackendUnavailableError("CUDA is not available")
        normalized = _normalize_cuda_device_id(device_id)
        if self._device_ids is not None and normalized not in self._device_ids:
            raise BackendError(
                f"device {normalized!r} is not configured for this backend"
            )
        try:
            index = int(normalized)
        except ValueError as exc:
            raise BackendError(f"invalid CUDA device id {device_id!r}") from exc
        if index < 0 or index >= torch.cuda.device_count():
            raise BackendError(
                f"CUDA device {index} is outside visible range "
                f"0..{torch.cuda.device_count() - 1}"
            )
        return index


def _normalize_cuda_device_id(device_id: str | int) -> str:
    text = normalize_device_id(device_id)
    if text.startswith("cuda:"):
        text = text.split(":", 1)[1]
    return text


def _import_torch() -> object:
    try:
        import torch
    except ModuleNotFoundError as exc:
        raise BackendUnavailableError(
            "CudaBackend requires torch in the active Python environment"
        ) from exc
    return torch


def _allocate_placeholder(torch: object, requested_mb: int) -> object | None:
    if requested_mb <= 0:
        return None
    byte_count = requested_mb * _BYTES_PER_MB
    tensor = torch.empty(byte_count, dtype=torch.uint8, device="cuda")
    tensor.fill_(1)
    return tensor


def _move_payload_to_cuda(torch: object, payload: object, index: int) -> object:
    mover = getattr(payload, "to", None)
    if not callable(mover):
        raise TypeError("CUDA payload must expose a callable .to(...) method")
    return mover(torch.device(f"cuda:{index}"))


def _flush_cuda_cache(torch: object, index: int) -> None:
    gc.collect()
    torch.cuda.empty_cache()
    torch.cuda.synchronize(index)
