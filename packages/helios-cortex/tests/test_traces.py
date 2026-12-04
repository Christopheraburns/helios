"""Trace records, keys and the execution fingerprint (trace burndown T.1)."""
from datetime import datetime, timedelta, timezone

import pytest

from helios_cortex import Caller
from helios_cortex.traces import (
    EVERYONE,
    Column,
    Digest,
    ExecutionFingerprint,
    Pin,
    QuestionRecord,
    QuestionStorage,
    ResultSummary,
    Trace,
    TraceHeader,
    TraceKeys,
    TraceQuery,
    TraceStep,
    canonical_result,
    identity_class,
    new_trace_id,
    trace_status,
)

T0 = datetime(2026, 12, 4, 23, 59, 30, tzinfo=timezone.utc)
KEY_A = b"a" * 32
KEY_B = b"b" * 32


def keys(current="k1", **extra):
    return TraceKeys({"k1": KEY_A, **extra}, current)


def step(seq, outcome="ok", trace_id="t-1", **kwargs):
    return TraceStep(trace_id=trace_id, seq=seq, tool="run_query", started_at=T0 + timedelta(seconds=seq),
                     outcome=outcome, **kwargs)


def header(trace_id="t-1", question="all flight history on AFL538"):
    return TraceHeader(trace_id=trace_id, owner="alice", started_at=T0,
                       question=QuestionRecord.of(question, "text", None), model="horus_lake")


# ---------------------------------------------------------------------------- keys
def test_a_digest_verifies_and_a_changed_input_does_not():
    ring = keys()
    digest = ring.digest("question", "all flight history on AFL538")
    assert digest.key_id == "k1" and len(digest.value) == 64
    assert ring.verify("question", "all flight history on AFL538", digest)
    assert not ring.verify("question", "all flight history on AFL539", digest)


def test_each_purpose_has_its_own_key():
    ring = keys()
    assert ring.digest("question", "x") != ring.digest("result", "x") != ring.digest("sql", "x")
    assert not ring.verify("result", "x", ring.digest("question", "x"))


def test_the_hash_is_keyed_so_a_guess_without_the_key_does_not_match():
    import hashlib

    digest = keys().digest("question", "show vessels near Bandar Abbas")
    assert digest.value != hashlib.sha256(b"show vessels near Bandar Abbas").hexdigest()
    other_deployment = TraceKeys({"k1": KEY_B}, "k1")
    assert not other_deployment.verify("question", "show vessels near Bandar Abbas", digest)


def test_a_rotated_key_still_verifies_old_hashes_until_it_leaves_the_ring():
    old = keys().digest("result", "rows")
    rotated = keys(current="k2", k2=KEY_B)
    assert rotated.digest("result", "rows").key_id == "k2"
    assert rotated.verify("result", "rows", old)
    assert not TraceKeys({"k2": KEY_B}, "k2").verify("result", "rows", old)


def test_keys_are_checked_and_never_shown():
    with pytest.raises(ValueError, match="shorter than 32"):
        TraceKeys({"k1": b"short"}, "k1")
    with pytest.raises(ValueError, match="not in the key ring"):
        TraceKeys({"k1": KEY_A}, "k2")
    with pytest.raises(ValueError, match="no ':'"):
        TraceKeys({"k:1": KEY_A}, "k:1")
    with pytest.raises(ValueError, match="at least one"):
        TraceKeys({}, "k1")
    with pytest.raises(ValueError, match="purpose"):
        keys().digest("answer", "x")
    assert "aaaa" not in repr(keys()) and "k1" in repr(keys())


def test_a_digest_round_trips_as_text():
    digest = keys().digest("sql", "SELECT 1")
    assert Digest.parse(str(digest)) == digest
    with pytest.raises(ValueError):
        Digest.parse("no-key-id")


# ---------------------------------------------------------------------------- questions
@pytest.mark.parametrize(("storage", "text", "hashed"), [
    ("text", True, True), ("hmac", False, True), ("none", False, False)])
def test_a_question_is_kept_as_the_storage_mode_says(storage, text, hashed):
    record = QuestionRecord.of("all flight history on AFL538", storage, keys())
    assert (record.text == "all flight history on AFL538") is text
    assert (record.digest is not None) is hashed
    assert record.withheld is not text


