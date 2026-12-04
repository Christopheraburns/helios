"""Tool calls recorded as traces (trace burndown T.3): which trace a call joins, what a step
keeps in each question-storage mode, and that no row value ever reaches the store."""
import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from helios_cortex import Caller
from helios_cortex.settings import Settings
from helios_cortex.trace_store import MemoryTraceStore, TraceWriter
from helios_cortex.traces import EVERYONE, TraceKeys, TraceQuery, canonical_result
from helios_serve import Stores, tools
from helios_serve.tracing import Tracer, placeholder_sql, tracer_from_settings

ALICE = Caller("alice")
BOB = Caller("bob")
KEY = "k" * 64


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


def traced(stores, clock, storage="text", keys=True):
    store = MemoryTraceStore()
    ring = TraceKeys({"k1": KEY.encode()}, "k1") if keys else None
    tracer = Tracer(writer=TraceWriter(store), store=store, keys=ring, question_storage=storage, clock=clock)
    return replace(stores, traces=tracer), store


def traces_of(stores, store, owner="alice"):
    assert stores.traces.writer.flush()
    return [store.get(s.trace_id) for s in store.list(TraceQuery(owner=owner))]


def ask_revenue_by_region(stores):
    tools.search_semantics(ALICE, stores, question="revenue by region")
    return tools.run_query(ALICE, stores, question="revenue by region", metrics=["revenue"],
                           dimensions=["shop.customers.c_region"],
                           filters=[{"column": "shop.customers.c_region", "op": "=", "value": "east"}])


def test_a_question_and_the_calls_after_it_make_one_trace(stores, clock):
    stores, store = traced(stores, clock)
    result = ask_revenue_by_region(stores)
    [trace] = traces_of(stores, store)
    assert trace.header.question.text == "revenue by region"
    assert trace.header.model == "shop" and trace.header.revision_id
    assert [(s.tool, s.linkage, s.outcome, s.owner) for s in trace.steps] == [
        ("search_semantics", "explicit", "ok", "alice"), ("run_query", "inferred", "ok", "alice")]
    assert result["trace_id"] == trace.trace_id
    assert trace.steps[1].question.text == "revenue by region" and not trace.steps[1].question_drift
    search, query = trace.steps
    assert {"kind": "metric", "name": "revenue", "dataset": "orders"} in search.observed["matches"]
    assert query.observed["fact"] == "shop.orders" and query.observed["joins"] == ["shop.customers"]
    assert query.observed["revision_id"] == trace.header.revision_id
    assert query.sql_text == result["sql"] and query.dialect == "duckdb"
    assert query.request["filters"][0]["value"] == "east"
    assert query.result.row_count == 1 and [c.name for c in query.result.columns] == ["c_region", "revenue"]
    assert stores.traces.keys.verify("result", canonical_result(result["columns"], result["rows"]), query.result.digest)
    assert query.execution.identity == "service" and query.execution.revision_id == trace.header.revision_id
    assert trace.status == "ok"


def test_a_new_question_starts_a_new_trace(stores, clock):
    stores, store = traced(stores, clock)
    tools.search_semantics(ALICE, stores, question="revenue by region")
    clock.advance(seconds=5)
    tools.search_semantics(ALICE, stores, question="how many orders")
    assert [t.header.question.text for t in traces_of(stores, store)] == ["how many orders", "revenue by region"]


def test_callers_are_kept_apart_and_a_quiet_spell_ends_a_trace(stores, clock):
    stores, store = traced(stores, clock)
    tools.search_semantics(ALICE, stores, question="revenue by region")
    tools.describe(BOB, stores, name="revenue")                          # bob's own trace, no question
    clock.advance(minutes=11)
    tools.describe(ALICE, stores, name="revenue")                        # too late to join alice's
    alice = traces_of(stores, store)
    assert [len(t.steps) for t in alice] == [1, 1]
    assert not alice[0].header.question.stated and alice[1].header.question.text == "revenue by region"
    [bob] = traces_of(stores, store, owner="bob")
    assert not bob.header.question.stated and bob.steps[0].linkage == "explicit"


