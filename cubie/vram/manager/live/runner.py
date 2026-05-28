from __future__ import annotations

import asyncio
import threading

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
]
