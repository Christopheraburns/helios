"""The SQL trace store (trace burndown T.6): the conformance suite on SQLite (a file and in
memory) and on PostgreSQL when HELIOS_TEST_POSTGRES names a database URL, every field
round-tripped, SQL texts kept once, the schema a retention job relies on, and the schema
version checked before use.

    docker run -d -e POSTGRES_PASSWORD=helios -p 127.0.0.1:25432:5432 postgres:17
    HELIOS_TEST_POSTGRES=postgresql+psycopg://postgres:helios@127.0.0.1:25432/postgres uv run pytest ...
"""
import os
from datetime import datetime, timedelta, timezone

import pytest
import sqlalchemy as sa

from helios_cortex.conformance import TraceStoreConformance
from helios_cortex.settings import Settings
from helios_cortex.trace_sql import (
    VERSION_TABLE,
    SqlTraceStore,
    TraceStoreNotReady,
    metadata,
    sql_trace_store,
)
from helios_cortex.trace_store import TraceWriter, trace_store_for
from helios_cortex.traces import (
    Column,
    ExecutionFingerprint,
    Pin,
    QuestionRecord,
    ResultSummary,
    TraceHeader,
    TraceKeys,
    TraceQuery,
    TraceStep,
)

POSTGRES = os.environ.get("HELIOS_TEST_POSTGRES")
T0 = datetime(2026, 12, 4, 23, 59, 30, 123456, tzinfo=timezone.utc)
KEYS = TraceKeys({"k1": b"a" * 32}, "k1")


def drop_traces(url):
    engine = sa.create_engine(url)
    with engine.begin() as connection:
        metadata.drop_all(connection)
        connection.execute(sa.text(f"DROP TABLE IF EXISTS {VERSION_TABLE}"))
    engine.dispose()


@pytest.fixture(params=["sqlite-file", "sqlite-memory", "postgres"])
def store(request, tmp_path):
    if request.param == "sqlite-file":
        found = sql_trace_store(f"sqlite:///{tmp_path / 'state' / 'traces.db'}")
    elif request.param == "sqlite-memory":
        found = sql_trace_store("sqlite://")
    else:
        if not POSTGRES:
            pytest.skip("set HELIOS_TEST_POSTGRES to a PostgreSQL URL to run against PostgreSQL")
        drop_traces(POSTGRES)
        found = sql_trace_store(POSTGRES, upgrade=True)
    yield found
    found.close()
    if request.param == "postgres":
        drop_traces(POSTGRES)


class TestSqlTraceStore(TraceStoreConformance):
    @pytest.fixture
    def trace_store(self, store):
        return store


# ---------------------------------------------------------------------------- every field
def full_trace():
    question = QuestionRecord.of("all flight history on AFL538", "text", KEYS)
    header = TraceHeader(trace_id="t-" + "a" * 32, owner="alice", started_at=T0, question=question,
                         model="horus_lake", revision_id="r7", session_id="mcp-7")
    search = TraceStep(trace_id=header.trace_id, seq=1, tool="search_semantics", started_at=T0, outcome="ok",
                       duration_ms=12.5, owner="alice", observed={"matches": [{"kind": "metric", "name": "n"}]})
    run = TraceStep(
        trace_id=header.trace_id, seq=2, tool="run_query", started_at=T0 + timedelta(seconds=1), outcome="ok",
        linkage="inferred", duration_ms=840.25, owner="alice",
        question=QuestionRecord.of("AFL538 positions", "hmac", KEYS), question_drift=True,
        request={"metrics": ["position_observations"], "filters": [{"column": "c", "op": "=", "value": "?"}]},
        observed={"fact": "aircraft_positions", "joins": ["aircraft"], "revision_id": "r7"},
        sql_fingerprint="k1:" + "f" * 64, sql_text="SELECT n FROM t WHERE callsign = ?", dialect="trino",
        execution=ExecutionFingerprint(sql_fingerprint="k1:" + "f" * 64, revision_id="r7", identity="user:alice",
                                       snapshots={"lake.events": "7023"}, pinned=False),
        result=ResultSummary(row_count=5, truncated=True, columns=(Column("callsign", "varchar"), Column("n")),
                             digest=KEYS.digest("result", b"rows")))
    failed = TraceStep(trace_id=header.trace_id, seq=3, tool="run_query", started_at=T0 + timedelta(seconds=2),
                       outcome="error", error_code="query_unavailable")
    return header, (search, run, failed)


def test_every_field_survives_the_round_trip(store):
    header, steps = full_trace()
    store.write([header], steps)
    trace = store.get(header.trace_id)
    assert trace.header == header
    assert trace.steps == steps                              # every compared field, timestamps to the microsecond
    for stored, written in zip(trace.steps, steps):
        assert stored.request == written.request and stored.observed == written.observed
        assert stored.sql_text == written.sql_text
    assert trace.steps[1].execution.key() == steps[1].execution.key()
    assert trace.steps[1].question.withheld and trace.steps[2].question is None


def test_each_sql_text_is_kept_once(store):
    header, steps = full_trace()
    again = TraceStep(trace_id=header.trace_id, seq=4, tool="run_query", started_at=T0 + timedelta(seconds=3),
                      outcome="ok", sql_fingerprint=steps[1].sql_fingerprint, sql_text=steps[1].sql_text)
    store.write([header], [*steps, again])
    with store._engine.connect() as c:
        assert c.execute(sa.text("SELECT count(*) FROM helios_trace_sql")).scalar() == 1
    assert store.get(header.trace_id).steps[-1].sql_text == "SELECT n FROM t WHERE callsign = ?"


