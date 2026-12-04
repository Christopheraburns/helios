"""SqlTraceStore: traces in SQLite or PostgreSQL, through SQLAlchemy (trace burndown T.6, TD.8).

    SqlTraceStore("sqlite:////home/me/.local/share/helios/state/traces.db")
    SqlTraceStore("postgresql+psycopg://helios@db.example.com/helios")

The store is independent of whatever Helios queries: a deployment on Trino, DuckDB or
Impala keeps its traces in the same three tables. ``[trace] store = "sqlite"`` is the file
``<data_dir>/state/traces.db``, beside the registry.

The schema is a contract a deployer's retention job can rely on (``docs/trace-store.md``):

- ``helios_traces``: one row per trace, with its question and pin. ``day`` (the UTC day it
  started) is indexed so a job can delete whole days; skip rows with ``pinned_at`` set.
- ``helios_trace_steps``: one row per tool call, keyed by (``trace_id``, ``seq``), with its own
  ``day``. No foreign key to ``helios_traces``: a step may be written before its trace.
- ``helios_trace_sql``: each SQL text once, by fingerprint. Rows no step refers to any more
  can be deleted after the steps are.

Migrations are Alembic's, shipped in this package (version table ``helios_trace_version``).
``upgrade()`` brings a database to the current schema; until then every call raises
TraceStoreNotReady. ``trace_store_for`` upgrades SQLite by itself and leaves PostgreSQL to the
operator (``helios traces upgrade``).

One process per SQLite file (several threads are fine). SQLite on a network filesystem only
with one writer. Use PostgreSQL when several processes or hosts trace to one store.
"""
from __future__ import annotations

import json
import threading
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError

from helios_cortex._optional import missing_extra
from helios_cortex.traces import (
    EVERYONE,
    Column,
    Digest,
    ExecutionFingerprint,
    Pin,
    QuestionRecord,
    ResultSummary,
    Trace,
    TraceHeader,
    TraceQuery,
    TraceStep,
    TraceSummary,
)

MIGRATIONS = Path(__file__).with_name("migrations")
VERSION_TABLE = "helios_trace_version"

metadata = sa.MetaData()

traces = sa.Table(
    "helios_traces", metadata,
    sa.Column("trace_id", sa.String(64), primary_key=True),
    sa.Column("day", sa.Date, nullable=False),
    sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
    sa.Column("owner", sa.String(255)),
    sa.Column("session_id", sa.String(255)),
    sa.Column("model", sa.String(255)),
    sa.Column("revision_id", sa.String(255)),
    sa.Column("question_stated", sa.Boolean, nullable=False),
    sa.Column("question_text", sa.Text),
    sa.Column("question_digest", sa.String(160)),
    sa.Column("pinned_by", sa.String(255)),
    sa.Column("pinned_at", sa.DateTime(timezone=True)),
    sa.Column("pin_reason", sa.Text),
    sa.Index("ix_helios_traces_day", "day"),
    sa.Index("ix_helios_traces_owner_started", "owner", "started_at"),
)

steps = sa.Table(
    "helios_trace_steps", metadata,
    sa.Column("trace_id", sa.String(64), primary_key=True),
    sa.Column("seq", sa.BigInteger, primary_key=True, autoincrement=False),
    sa.Column("day", sa.Date, nullable=False),
    sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
    sa.Column("ends_at_ms", sa.Float, nullable=False),     # started_at + duration, epoch milliseconds
    sa.Column("tool", sa.String(255), nullable=False),
    sa.Column("outcome", sa.String(16), nullable=False),
    sa.Column("linkage", sa.String(16), nullable=False),
    sa.Column("duration_ms", sa.Float),
    sa.Column("owner", sa.String(255)),
    sa.Column("question_stated", sa.Boolean),              # null: this call stated no question
    sa.Column("question_text", sa.Text),
    sa.Column("question_digest", sa.String(160)),
    sa.Column("question_drift", sa.Boolean, nullable=False),
    sa.Column("request", sa.JSON, nullable=False),
    sa.Column("observed", sa.JSON, nullable=False),
    sa.Column("sql_fingerprint", sa.String(160)),
    sa.Column("dialect", sa.String(64)),
    sa.Column("execution", sa.JSON),
    sa.Column("execution_key", sa.String(64)),             # ExecutionFingerprint.key(), for a result cache
    sa.Column("row_count", sa.BigInteger),
    sa.Column("truncated", sa.Boolean),
    sa.Column("result_columns", sa.JSON),
    sa.Column("result_digest", sa.String(160)),
    sa.Column("error_code", sa.String(255)),
    sa.Index("ix_helios_trace_steps_day", "day"),
    sa.Index("ix_helios_trace_steps_sql", "sql_fingerprint"),
    sa.Index("ix_helios_trace_steps_execution", "execution_key"),
)

