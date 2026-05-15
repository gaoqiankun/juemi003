from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from cubie.core import ServingConfig
from tests.api.test_api import admin_headers, create_test_app, wait_for_condition


def make_manifest_client(tmp_path: Path) -> TestClient:
    config = ServingConfig(
        admin_token="admin-token",
        database_path=tmp_path / "app.sqlite3",
        artifacts_dir=tmp_path / "artifacts",
        uploads_dir=tmp_path / "uploads",
        model_cache_dir=tmp_path / "models",
        queue_delay_ms=20,
    )
    return TestClient(create_test_app(config))


def make_local_weights(tmp_path: Path, name: str) -> Path:
    weights_dir = tmp_path / name
    weights_dir.mkdir(parents=True, exist_ok=True)
    (weights_dir / "weights.bin").write_bytes(b"ok")
    return weights_dir


def base_manifest(
    tmp_path: Path,
    model_id: str,
    *,
    provider_type: str = "hunyuan3d",
    component_id: str = "main_weights",
    target: str = "weights/",
) -> dict[str, Any]:
    weights_dir = make_local_weights(tmp_path, f"{model_id}-weights")
    return {
        "manifest_version": 1,
        "id": model_id,
        "provider_type": provider_type,
        "display_name": f"Manifest {model_id}",
        "components": [
            {
                "id": component_id,
                "source": {
                    "kind": "local",
                    "path": str(weights_dir),
                },
                "target": target,
            }
        ],
        "inference": {
            "vram_mb": 12000,
            "weight_vram_mb": 8000,
            "inference_vram_mb": 4000,
        },
        "dependencies": [],
    }


def wait_for_model_status(
    client: TestClient,
    model_id: str,
    status: str,
) -> dict:
    current: dict[str, Any] = {}

    def has_status() -> bool:
        response = client.get(
            f"/api/admin/models/{model_id}",
            headers=admin_headers(),
        )
        if response.status_code != 200:
            return False
        current.clear()
        current.update(response.json())
        return current.get("download_status") == status

    wait_for_condition(has_status, timeout_seconds=2.0)
    return current


def test_get_provider_manifest_returns_builtin_json(tmp_path: Path) -> None:
    with make_manifest_client(tmp_path) as client:
        response = client.get(
            "/api/admin/providers/hunyuan3d/manifest",
            headers=admin_headers(),
        )

    assert response.status_code == 200
    payload = response.json()
    assert payload["id"] == "hunyuan3d"
    assert payload["provider_type"] == "hunyuan3d"
    assert payload["components"][0]["id"] == "main_weights"


def test_get_provider_manifest_returns_404_for_unknown_provider(tmp_path: Path) -> None:
    with make_manifest_client(tmp_path) as client:
        response = client.get(
            "/api/admin/providers/missing/manifest",
            headers=admin_headers(),
        )

    assert response.status_code == 404


def test_upload_manifest_yaml_creates_model_and_downloads_local_component(
    tmp_path: Path,
) -> None:
    weights_dir = make_local_weights(tmp_path, "yaml-weights")
    manifest_yaml = f"""
manifest_version: 1
id: yaml-local
provider_type: hunyuan3d
display_name: YAML Local
components:
  - id: main_weights
    source:
      kind: local
      path: "{weights_dir}"
    target: weights/
inference:
  vram_mb: 12000
  weight_vram_mb: 8000
  inference_vram_mb: 4000
dependencies: []
"""

    with make_manifest_client(tmp_path) as client:
        response = client.post(
            "/api/admin/models/manifest",
            headers=admin_headers(),
            json={"content": manifest_yaml},
        )
        model = wait_for_model_status(client, "yaml-local", "done")
        time.sleep(1.1)
        stable_response = client.get(
            "/api/admin/models/yaml-local",
            headers=admin_headers(),
        )

    assert response.status_code == 201
    assert response.json()["id"] == "yaml-local"
    assert stable_response.status_code == 200
    assert stable_response.json()["download_status"] == "done"
    assert model["provider_type"] == "hunyuan3d"
    assert model["resolved_path"] is not None
    assert json.loads(model["manifest_json"])["id"] == "yaml-local"


