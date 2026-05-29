from __future__ import annotations

from typing import Any, Awaitable, Callable

from cubie.model import GenerationResult, StageProgress
from cubie.model.worker import log_cuda_memory_snapshot, looks_like_worker_crash
from cubie.vram import CancelSignal, InferenceAllocation


class InferenceMixin:
    def estimate_inference_mb(self, options: dict[str, Any]) -> int:
        _ = options
        hint_mb = getattr(self, "_inference_vram_hint_mb", None)
        if hint_mb is not None:
            return max(int(hint_mb), 1)
        return max(int(self.inference_vram_mb), 1)

    def begin_task_inference(self) -> None:
        setattr(self, "_inference_busy_holds", self._inference_busy_holds + 1)
        self.touch_last_used()

    def end_task_inference(self) -> None:
        setattr(self, "_inference_busy_holds", max(self._inference_busy_holds - 1, 0))
        self.touch_last_used()

    async def apply_inference_allocation(self, allocation: InferenceAllocation) -> None:
        if allocation.weight_allocation_id is None:
            return
        await self.do_migration(
            new_device=allocation.device_id,
            new_weight_alloc=allocation.weight_allocation_id,
            new_inference_alloc=allocation.inference_allocation_id,
        )

    async def run_batch(
        self,
        *,
        batch: list[object],
        options: dict[str, Any],
        progress_cb: Callable[[StageProgress], Awaitable[None] | None] | None,
        cancel_signal: CancelSignal | None = None,
    ) -> list[GenerationResult]:
        if self._evicting:
            raise RuntimeError(f"model {self.model_id} is evicting")
        if self._gpu_worker is None or self._device_id is None:
            raise RuntimeError(f"model {self.model_id} has no running GPU worker")

        log_cuda_memory_snapshot(
            self._logger,
            "model_worker.run_batch.cuda_memory",
            checkpoint="entry",
            model_id=self.model_id,
            device_id=self._device_id,
        )
        setattr(self, "_inference_busy_holds", self._inference_busy_holds + 1)
        self.touch_last_used()
        try:
            return await self._gpu_worker.run_batch(
                prepared_inputs=batch,
                options=options,
                progress_cb=progress_cb,
                cancel_signal=cancel_signal,
            )
        except Exception as exc:
            if looks_like_worker_crash(exc):
                await self.reset_after_crash()
            raise
        finally:
            setattr(self, "_inference_busy_holds", max(self._inference_busy_holds - 1, 0))
            self.touch_last_used()
            log_cuda_memory_snapshot(
                self._logger,
                "model_worker.run_batch.cuda_memory",
                checkpoint="finally",
                model_id=self.model_id,
                device_id=self._device_id,
            )

    async def run_inference(
        self,
        *,
        batch: list[object],
        options: dict[str, Any],
        progress_cb: Callable[[StageProgress], Awaitable[None] | None] | None,
        cancel_signal: CancelSignal | None = None,
    ) -> list[GenerationResult]:
        # Backward-compatible alias; allocation lifecycle now lives in pipeline lease.
        results = await self.run_batch(
            batch=batch,
            options=options,
            progress_cb=progress_cb,
            cancel_signal=cancel_signal,
        )
        await self.apply_successful_inference_measurement()
        self.empty_cuda_cache()
        return results
