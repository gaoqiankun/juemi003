# Project Snapshot

Last updated: 2026-05-26

## Overview

Cubie — self-hostable open-source 3D generation service (image → GLB). FastAPI backend + React frontend, Provider pattern for multi-model switching.

Core flow: `POST /v1/upload` → `POST /v1/tasks` → Worker claim → Stage pipeline (Preprocess → GPU → Export) → Artifact storage → SSE/Webhook notification.

**v0.2 complete (May 3–15, 2026)**: Restructured monolithic packages into 8 domain-organized packages (stages A–U, May 3–6); implemented Manifest schema + Fetcher abstraction with 6 implementations for multi-source model loading (M1–M7, May 8–9); eliminated all C901 violations and 180 legacy code paths (measurement callback, EMA backfill, from_pretrained BC). Manifest replaces implicit weight_source, providers declare components via YAML, cubie fetches from HF/URL/Git/Local/dep_ref sources. 

Test baseline: 300 passed (baseline 223 + 77 new from manifest work). Production: Docker + uvicorn. Test env: https://gen3d.frps.zhifouai.com

## Manifest & Component System (M1–M7, May 8–15)

### Manifest Schema & Parsing (M1, M2)

`cubie/model/manifest/` (5 modules):
- **schema.py** (Pydantic models): ManifestDocument, ManifestComponent, ManifestSource, DependencyManifest, InferenceHintsSchema; 5 error types (ManifestError, SchemaError, VersionError, InheritanceError, PathError)
- **types.py** (frozen dataclasses, slots): ResolvedManifest, ResolvedComponent, ResolvedSource (SourceKind enum: hf_files, hf_repo, url, git, local, dep_ref); InferenceHints (vram_mb/weight_vram_mb/inference_vram_mb + min_vram_mb overrides)
- **parser.py**: load_manifest (YAML/JSON, version strict, G4 target path traversal guard), parse_manifest, validate_manifest_targets, validate_target_path
- **inheritance.py**: expand_manifest (single-layer extends, G10 write barrier rejects parent-with-extends, id-based whole-replace semantics, frozen immutability via dataclasses.replace)
- **__init__.py** (facade): 15 exported types + functions

Builtin provider manifests: `cubie/model/providers/{trellis2,hunyuan3d,step1x3d}/manifest.yaml` (YAML format, components + inference + dependencies metadata). Mock manifest: `trellis2/mock_manifest.yaml` (kind: local stubs).

### Fetcher Abstraction & Multi-Source Loading (M2)

`cubie/model/fetcher/` (7 modules + base protocol):
- **base.py** (Fetcher Protocol): async fetch(source, target, on_progress), estimate_size(source); FetchResult(extracted_path, extracted_entries); 5 error types (FetchError, NetworkFetchError, ChecksumMismatchError, UnsupportedSourceError, DepRefMissingError). Helpers: path_has_entries, link_path, copy_path, sha256_file, validate_sha256
- **hf.py** (HFFilesFetcher, HFRepoFetcher): wraps huggingface_hub; target already-exists skips hub call; sha256 optional but recommended
- **url.py** (URLFetcher): httpx stream, atomic `.tmp` replace, sha256 failure cleanup
- **git.py** (GitFetcher): `git clone --depth 1 [--branch revision]` to tmp → rename
- **local.py** (LocalFetcher): symlink/copy dual mode, mock mode writes `.cubie-stub` for missing paths
- **dep_ref.py** (DepRefFetcher): resolver dual sync/async support, dispatcher delegation, symlink post-fetch
- **__init__.py** (dispatcher + factory): FetcherDispatcher (dispatch by source.kind), create_default_dispatcher(mock_mode, dep_resolver)

### Provider Manifest Interface (M5)

`cubie/model/base.py` new abstract methods:
- `declared_components() -> frozenset[str]`: static declaration of component ids (drift guard)
- `from_manifest(manifest: ResolvedManifest) -> Provider`: canonical load path (replaces from_pretrained BC)

`cubie/model/providers/manifest.py` (provider-specific manifest utilities):
- `load_builtin_provider_manifest(provider_type)`: load provider's manifest.yaml
- `builtin_provider_manifest_json(provider_type)`: JSON serialization for seed/backfill
- `provider_manifest_json_for_row(model_definition)`: fetch builtin or custom manifest JSON
- `assert_declared_components_available(provider_type, manifest)`: drift detection (declared != actual components)
- `require_component_local_path(manifest) -> str`: extract main component path
- `dependency_local_paths(provider, manifest) -> dict[dep_id, path]`: provider deps → local_path map
- `manifest_with_runtime_paths(manifest, main_path, dep_paths)`: overlay local_path on ResolvedComponent (option a pattern: same type, frozen via replace)

