from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from cubie.model.manifest.types import ResolvedSource

from .base import DepRefMissingError, FetchResult, ProgressCallback, link_path


@dataclass(frozen=True, slots=True)
class DepFetchSpec:
    dep_id: str
    source: ResolvedSource
    target: Path


DepResolver = Callable[[str], DepFetchSpec | Awaitable[DepFetchSpec | None] | None]


class FetchDispatcher(Protocol):
    async def fetch(
        self,
        source: ResolvedSource,
        target: Path,
        *,
        on_progress: ProgressCallback | None = None,
    ) -> FetchResult:
        ...


class DepRefFetcher:
    def __init__(
        self,
        resolver: DepResolver,
        dispatcher: FetchDispatcher,
    ) -> None:
        self._resolver = resolver
        self._dispatcher = dispatcher

    @classmethod
    def supports(cls, source: ResolvedSource) -> bool:
        return source.kind == "dep_ref"

    async def fetch(
        self,
        source: ResolvedSource,
        target: Path,
        *,
        on_progress: ProgressCallback | None = None,
    ) -> FetchResult:
        dep_id = _require_dep_id(source)
        spec = await _resolve_dep(self._resolver, dep_id)
        dep_result = await self._dispatcher.fetch(
            spec.source,
            Path(spec.target),
            on_progress=on_progress,
        )
        cache_hit = link_path(dep_result.path, Path(target))
        return FetchResult(
            path=Path(target),
            source=source,
            cache_hit=cache_hit and dep_result.cache_hit,
            bytes_downloaded=dep_result.bytes_downloaded,
        )

    async def estimate_size(self, source: ResolvedSource) -> int | None:
        del source
        return None


def _require_dep_id(source: ResolvedSource) -> str:
    if not source.dep_id:
        raise DepRefMissingError("dep_ref source requires dep_id")
    return source.dep_id


async def _resolve_dep(resolver: DepResolver, dep_id: str) -> DepFetchSpec:
    value = resolver(dep_id)
    if isinstance(value, Awaitable):
        value = await value
    if value is None:
        raise DepRefMissingError(f"dep_ref not found: {dep_id}")
    return value
