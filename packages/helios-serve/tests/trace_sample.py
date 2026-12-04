"""A trace like one Horus records: a search, a refused query, then the query that answered,
attached by session (inferred), on a view over an Iceberg table whose snapshot was recorded."""
from datetime import datetime, timedelta, timezone

from helios_cortex.traces import (
    Column,
    Digest,
    ExecutionFingerprint,
    Pin,
    QuestionRecord,
    ResultSummary,
    Trace,
    TraceHeader,
    TraceStep,
)
from helios_serve.trace_view import trace_document

T0 = datetime(2026, 11, 23, 14, 5, 9, tzinfo=timezone.utc)
TRACE_ID = "t-5f0c2a9e4b7d41c3a8e6f1d2c3b4a596"
SQL = ("SELECT aircraft_positions.flight_category AS flight_category, COUNT(*) AS position_observations,\n"
       "  AVG(aircraft_positions.altitude_m) AS average_altitude_m\n"
       "FROM horus_dev_views.aircraft_positions AS aircraft_positions\n"
       "WHERE aircraft_positions.event_time >= ? AND aircraft_positions.event_time < ?\n"
       "GROUP BY aircraft_positions.flight_category\nLIMIT ?")


def sample_trace(*, pinned=False):
    header = TraceHeader(trace_id=TRACE_ID, owner="analyst", started_at=T0, model="horus_lake",
                         revision_id="9c1f0e7a2b3d4c5e", session_id="mcp-7",
                         question=QuestionRecord(text="On 11/23/26, how many aircraft position observations and "
                                                      "what average altitude for each flight category?"))
    search = TraceStep(trace_id=TRACE_ID, seq=1, tool="search_semantics", started_at=T0, outcome="ok",
                       duration_ms=42.0, owner="analyst",
                       observed={"revision_id": "9c1f0e7a2b3d4c5e", "matches": [
                           {"kind": "metric", "name": "position_observations", "dataset": "aircraft_positions"},
                           {"kind": "metric", "name": "average_altitude_m", "dataset": "aircraft_positions"},
                           {"kind": "field", "name": "Flight category",
                            "column": "horus_dev_views.aircraft_positions.flight_category"},
                           {"kind": "dataset", "name": "aircraft_positions", "table": "horus_dev_views.aircraft_positions"}]})
    refused = TraceStep(trace_id=TRACE_ID, seq=2, tool="run_query", started_at=T0 + timedelta(seconds=3),
                        outcome="rejected", duration_ms=18.0, owner="analyst", error_code="invalid_semantic_query",
                        request={"metrics": ["observations"], "dimensions": ["flight_category"]})
    ran = TraceStep(
        trace_id=TRACE_ID, seq=3, tool="run_query", started_at=T0 + timedelta(seconds=6), outcome="ok",
        linkage="inferred", duration_ms=2310.0, owner="analyst",
        request={"metrics": ["position_observations", "average_altitude_m"],
                 "dimensions": ["horus_dev_views.aircraft_positions.flight_category"],
                 "filters": [{"column": "horus_dev_views.aircraft_positions.event_time", "op": ">=",
                              "value": "2026-11-23T00:00:00"},
                             {"column": "horus_dev_views.aircraft_positions.event_time", "op": "<",
                              "value": "2026-11-24T00:00:00"}], "limit": 100},
        observed={"fact": "horus_dev_views.aircraft_positions", "joins": ["horus_dev_views.aircraft",
                                                                           "horus_dev_views.flight_categories"],
                  "revision_id": "9c1f0e7a2b3d4c5e"},
        sql_fingerprint="k1:" + "3" * 64, sql_text=SQL, dialect="trino",
        execution=ExecutionFingerprint("k1:" + "3" * 64, "9c1f0e7a2b3d4c5e", "service",
                                       snapshots={"iceberg.horus_dev.events": "7023118842211876543"}, pinned=pinned),
        result=ResultSummary(row_count=4, columns=(Column("flight_category"), Column("position_observations"),
                                                   Column("average_altitude_m")),
                             digest=Digest("k1", "ab" * 32)))
    pin = Pin(by="auditor", at=T0 + timedelta(days=1), reason="review 2026-114")
    return Trace(header, (search, refused, ran), pin)


def sample_document(*, verifiable=True):
    document = trace_document(sample_trace())
    document["steps"][2]["execution"]["verifiable"] = verifiable
    return document
