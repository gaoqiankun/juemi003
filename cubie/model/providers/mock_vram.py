from __future__ import annotations

import os
from typing import Any

from cubie.model.base import ModelProviderConfigurationError

MOCK_VRAM_DEFAULTS_MB: dict[str, tuple[int, int]] = {
    "trellis2": (5_000, 3_000),
    "step1x3d": (4_000, 2_500),
    "hunyuan3d": (3_500, 2_000),
}

_MOCK_ENV_PREFIXES = {
    "trellis2": "TRELLIS2",
    "step1x3d": "STEP1X3D",
    "hunyuan3d": "HUNYUAN3D",
}


def normalize_mock_provider_key(provider_type: object) -> str:
    return str(provider_type or "").strip().lower()


def mock_vram_defaults(provider_type: object) -> tuple[int, int]:
    return MOCK_VRAM_DEFAULTS_MB.get(
        normalize_mock_provider_key(provider_type),
        MOCK_VRAM_DEFAULTS_MB["trellis2"],
    )


def mock_vram_env_overrides(provider_type: object) -> tuple[int | None, int | None]:
    return (
        _read_env_override(provider_type, "WEIGHT_MB"),
        _read_env_override(provider_type, "INFERENCE_MB"),
    )


def mock_vram_env_key(provider_type: object, suffix: str) -> str:
    provider_key = normalize_mock_provider_key(provider_type)
    prefix = _MOCK_ENV_PREFIXES.get(provider_key, provider_key.upper())
    return f"CUBIE_MOCK_{prefix}_{suffix}"


def resolve_mock_vram_mb(
    provider_type: object,
    *,
    inference: Any | None = None,
    weight_mb: int | None = None,
    inference_mb: int | None = None,
) -> tuple[int, int]:
    default_weight_mb, default_inference_mb = mock_vram_defaults(provider_type)
    resolved_weight_mb = (
        _positive_mb_or_none(weight_mb)
        or _positive_mb_or_none(_hint_value(inference, "weight_vram_mb"))
        or default_weight_mb
    )
    resolved_inference_mb = (
        _positive_mb_or_none(inference_mb)
        or _positive_mb_or_none(_hint_value(inference, "inference_vram_mb"))
        or default_inference_mb
    )
    return resolved_weight_mb, resolved_inference_mb


def _read_env_override(provider_type: object, suffix: str) -> int | None:
    env_key = mock_vram_env_key(provider_type, suffix)
    raw_value = os.getenv(env_key)
    if raw_value is None or not raw_value.strip():
        return None
    try:
        parsed = int(raw_value)
    except ValueError as exc:
        raise ModelProviderConfigurationError(
            f"{env_key} must be a positive integer MB value"
        ) from exc
    if parsed <= 0:
        raise ModelProviderConfigurationError(
            f"{env_key} must be a positive integer MB value"
        )
    return parsed


def _positive_mb_or_none(value: object) -> int | None:
    if value is None:
        return None
    try:
        parsed = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if parsed <= 0:
        return None
    return parsed


def _hint_value(inference: Any | None, field_name: str) -> object | None:
    if inference is None:
        return None
    return getattr(inference, field_name, None)
