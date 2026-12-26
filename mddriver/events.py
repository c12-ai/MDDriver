"""Thread-safe fan-out of runtime events to asyncio subscribers (SSE streams and async long polls)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, suppress
from threading import Lock
from typing import Any
from uuid import uuid4

Event = tuple[int, str, dict[str, Any]]
QUEUE_SIZE = 128


def _put_coalesced(queue: asyncio.Queue[Event], item: Event) -> None:
    """Never block a producer: a slow consumer loses its oldest event instead."""
    if queue.full():
        with suppress(asyncio.QueueEmpty):
            queue.get_nowait()
    with suppress(asyncio.QueueFull):
        queue.put_nowait(item)


class EventBus:
    def __init__(self) -> None:
        self._lock = Lock()
        self._seq = 0
        self.generation = uuid4().hex
        self._subscribers: set[tuple[asyncio.AbstractEventLoop, asyncio.Queue[Event]]] = set()
        self._global_streams = 0

    @property
    def sequence(self) -> int:
        with self._lock:
            return self._seq

    @property
    def has_global_subscribers(self) -> bool:
        with self._lock:
            return self._global_streams > 0

    def publish(self, event: str, data: dict[str, Any]) -> int:
        with self._lock:
            self._seq += 1
            seq = self._seq
            subscribers = list(self._subscribers)
        for loop, queue in subscribers:
            with suppress(RuntimeError):  # the subscriber's loop may already be closed
                loop.call_soon_threadsafe(_put_coalesced, queue, (seq, event, data))
        return seq

    @asynccontextmanager
    async def subscribe(self, *, global_stream: bool = False) -> AsyncGenerator[asyncio.Queue[Event], None]:
        entry = (asyncio.get_running_loop(), asyncio.Queue[Event](maxsize=QUEUE_SIZE))
        with self._lock:
            self._subscribers.add(entry)
            if global_stream:
                self._global_streams += 1
        try:
            yield entry[1]
        finally:
            with self._lock:
                self._subscribers.discard(entry)
                if global_stream:
                    self._global_streams -= 1


__all__ = ["EventBus"]