def test_rejections_and_errors_are_steps_too(stores, clock):
    stores, store = traced(stores, clock)
    tools.search_semantics(ALICE, stores, question="total profit")
    tools.run_query(ALICE, stores, question="total profit", metrics=["profit"])
    tools.run_query(ALICE, stores, question="total profit", metrics=["revenue"])
    [trace] = traces_of(stores, store)
    assert [(s.outcome, s.error_code) for s in trace.steps] == [
        ("ok", None), ("rejected", "invalid_semantic_query"), ("ok", None)]
    assert trace.status == "recovered"


def test_a_tool_that_raises_is_recorded_and_still_raises(stores, clock):
    stores, store = traced(stores, clock)

    class Broken:
        def sources(self):
            raise RuntimeError("down")

    stores.models = Broken()
    with pytest.raises(RuntimeError):
        tools.list_models(ALICE, stores)
    [trace] = traces_of(stores, store)
    assert (trace.steps[0].outcome, trace.steps[0].error_code) == ("error", "RuntimeError")


@pytest.mark.parametrize("storage", ["hmac", "none"])
def test_withheld_questions_withhold_the_values_and_literals_too(stores, clock, storage):
    stores, store = traced(stores, clock, storage=storage)
    result = ask_revenue_by_region(stores)
    [trace] = traces_of(stores, store)
    assert trace.header.question.withheld
    assert (trace.header.question.digest is not None) is (storage == "hmac")
    query = trace.steps[1]
    assert query.request["filters"][0]["value"] == "?"
    assert "east" not in query.sql_text and "?" in query.sql_text
    assert query.sql_fingerprint.startswith("k1:")                     # keyed: a guess can't be checked
    everything = json.dumps([repr(s) for s in trace.steps] + [repr(trace.header)])
    assert "revenue by region" not in everything and "'east'" not in everything
    assert result["sql"] not in everything


def test_no_row_value_reaches_the_store(stores, clock):
    stores, store = traced(stores, clock)
    result = tools.run_query(ALICE, stores, question="revenue and orders by region", metrics=["revenue", "order_count"],
                             dimensions=["shop.customers.c_region"])
    [trace] = traces_of(stores, store)
    stored = repr(trace)
    values = [v for row in result["rows"] for v in row if isinstance(v, str)]
    assert values == [v for v in values if repr(v) not in stored] and len(values) == 4   # regions and revenues


def test_without_keys_text_mode_keeps_no_hashes(stores, clock):
    stores, store = traced(stores, clock, keys=False)
    tools.run_query(ALICE, stores, question="revenue", metrics=["revenue"])
    [trace] = traces_of(stores, store)
    assert trace.steps[0].result.digest is None and len(trace.steps[0].sql_fingerprint) == 64


def test_a_failing_tracer_never_fails_the_tool(stores, clock):
    stores, _ = traced(stores, clock)
    stores.traces.writer.submit_step = None        # recording blows up inside the tracer
    assert tools.list_models(ALICE, stores)["models"]


def test_placeholder_sql_removes_every_literal():
    sql = "SELECT a FROM t WHERE callsign = 'AFL538' AND alt > 3000 LIMIT 100"
    assert placeholder_sql(sql, "trino") == "SELECT a FROM t WHERE callsign = ? AND alt > ? LIMIT ?"
    assert placeholder_sql("not sql at all (", "trino") is None


def test_the_tracer_comes_from_the_trace_settings(tmp_path):
    def settings(**trace):
        return Settings(data_dir=tmp_path, trace=trace)

    assert tracer_from_settings(settings()) is None
    tracer = tracer_from_settings(settings(store="memory", keys={"k1": KEY}, question_storage="hmac"))
    assert tracer.writer is not None and tracer.keys.current == "k1"
    assert tracer.question_storage.value == "hmac"
    with pytest.raises(ValueError, match="T.13"):
        tracer_from_settings(settings(export=["otel"]))
    with pytest.raises(ValueError, match="unknown trace store 'mongo'"):
        tracer_from_settings(settings(store="mongo"))
    sqlite = tracer_from_settings(settings(store="sqlite"))
    assert type(sqlite.store).__name__ == "SqlTraceStore" and (tmp_path / "state" / "traces.db").exists()
    with pytest.raises(ValueError, match="needs trace keys"):
        settings(store="memory", question_storage="hmac")


