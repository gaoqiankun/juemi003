from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path

from cubie.model.manifest.types import ResolvedSource

from .base import (
    ChecksumMismatchError,
    DepRefMissingError,
    FetchCancelledError,
    Fetcher,
    FetchError,
    FetchResult,
    NetworkFetchError,
    ProgressCallback,
    UnsupportedSourceError,
)
from .dep_ref import DepFetchSpec, DepRefFetcher, DepResolver
from .git import GitFetcher
from .hf import HFFilesFetcher, HFRepoFetcher
from .local import LocalFetcher
from .url import URLFetcher


class FetcherDispatcher:
    def __init__(self, fetchers: Iterable[Fetcher] | None = None) -> None:
        self._fetchers = list(fetchers or ())

    def add(self, fetcher: Fetcher) -> None:
        self._fetchers.append(fetcher)

    def dispatch(self, source: ResolvedSource) -> Fetcher:
        for fetcher in self._fetchers:
            if fetcher.supports(source):
                return fetcher
        raise UnsupportedSourceError(f"no fetcher registered for source kind: {source.kind}")

    async def fetch(
        self,
        source: ResolvedSource,
        target: Path,
        *,
        on_progress: ProgressCallback | None = None,
    ) -> FetchResult:
        return await self.dispatch(source).fetch(
            source,
            Path(target),
            on_progress=on_progress,
        )

    async def estimate_size(self, source: ResolvedSource) -> int | None:
        return await self.dispatch(source).estimate_size(source)


def create_default_dispatcher(
    *,
    mock_mode: bool = False,
    dep_resolver: DepResolver | None = None,
) -> FetcherDispatcher:
    dispatcher = FetcherDispatcher(
        [
            HFFilesFetcher(),
            HFRepoFetcher(),
            URLFetcher(),
            GitFetcher(),
            LocalFetcher(mock_mode=mock_mode),
        ],
    )
    if dep_resolver is not None:
        dispatcher.add(DepRefFetcher(dep_resolver, dispatcher))
    return dispatcher


def dispatch_fetcher(
    source: ResolvedSource,
    fetchers: Iterable[Fetcher] | None = None,
) -> Fetcher:
    if fetchers is None:
        dispatcher = create_default_dispatcher()
    else:
        dispatcher = FetcherDispatcher(fetchers)
    return dispatcher.dispatch(source)


__all__ = (
    "ChecksumMismatchError",
    "DepFetchSpec",
    "DepRefFetcher",
    "DepRefMissingError",
    "DepResolver",
    "FetchCancelledError",
    "Fetcher",
    "FetcherDispatcher",
    "FetchError",
    "FetchResult",
    "GitFetcher",
    "HFFilesFetcher",
    "HFRepoFetcher",
    "LocalFetcher",
    "NetworkFetchError",
    "ProgressCallback",
    "URLFetcher",
    "UnsupportedSourceError",
    "create_default_dispatcher",
    "dispatch_fetcher",
)