All 6 builtin providers (Trellis2, MockTrellis2, Hunyuan3D, MockHunyuan3D, Step1X3D, MockStep1X3D) implement `declared_components()` + `from_manifest()`.

### Model Definition ↔ Manifest Migration (M4)

`cubie/model/store/migrations.py`:
- **ensure_manifest_json_migration**: add manifest_json column + backfill (builtin row → provider manifest, custom row → legacy composite from weight_source + inference hints), drop weight_source / hf_repo_id (SQLite create+copy+drop+rename pattern)
- **legacy_model_row_to_manifest(db_row)**: old row → ResolvedManifest (InferenceHints 1:1 transfer, min_vram_mb / vram_gb → split via 75/25 default if split columns missing)
- **manifest_from_json / manifest_to_json**: bidirectional serialization

`cubie/model/store/` changes:
- `mutations.py`: create_model INSERT synthesizes manifest_json (builtin → provider manifest, custom → from-legacy); update_vram_hint now reads/writes manifest_json
- `normalize.py`: row dict exposes manifest_json field
- Fresh schema adds `manifest_json TEXT` column, seed insert uses provider manifest

Model loading (`cubie/model/worker/vram_estimate.py`, `cubie/vram/helpers.py`): read InferenceHints from manifest_json via `resolve_manifest_inference()`

### Weight Manager & Fetcher Dispatch (M3)

`cubie/model/weight/`:
- **sources.py** (deprecated, retained for dep_store): `normalize_legacy_weight_source()`, `resolved_source_from_legacy()` for backward-compatibility translation
- **downloader.py**:
  - Old if-elif `{huggingface, hf, url, local}` → `download_resolved_main(handler dict dispatch)`
  - `download_from_manifest(manifest, model_id, stop_event)`: component loop, fetcher dispatch, dep_ref resolves to dep_instance paths, extract: true unpacks archives
  - `validate_manifest_sources(manifest)`: fetcher dispatcher pre-check (D7: dep HF exempted, uses snapshot_download directly for byte-for-byte equivalence)
  - Progress race fixed: `report_progress` sleep followed by stop_event re-check before updating state
- **deps.py**: dep local/url walk fetcher dispatch; dep HF delegates directly to snapshot_download (dep_store namespace, unrelated to dropped model_definitions.weight_source column)
- Deleted 4 BC facades: `download_from_huggingface()`, `download_from_url_archive()`, `download_dep_from_huggingface()`, `download_dep_from_url()`

### Admin API & Manifest Upload (M6.1–M6.4)

`cubie/api/routers/admin/models/manifest_upload.py` (318 lines):
- `handle_get_provider_manifest(provider_type)`: GET /api/admin/providers/{type}/manifest → builtin manifest JSON; 404 if unknown
- `handle_create_model_from_manifest(payload)`: POST /api/admin/models/manifest main entry; resolve_uploaded_manifest → validate_provider_contract → create_manifest_model_row → start_manifest_download
- `parse_manifest_payload`: `{format: "yaml"|"json", content: str|dict|json_string}`
- `load_parent_documents`: extends → DB lookup, manifest_json reverse-reconstruct (runtime local_path removed), reject parent-with-extends (G10)
- `validate_provider_contract`: provider registration check (G9) + drift guard + fetcher pre-check
- Error mapping: ManifestError / FetchError → 422 + friendly_model_error_message; unknown provider → 404

`cubie/api/routers/admin/models/downloads.py`: `run_model_manifest_download()` background task wrapper

Frontend (`web/src/components/admin/manifest-upload-dialog.tsx`, 137 lines):
- Radix Dialog + `<textarea>` (font-mono, min-h-300px, resize-y) + submit/cancel buttons
- States: content / submitting / error
- Placeholder: full `extends: trellis2` fine-tune example (user onboarding)
- Success: toast + reset + onCreated() callback (list refresh)
- Error: 422 detail text in red block below textarea, onChange clears error

`web/src/lib/admin-api.ts`:
- `uploadManifest(yaml)`: POST /api/admin/models/manifest (`{format: "yaml", content: yaml}`)
- `getProviderManifest(providerType)`: GET /api/admin/providers/{type}/manifest (M6.2 export, M6.4 placeholder for future Form mode)