def test_a_retention_job_can_drop_whole_days_and_skip_pins(store):
    """The documented contract (docs/trace-store.md): delete by day, never a pinned trace."""
    header, steps = full_trace()
    later = TraceHeader(trace_id="t-" + "b" * 32, owner="alice", started_at=T0 + timedelta(days=2),
                        question=QuestionRecord(text="q?"))
    held = TraceHeader(trace_id="t-" + "c" * 32, owner="alice", started_at=T0, question=QuestionRecord(text="q?"))
    store.write([header, later, held], steps)
    store.pin(held.trace_id, Pin(by="auditor", at=T0, reason="legal hold"))
    cutoff = (T0 + timedelta(days=1)).date().isoformat()
    with store._engine.begin() as c:
        c.execute(sa.text("DELETE FROM helios_trace_steps WHERE trace_id IN (SELECT trace_id FROM helios_traces "
                          "WHERE day < :cutoff AND pinned_at IS NULL)"), {"cutoff": cutoff})
        c.execute(sa.text("DELETE FROM helios_traces WHERE day < :cutoff AND pinned_at IS NULL"), {"cutoff": cutoff})
    assert store.get(header.trace_id) is None
    assert store.get(later.trace_id) is not None and store.get(held.trace_id).pin is not None
    assert [s.trace_id for s in store.list(TraceQuery(owner="alice"))] == [later.trace_id, held.trace_id]


def test_contains_matches_text_literally(store):
    store.write([TraceHeader(trace_id="t-1", owner="alice", started_at=T0, question=QuestionRecord(text="100% of jets")),
                 TraceHeader(trace_id="t-2", owner="alice", started_at=T0, question=QuestionRecord(text="1000 jets"))], [])
    assert [s.trace_id for s in store.list(TraceQuery(owner="alice", contains="0%"))] == ["t-1"]
    assert [s.trace_id for s in store.list(TraceQuery(owner="alice", contains="_"))] == []


def test_the_writer_feeds_the_store(store):
    header, steps = full_trace()
    writer = TraceWriter(store, interval=0.01)
    writer.submit_header(header)
    for step in steps:
        writer.submit_step(step)
    assert writer.flush()
    writer.close()
    assert writer.stats().written_steps == 3 and writer.stats().healthy
    assert len(store.get(header.trace_id).steps) == 3


# ---------------------------------------------------------------------------- schema
def test_the_schema_is_checked_before_use(tmp_path):
    url = f"sqlite:///{tmp_path / 'traces.db'}"
    store = SqlTraceStore(url)
    assert store.current_revision() is None
    with pytest.raises(TraceStoreNotReady, match="helios traces upgrade"):
        store.get("t-1")
    store.upgrade()
    assert store.current_revision() == store.head_revision() == "0001_traces"
    assert store.get("t-1") is None
    store.close()


def test_the_migration_builds_the_schema_the_tables_describe(tmp_path):
    store = sql_trace_store(f"sqlite:///{tmp_path / 'traces.db'}")
    inspector = sa.inspect(store._engine)
    for table in metadata.sorted_tables:
        assert {c["name"] for c in inspector.get_columns(table.name)} == set(table.c.keys())
        assert {i["name"] for i in inspector.get_indexes(table.name)} == {i.name for i in table.indexes}
    store.close()


def test_a_failed_write_is_counted_not_raised(tmp_path):
    writer = TraceWriter(SqlTraceStore(f"sqlite:///{tmp_path / 'never-upgraded.db'}"), interval=0.01)
    header, _ = full_trace()
    writer.submit_header(header)
    assert writer.flush()
    writer.close()
    assert writer.stats().lost == 1 and writer.stats().last_error == "TraceStoreNotReady"


# ---------------------------------------------------------------------------- choosing the store
def test_sqlite_means_the_file_beside_the_registry(tmp_path):
    settings = Settings(data_dir=tmp_path / "data", trace={"store": "sqlite"})
    url = settings.trace.store.get_secret_value()
    assert url == f"sqlite:///{tmp_path / 'data' / 'state' / 'traces.db'}"
    store = trace_store_for(url)
    assert isinstance(store, SqlTraceStore) and (tmp_path / "data" / "state" / "traces.db").exists()
    assert store.current_revision() == "0001_traces"                  # SQLite is upgraded by itself
    store.close()


def test_a_relative_sqlite_path_in_a_config_file_means_beside_the_file(tmp_path):
    (tmp_path / "helios.toml").write_text('[trace]\nstore = "sqlite:///traces/t.db"\n')
    settings = Settings.from_file(tmp_path / "helios.toml")
    assert settings.trace.store.get_secret_value() == f"sqlite:///{tmp_path / 'traces' / 't.db'}"


def test_a_shared_database_is_left_for_the_operator_to_upgrade(tmp_path, monkeypatch):
    upgraded = []
    monkeypatch.setattr(SqlTraceStore, "upgrade", lambda self, revision="head": upgraded.append(revision))
    monkeypatch.setattr(SqlTraceStore, "__init__", lambda self, url, engine=None: None)
    sql_trace_store("postgresql+psycopg://svc:hunter2@db/traces")
    assert upgraded == []
    sql_trace_store("postgresql+psycopg://svc:hunter2@db/traces", upgrade=True)
    assert upgraded == ["head"]


def test_the_password_never_shows(tmp_path):
    store = SqlTraceStore("sqlite:///" + str(tmp_path / "t.db"))
    assert "t.db" in repr(store)
    pytest.importorskip("psycopg")
    remote = SqlTraceStore("postgresql+psycopg://svc:hunter2@db.example.com/traces")
    assert "hunter2" not in repr(remote) and "db.example.com" in repr(remote)


def test_an_unknown_store_is_refused():
    with pytest.raises(ValueError, match="unknown trace store 'mongo'"):
        trace_store_for("mongo")
