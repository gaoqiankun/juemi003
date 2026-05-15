from __future__ import annotations

import asyncio
from pathlib import Path

from cubie.model.manifest.types import ResolvedSource

from .base import FetchError, FetchResult, ProgressCallback, link_path, path_has_entries


class HFFilesFetcher:
    @classmethod
    def supports(cls, source: ResolvedSource) -> bool:
        return source.kind == "hf_files"

    async def fetch(
        self,
        source: ResolvedSource,
        target: Path,
        *,
        on_progress: ProgressCallback | None = None,
    ) -> FetchResult:
        del on_progress
        repo = _require(source.repo, "repo")
        paths = _require_paths(source.paths)
        target = Path(target)
        if path_has_entries(target):
            return FetchResult(path=target, source=source, cache_hit=True)

        target.mkdir(parents=True, exist_ok=True)
        for repo_path in paths:
            downloaded = await asyncio.to_thread(
                _hf_hub_download,
                repo_id=repo,
                filename=repo_path,
                revision=source.revision or "main",
            )
            link_path(Path(downloaded), target / repo_path)
        return FetchResult(path=target, source=source)

    async def estimate_size(self, source: ResolvedSource) -> int | None:
        del source
        return None


class HFRepoFetcher:
    @classmethod
    def supports(cls, source: ResolvedSource) -> bool:
        return source.kind == "hf_repo"

    async def fetch(
        self,
        source: ResolvedSource,
        target: Path,
        *,
        on_progress: ProgressCallback | None = None,
    ) -> FetchResult:
        del on_progress
        repo = _require(source.repo, "repo")
        target = Path(target)
        if path_has_entries(target):
            return FetchResult(path=target, source=source, cache_hit=True)

        target.parent.mkdir(parents=True, exist_ok=True)
        resolved = await asyncio.to_thread(
            _snapshot_download,
            repo_id=repo,
            revision=source.revision or "main",
            local_dir=str(target),
        )
        result_path = target if target.exists() else Path(resolved)
        return FetchResult(path=result_path, source=source)

    async def estimate_size(self, source: ResolvedSource) -> int | None:
        del source
        return None


def _require(value: str | None, field: str) -> str:
    if not value:
        raise FetchError(f"hf source requires {field}")
    return value


def _require_paths(paths: tuple[str, ...] | None) -> tuple[str, ...]:
    if not paths:
        raise FetchError("hf_files source requires paths")
    return paths


def _hf_hub_download(**kwargs: object) -> str:
    from huggingface_hub import hf_hub_download

    return hf_hub_download(**kwargs)


def _snapshot_download(**kwargs: object) -> str:
    from huggingface_hub import snapshot_download

    return snapshot_download(**kwargs)