def test_stores_from_settings_builds_the_tracer(tmp_path):
    built = Stores.from_settings(Settings(data_dir=tmp_path, trace={"store": "memory"}))
    assert isinstance(built.traces, Tracer)
    assert Stores.from_settings(Settings(data_dir=tmp_path)).traces is None


def test_every_caller_query_needs_an_explicit_scope(stores, clock):
    stores, store = traced(stores, clock)
    tools.list_models(ALICE, stores)
    tools.list_models(BOB, stores)
    assert stores.traces.writer.flush()
    assert len(store.list(TraceQuery(owner=EVERYONE))) == 2


# ---------------------------------------------------------------------------- linking (T.4)
def test_every_result_carries_the_trace_id_and_passing_it_back_joins_explicitly(stores, clock):
    stores, store = traced(stores, clock)
    found = tools.search_semantics(ALICE, stores, question="revenue by region")
    clock.advance(minutes=30)                                    # long after: inference would give up
    ran = tools.run_query(ALICE, stores, question="revenue by region", metrics=["revenue"], trace_id=found["trace_id"])
    described = tools.describe(ALICE, stores, name="revenue", trace_id=found["trace_id"])
    assert found["trace_id"] == ran["trace_id"] == described["trace_id"]
    [trace] = traces_of(stores, store)
    assert [s.linkage for s in trace.steps] == ["explicit", "explicit", "explicit"]
    assert [s.tool for s in trace.steps] == ["search_semantics", "run_query", "describe"]
    assert "trace_id" not in trace.steps[1].request


def test_a_different_question_on_a_passed_trace_is_flagged_not_split(stores, clock):
    stores, store = traced(stores, clock)
    found = tools.search_semantics(ALICE, stores, question="revenue by region")
    tools.run_query(ALICE, stores, question="how many orders were cancelled last week", metrics=["order_count"],
                    trace_id=found["trace_id"])
    [trace] = traces_of(stores, store)
    assert trace.steps[1].question_drift and trace.steps[1].question.text.startswith("how many orders")


def test_without_a_trace_id_a_different_question_starts_a_trace_and_a_similar_one_joins(stores, clock):
    stores, store = traced(stores, clock)
    tools.search_semantics(ALICE, stores, question="revenue by region")
    clock.advance(seconds=5)
    tools.run_query(ALICE, stores, question="Revenue by region, please", metrics=["revenue"])     # same question
    clock.advance(seconds=5)
    tools.run_query(ALICE, stores, question="how many orders were there", metrics=["order_count"])  # a new one
    newest, first = traces_of(stores, store)
    assert [s.tool for s in first.steps] == ["search_semantics", "run_query"]
    assert first.steps[1].linkage == "inferred"
    assert newest.header.question.text == "how many orders were there" and len(newest.steps) == 1


def test_sessions_keep_one_callers_chats_apart(stores, clock):
    stores, store = traced(stores, clock)
    window_a, window_b = Caller("alice", session_id="a"), Caller("alice", session_id="b")
    tools.search_semantics(window_a, stores, question="revenue by region")
    tools.describe(window_b, stores, name="revenue")
    tools.describe(window_a, stores, name="revenue")
    traces = traces_of(stores, store)
    by_session = {t.header.session_id: [s.tool for s in t.steps] for t in traces}
    assert by_session == {"a": ["search_semantics", "describe"], "b": ["describe"]}


