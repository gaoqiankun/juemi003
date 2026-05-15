from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from cubie.model.manifest.types import SourceKind

SUPPORTED_MANIFEST_VERSION = 1

NonEmptyStr = Annotated[str, Field(min_length=1)]


class ManifestError(ValueError):
    pass


class ManifestSchemaError(ManifestError):
    pass


class ManifestInheritanceError(ManifestError):
    pass


class ManifestPathError(ManifestError):
    pass


class ManifestVersionError(ManifestError):
    pass


class ManifestSource(BaseModel):
    kind: SourceKind
    repo: NonEmptyStr | None = None
    revision: NonEmptyStr | None = "main"
    paths: tuple[NonEmptyStr, ...] | None = None
    url: NonEmptyStr | None = None
    sha256: NonEmptyStr | None = None
    dep_id: NonEmptyStr | None = None
    path: NonEmptyStr | None = None
    tag: NonEmptyStr | None = None
    asset: NonEmptyStr | None = None

    model_config = ConfigDict(extra="forbid", frozen=True)

    @field_validator("paths", mode="before")
    @classmethod
    def reject_string_paths(cls, value: object) -> object:
        if isinstance(value, str):
            raise ValueError("paths must be a sequence of path patterns")
        return value

    @model_validator(mode="after")
    def validate_kind_requirements(self) -> "ManifestSource":
        required_fields = _required_source_fields(self.kind)
        missing = [field for field in required_fields if _is_missing(getattr(self, field))]
        if missing:
            fields = ", ".join(missing)
            raise ValueError(f"source kind {self.kind!r} requires: {fields}")
        return self


class ManifestComponent(BaseModel):
    id: NonEmptyStr
    source: ManifestSource
    target: NonEmptyStr
    extract: bool = False
    optional: bool = False

    model_config = ConfigDict(extra="forbid", frozen=True)


class InferenceHintsSchema(BaseModel):
    vram_mb: int | None = Field(default=None, ge=0)
    weight_vram_mb: int | None = Field(default=None, ge=0)
    inference_vram_mb: int | None = Field(default=None, ge=0)

    model_config = ConfigDict(extra="forbid", frozen=True)


class DependencyManifest(BaseModel):
    dep_id: NonEmptyStr
    role: NonEmptyStr

    model_config = ConfigDict(extra="forbid", frozen=True)


class ManifestDocument(BaseModel):
    manifest_version: Literal[1]
    id: NonEmptyStr
    provider_type: NonEmptyStr | None = None
    display_name: NonEmptyStr | None = None
    version: NonEmptyStr | None = None
    extends: NonEmptyStr | None = None
    description: NonEmptyStr | None = None
    default_enabled: bool = True
    default_default: bool = False
    components: tuple[ManifestComponent, ...] | None = None
    inference: InferenceHintsSchema | None = None
    dependencies: tuple[DependencyManifest, ...] = Field(default_factory=tuple)

    model_config = ConfigDict(extra="forbid", frozen=True)

    @model_validator(mode="after")
    def validate_unique_component_ids(self) -> "ManifestDocument":
        if self.components is not None:
            _ensure_unique_ids(
                [component.id for component in self.components],
                "component",
            )
        _ensure_unique_ids(
            [dependency.dep_id for dependency in self.dependencies],
            "dependency",
        )
        return self


def _required_source_fields(kind: SourceKind) -> tuple[str, ...]:
    requirements: dict[SourceKind, tuple[str, ...]] = {
        "hf_files": ("repo", "paths"),
        "hf_repo": ("repo",),
        "url": ("url",),
        "git": ("url",),
        "github_release": ("repo",),
        "local": ("path",),
        "dep_ref": ("dep_id",),
    }
    return requirements[kind]


def _is_missing(value: object) -> bool:
    if value is None:
        return True
    if isinstance(value, tuple) and len(value) == 0:
        return True
    return False


def _ensure_unique_ids(values: list[str], item_name: str) -> None:
    seen: set[str] = set()
    duplicates: set[str] = set()
    for value in values:
        if value in seen:
            duplicates.add(value)
        seen.add(value)
    if duplicates:
        duplicate_list = ", ".join(sorted(duplicates))
        raise ValueError(f"duplicate {item_name} id(s): {duplicate_list}")
