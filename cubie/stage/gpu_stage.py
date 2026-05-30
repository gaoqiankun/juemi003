from __future__ import annotations

import asyncio
import time
import traceback
from dataclasses import dataclass
from typing import Awaitable, Callable

import structlog
from structlog.contextvars import bound_contextvars

from cubie.core import observe_stage_duration
from cubie.model import (
    ModelProviderExecutionError,
    ModelRegistry,
    ModelRuntime,
    StageProgress,
)
from cubie.model.gpu import GPUSlot
from cubie.stage import (
    BaseStage,
    StageCancelled,
    StageExecutionError,
    StageUpdateHandler,
)
from cubie.task import RequestSequence, TaskStatus
from cubie.vram import (
    CancelSignal,
    InternalVRAMContentionTimeoutError,
    OperationCancelled,
)

_GPU_STATUS_ORDER: dict[TaskStatus, int] = {
    TaskStatus.GPU_SS: 1,
    TaskStatus.GPU_SHAPE: 2,
    TaskStatus.GPU_MATERIAL: 3,
}

_GPUInferenceRunner = Callable[[], Awaitable[RequestSequence]]
_GPUInferenceRetryHandler = Callable[[_GPUInferenceRunner], Awaitable[RequestSequence]]


@dataclass(slots=True)
class _GPUStageTiming:
    stage_started_at: float


@dataclass(slots=True)
class _GPUStageRunContext:
    started_at: float
    runtime: ModelRuntime
    slot: GPUSlot
    prepared_inputs: list[object]
    timings: _GPUStageTiming


