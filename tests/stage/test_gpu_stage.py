# ruff: noqa: E402

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any, cast

from cubie.model import ModelRegistry, StageProgress
from cubie.stage import GPUStage
from cubie.task import RequestSequence, TaskStatus


class _FakeModelRegistry:
    def ready_models(self) -> tuple[str, ...]:
        return ()


class _FakeTaskStore:
    def __init__(self) -> None:
        self.stage_stats: list[tuple[str, str, float]] = []

    async def get_task(self, task_id: str):
        _ = task_id
        return None

    async def update_stage_stats(self, *, model: str, stage: str, duration_seconds: float) -> None:
        self.stage_stats.append((model, stage, duration_seconds))


def _build_sequence() -> RequestSequence:
    sequence = RequestSequence.new_task(
        model="trellis2",
        input_url="https://example.com/demo.png",
        options={},
    )
    sequence.transition_to(TaskStatus.PREPROCESSING)
    sequence.transition_to(TaskStatus.GPU_QUEUED)
    sequence.transition_to(TaskStatus.GPU_SS)
    return sequence


def test_progress_idempotent_same_status() -> None:
    async def scenario() -> None:
        task_store = _FakeTaskStore()
        stage = GPUStage(
            delay_ms=0,
            model_registry=cast(ModelRegistry, _FakeModelRegistry()),
            task_store=task_store,
        )
        sequence = _build_sequence()
        before_updated_at = sequence.updated_at
        events: list[tuple[str, str, dict[str, Any] | None]] = []

        async def on_update(
            updated_sequence: RequestSequence,
            event: str,
            metadata: dict[str, Any] | None,
        ) -> None:
            events.append((updated_sequence.status.value, event, metadata))

        await asyncio.sleep(0)
        await stage.handle_progress(
            sequence,
            StageProgress(stage_name="ss", step=1, total_steps=1),
            on_update,
            timings=type("_Timing", (), {"stage_started_at": 0.0})(),
        )

        assert sequence.status == TaskStatus.GPU_SS
        assert sequence.updated_at == before_updated_at
        assert events == []
        assert task_store.stage_stats == []

    asyncio.run(scenario())


def test_transition_to_same_status_is_true_noop() -> None:
    sequence = _build_sequence()
    before = sequence.updated_at
    before_started = sequence.started_at
    before_completed = sequence.completed_at
    sequence.updated_at = before - timedelta(seconds=1)
    expected_updated_at = sequence.updated_at

    sequence.transition_to(
        TaskStatus.GPU_SS,
        current_stage="ignored",
        queue_position=99,
        estimated_wait_seconds=99,
        error_message="ignored",
        failed_stage="ignored",
    )

    assert sequence.status == TaskStatus.GPU_SS
    assert sequence.current_stage == TaskStatus.GPU_SS.value
    assert sequence.queue_position is None
    assert sequence.estimated_wait_seconds is None
    assert sequence.error_message is None
    assert sequence.failed_stage is None
    assert sequence.started_at == before_started
    assert sequence.completed_at == before_completed
    assert sequence.updated_at == expected_updated_at
