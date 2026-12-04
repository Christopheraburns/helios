"""The in-memory TraceStore and the background TraceWriter (trace burndown T.2)."""
import logging
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest

from helios_cortex.conformance import TraceStoreConformance
from helios_cortex.trace_store import MemoryTraceStore, TraceWriter
from helios_cortex.traces import QuestionRecord, TraceHeader, TraceStep

T0 = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)


class TestMemoryTraceStore(TraceStoreConformance):
    @pytest.fixture
    def trace_store(self):
        return MemoryTraceStore()


def header(trace_id="t-1"):
    return TraceHeader(trace_id=trace_id, owner="alice", started_at=T0, question=QuestionRecord(text="q?"))


def step(seq, trace_id="t-1"):
    return TraceStep(trace_id=trace_id, seq=seq, tool="run_query", outcome="ok",
                     started_at=T0 + timedelta(seconds=seq))


class Recording(MemoryTraceStore):
    """Remembers the size of each batch it was given."""

    def __init__(self):
        super().__init__()
        self.batches = []

    def write(self, headers, steps):
        self.batches.append(len(headers) + len(steps))
        super().write(headers, steps)


class Stuck(MemoryTraceStore):
    """Blocks every write until released, like a store that has stopped answering."""

    def __init__(self):
        super().__init__()
        self.release = threading.Event()
        self.entered = threading.Event()

    def write(self, headers, steps):
        self.entered.set()
        self.release.wait(10)
        super().write(headers, steps)


@pytest.fixture
def writers():
    made = []

    def make(store, **options):
        writer = TraceWriter(store, **options)
        made.append(writer)
        return writer

    yield make
    for writer in made:
        writer.close(timeout=2)


def test_items_reach_the_store_and_are_counted(writers):
    store = MemoryTraceStore()
    writer = writers(store)
    assert not writer.stats().running                 # no thread until there is something to write
    assert writer.submit_header(header())
    for seq in range(3):
        assert writer.submit_step(step(seq))
    assert writer.flush()
    assert [s.seq for s in store.get("t-1").steps] == [0, 1, 2]
    stats = writer.stats()
    assert (stats.written_headers, stats.written_steps, stats.dropped, stats.lost) == (1, 3, 0, 0)
    assert stats.running and stats.healthy and stats.queued == 0


def test_items_are_written_in_batches(writers):
    store = Recording()
    writer = writers(store, batch_size=3, interval=5)
    for seq in range(7):
        writer.submit_step(step(seq))
    assert writer.flush()
    assert sum(store.batches) == 7 and max(store.batches) <= 3


def test_a_batch_that_waits_long_enough_is_written_without_a_flush(writers):
    store = MemoryTraceStore()
    writer = writers(store, batch_size=100, interval=0.05)
    writer.submit_header(header())
    deadline = time.monotonic() + 5
    while store.get("t-1") is None and time.monotonic() < deadline:
        time.sleep(0.01)
    assert store.get("t-1") is not None


def test_a_full_queue_drops_and_counts_and_never_waits(writers, caplog):
    store = Stuck()
    writer = writers(store, capacity=2, batch_size=1)
    writer.submit_step(step(0))
    assert store.entered.wait(5)                      # the thread is stuck inside the store
    started = time.monotonic()
    with caplog.at_level(logging.WARNING, logger="helios_cortex.trace_store"):
        accepted = [writer.submit_step(step(seq)) for seq in range(1, 11)]
    assert time.monotonic() - started < 0.5           # a query is never slowed down
    assert accepted == [True, True] + [False] * 8
    assert writer.stats().dropped == 8 and not writer.stats().healthy
    assert "dropped 1 item" in caplog.text
    store.release.set()
    assert writer.flush()
    assert writer.stats().written_steps == 3


def test_a_failing_store_loses_the_batch_and_says_only_the_error_type(writers, caplog):
    class Broken(MemoryTraceStore):
        def write(self, headers, steps):
            raise ConnectionError("postgres://svc:hunter2@db.internal refused")

    writer = writers(Broken())
    with caplog.at_level(logging.WARNING, logger="helios_cortex.trace_store"):
        writer.submit_header(header())
        writer.submit_step(step(0))
        assert writer.flush()
    stats = writer.stats()
    assert (stats.lost, stats.failed_batches, stats.last_error) == (2, 1, "ConnectionError")
    assert not stats.healthy
    assert "hunter2" not in caplog.text and "ConnectionError" in caplog.text


def test_closing_writes_what_is_queued_and_drops_what_comes_after(writers):
    store = MemoryTraceStore()
    writer = writers(store, interval=60)
    writer.submit_header(header())
    writer.submit_step(step(0))
    writer.close()
    assert len(store.get("t-1").steps) == 1
    assert not writer.submit_step(step(1))
    assert writer.stats().dropped == 1 and not writer.stats().running


def test_flushing_an_idle_writer_returns_at_once(writers):
    assert writers(MemoryTraceStore()).flush(timeout=0.1)


def test_the_writer_checks_its_options():
    with pytest.raises(ValueError):
        TraceWriter(MemoryTraceStore(), capacity=0)
    with pytest.raises(ValueError):
        TraceWriter(MemoryTraceStore(), interval=0)
