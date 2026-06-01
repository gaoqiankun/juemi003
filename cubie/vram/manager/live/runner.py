from __future__ import annotations

import asyncio
import random
import threading

from cubie.task.sequence import RequestSequence, TaskStatus
from cubie.vram import (
    CancelSignal,
    OperationCancelled,
    VRAMAllocator,
    VRAMInsufficientError,
    VRAMMetricsHook,
)
from cubie.vram.manager.backend import BackendOOMError
from cubie.vram.manager.scheduler import ResidentManagerExecutionError
from cubie.vram.manager.types import DecisionKind

from .flow import LiveFlowHarness, looks_like_oom
from .telemetry import flush_cuda, log_snapshot, reset_peak_memory

TRELLIS = "live-scaled-trellis2"
HUNYUAN = "live-scaled-hunyuan3d"
STEP1 = "live-scaled-step1x3d"
BUSY_OPTIONS = {"resolution": 1024}
OOM_OPTIONS = {
    "resolution": 1024,
    "num_inference_steps": 65,
    "texture_steps": 65,
    "max_facenum": 100_000,
}
REJECT_OPTIONS = {**OOM_OPTIONS, "batch_size": 3}
G3_EXPORT_MESH_MB = 512
G5_REQUESTER_OVERRUN_MB = 512
LONG_SEQUENCE_CYCLES = 60
LONG_SEQUENCE_DRIFT_THRESHOLD_MB = 80
LONG_SEQUENCE_SEED = 20260528
LONG_SEQUENCE_OOM_RETRY_BUMP_MB = 256
LONG_SEQUENCE_OOM_RUNS = {5, 13}
LONG_SEQUENCE_MODELS = (STEP1, HUNYUAN, TRELLIS)
LONG_SEQUENCE_HIGH_OPTIONS = {
    STEP1: {
        "resolution": 640,
        "num_inference_steps": 35,
        "texture_steps": 35,
        "max_facenum": 60_000,
    },
    HUNYUAN: {
        "resolution": 768,
        "num_steps": 45,
        "max_facenum": 60_000,
    },
    TRELLIS: {
        "resolution": 1536,
        "ss_steps": 18,
        "shape_steps": 18,
        "material_steps": 18,
        "max_num_tokens": 70_000,
    },
}


class _AllocatorScenarioWorker:
    def __init__(
        self,
        *,
        allocator: VRAMAllocator,
        model_id: str,
        weight_allocation: object,
        logger: object,
        label: str,
    ) -> None:
        self._allocator = allocator
        self._model_id = model_id
        self._weight_allocation = weight_allocation
        self._logger = logger
        self._label = label
        self.device_id = getattr(weight_allocation, "device_id")
        self.weight_allocated = True
        self.inference_busy = False
        self.evicting = False
        self.last_used_tick = 0
        self.evict_calls = 0
        self.evict_started = asyncio.Event()
        self.allow_evict = asyncio.Event()
        self.evict_finished = asyncio.Event()

    async def evict(self) -> None:
        self.evict_calls += 1
        self.evicting = True
        self._logger.event(
            f"{self._label}.allocator_evict_started",
            model_id=self._model_id,
            evict_calls=self.evict_calls,
        )
        self.evict_started.set()
        await self.allow_evict.wait()
        self.weight_allocated = False
        self._allocator.release_weight(self._weight_allocation.allocation_id)
        self._allocator.unregister_worker(self._model_id)
        self.evicting = False
        self.evict_finished.set()
        self._logger.event(
            f"{self._label}.allocator_evict_finished",
            model_id=self._model_id,
            evict_calls=self.evict_calls,
        )


