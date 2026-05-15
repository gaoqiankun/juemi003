from __future__ import annotations

import asyncio
import tempfile
import threading
from pathlib import Path

from cubie.model.fetcher.base import link_path
from cubie.model.manifest.types import (
    ResolvedComponent,
    ResolvedManifest,
)

from .archive import (
    detect_archive_format,
    directory_has_entries,
    extract_archive,
)

_MAIN_COMPONENT_ID = "main_weights"


class DownloaderMixin:
    def validate_manifest_sources(self, manifest: ResolvedManifest) -> None:
        for component in manifest.components:
            if component.source.kind == "dep_ref":
                continue
            self._fetcher_dispatcher.dispatch(component.source)

    async def download_from_manifest(
        self,
        manifest: ResolvedManifest,
        model_id: str,
    ) -> str:
        tracker = _ProgressTracker()
        await self._model_store.update_download_progress(model_id, 0, 0)
        stop_event = asyncio.Event()
        progress_task = asyncio.create_task(
            self.report_progress(model_id, tracker, stop_event),
            name=f"manifest-progress-{model_id}",
        )
        try:
            resolved_path = await self.download_manifest_components(
                manifest,
                model_id,
                tracker,
            )
            await self._model_store.update_download_done(model_id, resolved_path)
            return resolved_path
        except asyncio.CancelledError:
            await self._model_store.update_download_error(model_id, "download canceled")
            raise
        except Exception as exc:
            await self._model_store.update_download_error(model_id, str(exc))
            raise
        finally:
            stop_event.set()
            await asyncio.gather(progress_task, return_exceptions=True)

    async def download_manifest_components(
        self,
        manifest: ResolvedManifest,
        model_id: str,
        tracker: "_ProgressTracker",
    ) -> str:
        target_dir = self.prepare_target_dir(model_id)
        component_paths: dict[str, str] = {}
        for component in manifest.components:
            try:
                component_paths[component.id] = await self.download_manifest_component(
                    manifest,
                    model_id,
                    component,
                    target_dir,
                    tracker,
                )
            except Exception:
                if not component.optional:
                    raise
                self._logger.warning(
                    "model.manifest_optional_component_failed",
                    model_id=model_id,
                    manifest_id=manifest.id,
                    component_id=component.id,
                )

        main_path = component_paths.get(_MAIN_COMPONENT_ID)
        if main_path is None:
            raise ValueError("manifest is missing main_weights component")
        if not path_has_payload(Path(main_path)):
            raise ValueError("manifest main_weights download produced an empty target")
        return main_path

    async def download_manifest_component(
        self,
        manifest: ResolvedManifest,
        model_id: str,
        component: ResolvedComponent,
        target_dir: Path,
        tracker: "_ProgressTracker",
    ) -> str:
        component_target = target_dir / component.target
        if component.source.kind == "dep_ref":
            return await self.download_manifest_dep_ref(
                manifest,
                model_id,
                component,
                component_target,
                tracker,
            )
        if component.extract:
            return await self.download_manifest_extract_component(
                model_id,
                component,
                component_target,
                tracker,
            )
        result = await self.fetch_source(
            component.source,
            component_target,
            on_progress=progress_callback_for_tracker(tracker),
        )
        return str(result.path.resolve(strict=False))

    async def download_manifest_extract_component(
        self,
        model_id: str,
        component: ResolvedComponent,
        component_target: Path,
        tracker: "_ProgressTracker",
    ) -> str:
        from . import cache_key

        with tempfile.TemporaryDirectory(
            prefix=f"{cache_key(model_id)}-{cache_key(component.id)}-",
            dir=str(self._cache_dir),
        ) as tmp_dir:
            result = await self.fetch_source(
                component.source,
                Path(tmp_dir) / "component",
                on_progress=progress_callback_for_tracker(tracker),
            )
            await asyncio.to_thread(
                extract_archive,
                result.path,
                component_target,
            )
        if not directory_has_entries(component_target):
            raise ValueError(
                f"manifest component {component.id} extracted an empty target",
            )
        return str(component_target.resolve(strict=False))

    async def download_manifest_dep_ref(
        self,
        manifest: ResolvedManifest,
        model_id: str,
        component: ResolvedComponent,
        component_target: Path,
        tracker: "_ProgressTracker",
    ) -> str:
        dep_id = str(component.source.dep_id or "").strip()
        if not dep_id:
            raise ValueError(f"manifest component {component.id} dep_ref requires dep_id")
        dep, dep_row = await self.ensure_manifest_dep_instance(
            manifest.provider_type,
            dep_id,
        )
        instance_id = str(dep_row["id"])
        if self._model_dep_requirements_store is not None:
            await self._model_dep_requirements_store.assign(
                model_id,
                dep_id,
                instance_id,
            )
        resolved_path = await self.download_manifest_dep_instance(
            dep,
            dep_row,
            tracker,
        )
        link_path(Path(resolved_path), component_target)
        return str(component_target.resolve(strict=False))

    async def ensure_manifest_dep_instance(
        self,
        provider_type: str,
        dep_id: str,
    ):
        from . import ProviderDependency, get_provider_deps

        if self._dep_store is None:
            raise ValueError("dep_ref components require a dependency store")

        provider_dep = next(
            (dep for dep in get_provider_deps(provider_type) if dep.dep_id == dep_id),
            None,
        )
        dep_row = await self._dep_store.get(dep_id)
        if dep_row is None:
            dep_row = await self.find_existing_manifest_dep_instance(dep_id)
        if dep_row is None:
            if provider_dep is None:
                raise ValueError(f"dep_ref not found: {dep_id}")
            dep_row = await self._dep_store.create(
                dep_id,
                dep_id,
                provider_dep.hf_repo_id,
                dep_id,
                weight_source="huggingface",
                dep_model_path=None,
            )
        if provider_dep is None:
            provider_dep = ProviderDependency(
                dep_id=dep_id,
                hf_repo_id=str(dep_row.get("hf_repo_id") or ""),
                description=str(dep_row.get("display_name") or ""),
            )
        return provider_dep, dep_row

    async def find_existing_manifest_dep_instance(self, dep_id: str) -> dict | None:
        if self._dep_store is None:
            return None
        instances = await self._dep_store.list_by_dep_type(dep_id)
        if not instances:
            return None
        done_instances = [
            item for item in instances
            if str(item.get("download_status") or "").lower() == "done"
        ]
        return (done_instances or instances)[0]

    async def download_manifest_dep_instance(
        self,
        dep,
        dep_row: dict,
        tracker: "_ProgressTracker",
    ) -> str:
        if self._dep_store is None:
            raise ValueError("dep_ref components require a dependency store")
        instance_id = str(dep_row["id"])
        dep_lock = self._dep_locks.setdefault(instance_id, asyncio.Lock())
        async with dep_lock:
            existing = await self._dep_store.get(instance_id)
            existing_path = str((existing or {}).get("resolved_path") or "").strip()
            existing_status = str((existing or {}).get("download_status") or "").lower()
            if existing_status == "done" and path_has_payload(Path(existing_path)):
                return str(Path(existing_path).expanduser().resolve(strict=False))

            await self._dep_store.update_status(instance_id, "downloading")
            try:
                resolved_path = await self.download_manifest_dep_source(
                    dep,
                    instance_id,
                    dep_row,
                    tracker,
                )
            except Exception as exc:
                await self._dep_store.update_error(instance_id, str(exc))
                raise
            await self._dep_store.update_done(instance_id, resolved_path)
            return resolved_path

    async def download_manifest_dep_source(
        self,
        dep,
        instance_id: str,
        dep_row: dict,
        tracker: "_ProgressTracker",
    ) -> str:
        weight_source = str(dep_row.get("weight_source") or "huggingface")
        dep_model_path = str(dep_row.get("dep_model_path") or "").strip()
        source = self.resolved_dep_source(dep, weight_source, dep_model_path)
        if source.kind == "url" and detect_archive_format(str(source.url or "")) is not None:
            return await self.download_dep_from_url_source(dep, instance_id, source)

        target = self.prepare_dep_target_dir(instance_id)
        result = await self.fetch_source(
            source,
            target,
            on_progress=progress_callback_for_tracker(tracker),
        )
        if not path_has_payload(result.path):
            raise ValueError(f"downloaded dependency is empty: {dep.dep_id}")
        return str(result.path.resolve(strict=False))

    async def report_progress(
        self,
        model_id: str,
        tracker: "_ProgressTracker",
        stop_event: asyncio.Event,
    ) -> None:
        loop = asyncio.get_running_loop()
        last_time = loop.time()
        last_completed = 0
        while not stop_event.is_set():
            await asyncio.sleep(self._PROGRESS_INTERVAL_SECONDS)
            if stop_event.is_set():
                break
            total_bytes, completed_bytes = tracker.snapshot()
            current_time = loop.time()
            elapsed = max(current_time - last_time, 1e-6)
            delta = max(0, completed_bytes - last_completed)
            speed_bps = int(delta / elapsed)
            progress = calculate_progress(total_bytes, completed_bytes)
            await self._model_store.update_download_progress(
                model_id,
                progress,
                speed_bps,
            )
            last_time = current_time
            last_completed = completed_bytes


