from __future__ import annotations

import asyncio
import gc
import math
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, ClassVar

from cubie.vram.manager.model import GenericModel
from cubie.vram.manager.types import ProviderDemand, normalize_mb

BYTES_PER_MB = 1024 * 1024
STAGE_WEIGHTS: tuple[tuple[str, float], ...] = (
    ("ss", 0.20),
    ("shape", 0.45),
    ("material", 0.35),
)


@dataclass(frozen=True, slots=True)
class ScaledProviderProfile:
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
class ScaledMesh:
    provider_name: str
    tensor: Any | None
    metadata: dict[str, object] = field(default_factory=dict)

    @property
    def is_cuda(self) -> bool:
        return bool(self.tensor is not None and self.tensor.device.type == "cuda")

    def release(self) -> None:
        self.tensor = None


@dataclass(frozen=True, slots=True)
class ScaledGenerationResult:
    mesh: ScaledMesh
    metadata: dict[str, object]


class ScaledProviderStageError(RuntimeError):
    def __init__(self, stage_name: str) -> None:
        self.stage_name = f"gpu_{stage_name}"
        super().__init__(f"scaled provider failure injected at {self.stage_name}")


class ScaledProviderBase(GenericModel):
    PROFILE: ClassVar[ScaledProviderProfile]

    def __init__(self) -> None:
        profile = self.PROFILE
        super().__init__(profile.model_id, profile.weight_mb, profile.base_inference_mb)
        self.last_run_stats: list[StageRunStat] = []
        self.empty_cache_between_geometry_texture = False
        self._last_mesh: ScaledMesh | None = None

    @property
    def stages(self) -> list[dict[str, float | str]]:
        return [{"name": name, "weight": weight} for name, weight in STAGE_WEIGHTS]

    @classmethod
    def demand(cls, model_id: str, options: Mapping[str, object]) -> ProviderDemand:
        profile = cls.PROFILE
        batch_size = _option_int(options, ("batch_size",), 1, minimum=1)
        resolution = _option_int(
            options, ("resolution",), profile.default_resolution, minimum=1
        )
        steps = sum(
            _option_int(options, (name,), profile.step_base, minimum=1)
            for name in profile.step_option_names
        )
        detail = _option_int(
            options, (profile.detail_option_name,), profile.detail_base, minimum=1
        )
        inference_mb = _inference_mb(profile, batch_size, resolution, steps, detail)
        return ProviderDemand(model_id, profile.weight_mb, inference_mb)

    def vram_demand(
        self, model_id: str, options: Mapping[str, object]
    ) -> ProviderDemand:
        return self.demand(model_id, options)

    def run(self, options: Mapping[str, object] | None = None) -> object:
        result = self.run_single(options or {})
        if result.mesh.tensor is None:
            raise RuntimeError("scaled provider produced no CUDA mesh tensor")
        return result.mesh.tensor.float().mean()

    async def run_batch(
        self,
        images: Sequence[object],
        options: Mapping[str, object],
        progress_cb: object | None = None,
        cancel_signal: object | None = None,
        cancel_flags: object | None = None,
    ) -> list[ScaledGenerationResult]:
        _ = progress_cb
        _ = cancel_signal
        _ = cancel_flags
        results = []
        for _image in images:
            await asyncio.sleep(0)
            results.append(self.run_single(options))
        return results

    def run_single(self, options: Mapping[str, object]) -> ScaledGenerationResult:
        self.release_export_mesh()
        self.last_run_stats = []
        self.empty_cache_between_geometry_texture = False
        demand = self.vram_demand(self.model_id, options)
        scalar = None
        try:
            for stage_name, stage_weight in STAGE_WEIGHTS:
                stage_mb = max(math.ceil(demand.inference_mb * stage_weight), 1)
                scalar = self._run_stage(stage_name, stage_mb, options)
                if stage_name == "shape":
                    self._flush_cuda()
                    self.empty_cache_between_geometry_texture = True
            mesh = self._make_cuda_mesh(options, scalar)
            self._last_mesh = mesh
            return ScaledGenerationResult(
                mesh=mesh,
                metadata={
                    "provider": self.PROFILE.provider_name,
                    "model_id": self.model_id,
                    "stages": [name for name, _ in STAGE_WEIGHTS],
                },
            )
        except BaseException:
            self.release_export_mesh()
            self._flush_cuda()
            raise

    def export_glb(
        self,
        result: ScaledGenerationResult,
        output_path: str | Path,
        options: Mapping[str, object],
    ) -> None:
        _ = options
        result.mesh.release()
        if self._last_mesh is result.mesh:
            self._last_mesh = None
        self._flush_cuda()
        Path(output_path).write_bytes(b"glTF-scaled-provider")

    def release_export_mesh(self) -> None:
        if self._last_mesh is not None:
            self._last_mesh.release()
            self._last_mesh = None
            self._flush_cuda()

    def _run_stage(
        self, stage_name: str, stage_mb: int, options: Mapping[str, object]
    ) -> object:
        torch = _torch()
        device = self.device
        torch.cuda.reset_peak_memory_stats(device)
        before_mb = _allocated_mb(torch, device)
        output = super().forward(stage_mb)
        torch.cuda.synchronize(device)
        peak_mb = int(torch.cuda.max_memory_allocated(device) // BYTES_PER_MB)
        after_mb = _allocated_mb(torch, device)
        self.last_run_stats.append(
            StageRunStat(stage_name, stage_mb, peak_mb - before_mb, after_mb - before_mb)
        )
        _raise_injected_failure(stage_name, options)
        return output

    def _make_cuda_mesh(
        self, options: Mapping[str, object], scalar: object | None
    ) -> ScaledMesh:
        torch = _torch()
        tensor = torch.empty(1, dtype=self._dtype, device=self.device)
        fill_value = 0.5
        if scalar is not None:
            fill_value = float(scalar.detach().float().cpu().item())
        tensor.fill_(fill_value)
        return ScaledMesh(
            provider_name=self.PROFILE.provider_name,
            tensor=tensor,
            metadata={"options": dict(options)},
        )

    def _flush_cuda(self) -> None:
        torch = _torch()
        gc.collect()
        torch.cuda.empty_cache()
        torch.cuda.synchronize(self.device)


def _inference_mb(
    profile: ScaledProviderProfile,
    batch_size: int,
    resolution: int,
    steps: int,
    detail: int,
) -> int:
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


def _option_int(
    options: Mapping[str, object], names: tuple[str, ...], default: int, *, minimum: int
) -> int:
    for name in names:
        if name in options:
            return normalize_mb(options[name], minimum=minimum)
    return max(default, minimum)


def _raise_injected_failure(stage_name: str, options: Mapping[str, object]) -> None:
    failure_stage = _normalized_stage(
        options.get("failure_stage", options.get("mock_failure_stage"))
    )
    oom_stage = _normalized_stage(
        options.get("fake_oom_stage", os.environ.get("CUBIE_FAKE_OOM"))
    )
    if oom_stage == stage_name:
        torch = _torch()
        raise torch.cuda.OutOfMemoryError(
            f"CUBIE_FAKE_OOM={stage_name}: CUDA out of memory"
        )
    if failure_stage == stage_name:
        raise ScaledProviderStageError(stage_name)


def _normalized_stage(value: object | None) -> str | None:
    if value is None:
        return None
    stage = str(value).strip().lower()
    if stage.startswith("gpu_"):
        return stage.removeprefix("gpu_")
    return stage


def _torch() -> Any:
    import torch

    return torch


def _allocated_mb(torch: Any, device: object) -> int:
    return int(torch.cuda.memory_allocated(device) // BYTES_PER_MB)
