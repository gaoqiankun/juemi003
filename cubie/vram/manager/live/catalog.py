from __future__ import annotations

from collections.abc import Mapping

from cubie.vram.manager.types import ProviderDemand, normalize_model_id

from .provider_support import LiveProviderProfile
from .providers import LiveScaledProviderBase


class LiveScaledTrellis2Provider(LiveScaledProviderBase):
    PROFILE = LiveProviderProfile(
        model_id="live-scaled-trellis2",
        provider_name="trellis2",
        weight_mb=2_600,
        base_inference_mb=1_700,
        batch_mb=900,
        resolution_base=1024,
        resolution_mb=700,
        step_base=12,
        step_mb=8,
        detail_base=49_152,
        detail_mb=200,
        step_option_names=("ss_steps", "shape_steps", "material_steps"),
        detail_option_name="max_num_tokens",
        default_resolution=1024,
    )


class LiveScaledHunyuan3DProvider(LiveScaledProviderBase):
    PROFILE = LiveProviderProfile(
        model_id="live-scaled-hunyuan3d",
        provider_name="hunyuan3d",
        weight_mb=3_600,
        base_inference_mb=2_200,
        batch_mb=1_200,
        resolution_base=512,
        resolution_mb=600,
        step_base=25,
        step_mb=10,
        detail_base=40_000,
        detail_mb=250,
        step_option_names=("num_steps",),
        detail_option_name="max_facenum",
        default_resolution=512,
    )


class LiveScaledStep1X3DProvider(LiveScaledProviderBase):
    PROFILE = LiveProviderProfile(
        model_id="live-scaled-step1x3d",
        provider_name="step1x3d",
        weight_mb=6_300,
        base_inference_mb=3_800,
        batch_mb=2_200,
        resolution_base=512,
        resolution_mb=1_000,
        step_base=25,
        step_mb=16,
        detail_base=50_000,
        detail_mb=300,
        step_option_names=("num_inference_steps", "texture_steps"),
        detail_option_name="max_facenum",
        default_resolution=512,
    )


LIVE_PROVIDER_CLASSES = {
    cls.PROFILE.model_id: cls
    for cls in (
        LiveScaledTrellis2Provider,
        LiveScaledHunyuan3DProvider,
        LiveScaledStep1X3DProvider,
    )
}
LIVE_PROVIDER_IDS = tuple(LIVE_PROVIDER_CLASSES)


class LiveProviderDemandCalculator:
    def vram_demand(
        self,
        model_id: str,
        options: Mapping[str, object],
    ) -> ProviderDemand:
        model_key = normalize_model_id(model_id)
        provider_cls = LIVE_PROVIDER_CLASSES[model_key]
        return provider_cls.demand(model_key, options)

    def create(self, model_id: str) -> LiveScaledProviderBase:
        model_key = normalize_model_id(model_id)
        return LIVE_PROVIDER_CLASSES[model_key]()