class LiveRealFlowRunner(LiveFlowHarness):
    def run(self, scenarios: list[str]) -> None:
        selected = ALL_SCENARIOS if scenarios == ["all"] else scenarios
        self.logger.event("runner.start", scenarios=selected, device_id=self.device_id)
        for scenario in selected:
            getattr(self, f"scenario_{scenario}")()
        self.cleanup()
        self.logger.event(
            "runner.done",
            text_log=str(self.logger.text_path),
            jsonl_log=str(self.logger.jsonl_path),
        )

    def scenario_single_lifecycle(self) -> None:
        self.new_manager("single_lifecycle")
        self.run_task(HUNYUAN, {}, "single.first_task")
        result = self.acquire(HUNYUAN, {}, "single.second_acquire_reuses_weight")
        if result.accepted:
            self.release(HUNYUAN, "single.second_release")

    def scenario_multi_model_eviction(self) -> None:
        self.new_manager("multi_model_eviction")
        self.run_task(TRELLIS, {}, "eviction.seed_trellis_idle")
        self.run_task(HUNYUAN, {}, "eviction.seed_hunyuan_idle")
        self.run_task(STEP1, {}, "eviction.step1_evicts_idle_peer")

    def scenario_busy_protection(self) -> None:
        self.new_manager("busy_protection")
        self.run_task(TRELLIS, {}, "busy.seed_trellis_idle")
        held = self.acquire(HUNYUAN, {}, "busy.hold_hunyuan_active")
        try:
            result = self.acquire(STEP1, BUSY_OPTIONS, "busy.step1_rejected")
            if result.accepted:
                self.release(STEP1, "busy.unexpected_step1_release")
        finally:
            if held.accepted:
                self.release(HUNYUAN, "busy.release_hunyuan")

    def scenario_capacity_reject(self) -> None:
        self.new_manager("capacity_reject")
        result = self.acquire(STEP1, REJECT_OPTIONS, "capacity.reject_before_cuda")
        if result.accepted:
            self.release(STEP1, "capacity.unexpected_release")

    def scenario_options_export_window(self) -> None:
        self.new_manager("options_export_window")
        self.logger.event(
            "options.demands",
            default=self.calculator.vram_demand(STEP1, {}),
            high=self.calculator.vram_demand(STEP1, BUSY_OPTIONS),
            reject=self.calculator.vram_demand(STEP1, REJECT_OPTIONS),
        )
        self.run_task(STEP1, BUSY_OPTIONS, "options.high_resolution_task")

    def scenario_true_oom_fault_path(self) -> None:
        self.new_manager("true_oom_fault_path")
        self.run_task(TRELLIS, {}, "oom.seed_idle_peer")
        result = self.acquire(STEP1, OOM_OPTIONS, "oom.acquire_underplanned_task")
        if not result.accepted:
            return
        provider = self.provider(STEP1)
        try:
            reset_peak_memory()
            try:
                asyncio.run(provider.run_batch([object()], dict(OOM_OPTIONS)))
            except BaseException as exc:
                if not looks_like_oom(exc):
                    raise
                self.logger.exception(
                    "oom.caught_real_torch_oom",
                    exc,
                    options=OOM_OPTIONS,
                    stage_stats=provider.last_run_stats,
                )
                log_snapshot(
                    self.logger,
                    "oom.after_catch",
                    self.require_manager(),
                    self.require_backend(),
                )
                # The live backend physically holds the reservation; keep
                # retry activation headroom while still rebooking via manager.
                retry_target_mb = max(result.demand.inference_mb - 256, 1)
                recovery = self.require_manager().handle_inference_oom(
                    STEP1,
                    target_mb=retry_target_mb,
                )
                self.logger.event(
                    "oom.manager_handle_inference_oom_done",
                    requested_inference_mb=result.demand.inference_mb,
                    target_inference_mb=recovery.target_inference_mb,
                    evicted_model_ids=recovery.evicted_model_ids,
                    manager_public_fault_api=True,
                )
                log_snapshot(
                    self.logger,
                    "oom.manager_fault_api_recovered",
                    self.require_manager(),
                    self.require_backend(),
                    recovery=recovery,
                )
                retry_results = asyncio.run(
                    provider.run_batch([object()], dict(OOM_OPTIONS))
                )
                log_snapshot(
                    self.logger,
                    "oom.retry_after_manager_fault_api_succeeded",
                    self.require_manager(),
                    self.require_backend(),
                    stage_stats=provider.last_run_stats,
                )
                provider.export_glb(
                    retry_results[0],
                    self.output_dir / "oom-retry-step1.glb",
                    dict(OOM_OPTIONS),
                )
                log_snapshot(
                    self.logger,
                    "oom.export_after_retry",
                    self.require_manager(),
                    self.require_backend(),
                )
        finally:
            self.release(STEP1, "oom.release_step1")

    def scenario_concurrent_acquires(self) -> None:
        self.new_manager("concurrent_acquires", backend_sleep_seconds=0.05)
        barrier = threading.Barrier(3)
        errors: list[str] = []

        def acquire_in_thread(model_id: str) -> None:
            try:
                barrier.wait()
                self.require_manager().acquire(model_id, {})
            except BaseException as exc:
                errors.append(f"{model_id}: {exc.__class__.__name__}: {exc}")

        threads = [
            threading.Thread(target=acquire_in_thread, args=(TRELLIS,)),
            threading.Thread(target=acquire_in_thread, args=(HUNYUAN,)),
        ]
        for thread in threads:
            thread.start()
        barrier.wait()
        for thread in threads:
            thread.join()
        log_snapshot(
            self.logger,
            "concurrent.after_threads",
            self.require_manager(),
            self.require_backend(),
            errors=errors,
        )
        self.release(TRELLIS, "concurrent.release_trellis")
        self.release(HUNYUAN, "concurrent.release_hunyuan")

    def scenario_external_drift(self) -> None:
        self.new_manager("external_drift")
        import torch

        external = torch.empty(768 * 1024 * 1024, dtype=torch.uint8, device="cuda:0")
        external.fill_(1)
        torch.cuda.synchronize()
        log_snapshot(
            self.logger,
            "external.after_alloc",
            self.require_manager(),
            self.require_backend(),
        )
        self.run_task(TRELLIS, {}, "external.task_with_external_pressure")
        external = None
        flush_cuda()
        log_snapshot(
            self.logger,
            "external.after_release",
            self.require_manager(),
            self.require_backend(),
        )

    def scenario_weight_inference_window_split(self) -> None:
        self.new_manager("weight_inference_window_split")
        sequence = [
            ("low_first", {}, DecisionKind.PLACE),
            ("high_middle", BUSY_OPTIONS, DecisionKind.RUN_IN_PLACE),
            ("low_again", {}, DecisionKind.RUN_IN_PLACE),
        ]
        inference_mb_by_step: list[int] = []
        for step, options, expected_kind in sequence:
            result = self.acquire(STEP1, options, f"g1.{step}.acquire")
            self._assert_live(
                f"g1.{step}.accepted",
                result.accepted,
                decision=result.decision,
            )
            self._assert_live(
                f"g1.{step}.decision_kind",
                result.decision.kind is expected_kind,
                expected=expected_kind,
                actual=result.decision.kind,
            )
            inference_mb_by_step.append(result.demand.inference_mb)
            self._assert_live(
                f"g1.{step}.inference_ledger_matches_options",
                self._device_inference_mb() == result.demand.inference_mb,
                expected_mb=result.demand.inference_mb,
                actual_mb=self._device_inference_mb(),
            )
            log_snapshot(
                self.logger,
                f"g1.{step}.held_window",
                self.require_manager(),
                self.require_backend(),
                options=options,
                demand=result.demand,
            )
            self.release(STEP1, f"g1.{step}.release")
            self._assert_live(
                f"g1.{step}.release_returns_to_weight_only",
                self._device_inference_mb() == 0,
                actual_mb=self._device_inference_mb(),
            )

        calls = self.require_backend().calls
        load_calls = [call for call in calls if call.startswith(f"load:{STEP1}:")]
        release_weight_calls = [
            call for call in calls if call == f"release-weight:{STEP1}"
        ]
        inference_calls = [
            call for call in calls if call.startswith(f"inference:{STEP1}:0:")
        ]
        self._assert_live(
            "g1.low_high_low_demands_differ",
            inference_mb_by_step[0] < inference_mb_by_step[1]
            and inference_mb_by_step[2] == inference_mb_by_step[0],
            inference_mb_by_step=inference_mb_by_step,
        )
        self._assert_live(
            "g1.weight_loaded_once",
            len(load_calls) == 1 and not release_weight_calls,
            load_calls=load_calls,
            release_weight_calls=release_weight_calls,
        )
        self._assert_live(
            "g1.inference_allocated_per_task",
            len(inference_calls) == len(sequence),
            inference_calls=inference_calls,
        )
        self.logger.event(
            "g1.conclusion",
            inference_mb_by_step=inference_mb_by_step,
            weight_load_calls=load_calls,
            inference_calls=inference_calls,
            equivalent=True,
        )

    def scenario_export_window_ledger(self) -> None:
        self.new_manager("export_window_ledger")
        result = self.acquire(HUNYUAN, {}, "g3.acquire_export_window")
        if not result.accepted:
            self.logger.event("g3.unexpected_reject", decision=result.decision)
            return
        provider = self.provider(HUNYUAN)
        simulated_mesh = None
        try:
            reset_peak_memory()
            run_results = asyncio.run(provider.run_batch([object()], {}))
            log_snapshot(
                self.logger,
                "g3.after_run_batch_before_export_mesh",
                self.require_manager(),
                self.require_backend(),
                stage_stats=provider.last_run_stats,
                mesh_is_cuda=getattr(run_results[0].mesh, "is_cuda", None),
            )

            import torch

            simulated_mesh = torch.empty(
                G3_EXPORT_MESH_MB * 1024 * 1024,
                dtype=torch.uint8,
                device="cuda:0",
            )
            simulated_mesh.fill_(1)
            torch.cuda.synchronize()
            for index in range(3):
                probes = self.require_manager().refresh_probes()
                self._assert_live(
                    f"g3.refresh_{index}.inference_still_held",
                    self._device_inference_mb() == result.demand.inference_mb,
                    expected_mb=result.demand.inference_mb,
                    actual_mb=self._device_inference_mb(),
                    probes=probes,
                )
            log_snapshot(
                self.logger,
                "g3.export_window_mesh_held",
                self.require_manager(),
                self.require_backend(),
                simulated_mesh_mb=G3_EXPORT_MESH_MB,
            )
            provider.export_glb(
                run_results[0],
                self.output_dir / "g3-export-window-ledger.glb",
                {},
            )
            log_snapshot(
                self.logger,
                "g3.after_export_before_simulated_mesh_release",
                self.require_manager(),
                self.require_backend(),
                simulated_mesh_mb=G3_EXPORT_MESH_MB,
            )
        finally:
            simulated_mesh = None
            flush_cuda()
            self.release(HUNYUAN, "g3.release_after_export")
        self._assert_live(
            "g3.release_returns_to_weight_only",
            self._device_inference_mb() == 0,
            actual_mb=self._device_inference_mb(),
        )
        self.logger.event(
            "g3.conclusion",
            export_window_covered=True,
            simulated_mesh_mb=G3_EXPORT_MESH_MB,
        )

    def scenario_account_drift_real_overrun(self) -> None:
        self.new_manager("account_drift_real_overrun")
        result = self.acquire(TRELLIS, {}, "g5.acquire_declared_demand")
        if not result.accepted:
            self.logger.event("g5.unexpected_reject", decision=result.decision)
            return
        requester_extra = None
        try:
            import torch

            requester_extra = torch.empty(
                G5_REQUESTER_OVERRUN_MB * 1024 * 1024,
                dtype=torch.uint8,
                device="cuda:0",
            )
            requester_extra.fill_(1)
            torch.cuda.synchronize()
            first_probe = self.require_manager().refresh_probes()[0]
            self._assert_live(
                "g5.first_probe_detects_requester_overrun_drift",
                first_probe.drift_mb >= G5_REQUESTER_OVERRUN_MB - 128,
                expected_min_mb=G5_REQUESTER_OVERRUN_MB - 128,
                probe=first_probe,
            )
            self._assert_live(
                "g5.first_probe_marks_external_pressure",
                first_probe.external_mb >= G5_REQUESTER_OVERRUN_MB - 128,
                expected_min_mb=G5_REQUESTER_OVERRUN_MB - 128,
                probe=first_probe,
            )
            residency = self._single_residency(TRELLIS)
            self._assert_live(
                "g5.ledger_remains_declared_not_corrected",
                residency.weight_mb == result.demand.weight_mb
                and self._device_inference_mb() == result.demand.inference_mb,
                demand=result.demand,
                residency=residency,
                device_inference_mb=self._device_inference_mb(),
            )
            log_snapshot(
                self.logger,
                "g5.after_requester_overrun_probe",
                self.require_manager(),
                self.require_backend(),
                requester_extra_mb=G5_REQUESTER_OVERRUN_MB,
                first_probe=first_probe,
                exposes_no_model_level_correction=True,
            )
            second_probe = self.require_manager().refresh_probes()[0]
            self.logger.event(
                "g5.second_probe_after_external_baseline_update",
                first_probe=first_probe,
                second_probe=second_probe,
                drift_folded_into_external=abs(second_probe.drift_mb) <= 128,
            )
        finally:
            requester_extra = None
            flush_cuda()
            self.release(TRELLIS, "g5.release_after_drift_probe")
        self._assert_live(
            "g5.release_returns_to_weight_only",
            self._device_inference_mb() == 0,
            actual_mb=self._device_inference_mb(),
        )
        self.logger.event(
            "g5.conclusion",
            drift_detected=True,
            model_level_correction=False,
            recommendation=(
                "manager exposes drift as external pressure but does not correct "
                "residency weight/inference"
            ),
        )

    def scenario_weight_load_oom_recovery(self) -> None:
        self.new_manager("weight_load_oom_recovery")
        self.run_task(TRELLIS, {}, "weight_oom.seed_idle_peer")
        self._arm_weight_load_oom(STEP1, 8_192, release_after_oom=True)
        result = self.acquire(STEP1, {}, "weight_oom.acquire_step1")
        self._assert_live("weight_oom.accepted_after_retry", result.accepted)
        calls = self.require_backend().calls
        load_calls = [call for call in calls if call.startswith(f"load:{STEP1}:")]
        self._assert_live(
            "fault_path_evicted",
            f"release-weight:{TRELLIS}" in calls,
            calls=calls,
        )
        self.logger.event("fault_path_evicted", evicted_model_ids=[TRELLIS])
        self._assert_live("retry_load_succeeded", len(load_calls) == 2, calls=calls)
        self.logger.event("retry_load_succeeded", load_calls=load_calls)
        try:
            provider = self.provider(STEP1)
            asyncio.run(provider.run_batch([object()], {}))
            self.logger.event("run_batch_succeeded", stage_stats=provider.last_run_stats)
        finally:
            self.release(STEP1, "weight_oom.release_step1")

    def scenario_weight_load_retry_also_oom(self) -> None:
        self.new_manager("weight_load_retry_also_oom")
        baseline_external_mb = self.require_manager().devices[0].external_mb
        pressure = self._arm_weight_load_oom(STEP1, 10_240, release_after_oom=False)
        try:
            try:
                self.acquire(STEP1, {}, "weight_retry.acquire_step1")
            except ResidentManagerExecutionError as exc:
                self.logger.exception(
                    "retry_also_oom_caught",
                    exc,
                    cause_type=exc.__cause__.__class__.__name__
                    if exc.__cause__ is not None
                    else None,
                )
                self._assert_live(
                    "retry_also_oom.backend_oom_cause",
                    isinstance(exc.__cause__, BackendOOMError),
                )
            else:
                raise AssertionError("expected ResidentManagerExecutionError")
            manager = self.require_manager()
            self._assert_live(
                "retry_also_oom_state_consistent",
                manager.active_model_ids == ()
                and manager.residencies == ()
                and manager.devices[0].inference_mb == 0
                and manager.devices[0].external_mb == baseline_external_mb
                and not manager._models,  # noqa: SLF001
            )
            self.logger.event("retry_also_oom_state_consistent")
        finally:
            pressure.clear()
            flush_cuda()
        result = self.acquire(TRELLIS, {}, "weight_retry.followup_acquire")
        self._assert_live("retry_also_oom_followup_succeeded", result.accepted)
        self.release(TRELLIS, "weight_retry.followup_release")


    def scenario_long_sequence_ledger_drift(self) -> None:
        self.new_manager("long_sequence_ledger_drift")
        rng = random.Random(LONG_SEQUENCE_SEED)
        evict_events: list[dict[str, object]] = []
        oom_events: list[dict[str, object]] = []
        drift_history: dict[str, list[int]] = {}
        cycle_records: list[dict[str, object]] = []
        events = (evict_events, oom_events, cycle_records)
        state = (None, {}, False, 0, 0)

        for cycle in range(1, LONG_SEQUENCE_CYCLES + 1):
            state = self._long_sequence_cycle(cycle, rng, state, events)
            self._long_sequence_maybe_assert_drift(cycle, drift_history)

        self._long_sequence_release_active_if_any(state[0])
        self._long_sequence_assert_drift(LONG_SEQUENCE_CYCLES, drift_history)
        self._long_sequence_assert_final_state(
            cycle_records=cycle_records,
            evict_events=evict_events,
            oom_events=oom_events,
            drift_history=drift_history,
        )

    def _long_sequence_cycle(self, cycle: int, rng: random.Random, state, events):
        active_model_id, active_options, active_ran, acquire_count, run_count = state
        if active_model_id is None:
            acquired = self._long_sequence_acquire_cycle(cycle, acquire_count, rng, events)
            return acquired[0], acquired[1], acquired[2], acquired[3], run_count
        model_id = active_model_id
        options = active_options
        if not active_ran and self._long_sequence_should_run(cycle, run_count, rng):
            ran = self._long_sequence_run_cycle(cycle, model_id, options, run_count, events)
            return model_id, options, ran[1], acquire_count, ran[0]
        released = self._long_sequence_release_cycle(cycle, model_id, active_ran, events)
        return released[0], released[1], released[2], acquire_count, run_count

    def _long_sequence_acquire_cycle(
        self,
        cycle: int,
        acquire_count: int,
        rng: random.Random,
        events,
    ) -> tuple[str | None, dict[str, object], bool, int]:
        evict_events = events[0]
        cycle_records = events[2]
        model_id = LONG_SEQUENCE_MODELS[acquire_count % len(LONG_SEQUENCE_MODELS)]
        active_options = self._long_sequence_options(model_id, cycle, rng)
        result = self.acquire(model_id, active_options, f"long.cycle_{cycle:02d}.acquire")
        record: dict[str, object] = {
            "cycle": cycle,
            "op": "acquire",
            "model_id": model_id,
            "accepted": result.accepted,
            "decision_kind": result.decision.kind.value,
            "options": active_options,
        }
        self._long_sequence_record_eviction(
            cycle,
            "planner",
            model_id,
            result.decision.evict_model_ids,
            evict_events,
            True,
        )
        self._long_sequence_log_cycle(record, cycle_records)
        active_model_id = model_id if result.accepted else None
        return active_model_id, active_options, False, acquire_count + 1

    def _long_sequence_run_cycle(
        self,
        cycle: int,
        model_id: str,
        options: dict[str, object],
        run_count: int,
        events,
    ) -> tuple[int, bool]:
        evict_events, oom_events, cycle_records = events
        run_count += 1
        inject_oom = run_count in LONG_SEQUENCE_OOM_RUNS
        evicted, g2_retry = self._long_sequence_run_batch(
            model_id, options, cycle, run_count, inject_oom
        )
        self._long_sequence_record_eviction(
            cycle, "g2_retry", model_id, evicted, evict_events, False
        )
        self._long_sequence_record_oom(
            cycle, run_count, model_id, inject_oom, g2_retry, oom_events
        )
        record = {
            "cycle": cycle,
            "op": "run_batch",
            "model_id": model_id,
            "run_count": run_count,
            "g2_retry": g2_retry,
            "injected_oom": inject_oom,
            "options": options,
        }
        self._long_sequence_log_cycle(record, cycle_records)
        return run_count, True

    def _long_sequence_release_cycle(
        self,
        cycle: int,
        active_model_id: str | None,
        active_ran: bool,
        events,
    ) -> tuple[None, dict[str, object], bool]:
        if active_model_id is None:
            raise AssertionError("long_sequence.release_without_active")
        cycle_records = events[2]
        self._long_sequence_release_and_flush(
            active_model_id, f"long.cycle_{cycle:02d}.release"
        )
        record = {
            "cycle": cycle,
            "op": "release",
            "model_id": active_model_id,
            "ran_before_release": active_ran,
        }
        self._long_sequence_log_cycle(record, cycle_records)
        return None, {}, False

    def _long_sequence_release_active_if_any(self, active_model_id) -> None:
        if active_model_id is None:
            return
        self._long_sequence_release_and_flush(active_model_id, "long.final.release_active")

    def _long_sequence_maybe_assert_drift(
        self,
        cycle: int,
        drift_history: dict[str, list[int]],
    ) -> None:
        if cycle % 10 == 0:
            self._long_sequence_assert_drift(cycle, drift_history)

    def _long_sequence_record_eviction(
        self,
        cycle: int,
        source: str,
        model_id: str,
        evicted_model_ids,
        evict_events: list[dict[str, object]],
        emit_event: bool,
    ) -> None:
        if not evicted_model_ids:
            return
        event = {
            "cycle": cycle,
            "source": source,
            "model_id": model_id,
            "evicted_model_ids": evicted_model_ids,
        }
        evict_events.append(event)
        if emit_event:
            self.logger.event("long_sequence.evict", **event)

    def _long_sequence_record_oom(
        self,
        cycle: int,
        run_count: int,
        model_id: str,
        inject_oom: bool,
        g2_retry: bool,
        oom_events: list[dict[str, object]],
    ) -> None:
        if not g2_retry:
            return
        event = {
            "cycle": cycle,
            "run_count": run_count,
            "model_id": model_id,
            "injected_oom": inject_oom,
        }
        oom_events.append(event)

    def _long_sequence_log_cycle(
        self,
        record: dict[str, object],
        cycle_records: list[dict[str, object]],
    ) -> None:
        cycle_records.append(record)
        self.logger.event("long_sequence.cycle", **record)

    def _arm_weight_load_oom(
        self, model_id: str, pressure_mb: int, *, release_after_oom: bool
    ) -> list[object]:
        backend = self.require_backend()
        original = backend.load_weight
        pressure: list[object] = []
        armed = True

        def load_weight(current_model_id, device_id, weight_mb, payload=None):
            nonlocal armed
            if armed and current_model_id == model_id:
                armed = False
                import torch

                pressure.append(
                    torch.empty(
                        pressure_mb * 1024 * 1024,
                        dtype=torch.uint8,
                        device=f"cuda:{device_id}",
                    )
                )
                pressure[0].fill_(1)
                torch.cuda.synchronize(int(device_id))
                try:
                    return original(current_model_id, device_id, weight_mb, payload)
                except BackendOOMError as exc:
                    self.logger.exception(
                        "weight_load_oom_caught",
                        exc,
                        model_id=model_id,
                        pressure_mb=pressure_mb,
                    )
                    if release_after_oom:
                        pressure.clear()
                        flush_cuda(int(device_id))
                    raise
            return original(current_model_id, device_id, weight_mb, payload)

        backend.load_weight = load_weight
        return pressure


    def _long_sequence_options(
        self,
        model_id: str,
        cycle: int,
        rng: random.Random,
    ) -> dict[str, object]:
        if cycle % 9 == 0 or rng.random() < 0.25:
            return dict(LONG_SEQUENCE_HIGH_OPTIONS[model_id])
        return {}

    def _long_sequence_should_run(
        self,
        cycle: int,
        run_count: int,
        rng: random.Random,
    ) -> bool:
        if run_count < max(LONG_SEQUENCE_OOM_RUNS):
            return True
        return cycle % 7 == 0 or rng.random() >= 0.25

    def _long_sequence_run_batch(
        self,
        model_id: str,
        options: dict[str, object],
        cycle: int,
        run_count: int,
        inject_oom: bool,
    ) -> tuple[tuple[str, ...], bool]:
        provider = self.provider(model_id)
        run_options = dict(options)
        if inject_oom:
            run_options["fake_oom_stage"] = "shape"
        context = {
            "provider": provider,
            "model_id": model_id,
            "options": options,
            "run_options": run_options,
            "cycle": cycle,
            "run_count": run_count,
            "inject_oom": inject_oom,
        }
        reset_peak_memory()
        try:
            results = asyncio.run(provider.run_batch([object()], run_options))
        except BaseException as exc:
            return self._long_sequence_handle_run_batch_exception(exc, context)

        self._long_sequence_log_run_batch_success(
            "long_sequence.run_batch_succeeded", provider, model_id, cycle, run_count
        )
        self._long_sequence_export(provider, results[0], model_id, cycle, run_count)
        return (), False

    def _long_sequence_handle_run_batch_exception(self, exc: BaseException, context):
        if not looks_like_oom(exc):
            raise exc.with_traceback(exc.__traceback__)
        return self._long_sequence_recover_run_batch_oom(exc, context)

    def _long_sequence_recover_run_batch_oom(
        self,
        exc: BaseException,
        context,
    ) -> tuple[tuple[str, ...], bool]:
        provider = context["provider"]
        model_id = context["model_id"]
        options = context["options"]
        cycle = context["cycle"]
        run_count = context["run_count"]
        self._long_sequence_log_run_batch_oom(exc, context)
        target_mb = self._device_inference_mb() + LONG_SEQUENCE_OOM_RETRY_BUMP_MB
        recovery = self.require_manager().handle_inference_oom(
            model_id,
            target_mb=target_mb,
        )
        self.logger.event(
            "long_sequence.g2_retry_recovered",
            cycle=cycle,
            run_count=run_count,
            model_id=model_id,
            requested_target_mb=target_mb,
            recovery=recovery,
        )
        log_snapshot(
            self.logger,
            "long_sequence.after_g2_retry_recovered",
            self.require_manager(),
            self.require_backend(),
            cycle=cycle,
            run_count=run_count,
        )
        results = asyncio.run(provider.run_batch([object()], dict(options)))
        self._long_sequence_log_run_batch_success(
            "long_sequence.g2_retry_run_batch_succeeded",
            provider,
            model_id,
            cycle,
            run_count,
        )
        self._long_sequence_export(provider, results[0], model_id, cycle, run_count)
        return recovery.evicted_model_ids, True

    def _long_sequence_log_run_batch_oom(
        self,
        exc: BaseException,
        context,
    ) -> None:
        provider = context["provider"]
        self.logger.exception(
            "long_sequence.inference_oom_caught",
            exc,
            cycle=context["cycle"],
            run_count=context["run_count"],
            model_id=context["model_id"],
            injected_oom=context["inject_oom"],
            options=context["run_options"],
            stage_stats=provider.last_run_stats,
        )

    def _long_sequence_log_run_batch_success(
        self,
        event_name: str,
        provider,
        model_id: str,
        cycle: int,
        run_count: int,
    ) -> None:
        self.logger.event(
            event_name,
            cycle=cycle,
            run_count=run_count,
            model_id=model_id,
            stage_stats=provider.last_run_stats,
        )

    def _long_sequence_export(
        self,
        provider,
        result,
        model_id: str,
        cycle: int,
        run_count: int,
    ) -> None:
        provider.export_glb(
            result,
            self.output_dir
            / f"long-sequence-c{cycle:02d}-r{run_count:02d}-{model_id}.glb",
            {},
        )
        log_snapshot(
            self.logger,
            "long_sequence.after_export",
            self.require_manager(),
            self.require_backend(),
            cycle=cycle,
            run_count=run_count,
            model_id=model_id,
            stage_stats=provider.last_run_stats,
        )

    def _long_sequence_release_and_flush(self, model_id: str, label: str) -> None:
        self.release(model_id, label)
        provider = self.require_manager()._models.get(model_id)  # noqa: SLF001
        provider_flush = getattr(provider, "_flush_cuda", None)
        if callable(provider_flush):
            provider_flush()
            flush_method = "provider._flush_cuda"
        else:
            flush_cuda(int(self.device_id))
            flush_method = "runner.flush_cuda"
        self.logger.event(
            "long_sequence.caller_side_empty_cuda_cache",
            task=label,
            model_id=model_id,
            flush_method=flush_method,
        )
        log_snapshot(
            self.logger,
            "long_sequence.after_release_flush",
            self.require_manager(),
            self.require_backend(),
            task=label,
            model_id=model_id,
        )

    def _long_sequence_assert_drift(
        self,
        cycle: int,
        drift_history: dict[str, list[int]],
    ) -> None:
        probes = self.require_manager().refresh_probes()
        for probe in probes:
            abs_drift = abs(probe.drift_mb)
            history = drift_history.setdefault(probe.device_id, [])
            history.append(abs_drift)
            window = history[-3:]
            span = max(window) - min(window)
            self._long_sequence_assert_probe_drift(cycle, probe, abs_drift, span)
        self.logger.event(
            "long_sequence.drift_checkpoint",
            cycle=cycle,
            threshold_mb=LONG_SEQUENCE_DRIFT_THRESHOLD_MB,
            probes=probes,
            drift_history=drift_history,
        )

    def _long_sequence_assert_probe_drift(
        self,
        cycle: int,
        probe,
        abs_drift: int,
        window_span: int,
    ) -> None:
        self._assert_live(
            f"long_sequence.cycle_{cycle:02d}.drift_within_threshold",
            abs_drift <= LONG_SEQUENCE_DRIFT_THRESHOLD_MB
            and window_span <= LONG_SEQUENCE_DRIFT_THRESHOLD_MB,
            threshold_mb=LONG_SEQUENCE_DRIFT_THRESHOLD_MB,
            abs_drift_mb=abs_drift,
            window_span_mb=window_span,
            probe=probe,
        )

    def _long_sequence_assert_final_state(
        self,
        *,
        cycle_records: list[dict[str, object]],
        evict_events: list[dict[str, object]],
        oom_events: list[dict[str, object]],
        drift_history: dict[str, list[int]],
    ) -> None:
        state = self._long_sequence_final_state_data(drift_history)
        manager = state["manager"]
        self._assert_live(
            "long_sequence.triggered_g2_retry",
            bool(oom_events),
            oom_events=oom_events,
        )
        self._assert_live(
            "long_sequence.triggered_eviction",
            bool(evict_events),
            evict_events=evict_events,
        )
        self._assert_live(
            "long_sequence.final_inference_zero",
            all(device.inference_mb == 0 for device in state["devices"]),
            devices=state["devices"],
        )
        self._long_sequence_assert_final_weights(state)
        self.logger.event(
            "long_sequence.conclusion",
            cycles=LONG_SEQUENCE_CYCLES,
            seed=LONG_SEQUENCE_SEED,
            drift_threshold_mb=LONG_SEQUENCE_DRIFT_THRESHOLD_MB,
            max_abs_drift_mb=state["max_abs_drift_mb"],
            cycle_records=cycle_records,
            evict_events=evict_events,
            oom_events=oom_events,
            devices=state["devices"],
            residencies=state["residencies"],
            active_model_ids=manager.active_model_ids,
            backend_loaded_weights=state["backend_loaded_weights"],
        )

    def _long_sequence_final_state_data(
        self,
        drift_history: dict[str, list[int]],
    ) -> dict[str, object]:
        manager = self.require_manager()
        backend = self.require_backend()
        residencies = manager.residencies
        loaded_weight_by_model = {
            model_id: self.calculator.vram_demand(model_id, {}).weight_mb
            for model_id in sorted(backend.loaded_weights)
        }
        max_abs_drift_mb = max(
            (value for values in drift_history.values() for value in values),
            default=0,
        )
        resident_weight_mb = sum(residency.weight_mb for residency in residencies)
        return {
            "manager": manager,
            "devices": manager.devices,
            "residencies": residencies,
            "backend_loaded_weights": sorted(backend.loaded_weights),
            "backend_loaded_weight_set": set(backend.loaded_weights),
            "loaded_weight_by_model": loaded_weight_by_model,
            "loaded_weight_mb": sum(loaded_weight_by_model.values()),
            "resident_weight_mb": resident_weight_mb,
            "max_abs_drift_mb": max_abs_drift_mb,
        }

    def _long_sequence_assert_final_weights(self, state: dict[str, object]) -> None:
        manager = state["manager"]
        residencies = state["residencies"]
        self._assert_live(
            "long_sequence.final_active_empty",
            manager.active_model_ids == (),
            active_model_ids=manager.active_model_ids,
        )
        self._assert_live(
            "long_sequence.final_weight_ledger_matches_backend",
            state["resident_weight_mb"] == state["loaded_weight_mb"]
            and {residency.model_id for residency in residencies}
            == state["backend_loaded_weight_set"],
            residencies=residencies,
            backend_loaded_weights=state["backend_loaded_weights"],
            loaded_weight_by_model=state["loaded_weight_by_model"],
            resident_weight_mb=state["resident_weight_mb"],
            loaded_weight_mb=state["loaded_weight_mb"],
        )

    def scenario_cancel_during_inference(self) -> None:
        label = "cancel_inference"
        self.new_manager("cancel_during_inference")
        self.run_task(TRELLIS, {}, f"{label}.seed_peer")
        sequence = self._new_live_sequence(label, HUNYUAN, {})
        self._transition_live_sequence(label, sequence, TaskStatus.PREPROCESSING)
        self._transition_live_sequence(label, sequence, TaskStatus.GPU_QUEUED)
        cancel_signal = CancelSignal()
        progress_cb = self._cancel_progress_callback(
            label,
            sequence,
            cancel_signal,
            cancel_stage="gpu_material",
        )
        calls_before = list(self.require_backend().calls)

        try:
            self.run_task(
                HUNYUAN,
                {},
                f"{label}.task",
                cancel_signal=cancel_signal,
                progress_cb=progress_cb,
            )
        except OperationCancelled as exc:
            self.logger.exception(
                f"{label}.provider_operation_cancelled",
                exc,
                stage_stats=self.provider(HUNYUAN).last_run_stats,
            )
            self._transition_live_sequence(
                label,
                sequence,
                TaskStatus.CANCELLED,
                error_message=str(exc),
            )
        else:
            self._assert_live(f"{label}.provider_cancelled", False)

        log_snapshot(
            self.logger,
            f"{label}.after_cancel_release",
            self.require_manager(),
            self.require_backend(),
            cancel_requested=cancel_signal.is_cancelled(),
        )
        self._assert_live(
            f"{label}.terminal_cancelled",
            sequence.status is TaskStatus.CANCELLED,
            status=sequence.status.value,
        )
        self._assert_live(
            f"{label}.inference_ledger_released",
            self._device_inference_mb() == 0,
            actual_mb=self._device_inference_mb(),
        )
        self._assert_live(
            f"{label}.requester_returned_idle",
            self._single_residency(HUNYUAN).state.value == "resident_idle",
            residency=self._single_residency(HUNYUAN),
        )
        self._assert_live(
            f"{label}.peer_still_resident",
            self._single_residency(TRELLIS).state.value == "resident_idle"
            and TRELLIS in self.require_backend().loaded_weights,
            residency=self._single_residency(TRELLIS),
            loaded_weights=sorted(self.require_backend().loaded_weights),
        )
        calls_after = self.require_backend().calls[len(calls_before) :]
        self._assert_live(
            f"{label}.cancel_did_not_evict_peer",
            f"release-weight:{TRELLIS}" not in calls_after,
            calls_after=calls_after,
        )
        self.logger.event(
            f"{label}.conclusion",
            terminal_status=sequence.status.value,
            peer_preserved=True,
            inference_ledger_mb=self._device_inference_mb(),
            provider_cancel_check="post_image_run_batch",
        )

    def scenario_cancel_during_allocator_wait(self) -> None:
        asyncio.run(self._scenario_cancel_during_allocator_wait_async())

    async def _scenario_cancel_during_allocator_wait_async(self) -> None:
        label = "cancel_allocator_wait"
        allocator = self._new_allocator(label, total_mb=12_000)
        allocator._INFERENCE_WAIT_SECONDS = 0.01  # noqa: SLF001
        allocator._MIGRATION_WAIT_SECONDS = 1.0  # noqa: SLF001
        sequence = self._new_live_sequence(label, "allocator-waiter", {})
        self._transition_live_sequence(label, sequence, TaskStatus.PREPROCESSING)
        self._transition_live_sequence(label, sequence, TaskStatus.GPU_QUEUED)

        blocker_weight = await allocator.request_weight("allocator-blocker", 1_000)
        waiter_weight = await allocator.request_weight("allocator-waiter", 1_000)
        blocker_inference = await allocator.request_inference(
            model_id="allocator-blocker",
            device_id=blocker_weight.device_id,
            inference_mb=8_500,
            weight_mb=1_000,
        )
        self._log_allocator_snapshot(label, allocator, step="blocker_holds_inference")

        cancel_signal = CancelSignal()
        task = asyncio.create_task(
            allocator.request_inference(
                model_id="allocator-waiter",
                device_id=waiter_weight.device_id,
                inference_mb=1_000,
                weight_mb=1_000,
                cancel_signal=cancel_signal,
            )
        )
        await asyncio.sleep(allocator._INFERENCE_WAIT_SECONDS / 2)  # noqa: SLF001
        self._log_allocator_snapshot(label, allocator, step="wait_loop_before_cancel")
        loop = asyncio.get_running_loop()
        cancelled_at = loop.time()
        self.logger.event(
            f"{label}.cancel_requested",
            status=sequence.status.value,
            inference_wait_seconds=allocator._INFERENCE_WAIT_SECONDS,  # noqa: SLF001
        )
        cancel_signal.cancel()

        try:
            await asyncio.wait_for(
                task,
                timeout=allocator._INFERENCE_WAIT_SECONDS + 0.25,  # noqa: SLF001
            )
        except OperationCancelled as exc:
            cancel_latency_s = loop.time() - cancelled_at
            self.logger.exception(
                f"{label}.operation_cancelled",
                exc,
                cancel_latency_s=cancel_latency_s,
            )
            self._transition_live_sequence(
                label,
                sequence,
                TaskStatus.CANCELLED,
                error_message=str(exc),
            )
        else:
            self._assert_live(f"{label}.request_cancelled", False)

        snapshot = allocator.snapshot()["0"]
        inference_models = set(snapshot["inference_allocation_models"].values())
        self._log_allocator_snapshot(
            label,
            allocator,
            step="after_cancel",
            cancel_latency_s=cancel_latency_s,
            inference_models=sorted(inference_models),
        )
        self._assert_live(
            f"{label}.terminal_cancelled",
            sequence.status is TaskStatus.CANCELLED,
            status=sequence.status.value,
        )
        self._assert_live(
            f"{label}.cancel_latency_within_wait",
            cancel_latency_s <= allocator._INFERENCE_WAIT_SECONDS + 0.1,  # noqa: SLF001
            cancel_latency_s=cancel_latency_s,
            inference_wait_seconds=allocator._INFERENCE_WAIT_SECONDS,  # noqa: SLF001
        )
        self._assert_live(
            f"{label}.no_waiter_inference_booking",
            "allocator-waiter" not in inference_models,
            snapshot=snapshot,
        )

        allocator.release_inference(blocker_inference.inference_allocation_id)
        allocator.release_weight(waiter_weight.allocation_id)
        allocator.release_weight(blocker_weight.allocation_id)
        self._log_allocator_snapshot(label, allocator, step="after_cleanup")
        self.logger.event(
            f"{label}.conclusion",
            terminal_status=sequence.status.value,
            cancel_latency_s=cancel_latency_s,
            residual_waiter_booking=False,
        )

    def scenario_cancel_during_load(self) -> None:
        asyncio.run(self._scenario_cancel_during_load_async())

    async def _scenario_cancel_during_load_async(self) -> None:
        label = "cancel_load"
        allocator = self._new_allocator(label, total_mb=12_000)
        sequence = self._new_live_sequence(label, "load-requester", {})
        self._transition_live_sequence(label, sequence, TaskStatus.PREPROCESSING)
        self._transition_live_sequence(label, sequence, TaskStatus.GPU_QUEUED)

        victim_weight = await allocator.request_weight("load-victim", 9_000)
        victim_worker = _AllocatorScenarioWorker(
            allocator=allocator,
            model_id="load-victim",
            weight_allocation=victim_weight,
            logger=self.logger,
            label=label,
        )
        allocator.register_worker("load-victim", victim_worker)
        self._log_allocator_snapshot(label, allocator, step="victim_resident")

        cancel_signal = CancelSignal()
        task = asyncio.create_task(
            allocator.request_weight(
                "load-requester",
                2_000,
                cancel_signal=cancel_signal,
            )
        )
        await asyncio.wait_for(victim_worker.evict_started.wait(), timeout=0.5)
        self.logger.event(
            f"{label}.cancel_requested",
            status=sequence.status.value,
            phase="weight_evict_in_progress",
        )
        cancel_signal.cancel()
        await asyncio.sleep(0)
        self._assert_live(
            f"{label}.request_waits_for_evict",
            not task.done(),
            task_done=task.done(),
        )

        allocation = None
        terminal_decision = "unknown"
        victim_worker.allow_evict.set()
        try:
            allocation = await asyncio.wait_for(task, timeout=0.5)
            cancel_signal.raise_if_cancelled()
        except OperationCancelled as exc:
            terminal_decision = "cancelled_after_weight_evict"
            if allocation is not None:
                allocator.release_weight(allocation.allocation_id)
            self.logger.exception(
                f"{label}.operation_cancelled",
                exc,
                terminal_decision=terminal_decision,
            )
            self._transition_live_sequence(
                label,
                sequence,
                TaskStatus.CANCELLED,
                error_message=str(exc),
            )
        except VRAMInsufficientError as exc:
            if cancel_signal.is_cancelled():
                terminal_decision = "cancelled_after_vram_insufficient"
                self.logger.exception(
                    f"{label}.cancel_preferred_over_vram_insufficient",
                    exc,
                    terminal_decision=terminal_decision,
                )
                self._transition_live_sequence(
                    label,
                    sequence,
                    TaskStatus.CANCELLED,
                    error_message="operation cancelled",
                )
            else:
                terminal_decision = "failed_vram_insufficient"
                self.logger.exception(
                    f"{label}.vram_insufficient",
                    exc,
                    terminal_decision=terminal_decision,
                )
                self._transition_live_sequence(
                    label,
                    sequence,
                    TaskStatus.FAILED,
                    error_message=str(exc),
                )
        else:
            terminal_decision = "succeeded_unexpectedly"
            self._assert_live(f"{label}.cancelled_after_load", False)

        snapshot = allocator.snapshot()["0"]
        self._log_allocator_snapshot(
            label,
            allocator,
            step="after_terminal",
            terminal_decision=terminal_decision,
            evict_finished=victim_worker.evict_finished.is_set(),
            evict_calls=victim_worker.evict_calls,
        )
        self._assert_live(
            f"{label}.terminal_cancelled",
            sequence.status is TaskStatus.CANCELLED,
            status=sequence.status.value,
            terminal_decision=terminal_decision,
        )
        self._assert_live(
            f"{label}.evict_completed_before_cancel_observed",
            victim_worker.evict_finished.is_set(),
            evict_calls=victim_worker.evict_calls,
        )
        self._assert_live(
            f"{label}.no_requester_weight_booking",
            "load-requester" not in snapshot["allocations"],
            snapshot=snapshot,
        )
        self.logger.event(
            f"{label}.conclusion",
            terminal_status=sequence.status.value,
            terminal_decision=terminal_decision,
            weight_allocator_signal_behavior=(
                "request_weight accepts cancel_signal but does not raise while "
                "awaiting evict; scenario checks the signal immediately after "
                "the evict/load await returns and releases the requester weight"
            ),
        )

    def _new_live_sequence(
        self,
        label: str,
        model_id: str,
        options: dict[str, object],
    ) -> RequestSequence:
        sequence = RequestSequence.new_task(
            model=model_id,
            input_url=f"live://{label}",
            options=dict(options),
        )
        self.logger.event(
            f"{label}.state_created",
            task_id=sequence.task_id,
            status=sequence.status.value,
            current_stage=sequence.current_stage,
            model_id=model_id,
        )
        return sequence

    def _transition_live_sequence(
        self,
        label: str,
        sequence: RequestSequence,
        status: TaskStatus,
        *,
        current_stage: str | None = None,
        error_message: str | None = None,
    ) -> None:
        previous = sequence.status
        sequence.transition_to(
            status,
            current_stage=current_stage,
            error_message=error_message,
        )
        self.logger.event(
            f"{label}.state_transition",
            task_id=sequence.task_id,
            from_status=previous.value,
            to_status=sequence.status.value,
            current_stage=sequence.current_stage,
            error_message=sequence.error_message,
        )

    def _cancel_progress_callback(
        self,
        label: str,
        sequence: RequestSequence,
        cancel_signal: CancelSignal,
        *,
        cancel_stage: str,
    ):
        status_by_stage = {
            "gpu_ss": TaskStatus.GPU_SS,
            "gpu_shape": TaskStatus.GPU_SHAPE,
            "gpu_material": TaskStatus.GPU_MATERIAL,
        }

        def callback(progress) -> None:
            stage_name = getattr(progress, "stage_name", "")
            status = status_by_stage.get(stage_name)
            if status is not None and sequence.status is not status:
                self._transition_live_sequence(
                    label,
                    sequence,
                    status,
                    current_stage=stage_name,
                )
            if stage_name == cancel_stage and not cancel_signal.is_cancelled():
                self.logger.event(
                    f"{label}.cancel_requested",
                    status=sequence.status.value,
                    current_stage=sequence.current_stage,
                )
                cancel_signal.cancel()

        return callback

    def _new_allocator(self, label: str, *, total_mb: int) -> VRAMAllocator:
        allocator = VRAMAllocator(device_totals_mb={"0": total_mb})

        def acquire_outcome(*, device: str, outcome: str) -> None:
            self.logger.event(
                f"{label}.allocator_event",
                kind="acquire_outcome",
                device=device,
                outcome=outcome,
            )

        def acquire_wait(*, device: str, wait_seconds: float) -> None:
            self.logger.event(
                f"{label}.allocator_event",
                kind="acquire_wait",
                device=device,
                wait_seconds=wait_seconds,
            )

        def evict(*, device: str, result: str) -> None:
            self.logger.event(
                f"{label}.allocator_event",
                kind="evict",
                device=device,
                result=result,
            )

        allocator.set_metrics_hook(
            VRAMMetricsHook(
                on_acquire_outcome=acquire_outcome,
                on_acquire_wait=acquire_wait,
                on_evict=evict,
            )
        )
        return allocator

    def _log_allocator_snapshot(
        self,
        label: str,
        allocator: VRAMAllocator,
        **extra,
    ) -> None:
        self.logger.event(
            f"{label}.allocator_snapshot",
            snapshot=allocator.snapshot(),
            **extra,
        )

    def _device_inference_mb(self) -> int:
        return self.require_manager().devices[0].inference_mb

    def _single_residency(self, model_id: str):
        matches = [
            residency
            for residency in self.require_manager().residencies
            if residency.model_id == model_id
        ]
        self._assert_live(
            f"{model_id}.single_residency",
            len(matches) == 1,
            matches=matches,
        )
        return matches[0]

    def _assert_live(self, check: str, condition: bool, **data) -> None:
        event_name = "live_assert.pass" if condition else "live_assert.fail"
        self.logger.event(event_name, check=check, **data)
        if not condition:
            raise AssertionError(check)


ALL_SCENARIOS = [
    "single_lifecycle",
    "multi_model_eviction",
    "busy_protection",
    "capacity_reject",
    "options_export_window",
    "true_oom_fault_path",
    "concurrent_acquires",
    "external_drift",
    "weight_inference_window_split",
    "export_window_ledger",
    "account_drift_real_overrun",
    "weight_load_oom_recovery",
    "weight_load_retry_also_oom",
    "long_sequence_ledger_drift",
    "cancel_during_inference",
    "cancel_during_allocator_wait",
    "cancel_during_load",
]
