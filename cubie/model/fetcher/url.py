from __future__ import annotations

from pathlib import Path
from urllib.parse import urlsplit

import httpx

from cubie.model.manifest.types import ResolvedSource

from .base import (
    ChecksumMismatchError,
    FetchError,
    FetchResult,
    NetworkFetchError,
    ProgressCallback,
    emit_progress,
    path_has_entries,
    remove_path,
    validate_sha256,
)


class URLFetcher:
    def __init__(self, timeout: httpx.Timeout | None = None) -> None:
        self._timeout = timeout or httpx.Timeout(
            connect=30.0,
            read=60.0,
            write=60.0,
            pool=30.0,
        )

    @classmethod
    def supports(cls, source: ResolvedSource) -> bool:
        return source.kind == "url"

    async def fetch(
        self,
        source: ResolvedSource,
        target: Path,
        *,
        on_progress: ProgressCallback | None = None,
    ) -> FetchResult:
        url = _require_url(source)
        destination = _destination_path(url, Path(target))
        if path_has_entries(destination):
            return FetchResult(path=destination, source=source, cache_hit=True)

        destination.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = destination.with_name(f"{destination.name}.tmp")
        if tmp_path.exists():
            remove_path(tmp_path)
        try:
            downloaded = await self._download(url, tmp_path, on_progress)
            validate_sha256(tmp_path, source.sha256)
            tmp_path.replace(destination)
        except ChecksumMismatchError:
            remove_path(tmp_path)
            raise
        except httpx.HTTPError as exc:
            if tmp_path.exists():
                remove_path(tmp_path)
            raise NetworkFetchError(str(exc)) from exc
        return FetchResult(path=destination, source=source, bytes_downloaded=downloaded)

    async def estimate_size(self, source: ResolvedSource) -> int | None:
        del source
        return None

    async def _download(
        self,
        url: str,
        destination: Path,
        on_progress: ProgressCallback | None,
    ) -> int:
        completed = 0
        async with httpx.AsyncClient(
            follow_redirects=True,
            timeout=self._timeout,
        ) as client:
            async with client.stream("GET", url) as response:
                response.raise_for_status()
                total = _content_length(response.headers.get("content-length"))
                with destination.open("wb") as handle:
                    async for chunk in response.aiter_bytes(chunk_size=1024 * 1024):
                        if not chunk:
                            continue
                        handle.write(chunk)
                        completed += len(chunk)
                        await emit_progress(on_progress, completed, total)
        if completed <= 0:
            raise FetchError("downloaded URL payload is empty")
        return completed


def _require_url(source: ResolvedSource) -> str:
    if not source.url:
        raise FetchError("url source requires url")
    return source.url


def _destination_path(url: str, target: Path) -> Path:
    if target.suffix:
        return target
    filename = Path(urlsplit(url).path).name or "download"
    return target / filename


def _content_length(value: str | None) -> int | None:
    if value is None:
        return None
    try:
        total = int(value)
    except ValueError:
        return None
    return total if total > 0 else None