class GPUStage(BaseStage):
    name = "gpu"

    def __init__(
        self,
        *,
        delay_ms: int = 0,
        model_registry: ModelRegistry,
        task_store,
    ) -> None:
        self._delay_seconds = max(delay_ms, 0) / 1000
        self._model_registry = model_registry
        self._task_store = task_store
        self._logger = structlog.get_logger(__name__)

    @property
    def slot_count(self) -> int:
        ready_models = self._model_registry.ready_models()
        if not ready_models:
            return 0
        runtime = self._model_registry.get_runtime(ready_models[0])
        return runtime.scheduler.slot_count()

    async def run(
        self,
        sequence: RequestSequence,
        on_update: StageUpdateHandler | None = None,
        *,
        cancel_signal: CancelSignal | None = None,
    ) -> RequestSequence:
        async def run_once(run_inference: _GPUInferenceRunner) -> RequestSequence:
            return await run_inference()

        return await self.run_with_inference_retry(
            sequence,
            on_update=on_update,
            retry_handler=run_once,
            cancel_signal=cancel_signal,
        )

    async def run_with_inference_retry(
        self,
        sequence: RequestSequence,
        *,
        on_update: StageUpdateHandler | None = None,
        retry_handler: _GPUInferenceRetryHandler,
        cancel_signal: CancelSignal | None = None,
    ) -> RequestSequence:
        started_at = time.perf_counter()
        with bound_contextvars(task_id=sequence.task_id):
            self._logger.info("stage.started", stage=self.name, model=sequence.model)
            run_context: _GPUStageRunContext | None = None
            try:
                setup_result = await self._setup_and_acquire_slot(
                    sequence,
                    on_update,
                    started_at=started_at,
                )
                if isinstance(setup_result, RequestSequence):
                    return setup_result
                run_context = setup_result

                async def run_inference() -> RequestSequence:
                    assert run_context is not None
                    return await self.run_inference_only(
                        sequence,
                        on_update=on_update,
                        run_context=run_context,
                        cancel_signal=cancel_signal,
                    )

                sequence = await retry_handler(run_inference)
                duration_seconds = time.perf_counter() - started_at
                self._logger.info(
                    "stage.completed",
                    stage=self.name,
                    duration_seconds=round(duration_seconds, 6),
                    worker_id=sequence.assigned_worker_id,
                    current_stage=sequence.current_stage,
                )
                return sequence
            except StageCancelled as exc:
                duration_seconds = time.perf_counter() - started_at
                self._logger.info(
                    "stage.cancelled",
                    stage=self.name,
                    duration_seconds=round(duration_seconds, 6),
                    current_stage=exc.stage_name,
                )
                raise
            except Exception as exc:
                duration_seconds = time.perf_counter() - started_at
                self._logger.warning(
                    "stage.failed",
                    stage=self.name,
                    duration_seconds=round(duration_seconds, 6),
                    error=str(exc),
                    traceback=traceback.format_exc(),
                )
                raise
            finally:
                if run_context is not None:
                    await self._release_slot(run_context)
                observe_stage_duration(
                    stage=self.name,
                    duration_seconds=time.perf_counter() - started_at,
                )

    async def _setup_and_acquire_slot(
        self,
        sequence: RequestSequence,
        on_update: StageUpdateHandler | None,
        *,
        started_at: float,
    ) -> _GPUStageRunContext | RequestSequence:
        runtime = self._model_registry.get_runtime(sequence.model)
        sequence.transition_to(
            TaskStatus.GPU_QUEUED,
            current_stage=TaskStatus.GPU_QUEUED.value,
            queue_position=0,
            estimated_wait_seconds=0,
        )
        await self._emit_update(sequence, on_update)

        if self._delay_seconds:
            await asyncio.sleep(self._delay_seconds)

        latest = await self._task_store.get_task(sequence.task_id)
        if latest is not None and latest.status == TaskStatus.CANCELLED:
            duration_seconds = time.perf_counter() - started_at
            self._logger.info(
                "stage.completed",
                stage=self.name,
                duration_seconds=round(duration_seconds, 6),
                status=latest.status.value,
            )
            return latest

        prepared_inputs = [sequence.prepared_input or {"image_url": sequence.input_url}]
        try:
            slot = await runtime.scheduler.acquire(
                batch_size=len(prepared_inputs),
                options=sequence.options,
            )
        except InternalVRAMContentionTimeoutError:
            raise

        sequence.assigned_worker_id = slot.worker.worker_id
        self._logger.info(
            "gpu.slot_acquired",
            device_id=slot.device_id,
            worker_id=slot.worker.worker_id,
        )
        return _GPUStageRunContext(
            started_at=started_at,
            runtime=runtime,
            slot=slot,
            prepared_inputs=prepared_inputs,
            timings=_GPUStageTiming(stage_started_at=time.perf_counter()),
        )

    async def run_inference_only(
        self,
        sequence: RequestSequence,
        *,
        on_update: StageUpdateHandler | None = None,
        run_context: _GPUStageRunContext,
        cancel_signal: CancelSignal | None = None,
    ) -> RequestSequence:
        return await self._run_batch_with_progress(
            sequence,
            on_update=on_update,
            run_context=run_context,
            cancel_signal=cancel_signal,
        )

    async def _run_batch_with_progress(
        self,
        sequence: RequestSequence,
        *,
        on_update: StageUpdateHandler | None,
        run_context: _GPUStageRunContext,
        cancel_signal: CancelSignal | None = None,
    ) -> RequestSequence:
        try:
            results = await run_context.slot.worker.run_batch(
                prepared_inputs=run_context.prepared_inputs,
                options=sequence.options,
                progress_cb=lambda progress: self.handle_progress(
                    sequence,
                    progress,
                    on_update,
                    run_context.timings,
                ),
                cancel_signal=cancel_signal,
            )
        except OperationCancelled as exc:
            raise StageCancelled(sequence.current_stage or self.name) from exc
        except ModelProviderExecutionError as exc:
            raise StageExecutionError(exc.stage_name, str(exc)) from exc

        sequence.generation_result = results[0]
        return sequence

    async def _release_slot(self, run_context: _GPUStageRunContext) -> None:
        await run_context.runtime.scheduler.release(run_context.slot.device_id)

    async def handle_progress(
        self,
        sequence: RequestSequence,
        progress: StageProgress,
        on_update: StageUpdateHandler | None,
        timings: _GPUStageTiming,
    ) -> None:
        status = {
            "ss": TaskStatus.GPU_SS,
            "shape": TaskStatus.GPU_SHAPE,
            "material": TaskStatus.GPU_MATERIAL,
        }[progress.stage_name]
        current_order = _GPU_STATUS_ORDER.get(sequence.status)
        next_order = _GPU_STATUS_ORDER[status]
        if current_order is not None and next_order <= current_order:
            return

        now = time.perf_counter()
        await self._task_store.update_stage_stats(
            model=sequence.model,
            stage=status.value,
            duration_seconds=now - timings.stage_started_at,
        )
        timings.stage_started_at = now
        sequence.transition_to(
            status,
            current_stage=status.value,
        )
        await self._emit_update(
            sequence,
            on_update,
            metadata={
                "status": sequence.status.value,
                "stage": progress.stage_name,
                "step": progress.step,
                "total_steps": progress.total_steps,
                "worker_id": sequence.assigned_worker_id,
            },
        )
