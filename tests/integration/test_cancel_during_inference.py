from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from cubie.task import TaskStatus
from tests.integration.cancel_inference_helpers import (
    assert_inference_ledger_clean,
    assert_no_oom_retry_or_success,
    build_cancel_engine,
    start_harness,
    stop_harness,
    submit_test_task,
    wait_for_cancel_cleanup,
    wait_for_engine_status,
)


def test_engine_cancel_gpu_queued_task_finishes_cancelled_and_cleans_lease(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        harness = await build_cancel_engine(
            tmp_path,
            cancel_at=None,
            queue_delay_ms=200,
        )
        await start_harness(harness)
        try:
            sequence = await submit_test_task(harness.engine)

            await wait_for_engine_status(
                harness.engine,
                sequence.task_id,
                TaskStatus.GPU_QUEUED,
                timeout_seconds=5.0,
            )
            cancel_result = await harness.engine.cancel_task(sequence.task_id)
            assert cancel_result.outcome == "cancelled"

            current = await wait_for_cancel_cleanup(harness, sequence.task_id)
            assert current.status == TaskStatus.CANCELLED
            assert current.current_stage == TaskStatus.CANCELLED.value
            assert harness.gpu_worker.run_calls == 0
            assert_inference_ledger_clean(harness.allocator)
            await assert_no_oom_retry_or_success(
                harness.task_store,
                sequence.task_id,
            )
        finally:
            await stop_harness(harness)

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "running_status",
    [TaskStatus.GPU_SS, TaskStatus.GPU_SHAPE, TaskStatus.GPU_MATERIAL],
)
def test_engine_cancel_running_gpu_task_reaches_provider_and_cleans_lease(
    tmp_path: Path,
    running_status: TaskStatus,
) -> None:
    async def scenario() -> None:
        harness = await build_cancel_engine(tmp_path, cancel_at=running_status)
        await start_harness(harness)
        try:
            sequence = await submit_test_task(harness.engine)

            await asyncio.wait_for(
                harness.gpu_worker.reached_statuses[running_status].wait(),
                timeout=5.0,
            )
            current = await harness.engine.get_task(sequence.task_id)
            assert current is not None
            assert current.status == running_status

            cancel_result = await harness.engine.cancel_task(sequence.task_id)
            assert cancel_result.outcome == "cancelling"

            current = await wait_for_cancel_cleanup(harness, sequence.task_id)
            assert current.status == TaskStatus.CANCELLED
            assert current.current_stage == TaskStatus.CANCELLED.value
            assert harness.gpu_worker.run_calls == 1
            assert harness.gpu_worker.cancel_signal_received is True
            assert harness.gpu_worker.cancelled_at_status == running_status
            assert_inference_ledger_clean(harness.allocator)
            await assert_no_oom_retry_or_success(
                harness.task_store,
                sequence.task_id,
            )
        finally:
            await stop_harness(harness)

    asyncio.run(scenario())
