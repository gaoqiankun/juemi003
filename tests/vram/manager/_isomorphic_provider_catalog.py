from __future__ import annotations

from collections.abc import Mapping

from cubie.vram.manager.types import ProviderDemand, normalize_model_id

from ._isomorphic_providers import ScaledProviderBase, ScaledProviderProfile


class ScaledHunyuan3DProvider(ScaledProviderBase):
    PROFILE = ScaledProviderProfile(
        model_id="scaled-hunyuan3d",
        provider_name="hunyuan3d",
        weight_mb=380,
        base_inference_mb=210,
        batch_mb=130,
        resolution_base=512,
        resolution_mb=90,
        step_base=25,
        step_mb=3,
        detail_base=40_000,
        detail_mb=45,
        step_option_names=("num_steps",),
        detail_option_name="max_facenum",
        default_resolution=512,
    )


class ScaledStep1X3DProvider(ScaledProviderBase):
    PROFILE = ScaledProviderProfile(
        model_id="scaled-step1x3d",
        provider_name="step1x3d",
        weight_mb=470,
        base_inference_mb=260,
        batch_mb=160,
        resolution_base=512,
        resolution_mb=110,
        step_base=25,
        step_mb=3,
        detail_base=50_000,
        detail_mb=55,
        step_option_names=("num_inference_steps", "texture_steps"),
        detail_option_name="max_facenum",
        default_resolution=512,
    )


class ScaledTrellis2Provider(ScaledProviderBase):
    PROFILE = ScaledProviderProfile(
        model_id="scaled-trellis2",
        provider_name="trellis2",
        weight_mb=300,
        base_inference_mb=150,
        batch_mb=100,
        resolution_base=1024,
        resolution_mb=120,
        step_base=12,
        step_mb=2,
        detail_base=49_152,
        detail_mb=40,
        step_option_names=("ss_steps", "shape_steps", "material_steps"),
        detail_option_name="max_num_tokens",
        default_resolution=1024,
    )


SCALED_PROVIDER_CLASSES = {
    cls.PROFILE.model_id: cls
    for cls in (
        ScaledHunyuan3DProvider,
        ScaledStep1X3DProvider,
        ScaledTrellis2Provider,
    )
}
SCALED_PROVIDER_IDS = tuple(SCALED_PROVIDER_CLASSES)


class ScaledProviderDemandCalculator:
    def vram_demand(
        self,
        model_id: str,
        options: Mapping[str, object],
    ) -> ProviderDemand:
        model_key = normalize_model_id(model_id)
        provider_cls = SCALED_PROVIDER_CLASSES[model_key]
        return provider_cls.demand(model_key, options)

    def create(self, model_id: str) -> ScaledProviderBase:
        model_key = normalize_model_id(model_id)
        return SCALED_PROVIDER_CLASSES[model_key]()
