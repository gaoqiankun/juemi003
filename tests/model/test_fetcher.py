from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path

import pytest

from cubie.model.fetcher import (
    ChecksumMismatchError,
    DepFetchSpec,
    DepRefFetcher,
    FetcherDispatcher,
    GitFetcher,
    HFFilesFetcher,
    HFRepoFetcher,
    LocalFetcher,
    UnsupportedSourceError,
    URLFetcher,
    create_default_dispatcher,
    dispatch_fetcher,
)
from cubie.model.manifest.types import ResolvedSource


def run(coro):
    return asyncio.run(coro)


def test_hf_files_fetcher_links_downloaded_files_and_reuses_target_cache(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    cache_dir = tmp_path / "hf-cache"
    calls: list[str] = []

    def fake_download(**kwargs):
        filename = str(kwargs["filename"])
        calls.append(filename)
        path = cache_dir / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"cached {filename}", encoding="utf-8")
        return str(path)

    monkeypatch.setattr("cubie.model.fetcher.hf._hf_hub_download", fake_download)
    source = ResolvedSource(
        kind="hf_files",
        repo="org/model",
        revision="rev1",
        paths=("weights/a.bin", "config.json"),
    )
    target = tmp_path / "model"

    first = run(HFFilesFetcher().fetch(source, target))
    second = run(HFFilesFetcher().fetch(source, target))

    assert first.cache_hit is False
    assert second.cache_hit is True
    assert calls == ["weights/a.bin", "config.json"]
    assert (target / "weights/a.bin").resolve() == (cache_dir / "weights/a.bin").resolve()