`web/src/pages/models-page.tsx`:
- Removed: "Add model" button + addDialogOpen state + AddModelDialog mount + createModel API call (607 lines → 659)
- Added: "Upload manifest" button (Upload icon) in list header, ManifestUploadDialog mount, handleManifestCreated() refresh callback
- i18n: models.uploadManifest, models.manifestUpload.* added; models.addModel.* removed; leaf keys balanced 607=607

### Factory Refactor & Helper Extraction (M7.4)

`cubie/model/factory.py` (272 lines, structured):
- **build_model_runtime** (43 logic lines, down from 95): resolve model def → load paths → build provider → resolve devices → build workers → return ModelRuntime
- **_load_provider_paths_for_runtime**: provider_type / download_status / model_path validation, dep_instance/model_dep lifecycle, dep_paths resolution
- **_build_provider_for_runtime**: resolve_runtime_manifest + asyncio.to_thread(build_provider) → manifest + provider
- **_resolve_runtime_devices**: device_ids default fallback + scheduler disabled subset filter
- **resolve_runtime_manifest**: model_definition.manifest_json (priority) → builtin provider manifest fallback, overlay runtime paths (main_path / dep_paths)

All helpers use keyword-only or positional-only params (no ContextVar; D29 decision: explicit form params for testability).

## Cleanup & Metric Additions (M7.1–M7.3)

**Removed (M7.1–M7.2)**:
- `measurement_callback` chain: weight load post-hooks removed from factory, GPU subprocess, model worker
- EMA backfill: `on_inference_measured()`, `_INFERENCE_EMA_*` coefficients, `update_vram_hint` write-back removed; replaced with observability-only `apply_successful_inference_measurement(model_id, peak_mb)` → `record_vram_observation()`
- `from_pretrained` BC: BaseModelProvider abstract method removed; all 6 builtin + mock providers deleted `from_pretrained` classmethod; internal `legacy_manifest_from_paths` utility deleted (64 lines)
- `metadata_only(model_path)` simplified: `legacy_manifest_from_paths` 4-step chain reduced to blank guard + resolve_model_reference() + manifest-only fetch

**Removed (M7.3)**:
- Old UI: `web/src/components/add-model-dialog.tsx` (638 lines) deleted; `createModel` / `use-models-data` create/retry paths removed
- DB columns: `model_definitions.weight_source` / `hf_repo_id` dropped via SQLite m5 migration (create+copy+drop+rename, 2 columns removed, 4+ columns preserved)
- API endpoint: `POST /api/admin/models` (old create) → tombstone route returns 404 (include_in_schema=False); `GET /api/admin/models` list endpoint unaffected
- Weight module: `sources.py` retained with deprecation note (dep_store namespace still uses); old `download_main` if-elif replaced with manifest fetcher dispatch; old create API schema removed

**Added (M7.1)**:
- Drift detection metrics (`cubie/core/observability/metrics.py`):
  - `cubie_vram_drift_detected_total` counter (labels: model, kind=weight|inference)
  - `cubie_vram_observed_mb` gauge (labels: model, kind)
  - `record_vram_observation(model, kind, peak_mb, manifest_mb)`: peak → gauge; peak > manifest → counter++; manifest_mb=None shorts drift logic

## VRAM OOM Hardening (vram-oom-hardening M1–M5, May 15–26)

Triggered by a 2026-05-15 prod OOM where step1x3d inference failed and logs exposed: illegal state transition (`gpu_shape → gpu_queued`), OOM retry that bumped the lease but never evicted, and multi-model pile-up on one card. Goal: restore the designed "evict idle peer → bump lease → retry once → succeed-or-fail-cleanly" self-heal.

**Done & committed (dev ahead of main, commits b038ea1…d520a13)**:
- **M3.1 state-machine retry boundary**: `GPUStage.run` split into `_setup_and_acquire_slot` / `run_inference_only` / `_release_slot`; `run_with_inference_retry(retry_handler=...)` lets the caller retry only the inference kernel (not setup/acquire). `transition_to(same_status)` → true noop; GPU progress monotonic via `_GPU_STATUS_ORDER`; `oom_retry` event emitted without status change.
- **M3.2 runtime eviction**: D-VRAM-1 order in `cubie/task/pipeline/gpu_stage.py` — `resolve_oom_bump_target_mb → empty_cuda_cache → evict_idle_peers_on (same-card idle peers) → [no_peer→metric, keep going] → apply_oom_bump_target_mb (process-local hint, no DB/manifest write) → bump_and_retry_once → retry run_inference_only once`. New `cubie_oom_retry_total{outcome=success|fail|no_peer}` counter.
- **M4 integration coverage**: state-machine / fail / no_peer-then-success / end-to-end repro covered by existing tests (no new e2e file). Test baseline 310 passed.

