from __future__ import annotations

import importlib
import sys
from pathlib import Path

import pytest

from cubie.vram.manager.backend import Backend

_PURE_KERNEL_MODULES = (
    "cubie.vram.manager.types",
    "cubie.vram.manager.demand",
    "cubie.vram.manager.planner",
    "cubie.vram.manager.simulation",
)


class _TorchBlocker:
    def find_spec(self, fullname, path=None, target=None):  # noqa: ANN001, ARG002
        if fullname == "torch" or fullname.startswith("torch."):
            raise ModuleNotFoundError("torch import blocked by boundary test")
        return None


def _without_loaded_torch(monkeypatch: pytest.MonkeyPatch) -> None:
    for module_name in list(sys.modules):
        if module_name == "torch" or module_name.startswith("torch."):
            monkeypatch.delitem(sys.modules, module_name, raising=False)


def test_pure_kernel_imports_when_torch_import_is_blocked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _without_loaded_torch(monkeypatch)
    blocker = _TorchBlocker()
    sys.meta_path.insert(0, blocker)
    try:
        for module_name in _PURE_KERNEL_MODULES:
            sys.modules.pop(module_name, None)
            importlib.import_module(module_name)
    finally:
        sys.meta_path.remove(blocker)

    assert "torch" not in sys.modules


def test_pure_kernel_sources_do_not_import_torch() -> None:
    for module_name in _PURE_KERNEL_MODULES:
        module = importlib.import_module(module_name)
        source = Path(str(module.__file__)).read_text(encoding="utf-8")
        assert "import torch" not in source
        assert "from torch" not in source


def test_cuda_backend_module_defers_torch_import(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _without_loaded_torch(monkeypatch)
    sys.modules.pop("cubie.vram.manager.cuda_backend", None)
    blocker = _TorchBlocker()
    sys.meta_path.insert(0, blocker)
    try:
        module = importlib.import_module("cubie.vram.manager.cuda_backend")
        backend = module.CudaBackend(device_ids=())
        assert isinstance(backend, Backend)
        assert backend.list_devices() == ()
    finally:
        sys.meta_path.remove(blocker)

    assert "torch" not in sys.modules