class _ProgressTracker:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._total_bytes: int | None = None
        self._completed_bytes: int = 0
        self._next_bar_id = 1
        self._bars: dict[int, tuple[int | None, int]] = {}

    def set_total(self, total_bytes: int | None) -> None:
        with self._lock:
            self._total_bytes = total_bytes if total_bytes and total_bytes > 0 else None

    def add_completed(self, byte_count: int) -> None:
        if byte_count <= 0:
            return
        with self._lock:
            self._completed_bytes += int(byte_count)

    def add_hf_bar(self, total: object) -> int:
        with self._lock:
            bar_id = self._next_bar_id
            self._next_bar_id += 1
            normalized_total = normalize_positive_int(total)
            self._bars[bar_id] = (normalized_total, 0)
            self.recompute_hf_totals_locked()
            return bar_id

    def update_hf_bar(self, bar_id: int, delta: object) -> None:
        normalized_delta = normalize_positive_int(delta)
        if normalized_delta <= 0:
            return
        with self._lock:
            total, completed = self._bars.get(bar_id, (None, 0))
            next_completed = completed + normalized_delta
            if total is not None:
                next_completed = min(next_completed, total)
            self._bars[bar_id] = (total, next_completed)
            self.recompute_hf_totals_locked()

    def close_hf_bar(self, bar_id: int) -> None:
        with self._lock:
            total, completed = self._bars.get(bar_id, (None, 0))
            if total is not None and completed < total:
                self._bars[bar_id] = (total, total)
            self.recompute_hf_totals_locked()

    def snapshot(self) -> tuple[int | None, int]:
        with self._lock:
            return self._total_bytes, self._completed_bytes

    def recompute_hf_totals_locked(self) -> None:
        totals: list[int] = []
        completed_sum = 0
        for total, completed in self._bars.values():
            if total is None:
                self._total_bytes = None
                self._completed_bytes = max(self._completed_bytes, completed_sum + completed)
                return
            totals.append(total)
            completed_sum += min(completed, total)
        self._total_bytes = sum(totals) if totals else None
        self._completed_bytes = completed_sum


def progress_callback_for_tracker(tracker: _ProgressTracker):
    last_completed = 0

    def on_progress(completed: int, total: int | None) -> None:
        nonlocal last_completed
        tracker.set_total(total)
        delta = max(0, int(completed) - last_completed)
        tracker.add_completed(delta)
        last_completed = max(last_completed, int(completed))

    return on_progress


def calculate_progress(total_bytes: int | None, completed_bytes: int) -> int:
    if total_bytes is None or total_bytes <= 0:
        return 0
    progress = int((completed_bytes / total_bytes) * 100)
    return max(0, min(99, progress))


def normalize_positive_int(value: object) -> int:
    try:
        normalized = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0
    return max(0, normalized)


def path_has_payload(path: Path) -> bool:
    candidate = path.expanduser()
    if not str(candidate):
        return False
    if candidate.is_file():
        return candidate.stat().st_size > 0
    if candidate.is_dir():
        return directory_has_entries(candidate)
    if candidate.is_symlink():
        return candidate.exists()
    return False
