from __future__ import annotations

import asyncio
import sys
import threading
from pathlib import Path

import pytest

from cubie.vram.manager.planner import plan_placement
from cubie.vram.manager.types import (
    AllocationRequest,
    DecisionKind,
    ModelResidency,
    RejectionReason,
    ResidencyState,
    normalize_model_id,
)

from ._isomorphic_provider_catalog import (
    SCALED_PROVIDER_IDS,
    ScaledProviderDemandCalculator,
)
from ._isomorphic_providers import STAGE_WEIGHTS, ScaledProviderBase
from ._live_cuda_harness import (
    LogicalCapacityBackend,
    assert_reconciled,
    cleanup,
    make_manager,
    record_observation,
    torch_and_device,
)


def _running_in_gpu_venv() -> bool:
    return ".venv-gpu" in Path(sys.executable).parts


pytestmark = pytest.mark.skipif(
    not _running_in_gpu_venv(),
    reason="isomorphic provider live CUDA tests run through .venv-gpu/bin/python",
)


def _manager(capacity_mb: int, backend: LogicalCapacityBackend | None = None):
    calculator = ScaledProviderDemandCalculator()
    return make_manager(
        capacity_mb=capacity_mb,
        backend=backend,
        calculator=calculator,
        model_factory=calculator,
    )


def _provider(manager, model_id: str) -> ScaledProviderBase:  # noqa: ANN001
    return manager._models[normalize_model_id(model_id)]  # noqa: SLF001


@pytest.mark.parametrize("model_id", SCALED_PROVIDER_IDS)
def test_scenarios_1_to_4_lifecycle_reuse_and_evict(model_id: str, tmp_path) -> None:
    calculator = ScaledProviderDemandCalculator()
    manager, backend, _ = _manager(capacity_mb=900)
    try:
        demand = calculator.vram_demand(model_id, {})
        first = manager.acquire(model_id, {})
        assert first.accepted
        assert first.decision.kind is DecisionKind.PLACE
        assert manager.devices[0].inference_mb == demand.inference_mb
        assert manager.residencies[0].state is ResidencyState.RESIDENT_BUSY
        assert_reconciled(manager, f"s1.{model_id}.cold_acquire")

        provider = _provider(manager, model_id)
        results = asyncio.run(provider.run_batch([object()], {}))
        result = results[0]
        assert [stage["name"] for stage in provider.stages] == [
            name for name, _ in STAGE_WEIGHTS
        ]
        assert result.mesh.is_cuda
        provider.export_glb(result, tmp_path / f"{model_id}.glb", {})
        assert not result.mesh.is_cuda
        assert manager.release(model_id) is True
        assert manager.residencies[0].state is ResidencyState.RESIDENT_IDLE
        assert manager.devices[0].inference_mb == 0
        assert_reconciled(manager, f"s2_s3.{model_id}.run_export_release")

        second = manager.acquire(model_id, {})
        assert second.accepted
        assert second.decision.kind is DecisionKind.RUN_IN_PLACE
        load_calls = [c for c in backend.calls if c.startswith(f"load:{model_id}")]
        assert load_calls == [f"load:{model_id}:0:{demand.weight_mb}"]
        assert manager.release(model_id) is True

        backend.release_weight(model_id)
        with manager._lock:  # noqa: SLF001
            manager._residencies = []  # noqa: SLF001
            manager.refresh_probes()
        assert backend.loaded_weights == set()
        assert manager.residencies == ()
        assert_reconciled(manager, f"s4.{model_id}.manual_evict")
        record_observation(
            scenario=f"s1_s4.{model_id}",
            weight_mb=demand.weight_mb,
            inference_mb=demand.inference_mb,
        )
    finally:
        cleanup(manager, backend)