def test_text_mode_without_keys_keeps_the_text_alone():
    assert QuestionRecord.of("q?", QuestionStorage.TEXT, None) == QuestionRecord(text="q?")


def test_hmac_mode_needs_keys_and_every_mode_needs_a_question():
    with pytest.raises(ValueError, match="needs trace keys"):
        QuestionRecord.of("q?", "hmac", None)
    with pytest.raises(ValueError, match="required"):
        QuestionRecord.of("  ", "none", None)
    with pytest.raises(ValueError):
        QuestionRecord.of("q?", "plain", None)


# ---------------------------------------------------------------------------- results
def test_the_result_hash_covers_columns_rows_and_their_order():
    ring = keys()
    columns = ["flight_category", "position_observations"]
    rows = [["jet", 10895], ["commercial", 95150]]
    digest = ring.digest("result", canonical_result(columns, rows))
    assert ring.verify("result", canonical_result(columns, [tuple(r) for r in rows]), digest)
    assert not ring.verify("result", canonical_result(columns, rows[::-1]), digest)
    assert not ring.verify("result", canonical_result(["category", "n"], rows), digest)


def test_values_json_cannot_hold_are_hashed_by_their_text():
    when = datetime(2026, 12, 3, 12, 11, 55)
    assert canonical_result(["t"], [[when]]) == b'{"columns":["t"],"rows":[["2026-12-03 12:11:55"]]}'


# ---------------------------------------------------------------------------- fingerprint
def test_identity_class_is_shared_only_in_service_mode():
    assert identity_class("service", Caller(username="alice")) == "service"
    assert identity_class("impersonate", Caller(username="alice")) == "user:alice"
    token_class = identity_class("token", Caller(token="secret-token"))
    assert token_class.startswith("token:") and "secret" not in token_class
    with pytest.raises(ValueError, match="needs a caller"):
        identity_class("impersonate", None)


def test_equal_fingerprints_mean_same_sql_revision_identity_and_snapshots():
    base = dict(sql_fingerprint="abc", revision_id="r7", identity="service")
    one = ExecutionFingerprint(**base, snapshots={"lake.events": 1, "lake.tiles": 2})
    same = ExecutionFingerprint(**base, snapshots={"lake.tiles": "2", "lake.events": "1"})
    assert one == same and one.key() == same.key() and hash(one) == hash(same)
    assert not one.pins_data                                            # recorded, not pinned
    pinned = ExecutionFingerprint(**base, snapshots=one.snapshots, pinned=True)
    assert pinned.pins_data and pinned != one
    for change in ({"sql_fingerprint": "abd"}, {"revision_id": "r8"}, {"identity": "user:alice"}):
        assert ExecutionFingerprint(**(base | change), snapshots=one.snapshots) != one
    assert ExecutionFingerprint(**base, snapshots={"lake.events": 3, "lake.tiles": 2}) != one
    assert not ExecutionFingerprint(**base).pins_data
    with pytest.raises(ValueError):
        ExecutionFingerprint(sql_fingerprint="", revision_id=None, identity="service")


# ---------------------------------------------------------------------------- records
def test_steps_never_hold_row_values():
    with pytest.raises(ValueError, match=r"row values \(rows\)"):
        step(0, observed={"rows": [["jet", 1]]})
    with pytest.raises(ValueError, match=r"row values \(compiled.sample_rows\)"):
        step(0, observed={"compiled": {"sample_rows": []}})
    with pytest.raises(ValueError, match=r"row values"):
        step(0, request={"filters": [{"column": "c", "op": "=", "value": "x", "rows": 1}]})
    ok = step(0, request={"metrics": ["position_observations"]}, observed={"fact": "aircraft_positions", "joins": []},
              result=ResultSummary(row_count=5, columns=[Column("callsign", "varchar")]))
    assert ok.result.columns == (Column("callsign", "varchar"),)
    with pytest.raises(TypeError):
        ok.request["metrics"] = []


