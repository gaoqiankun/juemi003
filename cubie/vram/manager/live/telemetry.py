from __future__ import annotations

import dataclasses
import json
import subprocess
import time
import traceback
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from cubie.vram.manager.scheduler import AcquireResult, ResidentManager

from .tracing_backend import TracingCudaBackend

BYTES_PER_MB = 1024 * 1024


class LiveLogger:
    def __init__(self, log_dir: Path, *, prefix: str = "live-real-run") -> None:
        log_dir.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        self.text_path = log_dir / f"{prefix}-{stamp}.log"
        self.jsonl_path = log_dir / f"{prefix}-{stamp}.jsonl"

    def event(self, name: str, **data: Any) -> None:
        payload = {"event": name, "ts": time.time(), **data}
        line = json.dumps(_jsonable(payload), ensure_ascii=False, sort_keys=True)
        with self.jsonl_path.open("a", encoding="utf-8") as stream:
            stream.write(line + "\n")

        summary = self._summary(name, data)
        with self.text_path.open("a", encoding="utf-8") as stream:
            stream.write(summary + "\n")
        print(summary, flush=True)

    def exception(self, name: str, exc: BaseException, **data: Any) -> None:
        self.event(
            name,
            exception={
                "type": exc.__class__.__name__,
                "message": str(exc),
                "traceback": traceback.format_exc(limit=8),
            },
            **data,
        )

    def _summary(self, name: str, data: Mapping[str, Any]) -> str:
        parts = [f"[{time.strftime('%H:%M:%S')}] {name}"]
        decision = data.get("decision")
        if isinstance(decision, Mapping):
            parts.append(
                "decision="
                f"{decision.get('kind')}"
                f"/target={decision.get('target_device_id')}"
                f"/evict={decision.get('evict_model_ids')}"
                f"/reject={decision.get('rejection_reason')}"
            )
        demand = data.get("demand")
        if isinstance(demand, Mapping):
            parts.append(
                f"demand={demand.get('weight_mb')}w+{demand.get('inference_mb')}i"
            )
        probe = _first(data.get("probes"))
        if isinstance(probe, Mapping):
            parts.append(
                "probe="
                f"used={probe.get('observed_used_mb')}"
                f"/ledger={probe.get('ledger_used_mb')}"
                f"/external={probe.get('external_mb')}"
                f"/drift={probe.get('drift_mb')}"
                f"/free={probe.get('free_mb')}"
            )
        torch_stats = data.get("torch")
        if isinstance(torch_stats, Mapping):
            parts.append(
                "torch="
                f"alloc={torch_stats.get('allocated_mb')}"
                f"/reserved={torch_stats.get('reserved_mb')}"
                f"/max={torch_stats.get('max_allocated_mb')}"
            )
        exception = data.get("exception")
        if isinstance(exception, Mapping):
            parts.append(
                f"exception={exception.get('type')}: {exception.get('message')}"
            )
        return " | ".join(parts)


def log_snapshot(
    logger: LiveLogger,
    name: str,
    manager: ResidentManager,
    backend: TracingCudaBackend,
    **extra: Any,
) -> None:
    logger.event(
        name,
        **extra,
        snapshot=manager_snapshot(manager),
        probes=[dataclasses.asdict(probe) for probe in manager.refresh_probes()],
        torch=torch_snapshot(),
        nvidia_smi=nvidia_smi_snapshot(),
        backend={
            "calls": list(backend.calls),
            "loaded_weights": sorted(backend.loaded_weights),
            "active_inference": sorted(backend.active_inference),
            "max_active_backend_writes": backend.max_active_backend_writes,
        },
    )


def manager_snapshot(manager: ResidentManager) -> dict[str, Any]:
    return {
        "devices": [dataclasses.asdict(device) for device in manager.devices],
        "residencies": [dataclasses.asdict(residency) for residency in manager.residencies],
        "active_model_ids": list(manager.active_model_ids),
    }


def acquire_snapshot(result: AcquireResult) -> dict[str, Any]:
    return {
        "accepted": result.accepted,
        "demand": dataclasses.asdict(result.demand),
        "request": dataclasses.asdict(result.request),
        "decision": dataclasses.asdict(result.decision),
        "inference_allocation_id": result.inference_allocation_id,
        "probes": [dataclasses.asdict(probe) for probe in result.probes],
    }


def torch_snapshot(device_index: int = 0) -> dict[str, int | bool | str]:
    try:
        import torch
    except ModuleNotFoundError:
        return {"available": False, "error": "torch missing"}
    if not torch.cuda.is_available():
        return {"available": False, "error": "cuda unavailable"}
    free_bytes, total_bytes = torch.cuda.mem_get_info(device_index)
    return {
        "available": True,
        "device": str(device_index),
        "allocated_mb": int(torch.cuda.memory_allocated(device_index) // BYTES_PER_MB),
        "reserved_mb": int(torch.cuda.memory_reserved(device_index) // BYTES_PER_MB),
        "max_allocated_mb": int(
            torch.cuda.max_memory_allocated(device_index) // BYTES_PER_MB
        ),
        "free_mb": int(free_bytes // BYTES_PER_MB),
        "total_mb": int(total_bytes // BYTES_PER_MB),
    }


def nvidia_smi_snapshot() -> dict[str, int | str] | dict[str, str]:
    cmd = [
        "nvidia-smi",
        "--query-gpu=name,memory.total,memory.used,memory.free",
        "--format=csv,noheader,nounits",
    ]
    try:
        output = subprocess.run(
            cmd,
            check=True,
            capture_output=True,
            text=True,
            timeout=5,
        ).stdout.strip()
    except Exception as exc:  # pragma: no cover - diagnostic path
        return {"error": f"{exc.__class__.__name__}: {exc}"}
    first = output.splitlines()[0] if output else ""
    parts = [part.strip() for part in first.split(",")]
    if len(parts) != 4:
        return {"raw": first}
    return {
        "name": parts[0],
        "total_mb": int(parts[1]),
        "used_mb": int(parts[2]),
        "free_mb": int(parts[3]),
    }


def reset_peak_memory(device_index: int = 0) -> None:
    import torch

    if torch.cuda.is_available():
        torch.cuda.reset_peak_memory_stats(device_index)


def flush_cuda(device_index: int = 0) -> None:
    import gc

    import torch

    gc.collect()
    if torch.cuda.is_available():
        torch.cuda.empty_cache()
        torch.cuda.synchronize(device_index)


def _jsonable(value: Any) -> Any:
    if dataclasses.is_dataclass(value):
        return _jsonable(dataclasses.asdict(value))
    if isinstance(value, Mapping):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_jsonable(item) for item in value]
    enum_value = getattr(value, "value", None)
    if isinstance(enum_value, str):
        return enum_value
    if isinstance(value, Path):
        return str(value)
    return value


def _first(value: object) -> object | None:
    if isinstance(value, list | tuple) and value:
        return value[0]
    return None
