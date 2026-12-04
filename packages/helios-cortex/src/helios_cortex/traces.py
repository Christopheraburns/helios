"""Traces: how a question became SQL, as the tools observed it (trace burndown T.1).

A trace is one question an agent asked and the tool calls that answered it. Each call
is a TraceStep: what was asked of the tool, what it decided, the SQL it compiled, and
a summary of what came back. A trace holds what the server observed and nothing more:
never row values (TD.4), and never the agent's final answer, which the server does not see.

Questions, results and SQL can be withheld from the store and kept only as keyed
hashes (TD.3). TraceKeys holds the deployment's secret keys: a hash records the id of
the key that made it, so traces made before a key was rotated still verify, and each
purpose (question, result, SQL) uses its own key derived from the secret, so a question's
hash can never be matched against a result's.

The ExecutionFingerprint names exactly what ran against exactly which data: the SQL,
the model revision, whose identity it ran as, and the snapshot of every table it read.
Traces record it; a result cache can later key on it.

Traces are kept in a TraceStore: SQL (SQLite or PostgreSQL) or, for tests, in memory,
independent of the data sources Helios queries (TD.8). Helios owns no retention (TD.6).
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from enum import Enum
from types import MappingProxyType
from typing import Any, Literal, Protocol

from helios_cortex.caller import Caller, IdentityMode

StepOutcome = Literal["ok", "rejected", "error"]
Linkage = Literal["explicit", "inferred"]
TraceStatus = Literal["open", "ok", "recovered", "failed"]
Purpose = Literal["question", "result", "sql"]

STEP_OUTCOMES = ("ok", "rejected", "error")
LINKAGES = ("explicit", "inferred")
PURPOSES = ("question", "result", "sql")
MIN_KEY_BYTES = 32

# Keys a step's request or result summary may never carry: trace stores hold no data (TD.4).
FORBIDDEN_KEYS = frozenset({"rows", "sample_rows"})


TRACE_ID = re.compile(r"t-[0-9a-f]{32}")


def new_trace_id() -> str:
    """A fresh trace id: ``t-`` and 32 hex digits."""
    return f"t-{uuid.uuid4().hex}"


def is_trace_id(value: object) -> bool:
    """Whether ``value`` has the shape of a trace id (a caller may pass anything back)."""
    return isinstance(value, str) and TRACE_ID.fullmatch(value) is not None


def _utc(moment: datetime, name: str) -> datetime:
    if moment.tzinfo is None:
        raise ValueError(f"{name} must be timezone-aware")
    return moment.astimezone(timezone.utc)


def _frozen(mapping: Mapping[str, Any], name: str) -> Mapping[str, Any]:
    """A read-only copy of ``mapping``, refused if it holds row values anywhere."""
    def check(value: Any, path: str) -> None:
        if isinstance(value, Mapping):
            for key, item in value.items():
                if key in FORBIDDEN_KEYS:
                    raise ValueError(f"{name} must not hold row values ({path}{key})")
                check(item, f"{path}{key}.")
        elif isinstance(value, (list, tuple)):
            for item in value:
                check(item, path)

    check(mapping, "")
    return MappingProxyType(dict(mapping))


# ---------------------------------------------------------------------------- keys
class QuestionStorage(str, Enum):
    """What a trace keeps of a question (``[trace] question_storage``)."""

    TEXT = "text"   # the text, and its keyed hash when keys are configured
    HMAC = "hmac"   # the keyed hash only
    NONE = "none"   # only that a question was given


@dataclass(frozen=True)
class Digest:
    """A keyed hash and the id of the key that made it. ``str()`` is ``key_id:hex``."""

    key_id: str
    value: str

    def __str__(self) -> str:
        return f"{self.key_id}:{self.value}"

    @classmethod
    def parse(cls, text: str) -> Digest:
        key_id, sep, value = text.rpartition(":")
        if not sep or not key_id or not value:
            raise ValueError(f"not a trace digest: {text!r}")
        return cls(key_id, value)


class TraceKeys:
    """The deployment's trace keys: HMAC-SHA-256 with a sub-key per purpose, and a key ring.

    ``keys`` maps a key id to its secret (at least 32 bytes); ``current`` names the one
    new hashes use. Keep a retired key in the ring for as long as traces hashed with it
    are kept, or their hashes can no longer be checked. The secrets never appear in repr.
    """

    def __init__(self, keys: Mapping[str, bytes], current: str) -> None:
        if not keys:
            raise ValueError("trace keys need at least one key")
        for key_id, secret in keys.items():
            if not key_id or ":" in key_id:
                raise ValueError(f"trace key id {key_id!r} must be non-empty and have no ':'")
            if len(secret) < MIN_KEY_BYTES:
                raise ValueError(f"trace key {key_id!r} is shorter than {MIN_KEY_BYTES} bytes")
        if current not in keys:
            raise ValueError(f"current trace key {current!r} is not in the key ring")
        self._subkeys = {
            key_id: {purpose: hmac.new(secret, f"helios-trace/{purpose}".encode(), hashlib.sha256).digest()
                     for purpose in PURPOSES}
            for key_id, secret in keys.items()
        }
        self.current = current

    @property
    def key_ids(self) -> tuple[str, ...]:
        return tuple(self._subkeys)

    def __repr__(self) -> str:
        return f"TraceKeys(key_ids={list(self._subkeys)!r}, current={self.current!r})"

    def digest(self, purpose: Purpose, data: bytes | str) -> Digest:
        """The keyed hash of ``data`` for ``purpose``, with the current key."""
        return Digest(self.current, self._mac(self.current, purpose, data))

    def verify(self, purpose: Purpose, data: bytes | str, digest: Digest) -> bool:
        """Whether ``data`` is what ``digest`` was made from. False for a key no longer in the ring."""
        if digest.key_id not in self._subkeys:
            return False
        return hmac.compare_digest(self._mac(digest.key_id, purpose, data), digest.value)

    def _mac(self, key_id: str, purpose: Purpose, data: bytes | str) -> str:
        if purpose not in PURPOSES:
            raise ValueError(f"unknown trace hash purpose {purpose!r}")
        raw = data.encode() if isinstance(data, str) else data
        return hmac.new(self._subkeys[key_id][purpose], raw, hashlib.sha256).hexdigest()


def canonical_result(columns: Sequence[str], rows: Sequence[Sequence[Any]]) -> bytes:
    """The bytes a result hash is made from: the columns and rows in the order the caller
    received them, as compact JSON (values JSON can't hold as their ``str``). An auditor
    who re-runs the SQL against the recorded snapshots hashes this to check the trace."""
    return json.dumps({"columns": list(columns), "rows": [list(r) for r in rows]},
                      separators=(",", ":"), ensure_ascii=False, default=str).encode()


@dataclass(frozen=True)
class QuestionRecord:
    """What a trace keeps of a question, as the agent stated it (not the user's own words).
    ``stated`` is False when no question was given (a tool call that takes none)."""

    text: str | None = None
    digest: Digest | None = None
    stated: bool = True

    def __post_init__(self) -> None:
        if not self.stated and (self.text is not None or self.digest is not None):
            raise ValueError("a question that was not stated has no text or digest")

    @property
    def withheld(self) -> bool:
        """A question was given, but the store keeps only its hash, or nothing."""
        return self.stated and self.text is None

    @classmethod
    def absent(cls) -> QuestionRecord:
        return cls(stated=False)

    @classmethod
    def of(cls, question: str, storage: QuestionStorage | str, keys: TraceKeys | None) -> QuestionRecord:
        """Keep ``question`` as ``storage`` says. ``hmac`` needs keys; ``text`` hashes too when there are keys."""
        storage = QuestionStorage(storage)
        if not question or not question.strip():
            raise ValueError("a question is required")
        if storage is QuestionStorage.NONE:
            return cls()
        if storage is QuestionStorage.HMAC and keys is None:
            raise ValueError("question_storage 'hmac' needs trace keys")
        digest = keys.digest("question", question) if keys is not None else None
        return cls(text=question if storage is QuestionStorage.TEXT else None, digest=digest)


def trace_owner(caller: Caller | None) -> str | None:
    """Whose a trace is: the caller's username; for a caller known only by a token, a short
    hash of it (``token:<hex>``), so two such callers never share traces; None for the service."""
    if caller is None:
        return None
    if caller.username:
        return caller.username
    if caller.token:
        return "token:" + hashlib.sha256(caller.token.encode()).hexdigest()[:16]
    return None


# ---------------------------------------------------------------------------- fingerprint
def identity_class(mode: IdentityMode | str, caller: Caller | None) -> str:
    """Whose identity a query ran as, for the fingerprint: ``service`` when every caller
    sees the same rows, else ``user:<name>`` (row filters and masks differ per user)."""
    mode = IdentityMode(mode)
    if mode is IdentityMode.SERVICE:
        return "service"
    if caller is not None and caller.username:
        return f"user:{caller.username}"
    if caller is not None and caller.token:
        return "token:" + hashlib.sha256(caller.token.encode()).hexdigest()[:16]
    raise ValueError(f"identity mode {mode.value!r} needs a caller with a username or token")


@dataclass(frozen=True)
class ExecutionFingerprint:
    """Exactly what ran against exactly which data. Two runs with equal fingerprints
    read the same snapshots with the same SQL as the same identity, so they returned
    the same result. ``snapshots`` maps each table read to its snapshot id; empty when
    the engine has none. ``pinned``: the query was fixed to them (``FOR VERSION AS OF``).
    Both count in ``key()``: a recorded snapshot is evidence, but only a pinned one is exact."""

    sql_fingerprint: str
    revision_id: str | None
    identity: str
    snapshots: Mapping[str, str] = field(default_factory=dict)
    pinned: bool = False

    def __post_init__(self) -> None:
        if not self.sql_fingerprint:
            raise ValueError("an execution fingerprint needs the SQL's fingerprint")
        object.__setattr__(self, "snapshots", MappingProxyType({str(k): str(v) for k, v in self.snapshots.items()}))

    @property
    def pins_data(self) -> bool:
        """The query was fixed to its snapshots, so it re-runs on exactly the same data.
        Snapshots that were only recorded (read just before the query, or behind a view)
        say what the data was, but a commit in between can make them approximate."""
        return self.pinned and bool(self.snapshots)

    def key(self) -> str:
        """One SHA-256 hex of every part, the order of tables not mattering."""
        parts = {"sql": self.sql_fingerprint, "revision": self.revision_id, "identity": self.identity,
                 "snapshots": dict(sorted(self.snapshots.items())), "pinned": self.pinned}
        return hashlib.sha256(json.dumps(parts, separators=(",", ":"), sort_keys=True).encode()).hexdigest()

    def __eq__(self, other: object) -> bool:
        return isinstance(other, ExecutionFingerprint) and self.key() == other.key()

    def __hash__(self) -> int:
        return hash(self.key())


# ---------------------------------------------------------------------------- records
@dataclass(frozen=True)
class Column:
    name: str
    type: str | None = None


@dataclass(frozen=True)
class ResultSummary:
    """What came back, without the values: how many rows, whether the limit cut them
    off, the columns, and a keyed hash of exactly what the caller received."""

    row_count: int
    truncated: bool = False
    columns: tuple[Column, ...] = ()
    digest: Digest | None = None

    def __post_init__(self) -> None:
        if self.row_count < 0:
            raise ValueError("row_count must not be negative")
        object.__setattr__(self, "columns", tuple(self.columns))


@dataclass(frozen=True)
class TraceHeader:
    """A trace as it starts: who asked, in which session, of which model, and the question."""

    trace_id: str
    owner: str | None
    started_at: datetime
    question: QuestionRecord
    model: str | None = None
    revision_id: str | None = None
    session_id: str | None = None

    def __post_init__(self) -> None:
        if not self.trace_id:
            raise ValueError("a trace needs an id")
        object.__setattr__(self, "started_at", _utc(self.started_at, "started_at"))

    @property
    def day(self) -> date:
        """The UTC day a store partitions the trace by."""
        return self.started_at.date()


@dataclass(frozen=True)
class TraceStep:
    """One tool call in a trace.

    ``request`` is what the tool was asked (after validation), ``observed`` what it
    decided along the way: search matches, the compiled fact and joins. Neither may hold
    row values. ``sql_text`` is the SQL as the question storage allows (with placeholders
    for its literals unless questions are kept as text); stores keep each text once, by
    ``sql_fingerprint``. ``linkage`` says whether the caller passed the trace id (explicit) or the
    step was attached to the caller's latest trace (inferred). ``owner`` is who made the
    call: a trace id can be passed by anyone, so a viewer checks it against the trace's
    owner. ``question`` is set when this call stated a question on a trace it joined, and
    ``question_drift`` when that question differs from the one the trace started with."""

    trace_id: str
    seq: int
    tool: str
    started_at: datetime
    outcome: StepOutcome
    linkage: Linkage = "explicit"
    duration_ms: float | None = None
    owner: str | None = None
    question: QuestionRecord | None = None
    question_drift: bool = False
    request: Mapping[str, Any] = field(default_factory=dict, compare=False, hash=False)
    observed: Mapping[str, Any] = field(default_factory=dict, compare=False, hash=False)
    sql_fingerprint: str | None = None
    sql_text: str | None = None
    dialect: str | None = None
    execution: ExecutionFingerprint | None = None
    result: ResultSummary | None = None
    error_code: str | None = None

    def __post_init__(self) -> None:
        if not self.trace_id or not self.tool:
            raise ValueError("a step needs its trace id and tool")
        if self.seq < 0:
            raise ValueError("seq must not be negative")
        if self.outcome not in STEP_OUTCOMES:
            raise ValueError(f"unknown step outcome {self.outcome!r}")
        if self.linkage not in LINKAGES:
            raise ValueError(f"unknown step linkage {self.linkage!r}")
        object.__setattr__(self, "started_at", _utc(self.started_at, "started_at"))
        object.__setattr__(self, "request", _frozen(self.request, "request"))
        object.__setattr__(self, "observed", _frozen(self.observed, "observed"))

    @property
    def day(self) -> date:
        return self.started_at.date()


@dataclass(frozen=True)
class Pin:
    """A hold on a trace: prune jobs skip it. A legal hold is a pin."""

    by: str
    at: datetime
    reason: str

    def __post_init__(self) -> None:
        if not self.by or not self.reason or not self.reason.strip():
            raise ValueError("a pin needs who placed it and why")
        object.__setattr__(self, "at", _utc(self.at, "at"))


def trace_status(steps: Sequence[TraceStep]) -> TraceStatus:
    """``open`` with no steps; else by the last step: ``failed`` if it did not succeed,
    ``recovered`` if it did after an earlier one failed, ``ok`` if all succeeded."""
    if not steps:
        return "open"
    ordered = sorted(steps, key=lambda s: s.seq)
    if ordered[-1].outcome != "ok":
        return "failed"
    return "recovered" if any(s.outcome != "ok" for s in ordered) else "ok"


@dataclass(frozen=True)
class Trace:
    """A trace with its steps in order."""

    header: TraceHeader
    steps: tuple[TraceStep, ...] = ()
    pin: Pin | None = None

    def __post_init__(self) -> None:
        if any(s.trace_id != self.header.trace_id for s in self.steps):
            raise ValueError("every step must belong to the trace")
        object.__setattr__(self, "steps", tuple(sorted(self.steps, key=lambda s: s.seq)))

    @property
    def trace_id(self) -> str:
        return self.header.trace_id

    @property
    def status(self) -> TraceStatus:
        return trace_status(self.steps)

    def summary(self) -> TraceSummary:
        ends = [s.started_at.timestamp() * 1000 + (s.duration_ms or 0) for s in self.steps]
        duration = max(ends) - self.header.started_at.timestamp() * 1000 if ends else None
        return TraceSummary(trace_id=self.trace_id, owner=self.header.owner, started_at=self.header.started_at,
                            question=self.header.question, model=self.header.model, status=self.status,
                            step_count=len(self.steps), duration_ms=duration, pinned=self.pin is not None)


@dataclass(frozen=True)
class TraceSummary:
    """One line of a trace list: enough to choose a trace without loading its steps."""

    trace_id: str
    owner: str | None
    started_at: datetime
    question: QuestionRecord
    status: TraceStatus
    step_count: int
    model: str | None = None
    duration_ms: float | None = None
    pinned: bool = False


# ---------------------------------------------------------------------------- store
class _Everyone:
    def __repr__(self) -> str:
        return "EVERYONE"


EVERYONE: Any = _Everyone()
"""TraceQuery.owner for every caller's traces. Only a host hook may decide a caller sees them (T.8)."""


@dataclass(frozen=True)
class TraceQuery:
    """Which traces to list. ``owner`` is required: a username, None for traces with no
    owner (the service), or EVERYONE. ``contains`` matches question text, so traces whose
    question is withheld never match it."""

    owner: Any
    since: datetime | None = None
    until: datetime | None = None
    contains: str | None = None
    status: TraceStatus | None = None
    session_id: str | None = None
    limit: int = 50

    def __post_init__(self) -> None:
        if self.owner is not EVERYONE and self.owner is not None and not isinstance(self.owner, str):
            raise ValueError("owner must be a username, None or EVERYONE")
        if not 1 <= self.limit <= 1000:
            raise ValueError("limit must be between 1 and 1000")
        for name in ("since", "until"):
            moment = getattr(self, name)
            if moment is not None:
                object.__setattr__(self, name, _utc(moment, name))


class TraceAccess(Protocol):
    """The host's hook: whether ``caller`` may see every caller's traces (an administrator or
    an auditor). Everyone else sees only their own (``trace_owner``)."""

    def sees_every_trace(self, caller: Caller | None) -> bool: ...


class OwnTracesOnly:
    """The default: every caller sees only their own traces."""

    def sees_every_trace(self, caller: Caller | None) -> bool:
        return False


@dataclass(frozen=True)
class TraceAdministrators:
    """These usernames see every caller's traces."""

    usernames: frozenset[str]

    def __init__(self, usernames: Sequence[str] | frozenset[str]) -> None:
        object.__setattr__(self, "usernames", frozenset(usernames))

    def sees_every_trace(self, caller: Caller | None) -> bool:
        return caller is not None and caller.username is not None and caller.username in self.usernames


class TraceSink(Protocol):
    """Somewhere traces go: a store, or an exporter that only sends them on. Writes are
    idempotent: a header is keyed by its trace id and a step by (trace id, seq), so a
    retried batch changes nothing."""

    def write(self, headers: Sequence[TraceHeader], steps: Sequence[TraceStep]) -> None:
        """Take new traces and steps. A step may arrive before or after its header."""
        ...


class TraceStore(TraceSink, Protocol):
    """A sink that can be read back: where ``show_trace`` and ``list_traces`` look.
    Partition by the UTC day (``TraceHeader.day``, ``TraceStep.day``) so a deployer's
    retention job can drop whole days; Helios itself deletes nothing on a schedule (TD.6)."""

    def get(self, trace_id: str) -> Trace | None:
        """The trace with its steps and pin, or None. Callers check ownership (T.8)."""
        ...

    def latest(self, owner: str | None, *, session_id: str | None = None,
               since: datetime | None = None) -> TraceHeader | None:
        """The owner's most recent trace (in ``session_id`` when given, started at or after
        ``since`` when given): where a step without a trace id is attached (inferred)."""
        ...

    def list(self, query: TraceQuery) -> list[TraceSummary]:
        """Traces matching ``query``, newest first, at most ``query.limit``."""
        ...

    def pin(self, trace_id: str, pin: Pin) -> bool:
        """Hold the trace (replacing an earlier pin). False when there is no such trace."""
        ...

    def unpin(self, trace_id: str) -> bool:
        """Release the hold. False when there is no such trace or it was not pinned."""
        ...
