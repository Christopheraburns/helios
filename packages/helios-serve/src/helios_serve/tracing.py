"""Recording tool calls as traces (trace burndown T.3).

``@audited`` hands every tool call to ``Stores.traces``, a ``Tracer``, which turns it into a
TraceStep and gives it to the TraceWriter, so recording never slows or fails a tool. The
tracer decides which trace a call belongs to:

* a call that states a question (``search_semantics``) starts a trace;
* a call that doesn't joins the caller's latest trace from the last ten minutes, marked
  ``inferred``; with none, it starts a trace with no question.

What a step keeps follows ``[trace] question_storage`` (TD.3). With ``text`` it keeps the
question, the filters' values and the SQL as they were. With ``hmac`` or ``none`` the
question is a keyed hash or nothing, and since ``WHERE callsign = 'AFL538'`` says what was
asked as plainly as the question does, the filters' values and the SQL's literals are
replaced by placeholders, and the SQL fingerprint is keyed. Row values are never kept (TD.4):
a result is its row count, columns and a keyed hash of exactly what the caller received.

A tool tells the tracer what it decided along the way (the model revision, the dialect,
the identity a query ran as) with ``observe(...)``; ``@audited`` collects it.
"""
from __future__ import annotations

import logging
import threading
from collections import OrderedDict
from collections.abc import Callable, Mapping
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any

from helios_cortex.audit_sink import sql_fingerprint
from helios_cortex.caller import Caller
from helios_cortex.trace_store import TraceWriter, TraceWriterStats, trace_store_for
from helios_cortex.traces import (
    Column,
    ExecutionFingerprint,
    QuestionRecord,
    QuestionStorage,
    ResultSummary,
    StepOutcome,
    TraceHeader,
    TraceKeys,
    TraceStep,
    TraceStore,
    canonical_result,
    identity_class,
    new_trace_id,
)

if TYPE_CHECKING:
    from helios_cortex.settings import Settings

LOGGER = logging.getLogger(__name__)

PLACEHOLDER = "?"
MAX_MATCHES = 20          # search matches kept per step: names, not definitions
RECENT_TRACES = 10_000    # open traces remembered for inferred linkage, per process

_observed: ContextVar[dict[str, Any] | None] = ContextVar("helios_trace_observed", default=None)


def observe(**facts: Any) -> None:
    """Note what a tool decided (``revision_id``, ``dialect``, ``identity_mode``, ...) for
    the step ``@audited`` is recording. Does nothing outside a recorded call."""
    current = _observed.get()
    if current is not None:
        current.update({k: v for k, v in facts.items() if v is not None})


def start_observing() -> object:
    return _observed.set({})


def stop_observing(token: object) -> dict[str, Any]:
    facts = _observed.get() or {}
    _observed.reset(token)  # type: ignore[arg-type]
    return facts


def placeholder_sql(sql: str, dialect: str | None) -> str | None:
    """``sql`` with every literal replaced by ``?``; None when it can't be parsed."""
    try:
        import sqlglot
        from sqlglot import exp

        tree = sqlglot.parse_one(sql, read=dialect or None)
        redacted = tree.transform(lambda node: exp.Placeholder() if isinstance(node, exp.Literal) else node)
        return redacted.sql(dialect=dialect or None)
    except Exception as exc:   # a dialect sqlglot doesn't know, or SQL it can't read
        LOGGER.warning("trace could not remove the literals from a statement: %s", type(exc).__name__)
        return None


def _redact_filters(filters: Any) -> Any:
    if not isinstance(filters, list):
        return filters
    return [{**f, "value": PLACEHOLDER} if isinstance(f, Mapping) and "value" in f else f for f in filters]


@dataclass
class _Open:
    trace_id: str
    last_seen: datetime
    next_seq: int


