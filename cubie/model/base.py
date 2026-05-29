from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from cubie.model.errors import (
    ModelProviderConfigurationError,
    ModelProviderExecutionError,
)
from cubie.model.manifest.types import ResolvedManifest
from cubie.vram.cancel import CancelSignal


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
class ProviderDependency:
    dep_id: str
    hf_repo_id: str
    description: str


class BaseModelProvider(ABC):
    @classmethod
    def dependencies(cls) -> list[ProviderDependency]:
        return []

    @classmethod
    @abstractmethod
    def declared_components(cls) -> frozenset[str]:
        raise NotImplementedError

    @classmethod
    @abstractmethod
    def from_manifest(
        cls,
        manifest: ResolvedManifest,
    ) -> "BaseModelProvider":
        raise NotImplementedError

    def estimate_weight_vram_mb(self, options: dict[str, Any]) -> int:
        total = self.estimate_vram_mb(batch_size=1, options=options)
        return max(int(total * 0.75), 1)

    def estimate_inference_vram_mb(self, batch_size: int, options: dict[str, Any]) -> int:
        total = self.estimate_vram_mb(batch_size=max(batch_size, 1), options=options)
        return max(total - self.estimate_weight_vram_mb(options=options), 1)

    @abstractmethod
    def estimate_vram_mb(self, batch_size: int, options: dict[str, Any]) -> int:
        raise NotImplementedError

    @property
    @abstractmethod
    def stages(self) -> list[dict[str, Any]]:
        raise NotImplementedError

    @abstractmethod
    async def run_batch(
        self,
        images: list[object],
        options: dict[str, Any],
        progress_cb=None,
        cancel_signal: CancelSignal | None = None,
        cancel_flags=None,  # deprecated, replaced by cancel_signal — see .ai/plan/2026-05-29-vram-cancel-mechanism.md
    ) -> list[GenerationResult]:
        raise NotImplementedError

    @abstractmethod
    def export_glb(
        self,
        result: GenerationResult,
        output_path: str | Path,
        options: dict[str, Any],
    ) -> None:
        raise NotImplementedError


__all__ = (
    "BaseModelProvider",
    "GenerationResult",
    "ModelProviderConfigurationError",
    "ModelProviderExecutionError",
    "ProviderDependency",
    "StageProgress",
)
