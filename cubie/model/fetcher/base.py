from __future__ import annotations

import hashlib
import os
import shutil
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, runtime_checkable

from cubie.model.manifest.types import ResolvedSource

ProgressCallback = Callable[[int, int | None], Awaitable[None] | None]


class FetchError(RuntimeError):
    pass


class NetworkFetchError(FetchError):
    pass


class ChecksumMismatchError(FetchError):
    pass


class DepRefMissingError(FetchError):
    pass


class FetchCancelledError(FetchError):
    pass


class UnsupportedSourceError(FetchError):
    pass


@dataclass(frozen=True, slots=True)
class FetchResult:
    path: Path
    source: ResolvedSource
    cache_hit: bool = False
    bytes_downloaded: int | None = None


@runtime_checkable
class Fetcher(Protocol):
    @classmethod
    def supports(cls, source: ResolvedSource) -> bool:
        ...

    async def fetch(
        self,
        source: ResolvedSource,
        target: Path,
        *,
        on_progress: ProgressCallback | None = None,
    ) -> FetchResult:
        ...

    async def estimate_size(self, source: ResolvedSource) -> int | None:
        ...


async def emit_progress(
    callback: ProgressCallback | None,
    completed: int,
    total: int | None,
) -> None:
    if callback is None:
        return
    result = callback(completed, total)
    if isinstance(result, Awaitable):
        await result


def path_has_entries(path: Path) -> bool:
    if path.is_symlink():
        return path.exists()
    if path.is_file():
        return path.stat().st_size > 0
    if path.is_dir():
        try:
            next(path.iterdir())
        except StopIteration:
            return False
        return True
    return False


def remove_path(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink()
        return
    if path.is_dir():
        shutil.rmtree(path)


def link_path(source: Path, target: Path) -> bool:
    source_path = source.expanduser().resolve(strict=False)
    if _target_matches_source(target, source_path):
        return True
    if path_has_entries(target):
        return True
    if target.exists() or target.is_symlink():
        remove_path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    os.symlink(source_path, target, target_is_directory=source_path.is_dir())
    return False


def copy_path(source: Path, target: Path) -> bool:
    source_path = source.expanduser()
    if path_has_entries(target):
        return True
    if target.exists() or target.is_symlink():
        remove_path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    if source_path.is_dir():
        shutil.copytree(source_path, target)
    else:
        shutil.copy2(source_path, target)
    return False


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def validate_sha256(path: Path, expected: str | None) -> None:
    if not expected:
        return
    actual = sha256_file(path)
    if actual.lower() != expected.lower():
        raise ChecksumMismatchError(
            f"sha256 mismatch for {path}: expected {expected}, got {actual}",
        )


def _target_matches_source(target: Path, source: Path) -> bool:
    if not target.is_symlink():
        return False
    return target.resolve(strict=False) == source
