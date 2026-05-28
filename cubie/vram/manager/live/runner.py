from __future__ import annotations

import asyncio
import threading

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


ALL_SCENARIOS = [
    "single_lifecycle",
    "multi_model_eviction",
    "busy_protection",
    "capacity_reject",
    "options_export_window",
    "true_oom_fault_path",
    "concurrent_acquires",
    "external_drift",
]
