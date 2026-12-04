"""show_trace and list_traces (trace burndown T.8): the caller's latest trace by default,
scoped to its owner, every caller's only through the host's TraceAccess hook, the document
holding no row values, and looking at traces never becoming a trace."""
import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from helios_cortex import Caller
from helios_cortex.trace_store import MemoryTraceStore, TraceWriter
from helios_cortex.traces import (
    QuestionRecord,
    TraceAdministrators,
    TraceHeader,
    TraceKeys,
    TraceStep,
    trace_owner,
)
from helios_serve import tools
from helios_serve.trace_view import parse_since
from helios_serve.tracing import Tracer

ALICE = Caller("alice", session_id="s-alice")
BOB = Caller("bob")
AUDITOR = Caller("auditor")


class Clock:
    def __init__(self):
        self.now = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)

    def __call__(self):
        return self.now

    def advance(self, **delta):
        self.now += timedelta(**delta)


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def traced(stores, clock):
    store = MemoryTraceStore()
    tracer = Tracer(writer=TraceWriter(store, interval=30.0), store=store,
                    keys=TraceKeys({"k1": b"k" * 32}, "k1"), clock=clock)
    return replace(stores, traces=tracer)


def ask(stores, caller=ALICE, question="revenue by region"):
    tools.search_semantics(caller, stores, question=question)
    return tools.run_query(caller, stores, question=question, metrics=["revenue"],
                           dimensions=["shop.customers.c_region"],
                           filters=[{"column": "shop.customers.c_region", "op": "=", "value": "east"}])


def test_without_an_id_it_shows_the_callers_latest_trace(traced, clock):
    ask(traced, question="how many customers per country")
    clock.advance(minutes=1)
    answer = ask(traced)
    shown = tools.show_trace(ALICE, traced, format="json")   # the writer's queue is flushed first: read-your-writes
    assert shown["format"] == "json"
    trace = shown["trace"]
    assert trace["trace_id"] == answer["trace_id"] and trace["question"]["text"] == "revenue by region"
    assert [s["tool"] for s in trace["steps"]] == ["search_semantics", "run_query"]
    assert trace["status"] == "ok" and trace["hidden_steps"] == 0 and trace["version"] == 1
    query = trace["steps"][1]
    assert query["sql"]["text"] == answer["sql"] and query["sql"]["dialect"] == "duckdb"
    assert query["observed"]["fact"] == "shop.orders"
    assert query["result"]["row_count"] == len(answer["rows"]) and query["result"]["digest"].startswith("k1:")
    assert query["execution"]["identity"] == "service" and query["execution"]["pins_data"] is False
    assert json.loads(json.dumps(shown)) == shown                        # JSON as it stands


def test_the_document_holds_no_row_values(traced):
    answer = ask(traced)
    rendered = json.dumps(tools.show_trace(ALICE, traced))
    for row in answer["rows"]:
        for value in row:
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                assert f": {value}," not in rendered and f": {value}}}" not in rendered
    assert '"rows"' not in rendered


def test_a_trace_is_shown_by_its_id_to_its_owner_only(traced):
    mine = ask(traced)["trace_id"]
    assert tools.show_trace(ALICE, traced, trace_id=mine)["trace"]["owner"] == "alice"
    refused = tools.show_trace(BOB, traced, trace_id=mine)
    assert refused["error"] == "trace_not_found"                         # someone else's reads as missing
    assert refused == tools.show_trace(BOB, traced, trace_id="t-" + "0" * 32) | {
        "message": f"no trace {mine} of yours"}
    assert tools.show_trace(BOB, traced)["error"] == "trace_not_found"   # bob has none
    assert tools.show_trace(ALICE, traced, trace_id="'; DROP TABLE x")["error"] == "invalid_trace_id"


def test_an_administrator_sees_every_trace_through_the_hook(traced):
    mine = ask(traced)["trace_id"]
    ask(traced, BOB, question="customers by region")
    assert tools.show_trace(AUDITOR, traced, trace_id=mine)["error"] == "trace_not_found"
    assert tools.list_traces(AUDITOR, traced, all_callers=True)["error"] == "authorization_denied"
    admin = replace(traced, trace_access=TraceAdministrators(["auditor"]))
    assert tools.show_trace(AUDITOR, admin, trace_id=mine)["trace"]["owner"] == "alice"
    everyone = tools.list_traces(AUDITOR, admin, all_callers=True)["traces"]
    assert sorted(t["owner"] for t in everyone) == ["alice", "bob"]
    assert tools.list_traces(AUDITOR, admin)["traces"] == []             # without all_callers: their own


def test_a_step_another_caller_attached_is_hidden_from_the_owner(traced, clock):
    """From another process the tracer can't refuse a passed id; the viewer hides the step."""
    store = traced.traces.store
    header = TraceHeader(trace_id="t-" + "a" * 32, owner="alice", started_at=clock(),
                         question=QuestionRecord(text="q?"))
    step = TraceStep(trace_id=header.trace_id, seq=1, tool="run_query", started_at=clock(), outcome="ok",
                     owner="alice")
    intruder = replace(step, seq=2, owner="bob", request={"metrics": ["salaries"]})
    store.write([header], [step, intruder])
    shown = tools.show_trace(ALICE, traced, trace_id=header.trace_id)["trace"]
    assert [s["owner"] for s in shown["steps"]] == ["alice"] and shown["hidden_steps"] == 1
    admin = replace(traced, trace_access=TraceAdministrators(["auditor"]))
    assert len(tools.show_trace(AUDITOR, admin, trace_id=header.trace_id)["trace"]["steps"]) == 2