@dataclass
class Tracer:
    """Records tool calls to ``writer`` (which writes to the store) as the settings say."""

    writer: TraceWriter | None
    store: TraceStore | None = None
    keys: TraceKeys | None = None
    question_storage: QuestionStorage = QuestionStorage.TEXT
    window: timedelta = timedelta(minutes=10)
    clock: Callable[[], datetime] = field(default=lambda: datetime.now(timezone.utc))

    def __post_init__(self) -> None:
        self.question_storage = QuestionStorage(self.question_storage)
        if self.question_storage is QuestionStorage.HMAC and self.keys is None:
            raise ValueError("question_storage 'hmac' needs trace keys")
        self._lock = threading.Lock()
        self._open: OrderedDict[tuple[str | None, str | None], _Open] = OrderedDict()

    @property
    def keeps_text(self) -> bool:
        return self.question_storage is QuestionStorage.TEXT

    def stats(self) -> TraceWriterStats | None:
        return self.writer.stats() if self.writer is not None else None

    def now(self) -> datetime:
        return self.clock()

    # -- linking
    def _place(self, owner: str | None, session_id: str | None, starts: bool,
               at: datetime) -> tuple[str, int, bool]:
        """(trace id, seq, new trace?) for a call by ``owner`` at ``at``."""
        key = (owner, session_id)
        with self._lock:
            current = self._open.get(key)
            if starts or current is None or at - current.last_seen > self.window:
                current = _Open(new_trace_id(), at, 0)
                new = True
            else:
                new = False
            seq = current.next_seq
            current.next_seq += 1
            current.last_seen = at
            self._open[key] = current
            self._open.move_to_end(key)
            while len(self._open) > RECENT_TRACES:
                self._open.popitem(last=False)
        return current.trace_id, seq, new

    # -- recording
    def record(self, *, tool: str, caller: Caller | None, arguments: Mapping[str, Any], result: Any,
               observed: Mapping[str, Any], started_at: datetime, duration_ms: float,
               raised: BaseException | None = None) -> str | None:
        """Record one call; the trace id it went to, or None when it could not be recorded."""
        try:
            return self._record(tool, caller, arguments, result, observed, started_at, duration_ms, raised)
        except Exception as exc:
            LOGGER.warning("tool %s could not be traced: %s", tool, type(exc).__name__)
            return None

    def _record(self, tool: str, caller: Caller | None, arguments: Mapping[str, Any], result: Any,
                observed: Mapping[str, Any], started_at: datetime, duration_ms: float,
                raised: BaseException | None) -> str | None:
        if self.writer is None:
            return None
        owner = caller.username if caller is not None else None
        session_id = observed.get("session_id")
        question = arguments.get("question")
        record = (QuestionRecord.of(question, self.question_storage, self.keys)
                  if isinstance(question, str) and question.strip() else None)
        stated = record is not None
        trace_id, seq, new = self._place(owner, session_id, stated, started_at)
        model = observed.get("model") or arguments.get("model")
        if new:
            self.writer.submit_header(TraceHeader(
                trace_id=trace_id, owner=owner, started_at=started_at,
                question=record or QuestionRecord.absent(), model=model,
                revision_id=observed.get("revision_id"), session_id=session_id))
        payload = result if isinstance(result, dict) else {}
        code = payload.get("error")
        outcome: StepOutcome = ("error" if raised is not None or (code and payload.get("retryable"))
                                else "rejected" if code else "ok")
        sql = payload.get("sql") if isinstance(payload.get("sql"), str) else None
        dialect = observed.get("dialect") or payload.get("dialect")
        fingerprint, text = self._sql(sql, dialect)
        self.writer.submit_step(TraceStep(
            trace_id=trace_id, seq=seq, tool=tool, started_at=started_at, outcome=outcome,
            linkage="explicit" if new or stated else "inferred", duration_ms=duration_ms,
            question=record if not new else None,
            request=self._request(arguments), observed=self._observed(tool, payload, observed),
            sql_fingerprint=fingerprint, sql_text=text, dialect=dialect,
            execution=self._execution(fingerprint, observed, caller) if "rows" in payload else None,
            result=self._result(payload, arguments) if "rows" in payload else None,
            error_code=code if isinstance(code, str) else type(raised).__name__ if raised else None))
        return trace_id

    def _request(self, arguments: Mapping[str, Any]) -> dict[str, Any]:
        request = {k: v for k, v in arguments.items() if k != "question" and v is not None}
        if not self.keeps_text and "filters" in request:
            request["filters"] = _redact_filters(request["filters"])
        return request

    def _observed(self, tool: str, payload: Mapping[str, Any], observed: Mapping[str, Any]) -> dict[str, Any]:
        out: dict[str, Any] = {k: observed[k] for k in ("revision_id",) if k in observed}
        if tool == "search_semantics" and isinstance(payload.get("matches"), list):
            out["matches"] = [{k: m[k] for k in ("kind", "name", "column", "table", "dataset") if k in m}
                              for m in payload["matches"][:MAX_MATCHES] if isinstance(m, Mapping)]
        if "dataset" in payload:
            out["fact"] = payload["dataset"]
            out["joins"] = list(payload.get("joins") or [])
        return out

    def _sql(self, sql: str | None, dialect: str | None) -> tuple[str | None, str | None]:
        if sql is None:
            return None, None
        if self.keeps_text:
            return sql_fingerprint(sql), sql
        text = placeholder_sql(sql, dialect)
        if self.keys is not None:
            return str(self.keys.digest("sql", " ".join(sql.split()))), text
        return (sql_fingerprint(text) if text else None), text

    def _execution(self, fingerprint: str | None, observed: Mapping[str, Any],
                   caller: Caller | None) -> ExecutionFingerprint | None:
        mode = observed.get("identity_mode")
        if fingerprint is None or mode is None:
            return None
        try:
            identity = identity_class(mode, caller)
        except ValueError:
            return None
        return ExecutionFingerprint(fingerprint, observed.get("revision_id"), identity,
                                    snapshots=observed.get("snapshots") or {})

    def _result(self, payload: Mapping[str, Any], arguments: Mapping[str, Any]) -> ResultSummary:
        rows = payload.get("rows") or []
        columns = [str(c) for c in payload.get("columns") or []]
        limit = arguments.get("limit")
        digest = self.keys.digest("result", canonical_result(columns, rows)) if self.keys is not None else None
        return ResultSummary(row_count=len(rows), truncated=isinstance(limit, int) and len(rows) >= limit,
                             columns=tuple(Column(c) for c in columns), digest=digest)


def tracer_from_settings(settings: Settings) -> Tracer | None:
    """The tracer ``[trace]`` describes, or None when tracing is off."""
    trace = settings.trace
    if not trace.enabled:
        return None
    if trace.export:
        raise ValueError("trace export to OpenTelemetry arrives with trace burndown T.13; "
                         "set [trace] export = [] for now")
    keys = (TraceKeys({k: v.get_secret_value().encode() for k, v in trace.keys.items()}, trace.current_key or "")
            if trace.keys else None)
    store = trace_store_for(trace.store.get_secret_value()) if trace.store is not None else None
    return Tracer(writer=TraceWriter(store) if store is not None else None, store=store, keys=keys,
                  question_storage=QuestionStorage(trace.question_storage),
                  window=timedelta(seconds=trace.inferred_window_seconds))
