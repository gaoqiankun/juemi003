from __future__ import annotations

import asyncio
from collections.abc import Mapping

import pytest

from cubie.vram import CancelSignal, OperationCancelled
from cubie.vram.manager.live.provider_support import GenerationResult
from cubie.vram.manager.live.providers import LiveScaledProviderBase


class _RunBatchProbe(LiveScaledProviderBase):
    def __init__(self) -> None:
        self.calls: list[int] = []
        self.cancel_after_image: int | None = None
        self.cancel_signal: CancelSignal | None = None

    def run_single(
        self,
        options: Mapping[str, object],
        *,
        progress_cb: object | None = None,
        image_index: int = 0,
    ) -> GenerationResult:
        _ = options
        _ = progress_cb
        self.calls.append(image_index)
        if self.cancel_after_image == image_index:
            if self.cancel_signal is None:
                raise AssertionError("cancel_signal not configured")
            self.cancel_signal.cancel()
        return GenerationResult(
            mesh=f"mesh-{image_index}",
            metadata={"image_index": image_index},
        )


@pytest.mark.parametrize("with_signal", [False, True])
def test_run_batch_completes_when_not_cancelled(with_signal: bool) -> None:
    async def scenario() -> None:
        provider = _RunBatchProbe()
        signal = CancelSignal() if with_signal else None

        results = await provider.run_batch(
            [object(), object()],
            {"option": "value"},
            cancel_signal=signal,
        )

        assert [result.mesh for result in results] == ["mesh-0", "mesh-1"]
        assert [result.metadata["image_index"] for result in results] == [0, 1]
        assert provider.calls == [0, 1]

    asyncio.run(scenario())


def test_run_batch_precancelled_signal_raises_before_single_image_work() -> None:
    async def scenario() -> None:
        provider = _RunBatchProbe()
        signal = CancelSignal()
        signal.cancel()
        loop = asyncio.get_running_loop()
        cancelled_at = loop.time()

        with pytest.raises(OperationCancelled):
            await asyncio.wait_for(
                provider.run_batch([object()], {}, cancel_signal=signal),
                timeout=0.25,
            )

        assert loop.time() - cancelled_at < 0.1
        assert provider.calls == []

    asyncio.run(scenario())


def test_run_batch_cancel_between_images_raises_at_next_iteration_point() -> None:
    async def scenario() -> None:
        provider = _RunBatchProbe()
        signal = CancelSignal()
        provider.cancel_signal = signal
        provider.cancel_after_image = 0
        loop = asyncio.get_running_loop()
        started_at = loop.time()

        with pytest.raises(OperationCancelled):
            await asyncio.wait_for(
                provider.run_batch([object(), object()], {}, cancel_signal=signal),
                timeout=0.25,
            )

        assert loop.time() - started_at < 0.1
        assert provider.calls == [0]

    asyncio.run(scenario())