def test_upload_manifest_json_object_creates_model(tmp_path: Path) -> None:
    manifest = base_manifest(tmp_path, "json-object")

    with make_manifest_client(tmp_path) as client:
        response = client.post(
            "/api/admin/models/manifest",
            headers=admin_headers(),
            json={"format": "json", "content": manifest},
        )
        model = wait_for_model_status(client, "json-object", "done")

    assert response.status_code == 201
    assert model["download_status"] == "done"
    assert json.loads(model["manifest_json"])["components"][0]["id"] == "main_weights"


def test_upload_manifest_json_string_creates_model(tmp_path: Path) -> None:
    manifest = base_manifest(tmp_path, "json-string")

    with make_manifest_client(tmp_path) as client:
        response = client.post(
            "/api/admin/models/manifest",
            headers=admin_headers(),
            json={"format": "json", "content": json.dumps(manifest)},
        )
        model = wait_for_model_status(client, "json-string", "done")

    assert response.status_code == 201
    assert model["download_status"] == "done"


def test_upload_manifest_extends_existing_parent(tmp_path: Path) -> None:
    weights_dir = make_local_weights(tmp_path, "child-weights")
    child_manifest = {
        "manifest_version": 1,
        "id": "child-hunyuan",
        "extends": "hunyuan3d",
        "components": [
            {
                "id": "main_weights",
                "source": {
                    "kind": "local",
                    "path": str(weights_dir),
                },
                "target": "weights/",
            }
        ],
    }

    with make_manifest_client(tmp_path) as client:
        response = client.post(
            "/api/admin/models/manifest",
            headers=admin_headers(),
            json={"format": "json", "content": child_manifest},
        )
        model = wait_for_model_status(client, "child-hunyuan", "done")

    assert response.status_code == 201
    stored_manifest = json.loads(model["manifest_json"])
    assert stored_manifest["provider_type"] == "hunyuan3d"
    assert stored_manifest["inference"]["vram_mb"] == 24000


def test_upload_manifest_rejects_missing_parent(tmp_path: Path) -> None:
    manifest = {
        "manifest_version": 1,
        "id": "missing-parent-child",
        "extends": "does-not-exist",
    }

    with make_manifest_client(tmp_path) as client:
        response = client.post(
            "/api/admin/models/manifest",
            headers=admin_headers(),
            json={"format": "json", "content": manifest},
        )

    assert response.status_code == 422
    assert "parent manifest not found" in response.json()["detail"]