**M5 deploy validation (2026-05-26, in progress)**:
- Hardware reality: deploy machine is **2× RTX A6000 (49140 MiB ≈ 47.4 GiB each)**, NOT a single card.
- AC5.1 PASS — under a real prod OOM the retry engine engaged cleanly, **no `invalid transition`**, task exited `failed`.
- AC5.2 not met (not a regression) — the OOM was caused by the **requester's own process holding 46.98 GiB (45.04 GiB allocated/live, ~1 GiB cached)** on GPU0 while GPU1 sat empty. Eviction found no peer (single model on card) and `empty_cache` can't reclaim live allocations → self-heal structurally cannot help this case.

**Open (under investigation, NOT decided design)**:
- **Root cause A vs B**: provider reference leak (M3.3) vs genuine inference peak too big for a 47.4 GiB card. Pending deploy `nvidia-smi --query-compute-apps` after task ends. M3.3 stays conditional.
- **Cross-card placement gap**: all models pile on GPU0, GPU1 idle; allocator's multi-GPU placement not effective. Root cause TBD; likely a separate plan. Was explicitly out-of-scope for vram-oom-hardening (single-card focus).

See `docs/vram-management.md` §6/§10, `.ai/vram-management-design.md` §3.5, `.ai/decisions.md` D-VRAM-1/2.

## Package Organization (v0.2 Final)

### `core/` — Shared Infrastructure
Config, pagination, security, observability, GPU detection, HuggingFace utilities.

### `task/` — Async Task Orchestration
- **`engine/` (6 Mixin)**: LifecycleMixin, TasksMixin, WorkerLoopMixin, CleanupMixin, PrewarmMixin. All 17 instance attrs in main __init__.
- **`pipeline/` (5 Mixin)**: LifecycleMixin, ExecutionMixin, GPUStageMixin, PublishMixin, RecoveryMixin. OOM recovery + GPU scheduling preserved.
- **`store/` (6 modules)**: SQLite persistence; cursor leak fixed.
- Other: eta.py, events.py, webhook.py, sequence.py

State machine: `QUEUED → PREPROCESSING → GPU_QUEUED → GPU_SS → GPU_SHAPE → GPU_MATERIAL → EXPORTING → UPLOADING → SUCCEEDED`. Crash recovery: QUEUED/PREPROCESSING → re-enqueue; GPU+ → force FAILED.

**Monotonicity (vram-oom-hardening M3.1, May 16)**: `transition_to(same_status)` is a true noop (no event, no `updated_at` bump); GPU progress callbacks are filtered by `_GPU_STATUS_ORDER` so a retry cannot replay an earlier sub-status. OOM retry emits an `oom_retry` update event WITHOUT changing status — no `gpu_shape → gpu_queued` regression.

### `vram/` — GPU Memory Management
**`allocator/` (8 Mixin)**: ConfigMixin, WeightMixin, InferenceMixin, BookingMixin, EvictionMixin, ProbeMixin, MetricsMixin. All 25+ instance attrs in __init__. C901 fixes applied. Allocator-registry sync bug fixed via listener pattern + stale-entry guard.

`EvictionMixin.evict_idle_peers_on(*, device_id, requester_model_id)`: public runtime-OOM entry — evicts same-card idle peers (LRU, excludes requester / inference_busy / evicting), returns evicted model_ids (empty = no peer). `ProbeMixin` maintains external-baseline via pynvml probe (skipped while inference in flight).

Other: probe.py (pynvml free-memory probe), helpers.py.

