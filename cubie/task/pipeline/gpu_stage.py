from __future__ import annotations

import inspect
import traceback
from typing import Awaitable, Callable

from cubie.core.observability.metrics import increment_oom_retry_total
from cubie.model.worker import ModelWorker, log_cuda_memory_snapshot
from cubie.stage import BaseStage, StageCancelled
from cubie.task import RequestSequence, TaskStatus
from cubie.vram import CancelSignal, InferenceLease, OperationCancelled

_GPUInferenceRunner = Callable[[], Awaitable[RequestSequence]]


class GPUStageMixin:
    async def run_gpu_export_with_lease(
        self,
        sequence: RequestSequence,
        *,
        gpu_stage: BaseStage,
        export_stage: BaseStage,
    ) -> RequestSequence:
        if self._inference_allocator is None or self._model_registry is None:
            return await self.run_gpu_export_directly(sequence, gpu_stage, export_stage)

        model_worker = self._model_registry.get_worker(sequence.model)
        if model_worker is None:
            return await self.run_gpu_export_directly(sequence, gpu_stage, export_stage)

        cancel_signal = self._register_cancel_signal(sequence.task_id)
        estimate_mb = model_worker.estimate_inference_mb(sequence.options)
        lease = self._inference_allocator.reserve_for_task(
            model_id=sequence.model,
            estimate_mb=estimate_mb,
            weight_mb=model_worker.weight_vram_mb,
            cancel_signal=cancel_signal,
        )
        model_worker.begin_task_inference()
        try:
            async with lease:
                await model_worker.apply_inference_allocation(lease.allocation)
                sequence = await self.run_gpu_with_oom_retry(
                    sequence=sequence,
                    gpu_stage=gpu_stage,
                    model_worker=model_worker,
                    lease=lease,
                    cancel_signal=cancel_signal,
                )
                if self.is_terminal(sequence):
                    return sequence
                sequence = await export_stage.run(
                    sequence, on_update=self.publish_update
                )
                await model_worker.apply_successful_inference_measurement()
                model_worker.empty_cuda_cache()
                return sequence
        finally:
            model_worker.end_task_inference()

    async def run_gpu_export_directly(
        self,
        sequence: RequestSequence,
        gpu_stage: BaseStage,
        export_stage: BaseStage,
    ) -> RequestSequence:
        cancel_signal = self._register_cancel_signal(sequence.task_id)
        sequence = await self._run_gpu_stage_directly(
            sequence,
            gpu_stage,
            cancel_signal=cancel_signal,
        )
        if self.is_terminal(sequence):
            return sequence
        return await export_stage.run(sequence, on_update=self.publish_update)

    async def _run_gpu_stage_directly(
        self,
        sequence: RequestSequence,
        gpu_stage: BaseStage,
        *,
        cancel_signal: CancelSignal,
    ) -> RequestSequence:
        run_kwargs: dict[str, object] = {"on_update": self.publish_update}
        if "cancel_signal" in inspect.signature(gpu_stage.run).parameters:
            run_kwargs["cancel_signal"] = cancel_signal
        return await gpu_stage.run(sequence, **run_kwargs)

    async def run_gpu_with_oom_retry(
        self,
        *,
        sequence: RequestSequence,
        gpu_stage: BaseStage,
        model_worker: ModelWorker,
        lease: InferenceLease,
        cancel_signal: CancelSignal | None = None,
    ) -> RequestSequence:
        run_with_inference_retry = getattr(gpu_stage, "run_with_inference_retry", None)
        if not callable(run_with_inference_retry):
            raise RuntimeError("gpu stage does not support inference-only retry")

        async def retry_handler(run_inference: _GPUInferenceRunner) -> RequestSequence:
            return await self._run_gpu_inference_with_oom_retry(
                run_inference=run_inference,
                sequence=sequence,
                model_worker=model_worker,
                lease=lease,
            )

        retry_kwargs: dict[str, object] = {
            "on_update": self.publish_update,
            "retry_handler": retry_handler,
        }
        if "cancel_signal" in inspect.signature(run_with_inference_retry).parameters:
            retry_kwargs["cancel_signal"] = cancel_signal
        return await run_with_inference_retry(sequence, **retry_kwargs)

    async def _run_gpu_inference_with_oom_retry(
        self,
        *,
        run_inference: _GPUInferenceRunner,
        sequence: RequestSequence,
        model_worker: ModelWorker,
        lease: InferenceLease,
    ) -> RequestSequence:
        try:
            return await run_inference()
        except (StageCancelled, OperationCancelled):
            raise
        except Exception as first_error:
            from cubie.task.pipeline import looks_like_oom

            if not looks_like_oom(first_error):
                raise
            log_cuda_memory_snapshot(
                self._logger,
                "oom_retry.cuda_memory",
                checkpoint="caught",
                model_id=sequence.model,
                device_id=lease.allocation.device_id,
            )
            await self.publish_update(
                sequence,
                "oom_retry",
                {
                    "status": sequence.status.value,
                    "stage": sequence.current_stage,
                    "message": str(first_error),
                },
            )

        bump_target_mb = model_worker.resolve_oom_bump_target_mb()
        model_worker.empty_cuda_cache()
        log_cuda_memory_snapshot(
            self._logger,
            "oom_retry.cuda_memory",
            checkpoint="after_empty_cache",
            model_id=sequence.model,
            device_id=lease.allocation.device_id,
        )
        device_id = lease.allocation.device_id
        evicted = await self._inference_allocator.evict_idle_peers_on(
            device_id=device_id,
            requester_model_id=sequence.model,
        )
        self._logger.warning(
            "oom_retry.evicted_peers",
            evicted=evicted,
            requester=sequence.model,
        )
        if not evicted:
            increment_oom_retry_total(outcome="no_peer")
        model_worker.apply_oom_bump_target_mb(bump_target_mb)

        try:
            await lease.bump_and_retry_once(bump_target_mb)
            await model_worker.apply_inference_allocation(lease.allocation)
            log_cuda_memory_snapshot(
                self._logger,
                "oom_retry.cuda_memory",
                checkpoint="before_retry",
                model_id=sequence.model,
                device_id=lease.allocation.device_id,
            )
            result = await run_inference()
        except (StageCancelled, OperationCancelled):
            raise
        except Exception:
            increment_oom_retry_total(outcome="fail")
            raise

        increment_oom_retry_total(outcome="success")
        return result

    async def mark_stage_cancelled(
        self,
        sequence: RequestSequence,
        *,
        stage_name: str,
        message: str,
    ) -> None:
        self._logger.info(
            "task.processing_cancelled",
            stage=stage_name,
            message=message,
        )
        sequence.transition_to(
            TaskStatus.CANCELLED,
            current_stage=TaskStatus.CANCELLED.value,
        )
        await self.publish_update(
            sequence,
            "cancelled",
            {
                "status": sequence.status.value,
                "stage": stage_name,
                "message": message,
            },
        )

    async def mark_stage_failed(
        self,
        sequence: RequestSequence,
        *,
        stage_name: str,
        message: str,
    ) -> None:
        self._logger.warning(
            "task.processing_failed",
            stage=stage_name,
            error=message,
            traceback=traceback.format_exc(),
        )
        sequence.transition_to(
            TaskStatus.FAILED,
            current_stage=stage_name,
            error_message=message,
            failed_stage=stage_name,
        )
        await self.publish_update(
            sequence,
            "failed",
            {
                "status": sequence.status.value,
                "stage": stage_name,
                "message": message,
            },
        )
