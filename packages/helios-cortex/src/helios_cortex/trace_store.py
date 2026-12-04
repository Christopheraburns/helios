"""The in-memory TraceStore, and the writer that feeds any TraceStore without slowing a query
(trace burndown T.2).

``TraceWriter`` sits between the tools and the store. A tool hands it a header or a step
and returns at once: the item goes into a bounded queue, and one background thread writes
the queue to the store in batches. When the queue is full the item is dropped and counted,
never waited for (TD.7), so a slow or broken store costs traces, not answers. ``stats()``
says how many were written, dropped or lost to failed writes; ``helios_serve.health``
reports them.

``MemoryTraceStore`` keeps everything in a dict, for tests and a laptop. It is the
reference the conformance suite (``helios_cortex.conformance.TraceStoreConformance``)
describes; real deployments use the SQL store (``helios_cortex.trace_sql``: SQLite or PostgreSQL).
"""
from __future__ import annotations

import atexit
import logging
import queue
import threading
import time
import weakref
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from helios_cortex.traces import (
    EVERYONE,
    Pin,
    Trace,
    TraceHeader,
    TraceQuery,
    TraceStep,
    TraceSink,
    TraceStore,
    TraceSummary,
)

LOGGER = logging.getLogger(__name__)

# ---------------------------------------------------------------------------- memory store