def test_list_traces_filters_and_is_newest_first(traced, clock):
    ask(traced, question="how many orders per country")
    clock.advance(hours=2)
    tools.run_query(ALICE, traced, question="revenue by nowhere", metrics=["no_such_metric"])
    listed = tools.list_traces(ALICE, traced)
    assert listed["count"] == 2
    assert [t["question"]["text"] for t in listed["traces"]] == ["revenue by nowhere", "how many orders per country"]
    assert listed["traces"][0]["status"] == "failed" and listed["traces"][1]["step_count"] == 2
    assert [t["status"] for t in tools.list_traces(ALICE, traced, since="1h")["traces"]] == ["failed"]
    assert tools.list_traces(ALICE, traced, contains="ORDERS")["count"] == 1
    assert tools.list_traces(ALICE, traced, status="ok")["count"] == 1
    assert tools.list_traces(ALICE, traced, limit=1)["count"] == 1
    assert tools.list_traces(BOB, traced)["count"] == 0
    assert tools.list_traces(ALICE, traced, since="last tuesday")["error"] == "invalid_argument"


def test_looking_at_traces_is_audited_but_never_traced(traced):
    answer = ask(traced)
    tools.show_trace(ALICE, traced)
    tools.list_traces(ALICE, traced)
    assert tools.show_trace(ALICE, traced)["trace"]["trace_id"] == answer["trace_id"]
    assert tools.list_traces(ALICE, traced)["count"] == 1
    assert "trace_id" not in tools.list_traces(ALICE, traced)
    actions = [r.action for r in traced.audit.records]
    assert actions.count("show_trace") == 2 and actions.count("list_traces") == 3


def test_without_a_store_the_tools_say_so(stores):
    assert tools.show_trace(ALICE, stores)["error"] == "traces_unavailable"
    assert tools.list_traces(ALICE, stores)["error"] == "traces_unavailable"


def test_a_caller_known_only_by_a_token_owns_its_traces(traced):
    one, two = Caller(token="jwt-one"), Caller(token="jwt-two")
    ask(traced, one)
    assert trace_owner(one).startswith("token:") and "jwt" not in trace_owner(one)
    assert tools.list_traces(one, traced)["count"] == 1
    assert tools.list_traces(two, traced)["count"] == 0
    assert tools.list_traces(None, traced)["count"] == 0                 # nor the service


def test_since_takes_a_duration_or_a_time():
    now = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)
    assert parse_since("30m", now) == now - timedelta(minutes=30)
    assert parse_since("7d", now) == now - timedelta(days=7)
    assert parse_since("2026-12-01T00:00:00Z", now) == datetime(2026, 12, 1, tzinfo=timezone.utc)
    assert parse_since("2026-12-01", now) == datetime(2026, 12, 1, tzinfo=timezone.utc)
    with pytest.raises(ValueError):
        parse_since("soon", now)


# ---------------------------------------------------------------------------- pictures (T.9)
def test_show_trace_draws_an_svg_by_default(traced):
    answer = ask(traced)
    shown = tools.show_trace(ALICE, traced)
    assert shown["format"] == "svg" and shown["trace"]["trace_id"] == answer["trace_id"]
    view = shown["view"]
    assert view["mime_type"] == "image/svg+xml" and view["text"].startswith("<svg")
    assert view["uri"] == f"ui://helios/trace/{answer['trace_id']}"
    assert tools.show_trace(ALICE, traced, format="mermaid")["view"]["text"].startswith("flowchart TD")
    page = tools.show_trace(ALICE, traced, format="html")["view"]
    assert page["mime_type"] == "text/html" and "<svg" in page["text"]
    assert "view" not in tools.show_trace(ALICE, traced, format="json")


class Snapshotting:
    """An engine that recorded snapshots and answers whether they still exist."""

    identity_mode = None

    def __init__(self, exists):
        self.exists = exists
        self.asked = []

    def snapshots_exist(self, snapshots, *, caller=None):
        self.asked.append((dict(snapshots), caller))
        return {t: self.exists for t in snapshots} if self.exists is not None else None


def with_snapshots(traced, clock):
    store = traced.traces.store
    header = TraceHeader(trace_id="t-" + "b" * 32, owner="alice", started_at=clock(),
                         question=QuestionRecord(text="q?"), model="shop")
    from helios_cortex.traces import ExecutionFingerprint

    step = TraceStep(trace_id=header.trace_id, seq=1, tool="run_query", started_at=clock(), outcome="ok",
                     owner="alice", execution=ExecutionFingerprint("f" * 64, "r1", "user:alice",
                                                                   snapshots={"lake.events": "42"}))
    store.write([header], [step])
    return header.trace_id


@pytest.mark.parametrize(("exists", "verifiable"), [(True, True), (False, False), (None, None)])
def test_a_step_says_whether_its_snapshots_still_exist(traced, clock, exists, verifiable):
    trace_id = with_snapshots(traced, clock)
    engine = Snapshotting(exists)
    traced = replace(traced, engines=lambda connection: engine)
    shown = tools.show_trace(ALICE, traced, trace_id=trace_id, format="json")
    assert shown["trace"]["steps"][0]["execution"]["verifiable"] is verifiable
    assert engine.asked == [({"lake.events": "42"}, ALICE)]              # read as the viewer


def test_a_failing_snapshot_check_never_fails_the_view(traced, clock):
    trace_id = with_snapshots(traced, clock)

    class Broken(Snapshotting):
        def snapshots_exist(self, snapshots, *, caller=None):
            raise RuntimeError("metastore down")

    traced = replace(traced, engines=lambda connection: Broken(True))
    shown = tools.show_trace(ALICE, traced, trace_id=trace_id)
    assert shown["trace"]["steps"][0]["execution"]["verifiable"] is None and shown["view"]["text"]
