from __future__ import annotations

from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

from cubie.model.manifest import (
    ManifestInheritanceError,
    ManifestPathError,
    ManifestSchemaError,
    ManifestVersionError,
    expand_manifest,
    load_manifest,
    parse_manifest,
)

DEFAULT_SOURCE = {
    "kind": "hf_files",
    "repo": "org/base-model",
    "revision": "abc123",
    "paths": ["*.safetensors", "config.json"],
}


def comp(cid="main_weights", *, source=None, target="weights/", extract=True, optional=False):
    return {
        "id": cid,
        "source": source or DEFAULT_SOURCE,
        "target": target,
        "extract": extract,
        "optional": optional,
    }


def base(**overrides):
    manifest = {
        "manifest_version": 1,
        "id": "base-model",
        "provider_type": "trellis2",
        "display_name": "Base Model",
        "version": "2026.05",
        "description": "base manifest",
        "default_enabled": False,
        "default_default": True,
        "components": [comp()],
        "inference": {"vram_mb": 24000, "weight_vram_mb": 16000, "inference_vram_mb": 8000},
        "dependencies": [{"dep_id": "birefnet_v1", "role": "rmbg"}],
    }
    manifest.update(overrides)
    return manifest


def child(**overrides):
    manifest = {"manifest_version": 1, "id": "child-model", "extends": "base-model"}
    manifest.update(overrides)
    return manifest


def parse_base(tmp_path: Path, **overrides):
    return parse_manifest(base(**overrides), working_dir=tmp_path)


def parse_child(tmp_path: Path, **overrides):
    return parse_manifest(child(**overrides), working_dir=tmp_path)


def test_parse_base_manifest_covers_schema_fields(tmp_path: Path):
    manifest = parse_base(tmp_path)
    assert manifest.manifest_version == 1
    assert manifest.id == "base-model"
    assert manifest.provider_type == "trellis2"
    assert manifest.display_name == "Base Model"
    assert manifest.version == "2026.05"
    assert manifest.extends is None
    assert manifest.description == "base manifest"
    assert manifest.default_enabled is False
    assert manifest.default_default is True

    assert manifest.components is not None
    item = manifest.components[0]
    assert (item.id, item.target, item.extract, item.optional) == ("main_weights", "weights/", True, False)
    assert item.source.kind == "hf_files"
    assert item.source.repo == "org/base-model"
    assert item.source.revision == "abc123"
    assert item.source.paths == ("*.safetensors", "config.json")

    assert manifest.inference is not None
    assert manifest.inference.vram_mb == 24000
    assert manifest.inference.weight_vram_mb == 16000
    assert manifest.inference.inference_vram_mb == 8000
    assert manifest.dependencies[0].dep_id == "birefnet_v1"
    assert manifest.dependencies[0].role == "rmbg"


def test_component_defaults_are_applied(tmp_path: Path):
    raw_comp = comp()
    raw_comp.pop("extract")
    raw_comp.pop("optional")
    manifest = parse_base(tmp_path, components=[raw_comp])
    assert manifest.components is not None
    assert manifest.components[0].extract is False
    assert manifest.components[0].optional is False


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ({"kind": "hf_repo", "repo": "org/snapshot"}, {"revision": "main"}),
        ({"kind": "url", "url": "https://example.test/m.zip", "sha256": "a" * 64}, {"url": "https://example.test/m.zip", "sha256": "a" * 64}),
        ({"kind": "github_release", "repo": "org/repo", "tag": "v1", "asset": "w.zip"}, {"repo": "org/repo", "tag": "v1", "asset": "w.zip"}),
        ({"kind": "local", "path": "/models/local"}, {"path": "/models/local"}),
        ({"kind": "dep_ref", "dep_id": "birefnet_v1"}, {"dep_id": "birefnet_v1"}),
    ],
)
def test_source_kind_fields(tmp_path: Path, source: dict, expected: dict):
    manifest = parse_base(tmp_path, components=[comp(source=source)])
    assert manifest.components is not None
    parsed_source = manifest.components[0].source
    assert parsed_source.kind == source["kind"]
    for field, value in expected.items():
        assert getattr(parsed_source, field) == value


@pytest.mark.parametrize(
    ("source", "missing"),
    [
        ({"kind": "git"}, "url"),
        ({"kind": "dep_ref"}, "dep_id"),
        ({"kind": "hf_files", "repo": "org/model", "paths": []}, "paths"),
    ],
)
def test_source_kind_required_fields(tmp_path: Path, source: dict, missing: str):
    with pytest.raises(ManifestSchemaError, match=f"requires: {missing}"):
        parse_base(tmp_path, components=[comp(source=source)])


@pytest.mark.parametrize(
    ("overrides", "error_type", "match"),
    [
        ({"unexpected": "nope"}, ManifestSchemaError, "extra_forbidden"),
        ({"components": [comp("x"), comp("x", target="other")]}, ManifestSchemaError, "duplicate component"),
        ({"manifest_version": 2}, ManifestVersionError, "unsupported"),
    ],
)
def test_schema_errors(tmp_path: Path, overrides: dict, error_type: type[Exception], match: str):
    with pytest.raises(error_type, match=match):
        parse_manifest(base(**overrides), working_dir=tmp_path)


def test_manifest_version_is_required(tmp_path: Path):
    manifest = base()
    manifest.pop("manifest_version")
    with pytest.raises(ManifestVersionError, match="required"):
        parse_manifest(manifest, working_dir=tmp_path)


@pytest.mark.parametrize("field", ["inference", "components", "provider_type"])
def test_base_manifest_post_schema_required_fields(tmp_path: Path, field: str):
    manifest = base()
    manifest.pop(field)
    with pytest.raises(ManifestSchemaError, match=field):
        parse_manifest(manifest, working_dir=tmp_path)


