from __future__ import annotations

import pytest

from cubie.vram.cancel import CancelSignal, OperationCancelled


def test_cancel_signal_starts_uncancelled() -> None:
    signal = CancelSignal()

    assert signal.is_cancelled() is False


def test_cancel_signal_cancel_sets_cancelled() -> None:
    signal = CancelSignal()

    signal.cancel()

    assert signal.is_cancelled() is True


def test_cancel_signal_raise_if_cancelled_raises() -> None:
    signal = CancelSignal()
    signal.cancel()

    with pytest.raises(OperationCancelled):
        signal.raise_if_cancelled()


def test_cancel_signal_cancel_is_idempotent() -> None:
    signal = CancelSignal()

    signal.cancel()
    signal.cancel()

    assert signal.is_cancelled() is True
