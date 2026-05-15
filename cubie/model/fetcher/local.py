from __future__ import annotations

from pathlib import Path

from cubie.model.manifest.types import ResolvedSource

from .base import (
    FetchError,
    FetchResult,
    ProgressCallback,
    copy_path,
    link_path,
    path_has_entries,
)


class LocalFetcher:
    def __init__(self, *, mock_mode: bool = False, use_symlink: bool = True) -> None:
        self._mock_mode = mock_mode
        self._use_symlink = use_symlink

    @classmethod
    def supports(cls, source: ResolvedSource) -> bool:
        return source.kind == "local"

    async def fetch(
        self,
        source: ResolvedSource,
        target: Path,
        *,
        on_progress: ProgressCallback | None = None,
    ) -> FetchResult:
        del on_progress
        source_path = _require_path(source)
        target = Path(target)
        if path_has_entries(target):
            return FetchResult(path=target, source=source, cache_hit=True)
        if not source_path.exists():
            return self._handle_missing_source(source, target)

        cache_hit = self._place_local_path(source_path, target)
        return FetchResult(path=target, source=source, cache_hit=cache_hit)

    async def estimate_size(self, source: ResolvedSource) -> int | None:
        source_path = _require_path(source)
        if not source_path.exists():
            return 0 if self._mock_mode else None
        if source_path.is_file():
            return source_path.stat().st_size
        return sum(path.stat().st_size for path in source_path.rglob("*") if path.is_file())

    def _handle_missing_source(self, source: ResolvedSource, target: Path) -> FetchResult:
        if not self._mock_mode:
            raise FetchError(f"local source path does not exist: {source.path}")
        target.mkdir(parents=True, exist_ok=True)
        (target / ".cubie-stub").write_text("mock local fetcher stub\n", encoding="utf-8")
        return FetchResult(path=target, source=source)

    def _place_local_path(self, source_path: Path, target: Path) -> bool:
        if self._use_symlink:
            return link_path(source_path, target)
        return copy_path(source_path, target)


def _require_path(source: ResolvedSource) -> Path:
    if not source.path:
        raise FetchError("local source requires path")
    return Path(source.path).expanduser()