def test_scenarios_5_to_8_and_10_eviction_and_protected_states() -> None:
    manager, backend, device_id = _manager(capacity_mb=1120)
    try:
        assert manager.acquire("scaled-trellis2", {}).accepted
        assert manager.acquire("scaled-hunyuan3d", {}).accepted
        assert set(manager.active_model_ids) == {"scaled-trellis2", "scaled-hunyuan3d"}
        assert all("release-weight" not in call for call in backend.calls)
        assert_reconciled(manager, "s5.two_small_profiles_co_resident")

        assert manager.release("scaled-trellis2") is True
        assert manager.release("scaled-hunyuan3d") is True
        step = manager.acquire("scaled-step1x3d", {})
        assert step.accepted
        assert step.decision.evict_model_ids == ("scaled-trellis2",)
        assert "release-weight:scaled-trellis2" in backend.calls
        assert "scaled-hunyuan3d" in backend.loaded_weights
        assert_reconciled(manager, "s6.idle_lru_single_peer_evicted")
    finally:
        cleanup(manager, backend)

    manager, backend, _ = _manager(capacity_mb=1120)
    try:
        assert manager.acquire("scaled-trellis2", {}).accepted
        assert manager.acquire("scaled-hunyuan3d", {}).accepted
        assert manager.release("scaled-hunyuan3d") is True
        rejected = manager.acquire("scaled-step1x3d", {})
        assert not rejected.accepted
        assert rejected.decision.rejection_reason is RejectionReason.NO_PLACEMENT_AFTER_EVICTION
        assert "release-weight:scaled-trellis2" not in backend.calls
        assert manager.residencies[0].state is ResidencyState.RESIDENT_BUSY
        assert_reconciled(manager, "s7_s10.busy_peer_not_evicted")
    finally:
        cleanup(manager, backend)

    manager, backend, device_id = _manager(capacity_mb=900)
    try:
        backend.load_weight("loading-peer", device_id, 300)
        backend.load_weight("evicting-peer", device_id, 380)
        with manager._lock:  # noqa: SLF001
            manager._residencies = [  # noqa: SLF001
                ModelResidency("loading-peer", device_id, 300, ResidencyState.LOADING),
                ModelResidency("evicting-peer", device_id, 380, ResidencyState.EVICTING),
            ]
            manager.refresh_probes()
        rejected = manager.acquire("scaled-trellis2", {})
        assert not rejected.accepted
        assert rejected.decision.rejection_reason is RejectionReason.NO_PLACEMENT_AFTER_EVICTION
        assert "release-weight:loading-peer" not in backend.calls
        assert "release-weight:evicting-peer" not in backend.calls
        assert_reconciled(manager, "s8.loading_evicting_not_candidates")
    finally:
        cleanup(manager, backend)


def test_scenarios_15_to_17_option_demand_and_profile_differences() -> None:
    calculator = ScaledProviderDemandCalculator()
    low = calculator.vram_demand("scaled-step1x3d", {"batch_size": 1})
    high = calculator.vram_demand("scaled-step1x3d", {"batch_size": 3})
    assert high.inference_mb > low.inference_mb
    assert calculator.vram_demand("scaled-step1x3d", {"batch_size": 3}) == high

    trellis = calculator.vram_demand("scaled-trellis2", {})
    hunyuan = calculator.vram_demand("scaled-hunyuan3d", {})
    step = calculator.vram_demand("scaled-step1x3d", {})
    assert trellis.weight_mb < hunyuan.weight_mb < step.weight_mb
    assert trellis.inference_mb < hunyuan.inference_mb < step.inference_mb

    manager, backend, _ = _manager(capacity_mb=900)
    try:
        low_decision = plan_placement(
            devices=manager.devices,
            residencies=manager.residencies,
            request=AllocationRequest.from_demand(low),
        )
        high_decision = plan_placement(
            devices=manager.devices,
            residencies=manager.residencies,
            request=AllocationRequest.from_demand(high),
        )
        assert low_decision.kind is DecisionKind.PLACE
        assert high_decision.kind is DecisionKind.REJECT
        record_observation(
            scenario="s15_s17.option_and_profile_demand",
            low_inference_mb=low.inference_mb,
            high_inference_mb=high.inference_mb,
            trellis_total_mb=trellis.weight_mb + trellis.inference_mb,
            hunyuan_total_mb=hunyuan.weight_mb + hunyuan.inference_mb,
            step_total_mb=step.weight_mb + step.inference_mb,
        )
    finally:
        cleanup(manager, backend)