def test_another_callers_trace_id_is_not_joined(stores, clock):
    stores, store = traced(stores, clock)
    alices = tools.search_semantics(ALICE, stores, question="revenue by region")["trace_id"]
    bobs = tools.describe(BOB, stores, name="revenue", trace_id=alices)["trace_id"]
    assert bobs != alices
    [alice] = traces_of(stores, store)
    assert [s.owner for s in alice.steps] == ["alice"]


def test_a_malformed_trace_id_is_ignored(stores, clock):
    stores, store = traced(stores, clock)
    assert tools.describe(ALICE, stores, name="revenue", trace_id="'; DROP TABLE traces --")["trace_id"].startswith("t-")


def test_a_trace_continued_by_another_process_stays_in_order(stores, clock):
    stores, store = traced(stores, clock)
    other = replace(stores, traces=Tracer(writer=TraceWriter(store), store=store, clock=clock))   # a second replica
    found = tools.search_semantics(ALICE, stores, question="revenue by region")
    clock.advance(seconds=1)
    tools.run_query(ALICE, other, question="revenue by region", metrics=["revenue"], trace_id=found["trace_id"])
    clock.advance(seconds=1)
    tools.describe(ALICE, stores, name="revenue", trace_id=found["trace_id"])
    assert other.traces.writer.flush()
    [trace] = traces_of(stores, store)
    assert [s.tool for s in trace.steps] == ["search_semantics", "run_query", "describe"]
    assert len({s.seq for s in trace.steps}) == 3


def test_query_tools_need_a_question(stores):
    for run in (tools.compile_query, tools.run_query):
        assert run(ALICE, stores, question="  ", metrics=["revenue"])["error"] == "question_required"
    assert "question" not in tools.query_values(ALICE, stores, metrics=["revenue"])     # optional for programs


# ---------------------------------------------------------------------------- snapshots (T.5)
def snapshotting(stores, mode, *, pinnable=True, fails=False):
    from helios_cortex.engines import Snapshots
    from helios_cortex.engines.duckdb_engine import DuckDBEngine

    path = stores.settings.connections["default"].options["path"]

    class Versioned(DuckDBEngine):
        def snapshots(self, tables, *, caller=None):
            if fails:
                raise ConnectionError("metadata unavailable")
            return Snapshots({t: "4471" for t in tables}, pinnable)

        def pin(self, sql, snapshots):
            return sql + " /* pinned */"              # DuckDB has no FOR VERSION AS OF; the call is what's checked

    settings = Settings(data_dir=stores.settings.data_dir,
                        connections={"default": {"engine": "duckdb", "path": path, "snapshots": mode}})
    return replace(stores, settings=settings, engines=lambda name: Versioned(path))


@pytest.mark.parametrize(("mode", "pinnable", "pinned"), [("pin", True, True), ("pin", False, False),
                                                          ("record", True, False)])
def test_a_traced_query_records_its_snapshots_and_pins_them_when_it_can(stores, clock, mode, pinnable, pinned):
    stores, store = traced(snapshotting(stores, mode, pinnable=pinnable), clock)
    result = tools.run_query(ALICE, stores, question="revenue", metrics=["revenue"])
    assert result["sql"].endswith("/* pinned */") is pinned
    [trace] = traces_of(stores, store)
    execution = trace.steps[0].execution
    assert dict(execution.snapshots) == {"shop.orders": "4471"} and execution.pins_data is pinned
    assert trace.steps[0].sql_text == result["sql"]


def test_snapshots_off_or_failing_leave_the_query_alone(stores, clock):
    for mode, fails in (("off", False), ("pin", True)):
        traced_stores, store = traced(snapshotting(stores, mode, fails=fails), clock)
        result = tools.run_query(ALICE, traced_stores, question="revenue", metrics=["revenue"])
        assert result["rows"] and "pinned" not in result["sql"]
        [trace] = traces_of(traced_stores, store)
        assert dict(trace.steps[0].execution.snapshots) == {}


def test_untraced_queries_read_no_snapshots(stores):
    untraced = snapshotting(stores, "pin")
    assert "pinned" not in tools.run_query(ALICE, untraced, question="revenue", metrics=["revenue"])["sql"]