trace_sql = sa.Table(
    "helios_trace_sql", metadata,
    sa.Column("sql_fingerprint", sa.String(160), primary_key=True),
    sa.Column("sql_text", sa.Text, nullable=False),
    sa.Column("first_day", sa.Date, nullable=False),
)


class TraceStoreNotReady(RuntimeError):
    """The database's trace schema is missing or older than this helios-cortex."""


def _utc(value: datetime | None) -> datetime | None:
    # SQLite keeps no time zone; everything is stored in UTC.
    if value is None:
        return None
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _sqlite_pragmas(dbapi_connection: Any, _record: Any) -> None:
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA busy_timeout=30000")   # threads of one process take turns writing
    cursor.execute("PRAGMA journal_mode=WAL")     # readers don't wait for the writer
    cursor.close()


def _json(mapping: Mapping[str, Any]) -> Any:
    """Plain JSON of a step's request or observations (values JSON can't hold as their text)."""
    return json.loads(json.dumps(dict(mapping), default=str))


def _digest(text: str | None) -> Digest | None:
    return Digest.parse(text) if text else None


def _question_values(question: QuestionRecord | None) -> dict[str, Any]:
    if question is None:
        return {"question_stated": None, "question_text": None, "question_digest": None}
    return {"question_stated": question.stated, "question_text": question.text,
            "question_digest": str(question.digest) if question.digest else None}


def _question(stated: bool | None, text: str | None, digest: str | None) -> QuestionRecord | None:
    if stated is None:
        return None
    return QuestionRecord(text=text, digest=_digest(digest), stated=bool(stated))