@pytest.mark.parametrize(("target", "match"), [("/absolute/weights", "relative"), ("../outside", "must not contain")])
def test_target_rejects_unsafe_paths(tmp_path: Path, target: str, match: str):
    with pytest.raises(ManifestPathError, match=match):
        parse_base(tmp_path, components=[comp(target=target)])


def test_target_accepts_working_dir_relative_path(tmp_path: Path):
    manifest = parse_base(tmp_path, components=[comp(target="nested/weights")])
    assert manifest.components is not None
    assert manifest.components[0].target == "nested/weights"


@pytest.mark.parametrize(
    ("filename", "content", "expected_kind"),
    [
        ("manifest.yaml", "manifest_version: 1\nid: file-model\nprovider_type: trellis2\ncomponents:\n  - id: main_weights\n    source: {kind: hf_repo, repo: org/file-model}\n    target: weights/\ninference: {vram_mb: 12000}\n", "hf_repo"),
        ("manifest.json", '{"manifest_version":1,"id":"json-model","provider_type":"trellis2","components":[{"id":"main_weights","source":{"kind":"url","url":"https://example.test/model.zip"},"target":"weights/"}],"inference":{"vram_mb":12000}}', "url"),
    ],
)
def test_load_manifest_reads_yaml_and_json(tmp_path: Path, filename: str, content: str, expected_kind: str):
    manifest_path = tmp_path / filename
    manifest_path.write_text(content, encoding="utf-8")
    manifest = load_manifest(manifest_path)
    assert manifest.components is not None
    assert manifest.components[0].source.kind == expected_kind


def test_expand_without_extends_returns_resolved_manifest(tmp_path: Path):
    resolved = expand_manifest(parse_base(tmp_path), working_dir=tmp_path)
    assert resolved.id == "base-model"
    assert resolved.provider_type == "trellis2"
    assert resolved.components[0].id == "main_weights"
    assert resolved.dependencies[0].dep_id == "birefnet_v1"


def test_extends_replaces_component_by_id_as_whole_component(tmp_path: Path):
    parent = parse_base(tmp_path, components=[comp("main_weights", optional=True), comp("tokenizer")])
    child_doc = parse_child(
        tmp_path,
        components=[comp("main_weights", source={"kind": "url", "url": "https://example.test/finetuned.zip"}, target="weights/finetuned")],
    )
    resolved = expand_manifest(child_doc, {parent.id: parent}, working_dir=tmp_path)
    assert [item.id for item in resolved.components] == ["main_weights", "tokenizer"]
    assert resolved.components[0].source.kind == "url"
    assert resolved.components[0].source.paths is None
    assert resolved.components[0].target == "weights/finetuned"
    assert resolved.components[0].optional is False


def test_extends_appends_and_omits_components(tmp_path: Path):
    parent = parse_base(tmp_path)
    appended = parse_child(tmp_path, components=[comp("lora", source={"kind": "url", "url": "https://e.test/lora"})])
    inherited = parse_child(tmp_path)
    resolved_appended = expand_manifest(appended, {parent.id: parent}, working_dir=tmp_path)
    resolved_inherited = expand_manifest(inherited, {parent.id: parent}, working_dir=tmp_path)
    assert [item.id for item in resolved_appended.components] == ["main_weights", "lora"]
    assert [item.id for item in resolved_inherited.components] == ["main_weights"]


def test_parent_manifest_with_extends_is_rejected(tmp_path: Path):
    parent = parse_child(tmp_path, id="middle-model", extends="grandparent-model")
    child_doc = parse_child(tmp_path, extends="middle-model")
    with pytest.raises(ManifestInheritanceError, match="must not declare extends"):
        expand_manifest(child_doc, {"middle-model": parent}, working_dir=tmp_path)


def test_missing_parent_manifest_is_rejected(tmp_path: Path):
    with pytest.raises(ManifestInheritanceError, match="parent manifest not found"):
        expand_manifest(parse_child(tmp_path), {}, working_dir=tmp_path)


def test_top_level_fields_replace_or_inherit_as_whole_fields(tmp_path: Path):
    parent = parse_base(tmp_path, default_enabled=False, default_default=True)
    child_doc = parse_child(tmp_path, default_enabled=True, dependencies=[], inference={"vram_mb": 32000})
    resolved = expand_manifest(child_doc, {parent.id: parent}, working_dir=tmp_path)
    assert resolved.default_enabled is True
    assert resolved.default_default is True
    assert resolved.dependencies == ()
    assert resolved.inference.vram_mb == 32000
    assert resolved.inference.weight_vram_mb is None


def test_extending_manifest_can_omit_inference_and_inherit_it(tmp_path: Path):
    parent = parse_base(tmp_path)
    resolved = expand_manifest(parse_child(tmp_path), {parent.id: parent}, working_dir=tmp_path)
    assert resolved.inference.vram_mb == parent.inference.vram_mb
    assert resolved.inference.weight_vram_mb == parent.inference.weight_vram_mb


def test_resolved_dataclasses_are_frozen_and_slotted(tmp_path: Path):
    resolved = expand_manifest(parse_base(tmp_path), working_dir=tmp_path)
    for obj, field, value in [
        (resolved, "id", "mutated"),
        (resolved.components[0], "target", "mutated"),
        (resolved.components[0].source, "repo", "mutated"),
        (resolved.inference, "vram_mb", 1),
        (resolved.dependencies[0], "role", "mutated"),
    ]:
        with pytest.raises(FrozenInstanceError):
            setattr(obj, field, value)
        assert not hasattr(obj, "__dict__")
