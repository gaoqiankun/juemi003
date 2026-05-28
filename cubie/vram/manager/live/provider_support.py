from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from cubie.vram.manager.types import normalize_mb

BYTES_PER_MB = 1024 * 1024
CUBIE_FAKE_OOM = "CUBIE_FAKE_OOM"
STAGE_WEIGHTS: tuple[tuple[str, float], ...] = (
    ("ss", 0.20),
    ("shape", 0.45),
    ("material", 0.35),
)


@dataclass(slots=True)
class StageProgress:
    stage_name: str
    step: int
    total_steps: int


@dataclass(slots=True)
class GenerationResult:
    mesh: object
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class LiveProviderProfile:
    model_id: str
    provider_name: str
    weight_mb: int
    base_inference_mb: int
    batch_mb: int
    resolution_base: int
    resolution_mb: int
    step_base: int
    step_mb: int
    detail_base: int
    detail_mb: int
    step_option_names: tuple[str, ...]
    detail_option_name: str
    default_resolution: int


@dataclass(frozen=True, slots=True)
class StageRunStat:
    name: str
    requested_mb: int
    peak_delta_mb: int
    after_delta_mb: int


@dataclass(slots=True)
class LiveScaledMesh:
    provider_name: str
    tensor: Any | None
    metadata: dict[str, object] = field(default_factory=dict)

    @property
    def is_cuda(self) -> bool:
        return bool(self.tensor is not None and self.tensor.device.type == "cuda")

    def release(self) -> None:
        self.tensor = None


class LiveProviderStageError(RuntimeError):
    def __init__(self, stage_name: str) -> None:
        self.stage_name = f"gpu_{stage_name}"
        super().__init__(f"live scaled provider failure injected at {self.stage_name}")


def inference_mb(
    profile: LiveProviderProfile,
    options: Mapping[str, object],
    *,
    batch_size: int,
) -> int:
    resolution = option_int(
        options, ("resolution",), profile.default_resolution, minimum=1
    )
    steps = sum(
        option_int(options, (name,), profile.step_base, minimum=1)
        for name in profile.step_option_names
    )
    detail = option_int(
        options, (profile.detail_option_name,), profile.detail_base, minimum=1
    )
    resolution_delta = max(resolution - profile.resolution_base, 0)
    step_delta = max(steps - profile.step_base * len(profile.step_option_names), 0)
    detail_delta = max(detail - profile.detail_base, 0)
    return (
        profile.base_inference_mb
        + (batch_size - 1) * profile.batch_mb
        + int(resolution_delta / profile.resolution_base * profile.resolution_mb)
        + step_delta * profile.step_mb
        + int(detail_delta / profile.detail_base * profile.detail_mb)
    )


def option_int(
    options: Mapping[str, object], names: tuple[str, ...], default: int, *, minimum: int
) -> int:
    for name in names:
        if name in options:
            return normalize_mb(options[name], minimum=minimum)
    return max(default, minimum)


def emit_progress(
    progress_cb: object | None, stage_name: str, step: int, total_steps: int
) -> None:
    if callable(progress_cb):
        progress_cb(StageProgress(f"gpu_{stage_name}", step, total_steps))


def raise_injected_failure(stage_name: str, options: Mapping[str, object]) -> None:
    failure_stage = normalized_stage(
        options.get("failure_stage", options.get("mock_failure_stage"))
    )
    oom_stage = normalized_stage(options.get("fake_oom_stage", os.environ.get(CUBIE_FAKE_OOM)))
    if oom_stage == stage_name:
        torch = torch_module()
        raise torch.cuda.OutOfMemoryError(
            f"{CUBIE_FAKE_OOM}={stage_name}: CUDA out of memory"
        )
    if failure_stage == stage_name:
        raise LiveProviderStageError(stage_name)


def normalized_stage(value: object | None) -> str | None:
    if value is None:
        return None
    stage = str(value).strip().lower()
    if stage.startswith("gpu_"):
        return stage.removeprefix("gpu_")
    return stage


def torch_module() -> Any:
    import torch

    return torch


def allocated_mb(torch: Any, device: object) -> int:
    return int(torch.cuda.memory_allocated(device) // BYTES_PER_MB)