def test_steps_check_their_fields_and_keep_times_in_utc():
    for bad in ({"outcome": "maybe"}, {"linkage": "guessed"}):
        with pytest.raises(ValueError):
            step(0, **bad)
    with pytest.raises(ValueError):
        step(-1)
    with pytest.raises(ValueError, match="timezone-aware"):
        TraceStep(trace_id="t-1", seq=0, tool="x", started_at=datetime(2026, 12, 4), outcome="ok")
    later_zone = TraceStep(trace_id="t-1", seq=0, tool="x", outcome="ok",
                           started_at=datetime(2026, 12, 5, 1, 0, tzinfo=timezone(timedelta(hours=3))))
    assert later_zone.started_at.tzinfo == timezone.utc and later_zone.day.isoformat() == "2026-12-04"
    with pytest.raises(ValueError):
        ResultSummary(row_count=-1)


@pytest.mark.parametrize(("outcomes", "status"), [
    ((), "open"), (("ok", "ok"), "ok"), (("rejected", "ok"), "recovered"), (("ok", "error"), "failed")])
def test_a_traces_status_follows_its_last_step(outcomes, status):
    assert trace_status([step(i, o) for i, o in enumerate(outcomes)]) == status


def test_a_trace_orders_its_steps_and_summarises_without_them():
    trace = Trace(header(), steps=(step(2, duration_ms=800), step(0), step(1, "rejected")),
                  pin=Pin(by="auditor", at=T0, reason="legal hold 2026-114"))
    assert [s.seq for s in trace.steps] == [0, 1, 2]
    summary = trace.summary()
    assert (summary.status, summary.step_count, summary.pinned, summary.duration_ms) == ("recovered", 3, True, 2800)
    assert summary.question.text == "all flight history on AFL538"
    assert trace.header.day.isoformat() == "2026-12-04"
    with pytest.raises(ValueError, match="belong"):
        Trace(header(), steps=(step(0, trace_id="t-2"),))


def test_a_pin_says_who_and_why():
    with pytest.raises(ValueError):
        Pin(by="auditor", at=T0, reason=" ")


def test_trace_ids_are_unique():
    ids = {new_trace_id() for _ in range(100)}
    assert len(ids) == 100 and all(i.startswith("t-") and len(i) == 34 for i in ids)


def test_a_query_must_say_whose_traces():
    assert TraceQuery(owner=EVERYONE).owner is EVERYONE
    assert TraceQuery(owner=None).owner is None
    with pytest.raises(ValueError, match="owner"):
        TraceQuery(owner=42)
    with pytest.raises(ValueError, match="limit"):
        TraceQuery(owner="alice", limit=0)
    with pytest.raises(ValueError, match="timezone-aware"):
        TraceQuery(owner="alice", since=datetime(2026, 12, 4))


def test_a_question_that_was_never_stated_is_not_a_withheld_one():
    absent = QuestionRecord.absent()
    assert not absent.stated and not absent.withheld
    assert QuestionRecord.of("q?", "none", None).withheld
    with pytest.raises(ValueError, match="not stated"):
        QuestionRecord(text="q?", stated=False)


def test_a_trace_id_must_have_the_right_shape():
    from helios_cortex.traces import is_trace_id

    assert is_trace_id(new_trace_id())
    for wrong in (None, 42, "t-123", "T-" + "0" * 32, "t-" + "0" * 32 + "\n", "'; DROP TABLE traces --"):
        assert not is_trace_id(wrong)


def test_a_caller_may_carry_its_session():
    assert Caller("alice", session_id="mcp-7").session_id == "mcp-7"
    assert Caller("alice", session_id="a") == Caller("alice", session_id="b")    # the same person
    with pytest.raises(ValueError, match="session_id"):
        Caller("alice", session_id=" ")


def test_a_trace_belongs_to_a_username_a_token_or_the_service():
    from helios_cortex.traces import trace_owner

    assert trace_owner(Caller("alice", "jwt")) == "alice"
    by_token = trace_owner(Caller(token="secret-jwt"))
    assert by_token.startswith("token:") and "secret" not in by_token
    assert by_token != trace_owner(Caller(token="other-jwt"))
    assert trace_owner(None) is None and trace_owner(Caller()) is None


def test_only_the_hooks_administrators_see_every_trace():
    from helios_cortex.traces import OwnTracesOnly, TraceAdministrators

    assert not OwnTracesOnly().sees_every_trace(Caller("root"))
    admins = TraceAdministrators(["auditor"])
    assert admins.sees_every_trace(Caller("auditor"))
    assert not admins.sees_every_trace(Caller("alice")) and not admins.sees_every_trace(None)
    assert not admins.sees_every_trace(Caller(token="auditor"))
