from __future__ import annotations

import time

from cubie.core.observability.metrics import record_vram_observation
from cubie.model.base import ModelProviderConfigurationError
from cubie.model.manifest import resolve_manifest_inference
from cubie.model.providers.manifest import load_builtin_provider_manifest
from cubie.model.providers.mock_vram import (
    mock_vram_env_overrides,
    normalize_mock_provider_key,
    resolve_mock_vram_mb,
)
from cubie.model.worker import (
    maybe_empty_cuda_cache,
    normalize_optional_vram_mb,
    resolve_total_vram_mb,
)


class VRAMEstimateMixin:
    async def load_estimates_from_db(self) -> None:
        model_definition = await self._db_store.get_model(self.model_id)
        if model_definition is None:
            return

        inference_hints = resolve_manifest_inference(model_definition)
        weight_mb = normalize_optional_vram_mb(inference_hints.weight_vram_mb)
        total_vram_mb = normalize_optional_vram_mb(inference_hints.vram_mb)
        if total_vram_mb is None:
            total_vram_mb = resolve_total_vram_mb(model_definition)
        if weight_mb is None:
            if total_vram_mb is not None:
                weight_mb = max(int(round(total_vram_mb * 0.75)), 1)
            else:
                weight_mb = 1
        self.weight_vram_mb = max(weight_mb, 1)

        inference_mb = normalize_optional_vram_mb(inference_hints.inference_vram_mb)
        if inference_mb is None:
            if total_vram_mb is not None:
                inference_mb = max(total_vram_mb - self.weight_vram_mb, 1)
            else:
                inference_mb = 1
        self.inference_vram_mb = max(inference_mb, 1)
        if getattr(self, "_mock_provider_mode", False):
            self.apply_mock_provider_vram_estimates(model_definition)

    def apply_mock_provider_vram_estimates(
        self,
        model_definition: dict[str, object],
    ) -> None:
        provider_key = normalize_mock_provider_key(
            model_definition.get("provider_type") or self.model_id
        )
        model_key = normalize_mock_provider_key(
            model_definition.get("id") or self.model_id
        )
        env_weight_mb, env_inference_mb = mock_vram_env_overrides(provider_key)
        inference_hints = resolve_manifest_inference(model_definition)

        if model_key == provider_key:
            try:
                inference_hints = load_builtin_provider_manifest(
                    provider_key,
                    mock=True,
                ).inference
            except ModelProviderConfigurationError:
                if env_weight_mb is None and env_inference_mb is None:
                    return
        elif env_weight_mb is None and env_inference_mb is None:
            return

        weight_mb, inference_mb = resolve_mock_vram_mb(
            provider_key,
            inference=inference_hints,
            weight_mb=env_weight_mb,
            inference_mb=env_inference_mb,
        )
        self.weight_vram_mb = weight_mb
        self.inference_vram_mb = inference_mb

    def consume_latest_inference_peak_mb(self) -> int | None:
        gpu_worker = self._gpu_worker
        if gpu_worker is None:
            return None
        consume_peak = getattr(gpu_worker, "consume_latest_inference_peak_mb", None)
        if not callable(consume_peak):
            return None
        try:
            peak_mb = consume_peak()
        except Exception:
            return None
        if peak_mb is None:
            return None
        try:
            return max(int(peak_mb), 0)
        except (TypeError, ValueError):
            return None

    async def apply_successful_inference_measurement(self) -> None:
        peak_mb = self.consume_latest_inference_peak_mb()
        if peak_mb is None:
            return
        record_vram_observation(
            self.model_id,
            "inference",
            peak_mb,
            self.inference_vram_mb,
        )

    def resolve_oom_bump_target_mb(self) -> int:
        current_mb = getattr(self, "_inference_vram_hint_mb", None)
        if current_mb is None:
            current_mb = self.inference_vram_mb
        return max(int(round(current_mb * 1.5)), 1)

    def apply_oom_bump_target_mb(self, target_mb: int) -> None:
        normalized_target = normalize_optional_vram_mb(target_mb)
        if normalized_target is None:
            return
        self._inference_vram_hint_mb = max(normalized_target, 1)

    def release_weight_allocation(self) -> None:
        if self._weight_allocation is not None:
            self._allocator.release_weight(self._weight_allocation.allocation_id)
        self._allocator.unregister_worker(self.model_id)
        setattr(self, "_weight_allocation", None)
        setattr(self, "_device_id", None)

    async def apply_measured_weight(self, measured_mb: int | None) -> None:
        _ = measured_mb

    def touch_last_used(self) -> None:
        setattr(self, "_last_used_tick", time.monotonic_ns())

    def empty_cuda_cache(self) -> None:
        maybe_empty_cuda_cache()

    def is_mock_runtime(self) -> bool:
        runtime = self._runtime
        if runtime is None:
            return False
        provider_name = runtime.provider.__class__.__name__.strip().lower()
        return provider_name.startswith("mock")