### `model/` — Model Lifecycle & Providers
- **`manifest/`** (NEW, M1): Schema + parser + inheritance + types + migration utilities
- **`fetcher/`** (NEW, M2): Protocol + 6 implementations + dispatcher
- **`worker/` (5 Mixin)**: LifecycleMixin, InferenceMixin, VRAMEstimateMixin. EMA/OOM logic preserved.
- **`registry/` (5 Mixin)**: LifecycleMixin, QueriesMixin, ListenersMixin. State machine intact.
- **`dep_store/` (5 files)**: Composition pattern; DepInstanceStore + ModelDepRequirementsStore.
- **`weight/` (5 files)**: Weight sourcing + downloader (now fetcher-dispatched) + deps. HF/URL/Local/dep_ref routing via Fetcher.
- **`gpu/` (4 files)**: GPU worker lifecycle, subprocess config (manifest field added), message serialization.
- **`providers/`**: 3 real (Trellis2, Hunyuan3D, Step1X3D) + 3 mock. All implement `declared_components()` + `from_manifest()` + `metadata_only_from_manifest()`. Builtin manifest.yaml per provider.
- **`store/` (5 files)**: Model registry persistence (manifest_json column, weight_source / hf_repo_id dropped). Migration m4 + m5.
- Other: scheduler.py (LRU), factory.py (45 lines after extraction), types.py (ModelRuntime), errors.py, dep_paths.py.

### `auth/` — Authentication & API Keys
**`api_key_store/` (6 files)**: Composition pattern. Static Bearer persistence, rate limiting per key.

Other: helpers.py.

### `settings/` — Configuration Persistence
store.py: max_loaded_models, gpu_disabled_devices, tasks_per_slot.

### `stage/` — Pipeline Stages
Three-stage processing:
1. **PreprocessStage** (317 lines): Download/validate image, format conversion.
2. **GPUStage** (671 lines): GPU slot allocation, worker process mgmt, provider invocation.
3. **ExportStage** (784 lines): GLB post-processing, preview rendering, artifact storage.

### `artifact/` — Asset Storage & Management
store.py (unified I/O), manifest.py (SQLite tracking, atomic ops), types.py, utils.py, object_client.py, backends/ (local + MinIO).

## AppContainer & API

Dependency container in `api/server.py::create_app()`: 17 objects (config, devices, stores, services, providers, etc.). Injected via closure into all routes.

**api/routers/** (13 + subpackages):
- Infrastructure: health, metrics, spa
- Public: upload, tasks (SSE), public_models
- Admin Models: handlers, manifest_upload (NEW), downloads
- Admin Config: settings, admin_deps, admin_hf, admin_keys
- Admin Ops: admin_storage, admin_gpu, admin_dashboard, admin_tasks
- Dev: dev_proxy

## Testing & Validation

`tests/` mirrored to domains. Root conftest.py: sole sys.path source. **300 tests passed** (baseline 223 + new):
- test_manifest.py (30 tests): schema, inheritance, path safety, frozen
- test_fetcher.py (9 tests): multi-source, mocked (no real network)
- test_provider_manifest.py (10 tests): builtin loading, declared vs. manifest, drift, metadata_only, seeding
- test_store_migrations.py (4 tests): m4/m5 backfill, column drops, legacy compositing
- test_admin_models_manifest.py (13 tests): provider manifest GET, YAML/JSON upload, extends, drift, 404 cases
- test_vram_observation_metrics.py (3 tests): drift detection, metric export, None manifest short-circuit

Adjustments:
- test_model_worker: removed measurement callback expectations
- test_model_registry: removed weight_measured listener, stale entry guard tests added
- test_api: fixture updates for manifest-based seeding

## Code Quality

**Post-M7 (May 15, 2026)**: **0 C901 violations** (all eliminated A–U)
- C901 fixes (R, S, Q) + monolith splits (K–P) + helper extraction (M7.4)
- Vendor exclusions: `model/providers/{trellis2,step1x3d}/ext/` + `model/providers/hunyuan3d/pipeline/`
- Ruff: all checks passing

**Import dependencies**: Zero reverse dependencies (all 8 domains → api). Public API preserved:
- Manifest, Fetcher, Provider manifest protocols all new, no BC constraints
- model_store, model_registry, weight_manager facades stable
- drop of weight_source / measurement_callback / from_pretrained BC is clean (no hanging imports)

## Refactoring History (May 2026)

**Stages A–U (13 commits, May 3–15)**:
1. **A–J** (May 3–5): Extracted helpers, split API, reorganized routers
2. **K–P** (May 5): 6 monolith splits via Mixin pattern
3. **Q** (May 6): Allocator split (1026 → 8 files), C901 fixes, allocator-registry sync bug
4. **R–S** (May 5–6): C901 fixes (settings, dep_store)
5. **T** (May 6): Pipeline setattr cleanup
6. **U** (May 6): Allocator-registry sync bugfix
7. **M1–M7.4** (May 8–9): Manifest schema, Fetcher abstraction, Provider interface, DB migration, Admin UI, legacy cleanup, factory helpers

All 21 cleanup stages + manifest work complete; tests 300 passed; imports verified; all violations eliminated.

