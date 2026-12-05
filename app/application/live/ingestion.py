"""Bounded, ordered batches for the live input journal."""

import asyncio
from collections import deque
from collections.abc import Awaitable, Callable
from concurrent.futures import Executor
from dataclasses import dataclass
from datetime import datetime
from time import monotonic_ns

from app.application.live.recovery import ClockDiscontinuity
from app.domain.live.events import InputEnvelope, InputKind, InputOrigin

_BATCH_WAIT_NS = 25_000_000
_MAX_BATCH = 100


class IngestionOverload(RuntimeError):
    """The runner must stop capture and record an explicit gap."""


@dataclass(frozen=True, slots=True)
class PendingInput:
    kind: InputKind
    origin: InputOrigin
    observed_at: datetime
    ingress_monotonic_ns: int
    connection_generation: int
    payload_json: bytes
    instrument_key: str | None = None
    source_at: datetime | None = None
    system_event_key: str | None = None
    quality: tuple[str, ...] = ()

    @property
    def budget_bytes(self) -> int:
        return (
            len(self.payload_json)
            + len((self.instrument_key or "").encode())
            + len((self.system_event_key or "").encode())
            + sum(len(code.encode()) for code in self.quality)
        )


class IngestionQueue:
    """A single-loop queue that accepts each normalized provider packet atomically."""

    def __init__(
        self,
        *,
        max_count: int = 4096,
        max_bytes: int = 16 * 1024 * 1024,
        max_age_ns: int = 1_000_000_000,
    ) -> None:
        if min(max_count, max_bytes, max_age_ns) < 1:
            raise ValueError("Ingestion queue budgets must be positive")
        self._max_count = max_count
        self._max_bytes = max_bytes
        self._max_age_ns = max_age_ns
        self._items: deque[PendingInput] = deque()
        self._bytes = 0
        self._closed = False
        self._changed = asyncio.Event()

    def _check_age(self, now_ns: int) -> None:
        if self._items and now_ns - self._items[0].ingress_monotonic_ns >= self._max_age_ns:
            raise IngestionOverload("Input queue exceeded its age budget")

    def offer(self, packet: tuple[PendingInput, ...]) -> None:
        if self._closed:
            raise RuntimeError("Input queue is closed")
        if not packet:
            return
        now = monotonic_ns()
        self._check_age(now)
        if any(
            event.ingress_monotonic_ns < 0 or event.ingress_monotonic_ns > now for event in packet
        ):
            raise ClockDiscontinuity("Incoming packet has an invalid local receipt clock")
        if any(now - event.ingress_monotonic_ns >= self._max_age_ns for event in packet):
            raise IngestionOverload("Incoming packet exceeded its age budget")
        times = [item.ingress_monotonic_ns for item in packet]
        if times != sorted(times) or (
            self._items and times[0] < self._items[-1].ingress_monotonic_ns
        ):
            raise ValueError("Input packets must be offered in receipt order")
        cost = sum(item.budget_bytes for item in packet)
        if len(self._items) + len(packet) > self._max_count or self._bytes + cost > self._max_bytes:
            raise IngestionOverload("Input queue exceeded its count or byte budget")
        self._items.extend(packet)
        self._bytes += cost
        self._changed.set()

    def close(self) -> None:
        """Stop admission and let the writer drain the still-eligible backlog."""
        self._closed = True
        self._changed.set()

    async def take_batch(self) -> tuple[PendingInput, ...]:
        while True:
            now = monotonic_ns()
            self._check_age(now)
            if self._items:
                remaining = (self._items[0].ingress_monotonic_ns + _BATCH_WAIT_NS - now) / 1e9
                if self._closed or len(self._items) >= _MAX_BATCH or remaining <= 0:
                    items = tuple(
                        self._items.popleft() for _ in range(min(_MAX_BATCH, len(self._items)))
                    )
                    self._bytes -= sum(item.budget_bytes for item in items)
                    return items
            elif self._closed:
                return ()
            else:
                remaining = None
            self._changed.clear()
            try:
                async with asyncio.timeout(remaining):
                    await self._changed.wait()
            except TimeoutError:
                continue


async def write_journal(
    queue: IngestionQueue,
    append: Callable[[tuple[PendingInput, ...]], tuple[InputEnvelope, ...]],
    deliver: Callable[[tuple[InputEnvelope, ...]], Awaitable[None]],
    *,
    executor: Executor,
) -> None:
    """Run one blocking journal transaction at a time, then publish committed inputs."""
    loop = asyncio.get_running_loop()
    while batch := await queue.take_batch():
        committed = await loop.run_in_executor(executor, append, batch)
        await deliver(committed)
