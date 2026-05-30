from __future__ import annotations

import inspect

from structlog.contextvars import bound_contextvars

from cubie.task import TaskStatus
from cubie.task.pipeline import CancelRequestResult, PipelineListener
from cubie.vram import CancelSignal

_CANCELLING_GPU_STATUSES = frozenset(
    {
        TaskStatus.GPU_SS,
        TaskStatus.GPU_SHAPE,
        TaskStatus.GPU_MATERIAL,
    }
)


class LifecycleMixin:
    def add_listener(self, listener: PipelineListener) -> None:
        self._listeners.append(listener)

    async def start(self) -> None:
        if self._started:
            return
        await self.run_stage_lifecycle("start")
        recovery_summary = await self.recover_incomplete_tasks()
        self._logger.info(
            "task.recovery_summary",
            scanned=recovery_summary.scanned,
            requeued=recovery_summary.requeued,
            failed_interrupted=recovery_summary.failed_interrupted,
            failed_timeout=recovery_summary.failed_timeout,
            task_timeout_seconds=self._task_timeout_seconds,
            worker_count=self._worker_count,
        )
        self._started = True

    async def stop(self) -> None:
        if not self._started:
            return
        await self.run_stage_lifecycle("stop")
        self._cancel_signals.clear()
        self._started = False

    @property
    def worker_count(self) -> int:
        return self._worker_count

    @property
    def queue_capacity(self) -> int:
        return self._worker_count + self._queue_max_size

    def _register_cancel_signal(self, task_id: str) -> CancelSignal:
        signal = CancelSignal()
        self._cancel_signals[task_id] = signal
        return signal

    def _cancel_signal_for_task(self, task_id: str) -> CancelSignal | None:
        return self._cancel_signals.get(task_id)

    def _drop_cancel_signal(self, task_id: str) -> None:
        self._cancel_signals.pop(task_id, None)

    async def cancel_task(self, task_id: str) -> CancelRequestResult:
        sequence = await self._task_store.get_task(task_id)
        if sequence is None:
            return CancelRequestResult(outcome="not_found", sequence=None)
        if sequence.status in {
            TaskStatus.SUCCEEDED,
            TaskStatus.FAILED,
            TaskStatus.CANCELLED,
        }:
            return CancelRequestResult(outcome="already_terminal", sequence=sequence)
        if sequence.status in _CANCELLING_GPU_STATUSES:
            signal = self._cancel_signal_for_task(task_id)
            if signal is None:
                return CancelRequestResult(outcome="not_cancellable", sequence=sequence)
            signal.cancel()
            with bound_contextvars(task_id=sequence.task_id):
                self._logger.info(
                    "task.cancelling",
                    requested_from_status=sequence.status.value,
                )
            return CancelRequestResult(outcome="cancelling", sequence=sequence)
        if sequence.status != TaskStatus.GPU_QUEUED:
            return CancelRequestResult(outcome="not_cancellable", sequence=sequence)

        sequence.transition_to(
            TaskStatus.CANCELLED,
            current_stage=TaskStatus.CANCELLED.value,
        )
        with bound_contextvars(task_id=sequence.task_id):
            self._logger.info(
                "task.cancelled",
                requested_from_status=TaskStatus.GPU_QUEUED.value,
            )
        await self.publish_update(
            sequence,
            "cancelled",
            {
                "message": "task cancelled by client",
                "requested_from_status": TaskStatus.GPU_QUEUED.value,
            },
        )
        return CancelRequestResult(outcome="cancelled", sequence=sequence)

    async def run_stage_lifecycle(self, method_name: str) -> None:
        for stage in self._stages:
            method = getattr(stage, method_name, None)
            if method is None:
                continue
            maybe_awaitable = method()
            if inspect.isawaitable(maybe_awaitable):
                await maybe_awaitable
