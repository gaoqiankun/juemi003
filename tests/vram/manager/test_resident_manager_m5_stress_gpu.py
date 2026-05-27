from __future__ import annotations

import sys
from pathlib import Path

import pytest

from cubie.vram.manager.scheduler import ResidentManagerExecutionError
from cubie.vram.manager.types import DecisionKind, ResidencyState

from ._live_cuda_harness import (
    LogicalCapacityBackend,
    assert_reconciled,
    cleanup,
    make_manager,
)


def _running_in_gpu_venv() -> bool:
    return ".venv-gpu" in Path(sys.executable).parts


pytestmark = pytest.mark.skipif(
    not _running_in_gpu_venv(),
    reason="M5 live CUDA stress tests run through .venv-gpu/bin/python",
)


def test_repeated_load_evict_release_reuse_cycles_reconcile() -> None:
    manager, backend, _ = make_manager(capacity_mb=170)
    try:
        for index in range(3):
            fixed = manager.acquire("fixed-footprint", {})
            assert fixed.accepted
            assert manager.release("fixed-footprint") is True
            assert_reconciled(manager, f"stress.cycle_{index}.fixed_released")

            large = manager.acquire("variant-large", {})
            assert large.accepted
            assert large.decision.evict_model_ids == ("fixed-footprint",)
            assert manager.release("variant-large") is True
            assert_reconciled(manager, f"stress.cycle_{index}.large_released")

        reuse = manager.acquire("variant-large", {})
        assert reuse.accepted
        assert reuse.decision.kind is DecisionKind.RUN_IN_PLACE
        assert_reconciled(manager, "stress.release_then_reuse")
    finally:
        cleanup(manager, backend)


def test_oom_boundary_and_mid_acquire_failure_rollback() -> None:
    exact_manager, exact_backend, _ = make_manager(capacity_mb=96)
    try:
        exact = exact_manager.acquire("fixed-footprint", {})
        assert exact.accepted
        assert exact.decision.kind is DecisionKind.PLACE
        assert_reconciled(exact_manager, "oom_boundary.exact_fit")
    finally:
        cleanup(exact_manager, exact_backend)

    reject_manager, reject_backend, _ = make_manager(capacity_mb=95)
    try:
        reject = reject_manager.acquire("fixed-footprint", {})
        assert not reject.accepted
        assert reject_backend.calls == []
        assert_reconciled(reject_manager, "oom_boundary.one_mb_short")
    finally:
        cleanup(reject_manager, reject_backend)

    backend = LogicalCapacityBackend(
        capacity_mb=170,
        fail_inference_for={"variant-large"},
    )
    manager, backend, _ = make_manager(capacity_mb=170, backend=backend)
    try:
        assert manager.acquire("fixed-footprint", {}).accepted
        assert manager.release("fixed-footprint") is True
        with pytest.raises(ResidentManagerExecutionError):
            manager.acquire("variant-large", {})

        assert backend.loaded_weights == {"fixed-footprint"}
        assert backend.active_inference == set()
        assert [(r.model_id, r.state) for r in manager.residencies] == [
            ("fixed-footprint", ResidencyState.RESIDENT_IDLE)
        ]
        assert_reconciled(manager, "mid_acquire_failure.rollback_restored")
    finally:
        cleanup(manager, backend)
