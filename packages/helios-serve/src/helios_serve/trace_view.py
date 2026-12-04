"""Traces as plain JSON documents, for ``show_trace`` and ``list_traces`` (trace burndown T.8).

``trace_document(trace)`` is the one shape every view starts from: the JSON ``show_trace``
returns, and the input of the SVG, Mermaid and HTML renderers (T.9), each a pure function
of it. It holds what the store holds and nothing more: no row values (TD.4), and a
withheld question appears as withheld, never guessed.

A trace belongs to the caller who started it. Anyone can pass a trace id to a tool, so a
step another caller attached to the trace (from another process, where the tracer could not
refuse it) is hidden from the owner and counted in ``hidden_steps``. A caller the host's
``TraceAccess`` hook trusts sees every step.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import Any

from helios_cortex.traces import (
    ExecutionFingerprint,
    QuestionRecord,
    ResultSummary,
    Trace,
    TraceStep,
    TraceSummary,
)

DOCUMENT_VERSION = 1
_DURATION = re.compile(r"(\d+)\s*([mhd])")
_UNITS = {"m": "minutes", "h": "hours", "d": "days"}


def _time(moment: datetime) -> str:
    return moment.isoformat().replace("+00:00", "Z")


def question_document(question: QuestionRecord) -> dict[str, Any]:
    """``text`` when kept; ``withheld`` when a question was stated but only its hash (or
    nothing) is kept; ``stated`` false when the trace began with a call that takes none."""
    return {"stated": question.stated, "withheld": question.withheld, "text": question.text,
            "digest": str(question.digest) if question.digest else None}


def _execution(execution: ExecutionFingerprint) -> dict[str, Any]:
    return {"key": execution.key(), "identity": execution.identity, "revision_id": execution.revision_id,
            "snapshots": dict(execution.snapshots), "pinned": execution.pinned, "pins_data": execution.pins_data}


def _result(result: ResultSummary) -> dict[str, Any]:
    return {"row_count": result.row_count, "truncated": result.truncated,
            "columns": [{"name": c.name, "type": c.type} for c in result.columns],
            "digest": str(result.digest) if result.digest else None}


def step_document(step: TraceStep) -> dict[str, Any]:
    return {
        "seq": step.seq, "tool": step.tool, "started_at": _time(step.started_at), "duration_ms": step.duration_ms,
        "outcome": step.outcome, "error_code": step.error_code, "linkage": step.linkage, "owner": step.owner,
        "question": question_document(step.question) if step.question is not None else None,
        "question_drift": step.question_drift,
        "request": dict(step.request), "observed": dict(step.observed),
        "sql": None if step.sql_fingerprint is None and step.sql_text is None else {
            "text": step.sql_text, "fingerprint": step.sql_fingerprint, "dialect": step.dialect},
        "execution": _execution(step.execution) if step.execution is not None else None,
        "result": _result(step.result) if step.result is not None else None,
    }


def trace_document(trace: Trace, *, every_step: bool = False) -> dict[str, Any]:
    """The trace as JSON. Steps another caller attached are left out (and counted) unless
    ``every_step``."""
    owner = trace.header.owner
    shown = [s for s in trace.steps if every_step or s.owner is None or s.owner == owner]
    summary = Trace(trace.header, tuple(shown), trace.pin).summary()
    return {
        "version": DOCUMENT_VERSION,
        "trace_id": trace.trace_id, "owner": owner, "session_id": trace.header.session_id,
        "started_at": _time(trace.header.started_at), "duration_ms": summary.duration_ms,
        "status": summary.status, "model": trace.header.model, "revision_id": trace.header.revision_id,
        "question": question_document(trace.header.question),
        "pin": None if trace.pin is None else {"by": trace.pin.by, "at": _time(trace.pin.at),
                                               "reason": trace.pin.reason},
        "steps": [step_document(s) for s in shown],
        "hidden_steps": len(trace.steps) - len(shown),
    }


def summary_document(summary: TraceSummary) -> dict[str, Any]:
    return {"trace_id": summary.trace_id, "owner": summary.owner, "started_at": _time(summary.started_at),
            "status": summary.status, "step_count": summary.step_count, "duration_ms": summary.duration_ms,
            "model": summary.model, "question": question_document(summary.question), "pinned": summary.pinned}


def parse_since(text: str, now: datetime) -> datetime:
    """``30m``, ``24h``, ``7d`` back from ``now``, or an ISO 8601 time (UTC when it names no zone)."""
    value = text.strip()
    match = _DURATION.fullmatch(value)
    if match:
        return now - timedelta(**{_UNITS[match.group(2)]: int(match.group(1))})
    moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=now.tzinfo)