def test_upload_manifest_rejects_parent_that_declares_extends(tmp_path: Path) -> None:
    database_path = tmp_path / "app.sqlite3"
    raw_parent_manifest = {
        "manifest_version": 1,
        "id": "parent-with-extends",
        "extends": "hunyuan3d",
    }

    with make_manifest_client(tmp_path) as client:
        with sqlite3.connect(database_path) as db:
            db.execute(
                """
                INSERT INTO model_definitions
                    (id, provider_type, display_name, model_path,
                     download_status, download_progress, download_speed_bps,
                     is_enabled, is_default, min_vram_mb, vram_gb,
                     manifest_json, config_json, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    "parent-with-extends",
                    "hunyuan3d",
                    "Parent With Extends",
                    "parent-with-extends",
                    "done",
                    100,
                    0,
                    1,
                    0,
                    24000,
                    24.0,
                    json.dumps(raw_parent_manifest),
                    "{}",
                    "2026-05-09T00:00:00+00:00",
                    "2026-05-09T00:00:00+00:00",
                ),
            )
            db.commit()

        response = client.post(
            "/api/admin/models/manifest",
            headers=admin_headers(),
            json={
                "format": "json",
                "content": {
                    "manifest_version": 1,
                    "id": "grandchild",
                    "extends": "parent-with-extends",
                },
            },
        )

    assert response.status_code == 422
    assert "must not declare extends" in response.json()["detail"]


def test_upload_manifest_rejects_schema_error(tmp_path: Path) -> None:
    manifest = base_manifest(tmp_path, "schema-error")
    manifest.pop("manifest_version")

    with make_manifest_client(tmp_path) as client:
        response = client.post(
            "/api/admin/models/manifest",
            headers=admin_headers(),
            json={"format": "json", "content": manifest},
        )

    assert response.status_code == 422
    assert "manifest_version" in response.json()["detail"]


def test_upload_manifest_rejects_component_drift(tmp_path: Path) -> None:
    manifest = base_manifest(
        tmp_path,
        "component-drift",
        component_id="not-main-weights",
    )

    with make_manifest_client(tmp_path) as client:
        response = client.post(
            "/api/admin/models/manifest",
            headers=admin_headers(),
            json={"format": "json", "content": manifest},
        )

    assert response.status_code == 422
    assert "main_weights" in response.json()["detail"]


def test_upload_manifest_rejects_unknown_provider_type(tmp_path: Path) -> None:
    manifest = base_manifest(tmp_path, "unknown-provider", provider_type="missing")

    with make_manifest_client(tmp_path) as client:
        response = client.post(
            "/api/admin/models/manifest",
            headers=admin_headers(),
            json={"format": "json", "content": manifest},
        )

    assert response.status_code == 404


def test_upload_manifest_rejects_target_traversal(tmp_path: Path) -> None:
    manifest = base_manifest(tmp_path, "target-traversal", target="../weights")

    with make_manifest_client(tmp_path) as client:
        response = client.post(
            "/api/admin/models/manifest",
            headers=admin_headers(),
            json={"format": "json", "content": manifest},
        )

    assert response.status_code == 422
    assert "must not contain '..'" in response.json()["detail"]


def test_finetune_e2e_extends_trellis2_with_local_overrides(tmp_path: Path) -> None:
    main_dir = make_local_weights(tmp_path, "ft-main")
    trellis_dir = make_local_weights(tmp_path, "ft-trellis-image-large")
    dinov3_dir = make_local_weights(tmp_path, "ft-dinov3")
    rmbg_dir = make_local_weights(tmp_path, "ft-rmbg")

    child_manifest = {
        "manifest_version": 1,
        "id": "trellis2-finetune",
        "extends": "trellis2",
        "display_name": "TRELLIS2 Fine-tune (e2e)",
        "components": [
            {
                "id": "main_weights",
                "source": {"kind": "local", "path": str(main_dir)},
                "target": "weights/",
            },
            {
                "id": "trellis-image-large",
                "source": {"kind": "local", "path": str(trellis_dir)},
                "target": "dependencies/trellis-image-large/",
            },
            {
                "id": "dinov3-vitl16",
                "source": {"kind": "local", "path": str(dinov3_dir)},
                "target": "dependencies/dinov3-vitl16/",
            },
            {
                "id": "rmbg-2.0",
                "source": {"kind": "local", "path": str(rmbg_dir)},
                "target": "dependencies/rmbg-2.0/",
            },
        ],
    }

    with make_manifest_client(tmp_path) as client:
        response = client.post(
            "/api/admin/models/manifest",
            headers=admin_headers(),
            json={"format": "json", "content": child_manifest},
        )
        model = wait_for_model_status(client, "trellis2-finetune", "done")

    assert response.status_code == 201
    assert model["download_status"] == "done"
    assert model["resolved_path"]
    stored_manifest = json.loads(model["manifest_json"])
    assert stored_manifest["provider_type"] == "trellis2"
    assert stored_manifest["inference"]["vram_mb"] == 24000
    assert stored_manifest["inference"]["weight_vram_mb"] == 16000
    component_ids = sorted(component["id"] for component in stored_manifest["components"])
    assert component_ids == sorted(
        ["main_weights", "trellis-image-large", "dinov3-vitl16", "rmbg-2.0"]
    )
    component_kinds = {
        component["id"]: component["source"]["kind"]
        for component in stored_manifest["components"]
    }
    assert all(kind == "local" for kind in component_kinds.values())
    component_paths = {
        component["id"]: component["source"]["path"]
        for component in stored_manifest["components"]
    }
    assert component_paths["main_weights"] == str(main_dir)
    assert component_paths["trellis-image-large"] == str(trellis_dir)
    assert component_paths["dinov3-vitl16"] == str(dinov3_dir)
    assert component_paths["rmbg-2.0"] == str(rmbg_dir)


def test_legacy_create_model_endpoint_returns_404(tmp_path: Path) -> None:
    weights_dir = make_local_weights(tmp_path, "legacy-local-weights")

    with make_manifest_client(tmp_path) as client:
        response = client.post(
            "/api/admin/models",
            headers=admin_headers(),
            json={
                "id": "legacy-local",
                "providerType": "hunyuan3d",
                "displayName": "Legacy Local",
                "modelPath": str(weights_dir),
                "weightSource": "local",
            },
        )

    assert response.status_code == 404