def test_hf_repo_fetcher_uses_existing_target_without_network(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    calls: list[dict] = []

    def fake_snapshot(**kwargs):
        calls.append(kwargs)
        target = Path(str(kwargs["local_dir"]))
        target.mkdir(parents=True, exist_ok=True)
        (target / "model.safetensors").write_text("weights", encoding="utf-8")
        return str(target)

    monkeypatch.setattr("cubie.model.fetcher.hf._snapshot_download", fake_snapshot)
    source = ResolvedSource(kind="hf_repo", repo="org/repo", revision="main")
    target = tmp_path / "repo"

    run(HFRepoFetcher().fetch(source, target))
    second = run(HFRepoFetcher().fetch(source, target))

    assert second.cache_hit is True
    assert len(calls) == 1
    assert calls[0]["repo_id"] == "org/repo"
    assert (target / "model.safetensors").read_text(encoding="utf-8") == "weights"


def test_url_fetcher_downloads_with_sha256_and_progress(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    payload = b"abc123"
    monkeypatch.setattr("cubie.model.fetcher.url.httpx.AsyncClient", fake_http_client(payload))
    progress: list[tuple[int, int | None]] = []
    source = ResolvedSource(
        kind="url",
        url="https://example.test/model.bin",
        sha256=hashlib.sha256(payload).hexdigest(),
    )

    result = run(
        URLFetcher().fetch(
            source,
            tmp_path / "downloads",
            on_progress=lambda done, total: progress.append((done, total)),
        ),
    )

    assert result.bytes_downloaded == len(payload)
    assert result.path.read_bytes() == payload
    assert progress[-1] == (len(payload), len(payload))


def test_url_fetcher_rejects_sha256_mismatch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr("cubie.model.fetcher.url.httpx.AsyncClient", fake_http_client(b"bad"))
    source = ResolvedSource(
        kind="url",
        url="https://example.test/model.bin",
        sha256="0" * 64,
    )

    with pytest.raises(ChecksumMismatchError):
        run(URLFetcher().fetch(source, tmp_path / "downloads"))
    assert not (tmp_path / "downloads" / "model.bin").exists()


def test_git_fetcher_clones_with_depth_one(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    calls: list[tuple[str, ...]] = []

    async def fake_create_subprocess_exec(*args, stdout=None, stderr=None):
        del stdout, stderr
        calls.append(tuple(args))
        target = Path(args[-1])
        target.mkdir(parents=True, exist_ok=True)
        (target / "README.md").write_text("repo", encoding="utf-8")
        return FakeProcess()

    monkeypatch.setattr(
        "cubie.model.fetcher.git.asyncio.create_subprocess_exec",
        fake_create_subprocess_exec,
    )
    source = ResolvedSource(kind="git", url="https://example.test/repo.git", revision="v1")

    result = run(GitFetcher().fetch(source, tmp_path / "repo"))

    assert result.path == tmp_path / "repo"
    assert (tmp_path / "repo" / "README.md").read_text(encoding="utf-8") == "repo"
    assert calls[0][:5] == ("git", "clone", "--depth", "1", "--branch")
    assert calls[0][5] == "v1"


def test_local_fetcher_links_existing_path(tmp_path: Path):
    source_dir = tmp_path / "source"
    source_dir.mkdir()
    (source_dir / "weights.bin").write_text("weights", encoding="utf-8")
    source = ResolvedSource(kind="local", path=str(source_dir))
    target = tmp_path / "target"

    result = run(LocalFetcher().fetch(source, target))

    assert result.cache_hit is False
    assert target.is_symlink()
    assert (target / "weights.bin").read_text(encoding="utf-8") == "weights"


def test_local_fetcher_creates_mock_stub_for_missing_path(tmp_path: Path):
    source = ResolvedSource(kind="local", path=str(tmp_path / "missing"))
    target = tmp_path / "stub"

    result = run(LocalFetcher(mock_mode=True).fetch(source, target))

    assert result.path == target
    assert (target / ".cubie-stub").read_text(encoding="utf-8").startswith("mock")


def test_dep_ref_fetcher_resolves_dependency_and_symlinks_target(tmp_path: Path):
    source_dir = tmp_path / "dep-source"
    source_dir.mkdir()
    (source_dir / "dep.bin").write_text("dep", encoding="utf-8")
    dep_cache = tmp_path / "dep-cache"
    dispatcher = FetcherDispatcher([LocalFetcher()])

    def resolver(dep_id: str) -> DepFetchSpec:
        assert dep_id == "birefnet_v1"
        return DepFetchSpec(
            dep_id=dep_id,
            source=ResolvedSource(kind="local", path=str(source_dir)),
            target=dep_cache,
        )

    source = ResolvedSource(kind="dep_ref", dep_id="birefnet_v1")
    model_target = tmp_path / "model" / "rmbg"

    result = run(DepRefFetcher(resolver, dispatcher).fetch(source, model_target))

    assert result.path == model_target
    assert dep_cache.is_symlink()
    assert model_target.is_symlink()
    assert (model_target / "dep.bin").read_text(encoding="utf-8") == "dep"


def test_dispatcher_selects_fetcher_and_rejects_unknown_kind(tmp_path: Path):
    source = ResolvedSource(kind="local", path=str(tmp_path / "missing"))
    dispatcher = create_default_dispatcher(mock_mode=True)

    result = run(dispatcher.fetch(source, tmp_path / "stub"))

    assert result.path == tmp_path / "stub"
    assert isinstance(dispatch_fetcher(source, [LocalFetcher()]), LocalFetcher)
    with pytest.raises(UnsupportedSourceError):
        dispatch_fetcher(ResolvedSource(kind="github_release", repo="org/repo"), [])


class FakeProcess:
    returncode = 0

    async def communicate(self):
        return b"", b""


def fake_http_client(payload: bytes):
    class FakeStream:
        headers = {"content-length": str(len(payload))}

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        def raise_for_status(self) -> None:
            return None

        async def aiter_bytes(self, chunk_size: int):
            del chunk_size
            yield payload[:3]
            yield payload[3:]

    class FakeClient:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        def stream(self, method: str, url: str):
            assert method == "GET"
            assert url == "https://example.test/model.bin"
            return FakeStream()

    return FakeClient
