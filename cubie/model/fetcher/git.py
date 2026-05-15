from __future__ import annotations

import asyncio
from pathlib import Path

from cubie.model.manifest.types import ResolvedSource

from .base import (
    FetchError,
    FetchResult,
    NetworkFetchError,
    ProgressCallback,
    path_has_entries,
    remove_path,
)


class GitFetcher:
    @classmethod
    def supports(cls, source: ResolvedSource) -> bool:
        return source.kind == "git"

    async def fetch(
        self,
        source: ResolvedSource,
        target: Path,
        *,
        on_progress: ProgressCallback | None = None,
    ) -> FetchResult:
        del on_progress
        url = _require_url(source)
        target = Path(target)
        if path_has_entries(target):
            return FetchResult(path=target, source=source, cache_hit=True)

        tmp_target = target.with_name(f"{target.name}.tmp")
        if tmp_target.exists():
            remove_path(tmp_target)
        target.parent.mkdir(parents=True, exist_ok=True)
        await _clone(url, source.revision, tmp_target)
        if target.exists() or target.is_symlink():
            remove_path(target)
        tmp_target.rename(target)
        return FetchResult(path=target, source=source)

    async def estimate_size(self, source: ResolvedSource) -> int | None:
        del source
        return None


async def _clone(url: str, revision: str | None, target: Path) -> None:
    cmd = ["git", "clone", "--depth", "1"]
    if revision and revision != "main":
        cmd.extend(["--branch", revision])
    cmd.extend([url, str(target)])
    process = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await process.communicate()
    if process.returncode != 0:
        message = (stderr or stdout).decode(errors="replace").strip()
        raise NetworkFetchError(message or f"git clone failed for {url}")


def _require_url(source: ResolvedSource) -> str:
    if not source.url:
        raise FetchError("git source requires url")
    return source.url
