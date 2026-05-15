from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

SourceKind = Literal[
    "hf_files",
    "hf_repo",
    "url",
    "git",
    "github_release",
    "local",
    "dep_ref",
]


@dataclass(frozen=True, slots=True)
class ResolvedSource:
    kind: SourceKind
    repo: str | None = None
    revision: str | None = None
    paths: tuple[str, ...] | None = None
    url: str | None = None
    sha256: str | None = None
    dep_id: str | None = None
    path: str | None = None
    tag: str | None = None
    asset: str | None = None


@dataclass(frozen=True, slots=True)
class ResolvedComponent:
    id: str
    source: ResolvedSource
    target: str
    extract: bool = False
    optional: bool = False
    local_path: str | None = None


@dataclass(frozen=True, slots=True)
class InferenceHints:
    vram_mb: int | None = None
    weight_vram_mb: int | None = None
    inference_vram_mb: int | None = None


@dataclass(frozen=True, slots=True)
class ResolvedDependency:
    dep_id: str
    role: str


@dataclass(frozen=True, slots=True)
class ResolvedManifest:
    manifest_version: Literal[1]
    id: str
    provider_type: str
    display_name: str | None
    version: str | None
    description: str | None
    default_enabled: bool
    default_default: bool
    components: tuple[ResolvedComponent, ...]
    inference: InferenceHints
    dependencies: tuple[ResolvedDependency, ...] = ()
