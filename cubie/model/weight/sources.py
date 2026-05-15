from __future__ import annotations

from cubie.model.manifest.types import ResolvedSource

_HF_SOURCES = frozenset({"huggingface", "hf"})
_LEGACY_SOURCES = frozenset({"huggingface", "url", "local"})


def normalize_legacy_weight_source(value: object) -> str:
    """Deprecated: only dependency instance compatibility still uses this."""
    normalized = str(value or "").strip().lower()
    if normalized in _HF_SOURCES:
        return "huggingface"
    if normalized in _LEGACY_SOURCES:
        return normalized
    raise ValueError("weight_source must be one of: huggingface, hf, url, local")


def normalize_legacy_weight_source_loose(value: object) -> str:
    normalized = str(value or "").strip().lower()
    if not normalized:
        return "huggingface"
    return normalize_legacy_weight_source(normalized)


def resolved_source_from_legacy(
    weight_source: object,
    model_path: str | None,
    *,
    default_hf_repo_id: str | None = None,
) -> ResolvedSource:
    """Deprecated: retained for dep_store rows that predate manifest components."""
    normalized_source = normalize_legacy_weight_source(weight_source)
    if normalized_source == "huggingface":
        return ResolvedSource(
            kind="hf_repo",
            repo=required_text(model_path or default_hf_repo_id, "hf repo_id"),
        )
    if normalized_source == "url":
        return ResolvedSource(kind="url", url=required_text(model_path, "url"))
    if normalized_source == "local":
        return ResolvedSource(kind="local", path=required_text(model_path, "local path"))
    raise ValueError(f"unsupported weight source: {normalized_source}")


def required_text(value: object, field: str) -> str:
    normalized = str(value or "").strip()
    if not normalized:
        raise ValueError(f"{field} is required")
    return normalized
