from __future__ import annotations

import asyncio
import gc
import math
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar

from cubie.vram.cancel import CancelSignal
from cubie.vram.manager.model import GenericModel
from cubie.vram.manager.types import ProviderDemand

if TYPE_CHECKING:
    from cubie.model.manifest.types import ResolvedManifest

from .provider_support import (
    BYTES_PER_MB,
    STAGE_WEIGHTS,
    GenerationResult,
    LiveProviderProfile,
    LiveScaledMesh,
    StageRunStat,
    allocated_mb,
    emit_progress,
    inference_mb,
    option_int,
    raise_injected_failure,
    torch_module,
)


class LiveScaledProviderBase(GenericModel):
    PROFILE: ClassVar[LiveProviderProfile]

    def __init__(self) -> None:
        profile = self.PROFILE
        super().__init__(profile.model_id, profile.weight_mb, profile.base_inference_mb)
        self.last_run_stats: list[StageRunStat] = []
        self.empty_cache_between_geometry_texture = False
        self._last_mesh: LiveScaledMesh | None = None

    @classmethod
    def declared_components(cls) -> frozenset[str]:
        return frozenset({f"{cls.PROFILE.provider_name}-weights"})

    @classmethod
    def from_manifest(cls, manifest: "ResolvedManifest") -> "LiveScaledProviderBase":
        _ = manifest
        return cls()

    @classmethod
    def demand(cls, model_id: str, options: Mapping[str, object]) -> ProviderDemand:
        options_dict = dict(options)
        batch_size = option_int(options_dict, ("batch_size",), 1, minimum=1)
        return ProviderDemand(
            model_id,
            cls.PROFILE.weight_mb,
            inference_mb(cls.PROFILE, options_dict, batch_size=batch_size),
        )

    def vram_demand(
        self, model_id: str, options: Mapping[str, object]
    ) -> ProviderDemand:
        return self.demand(model_id, options)

    def estimate_weight_vram_mb(self, options: dict[str, Any]) -> int:
        _ = options
        return self.PROFILE.weight_mb

    def estimate_inference_vram_mb(
        self, batch_size: int, options: dict[str, Any]
    ) -> int:
        return inference_mb(
            self.PROFILE,
            options,
            batch_size=max(int(batch_size), 1),
        )

    def estimate_vram_mb(self, batch_size: int, options: dict[str, Any]) -> int:
        return self.estimate_weight_vram_mb(
            options
        ) + self.estimate_inference_vram_mb(batch_size, options)

    @property
    def stages(self) -> list[dict[str, Any]]:
        return [{"name": name, "weight": weight} for name, weight in STAGE_WEIGHTS]

    async def run_batch(
        self,
        images: list[object],
        options: dict[str, Any],
        progress_cb=None,
        cancel_signal: CancelSignal | None = None,
        cancel_flags=None,
    ) -> list[GenerationResult]:
        _ = cancel_flags
        if cancel_signal is not None:
            cancel_signal.raise_if_cancelled()
        results: list[GenerationResult] = []
        for image_index, _image in enumerate(images):
            if cancel_signal is not None:
                cancel_signal.raise_if_cancelled()
            await asyncio.sleep(0)
            results.append(
                self.run_single(
                    options,
                    progress_cb=progress_cb,
                    image_index=image_index,
                )
            )
            if cancel_signal is not None:
                cancel_signal.raise_if_cancelled()
        return results

    def run_single(
        self,
        options: Mapping[str, object],
        *,
        progress_cb: object | None = None,
        image_index: int = 0,
    ) -> GenerationResult:
        self.release_export_mesh()
        self.last_run_stats = []
        self.empty_cache_between_geometry_texture = False
        demand = self.vram_demand(self.model_id, options)
        scalar = None
        try:
            for step, (stage_name, stage_weight) in enumerate(STAGE_WEIGHTS, start=1):
                emit_progress(progress_cb, stage_name, step, len(STAGE_WEIGHTS))
                stage_mb = max(math.ceil(demand.inference_mb * stage_weight), 1)
                scalar = self._run_stage(stage_name, stage_mb, options)
                if stage_name == "shape":
                    self._flush_cuda()
                    self.empty_cache_between_geometry_texture = True
            mesh = self._make_cuda_mesh(options, scalar)
            self._last_mesh = mesh
            return GenerationResult(
                mesh=mesh,
                metadata={
                    "provider": self.PROFILE.provider_name,
                    "model_id": self.model_id,
                    "image_index": image_index,
                    "stages": [name for name, _ in STAGE_WEIGHTS],
                    "demand": {
                        "weight_mb": demand.weight_mb,
                        "inference_mb": demand.inference_mb,
                    },
                },
            )
        except BaseException:
            self.release_export_mesh()
            self._flush_cuda()
            raise

    def export_glb(
        self,
        result: GenerationResult,
        output_path: str | Path,
        options: dict[str, Any],
    ) -> None:
        _ = options
        mesh = result.mesh
        if not isinstance(mesh, LiveScaledMesh):
            raise TypeError("live scaled provider expected LiveScaledMesh result")
        if mesh.tensor is not None:
            mesh.tensor.detach().cpu()
        mesh.release()
        if self._last_mesh is mesh:
            self._last_mesh = None
        self._flush_cuda()
        Path(output_path).write_bytes(b"glTF-live-scaled-provider")

    def release_export_mesh(self) -> None:
        if self._last_mesh is not None:
            self._last_mesh.release()
            self._last_mesh = None
            self._flush_cuda()

    def _run_stage(
        self, stage_name: str, stage_mb: int, options: Mapping[str, object]
    ) -> object:
        torch = torch_module()
        device = self.device
        torch.cuda.reset_peak_memory_stats(device)
        before_mb = allocated_mb(torch, device)
        with torch.inference_mode():
            output = super().forward(stage_mb)
        torch.cuda.synchronize(device)
        peak_mb = int(torch.cuda.max_memory_allocated(device) // BYTES_PER_MB)
        after_mb = allocated_mb(torch, device)
        self.last_run_stats.append(
            StageRunStat(stage_name, stage_mb, peak_mb - before_mb, after_mb - before_mb)
        )
        raise_injected_failure(stage_name, options)
        return output

    def _make_cuda_mesh(
        self, options: Mapping[str, object], scalar: object | None
    ) -> LiveScaledMesh:
        torch = torch_module()
        tensor = torch.empty(1, dtype=self._dtype, device=self.device)
        fill_value = 0.5
        if scalar is not None:
            fill_value = float(scalar.detach().float().cpu().item())
        tensor.fill_(fill_value)
        return LiveScaledMesh(
            provider_name=self.PROFILE.provider_name,
            tensor=tensor,
            metadata={"options": dict(options)},
        )

    def _flush_cuda(self) -> None:
        torch = torch_module()
        gc.collect()
        torch.cuda.empty_cache()
        torch.cuda.synchronize(self.device)