class SqlTraceStore:
    """A TraceStore in any database SQLAlchemy supports; SQLite and PostgreSQL are tested."""

    def __init__(self, url: str, *, engine: sa.Engine | None = None):
        parsed = sa.make_url(url)
        options: dict[str, Any] = {"pool_pre_ping": True}
        # An in-memory database is one connection shared by every thread (or each would see its
        # own empty database), so its transactions take turns.
        self._shared: threading.RLock | None = None
        if parsed.get_backend_name() == "sqlite" and parsed.database in (None, "", ":memory:"):
            options = {"poolclass": sa.StaticPool, "connect_args": {"check_same_thread": False}}
            self._shared = threading.RLock()
        try:
            self._engine = engine or sa.create_engine(url, **options)
        except ModuleNotFoundError as exc:  # the database's driver is not installed
            if parsed.get_backend_name() == "postgresql":
                raise missing_extra("a PostgreSQL trace store", "postgres", exc) from exc
            raise ModuleNotFoundError(
                f"the trace store's database driver is not installed: {exc.name}", name=exc.name) from exc
        if self._engine.dialect.name == "sqlite":
            sa.event.listen(self._engine, "connect", _sqlite_pragmas)
        self._ready = False

    def __repr__(self) -> str:
        return f"SqlTraceStore({self._engine.url.render_as_string(hide_password=True)!r})"

    @property
    def dialect(self) -> str:
        return self._engine.dialect.name

    # ------------------------------------------------------------ schema
    def _alembic_config(self, connection: sa.Connection):
        from alembic.config import Config

        config = Config()
        config.set_main_option("script_location", str(MIGRATIONS))
        config.attributes["connection"] = connection
        return config

    def upgrade(self, revision: str = "head") -> None:
        """Bring the database to the current trace schema (Alembic)."""
        from alembic import command

        with self._engine.begin() as connection:
            command.upgrade(self._alembic_config(connection), revision)
        self._ready = False

    def current_revision(self) -> str | None:
        """The schema revision the database is at; None before the first upgrade."""
        from alembic.runtime.migration import MigrationContext

        with self._engine.connect() as connection:
            return MigrationContext.configure(connection, opts={"version_table": VERSION_TABLE}).get_current_revision()

    def head_revision(self) -> str:
        from alembic.script import ScriptDirectory

        head = ScriptDirectory(str(MIGRATIONS)).get_current_head()
        assert head is not None  # the package ships its migrations
        return head

    def _check_ready(self) -> None:
        if self._ready:
            return
        current, head = self.current_revision(), self.head_revision()
        if current != head:
            raise TraceStoreNotReady(
                f"the trace store schema is at {current or 'nothing'}, not {head}; "
                "run `helios traces upgrade` (or SqlTraceStore.upgrade())")
        self._ready = True

    @contextmanager
    def _begin(self) -> Iterator[sa.Connection]:
        self._check_ready()
        with self._shared or nullcontext(), self._engine.begin() as connection:
            yield connection

    def close(self) -> None:
        self._engine.dispose()

    # ------------------------------------------------------------ writing
    def _insert_new(self, c: sa.Connection, table: sa.Table, rows: list[dict[str, Any]]) -> None:
        """Insert the rows whose keys are not there yet: a retried batch changes nothing."""
        if not rows:
            return
        if c.dialect.name == "sqlite":
            from sqlalchemy.dialects.sqlite import insert as sqlite_insert

            c.execute(sqlite_insert(table).on_conflict_do_nothing(), rows)
            return
        if c.dialect.name == "postgresql":
            from sqlalchemy.dialects.postgresql import insert as postgresql_insert

            c.execute(postgresql_insert(table).on_conflict_do_nothing(), rows)
            return
        for row in rows:  # other databases: one savepoint per row
            try:
                with c.begin_nested():
                    c.execute(table.insert().values(**row))
            except IntegrityError:
                pass

    @staticmethod
    def _header_row(h: TraceHeader) -> dict[str, Any]:
        question = _question_values(h.question)
        return {"trace_id": h.trace_id, "day": h.day, "started_at": h.started_at, "owner": h.owner,
                "session_id": h.session_id, "model": h.model, "revision_id": h.revision_id,
                **question, "question_stated": h.question.stated}

    @staticmethod
    def _step_row(s: TraceStep) -> dict[str, Any]:
        execution = s.execution
        result = s.result
        return {
            "trace_id": s.trace_id, "seq": s.seq, "day": s.day, "started_at": s.started_at,
            "ends_at_ms": s.started_at.timestamp() * 1000 + (s.duration_ms or 0),
            "tool": s.tool, "outcome": s.outcome, "linkage": s.linkage, "duration_ms": s.duration_ms,
            "owner": s.owner, **_question_values(s.question), "question_drift": s.question_drift,
            "request": _json(s.request), "observed": _json(s.observed),
            "sql_fingerprint": s.sql_fingerprint, "dialect": s.dialect,
            "execution": None if execution is None else {
                "sql_fingerprint": execution.sql_fingerprint, "revision_id": execution.revision_id,
                "identity": execution.identity, "snapshots": dict(execution.snapshots),
                "pinned": execution.pinned},
            "execution_key": None if execution is None else execution.key(),
            "row_count": None if result is None else result.row_count,
            "truncated": None if result is None else result.truncated,
            "result_columns": None if result is None else [[col.name, col.type] for col in result.columns],
            "result_digest": str(result.digest) if result is not None and result.digest else None,
            "error_code": s.error_code,
        }

    def write(self, headers: Sequence[TraceHeader], steps_: Sequence[TraceStep]) -> None:
        texts: dict[str, dict[str, Any]] = {}
        for s in steps_:
            if s.sql_fingerprint and s.sql_text is not None:
                texts.setdefault(s.sql_fingerprint, {"sql_fingerprint": s.sql_fingerprint,
                                                     "sql_text": s.sql_text, "first_day": s.day})
        with self._begin() as c:
            self._insert_new(c, traces, [self._header_row(h) for h in headers])
            self._insert_new(c, trace_sql, list(texts.values()))
            self._insert_new(c, steps, [self._step_row(s) for s in steps_])

    # ------------------------------------------------------------ reading
    @staticmethod
    def _header(row: Any) -> TraceHeader:
        question = _question(row.question_stated, row.question_text, row.question_digest)
        assert question is not None  # a trace's question_stated is never null
        started = _utc(row.started_at)
        assert started is not None
        return TraceHeader(trace_id=row.trace_id, owner=row.owner, started_at=started, question=question,
                           model=row.model, revision_id=row.revision_id, session_id=row.session_id)

    @staticmethod
    def _pin(row: Any) -> Pin | None:
        if row.pinned_by is None:
            return None
        at = _utc(row.pinned_at)
        assert at is not None  # set with pinned_by
        return Pin(by=row.pinned_by, at=at, reason=row.pin_reason)

    @staticmethod
    def _step(row: Any) -> TraceStep:
        execution = row.execution
        result = None
        if row.row_count is not None:
            result = ResultSummary(row_count=row.row_count, truncated=bool(row.truncated),
                                   columns=tuple(Column(name, kind) for name, kind in row.result_columns or ()),
                                   digest=_digest(row.result_digest))
        started = _utc(row.started_at)
        assert started is not None
        return TraceStep(
            trace_id=row.trace_id, seq=row.seq, tool=row.tool, started_at=started, outcome=row.outcome,
            linkage=row.linkage, duration_ms=row.duration_ms, owner=row.owner,
            question=_question(row.question_stated, row.question_text, row.question_digest),
            question_drift=bool(row.question_drift), request=row.request or {}, observed=row.observed or {},
            sql_fingerprint=row.sql_fingerprint, sql_text=row.sql_text, dialect=row.dialect,
            execution=None if execution is None else ExecutionFingerprint(
                sql_fingerprint=execution["sql_fingerprint"], revision_id=execution["revision_id"],
                identity=execution["identity"], snapshots=execution.get("snapshots") or {},
                pinned=bool(execution.get("pinned"))),
            result=result, error_code=row.error_code)

    def get(self, trace_id: str) -> Trace | None:
        with self._begin() as c:
            row = c.execute(sa.select(traces).where(traces.c.trace_id == trace_id)).first()
            if row is None:
                return None
            found = c.execute(sa.select(steps, trace_sql.c.sql_text)
                              .select_from(steps.outerjoin(trace_sql,
                                                           trace_sql.c.sql_fingerprint == steps.c.sql_fingerprint))
                              .where(steps.c.trace_id == trace_id).order_by(steps.c.seq)).all()
        return Trace(self._header(row), tuple(self._step(s) for s in found), self._pin(row))

    @staticmethod
    def _owner_is(owner: str | None) -> sa.ColumnElement[bool]:
        return traces.c.owner.is_(None) if owner is None else traces.c.owner == owner

    def latest(self, owner: str | None, *, session_id: str | None = None,
               since: datetime | None = None) -> TraceHeader | None:
        query = sa.select(traces).where(self._owner_is(owner))
        if session_id is not None:
            query = query.where(traces.c.session_id == session_id)
        if since is not None:
            query = query.where(traces.c.started_at >= _utc(since))
        with self._begin() as c:
            row = c.execute(query.order_by(traces.c.started_at.desc(), traces.c.trace_id.desc()).limit(1)).first()
        return self._header(row) if row else None

    def list(self, query: TraceQuery) -> list[TraceSummary]:
        conditions: list[sa.ColumnElement[bool]] = []
        if query.owner is not EVERYONE:
            conditions.append(self._owner_is(query.owner))
        if query.since is not None:
            conditions.append(traces.c.started_at >= query.since)
        if query.until is not None:
            conditions.append(traces.c.started_at < query.until)
        if query.session_id is not None:
            conditions.append(traces.c.session_id == query.session_id)
        if query.contains:
            conditions.append(sa.func.lower(traces.c.question_text).contains(query.contains.lower(), autoescape=True))
        chosen = sa.select(traces.c.trace_id).where(*conditions)
        # Each chosen trace's steps, counted: how many, how many failed, the last one, the end.
        counted = (sa.select(steps.c.trace_id,
                             sa.func.count().label("step_count"),
                             sa.func.sum(sa.case((steps.c.outcome != "ok", 1), else_=0)).label("failed"),
                             sa.func.max(steps.c.seq).label("last_seq"),
                             sa.func.max(steps.c.ends_at_ms).label("ends_at_ms"))
                   .where(steps.c.trace_id.in_(chosen)).group_by(steps.c.trace_id).subquery())
        last = steps.alias("last_step")
        status = sa.case((counted.c.step_count.is_(None), "open"),
                         (last.c.outcome != "ok", "failed"),
                         (counted.c.failed > 0, "recovered"),
                         else_="ok").label("status")
        select = (sa.select(traces, counted.c.step_count, counted.c.ends_at_ms, status)
                  .select_from(traces
                               .outerjoin(counted, counted.c.trace_id == traces.c.trace_id)
                               .outerjoin(last, sa.and_(last.c.trace_id == traces.c.trace_id,
                                                        last.c.seq == counted.c.last_seq)))
                  .where(*conditions))
        if query.status is not None:
            select = select.where(status == query.status)
        select = select.order_by(traces.c.started_at.desc(), traces.c.trace_id.desc()).limit(query.limit)
        with self._begin() as c:
            rows = c.execute(select).all()
        found = []
        for row in rows:
            header = self._header(row)
            duration = (row.ends_at_ms - header.started_at.timestamp() * 1000
                        if row.ends_at_ms is not None else None)
            found.append(TraceSummary(trace_id=header.trace_id, owner=header.owner, started_at=header.started_at,
                                      question=header.question, model=header.model, status=row.status,
                                      step_count=row.step_count or 0, duration_ms=duration,
                                      pinned=row.pinned_by is not None))
        return found

    # ------------------------------------------------------------ holds
    def pin(self, trace_id: str, pin: Pin) -> bool:
        with self._begin() as c:
            return c.execute(traces.update().where(traces.c.trace_id == trace_id)
                             .values(pinned_by=pin.by, pinned_at=pin.at, pin_reason=pin.reason)).rowcount > 0

    def unpin(self, trace_id: str) -> bool:
        with self._begin() as c:
            return c.execute(traces.update()
                             .where(traces.c.trace_id == trace_id, traces.c.pinned_by.is_not(None))
                             .values(pinned_by=None, pinned_at=None, pin_reason=None)).rowcount > 0


def sql_trace_store(url: str, *, upgrade: bool | None = None) -> SqlTraceStore:
    """The store at ``url``, its SQLite directory made. ``upgrade`` defaults to True for
    SQLite (one process, the local default) and False for a shared database."""
    parsed = sa.make_url(url)
    sqlite = parsed.get_backend_name() == "sqlite"
    if sqlite and parsed.database not in (None, "", ":memory:"):
        Path(parsed.database).parent.mkdir(parents=True, exist_ok=True)
    store = SqlTraceStore(url)
    if upgrade if upgrade is not None else sqlite:
        store.upgrade()
    return store


__all__ = ["SqlTraceStore", "TraceStoreNotReady", "VERSION_TABLE", "metadata", "sql_trace_store",
           "steps", "trace_sql", "traces"]