class MemoryTraceStore:
    """Every trace in memory, until the process ends. Thread-safe."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._headers: dict[str, TraceHeader] = {}
        self._steps: dict[str, dict[int, TraceStep]] = {}
        self._pins: dict[str, Pin] = {}

    def write(self, headers: Sequence[TraceHeader], steps: Sequence[TraceStep]) -> None:
        with self._lock:
            for header in headers:
                self._headers.setdefault(header.trace_id, header)
            for step in steps:
                self._steps.setdefault(step.trace_id, {}).setdefault(step.seq, step)

    def get(self, trace_id: str) -> Trace | None:
        with self._lock:
            return self._trace(trace_id)

    def latest(self, owner: str | None, *, session_id: str | None = None,
               since: datetime | None = None) -> TraceHeader | None:
        with self._lock:
            matching = [h for h in self._headers.values()
                        if h.owner == owner
                        and (session_id is None or h.session_id == session_id)
                        and (since is None or h.started_at >= since)]
        return max(matching, key=lambda h: h.started_at, default=None)

    def list(self, query: TraceQuery) -> list[TraceSummary]:
        with self._lock:
            traces = [t for t in (self._trace(i) for i in self._headers) if t is not None]
        needle = query.contains.casefold() if query.contains else None
        found = [t.summary() for t in traces
                 if (query.owner is EVERYONE or t.header.owner == query.owner)
                 and (query.since is None or t.header.started_at >= query.since)
                 and (query.until is None or t.header.started_at < query.until)
                 and (query.session_id is None or t.header.session_id == query.session_id)
                 and (query.status is None or t.status == query.status)
                 and (needle is None or (t.header.question.text is not None
                                         and needle in t.header.question.text.casefold()))]
        found.sort(key=lambda s: s.started_at, reverse=True)
        return found[:query.limit]

    def pin(self, trace_id: str, pin: Pin) -> bool:
        with self._lock:
            if trace_id not in self._headers:
                return False
            self._pins[trace_id] = pin
            return True

    def unpin(self, trace_id: str) -> bool:
        with self._lock:
            return self._pins.pop(trace_id, None) is not None

    def _trace(self, trace_id: str) -> Trace | None:
        header = self._headers.get(trace_id)
        if header is None:
            return None
        return Trace(header, tuple(self._steps.get(trace_id, {}).values()), self._pins.get(trace_id))


def trace_store_for(location: str, *, upgrade: bool | None = None) -> TraceStore:
    """The TraceStore ``[trace] store`` names: ``memory``, or a SQLAlchemy URL (``sqlite:///...``,
    ``postgresql+psycopg://...``; Settings turns ``sqlite`` into ``<data_dir>/state/traces.db``).
    SQLite is upgraded to the current schema here; PostgreSQL only when ``upgrade`` says so."""
    if location == "memory":
        return MemoryTraceStore()
    if "://" in location:
        from helios_cortex.trace_sql import sql_trace_store

        return sql_trace_store(location, upgrade=upgrade)
    raise ValueError(f"unknown trace store {location!r}: this Helios knows 'memory', 'sqlite' and SQLAlchemy URLs")


# ---------------------------------------------------------------------------- writer


@dataclass(frozen=True)
class TraceWriterStats:
    """What the writer has done since it started. ``dropped``: refused because the queue
    was full or the writer closed. ``lost``: taken from the queue but in a batch the store
    failed to write. ``last_error``: the type of the store's last exception (never its
    message, which can name a host or carry a credential)."""

    queued: int
    capacity: int
    written_headers: int
    written_steps: int
    dropped: int
    lost: int
    failed_batches: int
    last_error: str | None
    running: bool

    @property
    def healthy(self) -> bool:
        return self.dropped == 0 and self.lost == 0


class _Flush:
    def __init__(self) -> None:
        self.done = threading.Event()


_STOP = object()


def _close_at_exit(ref: weakref.ref[TraceWriter]) -> None:
    writer = ref()
    if writer is not None:
        writer.close(timeout=2.0)


class TraceWriter:
    """Writes headers and steps to ``store`` (any TraceSink) in the background, in batches.

    ``capacity`` bounds the queue; ``batch_size`` and ``interval`` (seconds) decide when a
    batch is written: when it is full, or when its oldest item has waited ``interval``.
    The thread starts with the first item, and is closed (its queue written) when the
    process exits, or by ``close()``."""

    def __init__(self, store: TraceSink, *, capacity: int = 10_000, batch_size: int = 500,
                 interval: float = 1.0) -> None:
        if capacity < 1 or batch_size < 1 or interval <= 0:
            raise ValueError("capacity and batch_size must be at least 1, interval above 0")
        self.store = store
        self.batch_size = batch_size
        self.interval = interval
        self._queue: queue.Queue[object] = queue.Queue(maxsize=capacity)
        self._capacity = capacity
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._closed = False
        self._written_headers = self._written_steps = 0
        self._dropped = self._lost = self._failed_batches = 0
        self._last_error: str | None = None

    # -- submitting (never blocks)
    def submit_header(self, header: TraceHeader) -> bool:
        """Queue a new trace. False when it was dropped."""
        return self._submit(header)

    def submit_step(self, step: TraceStep) -> bool:
        """Queue a step. False when it was dropped."""
        return self._submit(step)

    def _submit(self, item: TraceHeader | TraceStep) -> bool:
        if self._closed:
            self._count_drop()
            return False
        self._start()
        try:
            self._queue.put_nowait(item)
        except queue.Full:
            self._count_drop()
            return False
        return True

    def _count_drop(self) -> None:
        with self._lock:
            self._dropped += 1
            dropped = self._dropped
        if dropped == 1 or dropped % 1000 == 0:
            LOGGER.warning("trace writer dropped %d item(s): the queue is full or the writer is closed", dropped)

    # -- control
    def flush(self, timeout: float = 5.0) -> bool:
        """Wait until everything queued before this call is written (or lost). False on timeout."""
        if self._thread is None or not self._thread.is_alive():
            return self._queue.empty()
        marker = _Flush()
        try:
            self._queue.put(marker, timeout=timeout)
        except queue.Full:
            return False
        return marker.done.wait(timeout)

    def close(self, timeout: float = 5.0) -> None:
        """Write what is queued and stop. Items submitted afterwards are dropped."""
        self._closed = True
        thread = self._thread
        if thread is None or not thread.is_alive():
            return
        try:
            self._queue.put(_STOP, timeout=timeout)
        except queue.Full:
            LOGGER.warning("trace writer could not stop within %.1fs; %d item(s) not written",
                           timeout, self._queue.qsize())
            return
        thread.join(timeout)

    def stats(self) -> TraceWriterStats:
        with self._lock:
            return TraceWriterStats(
                queued=self._queue.qsize(), capacity=self._capacity,
                written_headers=self._written_headers, written_steps=self._written_steps,
                dropped=self._dropped, lost=self._lost, failed_batches=self._failed_batches,
                last_error=self._last_error,
                running=self._thread is not None and self._thread.is_alive())

    # -- the background thread
    def _start(self) -> None:
        if self._thread is not None:
            return
        with self._lock:
            if self._thread is None:
                thread = threading.Thread(target=self._run, name="helios-trace-writer", daemon=True)
                thread.start()
                self._thread = thread
                atexit.register(_close_at_exit, weakref.ref(self))

    def _run(self) -> None:
        pending: list[TraceHeader | TraceStep] = []
        oldest = 0.0
        while True:
            wait = self.interval - (time.monotonic() - oldest) if pending else None
            try:
                item = self._queue.get(timeout=max(wait, 0.0) if wait is not None else None)
            except queue.Empty:
                item = None
            if isinstance(item, (TraceHeader, TraceStep)):
                if not pending:
                    oldest = time.monotonic()
                pending.append(item)
                if len(pending) < self.batch_size:
                    continue
            # a full batch, a batch that has waited long enough, a flush, or stop
            if pending:
                self._write(pending)
                pending = []
            if isinstance(item, _Flush):
                item.done.set()
            elif item is _STOP:
                return

    def _write(self, items: list[TraceHeader | TraceStep]) -> None:
        headers = [i for i in items if isinstance(i, TraceHeader)]
        steps = [i for i in items if isinstance(i, TraceStep)]
        try:
            self.store.write(headers, steps)
        except Exception as exc:
            LOGGER.warning("trace store %s failed to write %d item(s): %s",
                           type(self.store).__name__, len(items), type(exc).__name__)
            with self._lock:
                self._lost += len(items)
                self._failed_batches += 1
                self._last_error = type(exc).__name__
            return
        with self._lock:
            self._written_headers += len(headers)
            self._written_steps += len(steps)


__all__ = ["MemoryTraceStore", "TraceWriter", "TraceWriterStats", "trace_store_for"]
