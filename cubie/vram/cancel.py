from __future__ import annotations

import asyncio


class OperationCancelled(Exception):
    """Raised when cooperative cancellation has been requested."""


class CancelSignal:
    """Single-shot cooperative cancellation signal."""

    __slots__ = ("_event",)

    def __init__(self) -> None:
        self._event = asyncio.Event()

    def cancel(self) -> None:
        self._event.set()

    def is_cancelled(self) -> bool:
        return self._event.is_set()

    def raise_if_cancelled(self) -> None:
        if self.is_cancelled():
            raise OperationCancelled("operation cancelled")


__all__ = ("CancelSignal", "OperationCancelled")