def test_scenarios_18_19_21_export_lease_and_multistage_reconcile(tmp_path) -> None:
    calculator = ScaledProviderDemandCalculator()
    manager, backend, _ = _manager(capacity_mb=900)
    try:
        demand = calculator.vram_demand("scaled-hunyuan3d", {})
        assert manager.acquire("scaled-hunyuan3d", {}).accepted
        provider = _provider(manager, "scaled-hunyuan3d")
        result = asyncio.run(provider.run_batch([object()], {}))[0]

        assert result.mesh.is_cuda
        assert manager.active_model_ids == ("scaled-hunyuan3d",)
        assert manager.devices[0].inference_mb == demand.inference_mb
        assert provider.empty_cache_between_geometry_texture is True
        assert [stat.name for stat in provider.last_run_stats] == [
            name for name, _ in STAGE_WEIGHTS
        ]
        assert all(stat.peak_delta_mb >= stat.requested_mb - 64 for stat in provider.last_run_stats)
        assert all(abs(stat.after_delta_mb) <= 64 for stat in provider.last_run_stats)
        assert_reconciled(manager, "s18_s19.before_export_mesh_resident")

        provider.export_glb(result, tmp_path / "scaled-hunyuan3d.glb", {})
        assert not result.mesh.is_cuda
        assert manager.release("scaled-hunyuan3d") is True
        assert manager.devices[0].inference_mb == 0
        assert_reconciled(manager, "s18_s19.after_export_release")
    finally:
        cleanup(manager, backend)


def test_scenario_20_concurrent_acquires_are_serialized() -> None:
    backend = LogicalCapacityBackend(capacity_mb=1120, sleep_seconds=0.02)
    manager, backend, _ = _manager(capacity_mb=1120, backend=backend)
    barrier = threading.Barrier(3)
    errors: list[BaseException] = []

    def acquire(model_id: str) -> None:
        try:
            barrier.wait()
            manager.acquire(model_id, {})
        except BaseException as exc:  # pragma: no cover - asserted below
            errors.append(exc)

    threads = [
        threading.Thread(target=acquire, args=("scaled-trellis2",)),
        threading.Thread(target=acquire, args=("scaled-hunyuan3d",)),
    ]
    try:
        for thread in threads:
            thread.start()
        barrier.wait()
        for thread in threads:
            thread.join()
        assert errors == []
        assert backend.max_active_backend_writes == 1
        assert set(manager.active_model_ids) == {"scaled-trellis2", "scaled-hunyuan3d"}
        used_mb = manager.devices[0].inference_mb + sum(r.weight_mb for r in manager.residencies)
        assert used_mb <= manager.devices[0].capacity_mb
        assert_reconciled(manager, "s20.concurrent_serialized")
    finally:
        for thread in threads:
            thread.join(timeout=1)
        cleanup(manager, backend)


def test_scenario_22_external_drift_is_detected_and_accounted() -> None:
    torch, device = torch_and_device()
    manager, backend, _ = _manager(capacity_mb=900)
    external = None
    try:
        external = torch.empty(96 * 1024 * 1024, dtype=torch.uint8, device=device)
        external.fill_(1)
        torch.cuda.synchronize(device)
        probe = manager.refresh_probes()[0]
        assert probe.external_mb >= 80
        assert abs(probe.drift_mb) <= 160
        assert_reconciled(manager, "s22.external_drift_accounted")
        record_observation(
            scenario="s22.external_drift",
            external_mb=probe.external_mb,
            drift_mb=probe.drift_mb,
        )
    finally:
        external = None
        cleanup(manager, backend)
