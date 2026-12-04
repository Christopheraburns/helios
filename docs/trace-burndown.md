# Helios traces — burndown

The old Helios console recorded how a question became SQL and drew it (`TraceRecorder`,
`TraceWorkspace`); both were removed with the monolith (decomposition 8.2, 8.3). This track
brings traces back to the libraries: Helios records what its tools observed, keeps it in a store
the deployment chooses, and serves it as a picture through two tools. Designed with the owner
on 2026-12-03 and 2026-12-04, from the first host's use (Horus, through Daedalus).

Estimates are engineer-days. Check an item when it is done and tested, with the date and commit.
Breaking changes are allowed (Helios is not yet in production at a customer); this track ships as
**0.4.0**. Cross-repository work is named in each item (`Needs:` / `Then:`).

## Decisions

- [x] **TD.1** Record only what the server observed: the question as the agent stated it, the
  `search_semantics` matches, the validated request, the model revision, the compiled path (fact,
  joins) and SQL, and the outcome. Not the LLM's final answer, which the server never sees.
  *(2026-12-03)*
- [x] **TD.2** Linking: `search_semantics` starts a trace and returns `trace_id`; the other tools
  take it back. A call without it joins the caller's latest open trace, marked **inferred**, by
  the MCP session when the host passes one, else by caller and a time window. `question` is
  **required** on `search_semantics`, `compile_query` and `run_query` (optional on the metadata
  tools), and is labelled "as stated by the agent". *(2026-12-04)*
- [x] **TD.3** The question is stored per `[trace] question_storage`: `text` (default), `hmac` (a
  keyed hash only) or `none`. Keyed (HMAC-SHA-256 with a deployment secret), because a plain hash
  of a short question can be guessed. *(2026-12-04)*
- [x] **TD.4** Never row values, and no setting to allow them: a trace store that holds no data
  stays an audit log, not a second copy of governed data. A step keeps row count, truncated,
  columns and types, a keyed result hash, and the Iceberg snapshot ids read. *(2026-12-04)*
- [x] **TD.5** Pictures for any client, with no processing by the caller: `show_trace(format=)`
  gives SVG (default, drawn by Helios), Mermaid, JSON (`structuredContent`) or self-contained HTML
  (an MCP Apps `ui://` resource where the client supports it); PNG is an extra. No client is
  required; Cursor is a convenience, not a target. *(2026-12-04)*
- [x] **TD.6** Helios owns no retention. It writes a day-partitioned, documented layout and ships
  a `prune` helper the deployer may schedule, a warning when old traces pile up, a **pin/hold** that
  prune jobs skip, and an optional OpenTelemetry exporter. How long traces live is the
  deployment's (often legal) decision. *(2026-12-04, after comparing LangSmith, Langfuse, Phoenix
  and Palantir, and OMB M-26-14)*
- [x] **TD.7** No state in the library beyond a bounded write queue: steps are written
  asynchronously, dropped and counted when the queue is full, never slowing a query. The store is
  the deployment's: in-memory (tests), SQL (PostgreSQL), or the lakehouse (helios-cloudera).
  *(2026-12-04)*

## T0 Records and store (8.5)

- [x] **T.1** Records in helios-cortex: `Trace`, `TraceStep`, the `TraceStore` protocol (write
  steps, get, list for a caller, pin, unpin), and the **execution fingerprint** (SQL fingerprint +
  model revision + identity class + `{table: snapshot id}`), designed so a result cache can key on
  it later (see "Later"). An HMAC helper with a sub-key per purpose (question, result, SQL) and a
  key ring: each hash stores its key id, so a rotated key still verifies old traces. — 1d
  *(Done 2026-12-04: `helios_cortex.traces`. Also there: `QuestionStorage` and `QuestionRecord.of`
  (TD.3), `canonical_result` (the bytes a result hash is made from, so an auditor can reproduce
  it), `identity_class` (`service`, `user:<name>`, or a token's short hash), `Pin`, `TraceQuery`
  with a required owner (`EVERYONE` only by a host hook), and `trace_status` (`open`, `ok`,
  `recovered`, `failed`). A step refuses `rows` anywhere in its request or observations. Tests:
  `test_traces.py`, 25.)*
- [x] **T.2** The in-memory store, and the asynchronous writer: a bounded queue, drop and count
  when full, flush on shutdown; the dropped count is in `health`. — 0.5d
  *(Done 2026-12-04: `helios_cortex.trace_store`: `MemoryTraceStore`, and `TraceWriter` (capacity
  10,000, batches of 500 or after 1 s, the thread started by the first item and closed at exit;
  `stats()` counts dropped (queue full or closed) and lost (a failed write) items, and logs only
  the store error's type). Also `TraceStoreConformance` in `helios_cortex.conformance`, which
  T.6 and T.7 must pass; `Stores.traces` and a `traces` component in `health`, degraded once
  anything was dropped or lost. Tests: `test_trace_store.py`, `test_serve_health.py`.)*
- [ ] **T.3** Recording: `@audited` writes a step per tool call (tool, started, duration, outcome,
  linkage, request, matches for `search_semantics`, compiled path and SQL for `compile_query` and
  `run_query`, row count, truncated, columns and types, result HMAC, error code). SQL text is
  stored once by fingerprint. In `hmac` and `none` modes the SQL's literals are replaced by
  placeholders and the fingerprint is keyed: `WHERE callsign = 'AFL538'` says what was asked as
  plainly as the question does. A test asserts that no row value reaches any store. — 1.5d
- [ ] **T.4** Linking (TD.2): `trace_id` returned and accepted; `question` required on the three
  tools (breaking); `Caller` gains an optional `session_id` for the inferred fallback; a step whose
  question differs from its trace's first question is flagged. — 1d *(Then: Daedalus passes the
  MCP session id.)*
- [ ] **T.5** Snapshot ids per table read. Spike first: read them from Iceberg's metadata tables
  before the query, or pin the query to them (`FOR VERSION AS OF`), which makes the run
  reproducible by construction. Trino first; an engine without snapshots records none. — 1d
- [ ] **T.6** SQL backend (PostgreSQL, SQLAlchemy): `traces`, `trace_steps`, `trace_sql`,
  partitioned by day, with the `pinned` columns; the schema documented as a contract a deployer's
  retention job can rely on. — 1.5d
- [ ] **T.7** Lakehouse backend in helios-cloudera: steps produced to a Kafka topic; a documented
  Iceberg layout (partitioned by day) and the Flink SQL a host deploys to write it; reads through
  the Trino engine. Commits lag about a minute, so the serving process merges each caller's last
  few minutes of steps from its own buffer (read your writes). — 2d *(Then: Horus creates the
  topic, the job and the table.)*

## T1 Viewing (4.75)

- [ ] **T.8** `show_trace(trace_id?, format?)` (no id: the caller's latest) and
  `list_traces(since?, contains?, status?, limit?)`, scoped to the caller; a host hook decides who
  may see every caller's traces (an administrator or auditor). Read effect. — 1d
- [ ] **T.9** Renderers, each a pure function of the trace document, with golden-file tests:
  **SVG** in pure Python with no dependencies (lanes: question, matches, request, model path, SQL,
  result; the join path as a small layered drawing; inferred steps drawn differently; "result
  verifiable until" from whether the recorded snapshot still exists), **Mermaid**, **JSON** as
  `structuredContent`, and **HTML** with its script inlined (air-gap) as an MCP Apps `ui://` resource,
  reusing `examples/viewer`'s query-path drawing. — 2.5d *(Then: Daedalus passes images, structured
  content and `ui://` resources through.)*
- [ ] **T.10** PNG as an extra, `helios-serve[png]`, so the base install has no native libraries.
  — 0.25d
- [ ] **T.11** Pin/hold: `pin_trace(trace_id, reason)` and `unpin_trace`, by the trace's owner or
  the hook's administrator; who, when and why are kept; `show_trace` shows a pin. A legal hold is a
  pin. — 0.5d
- [ ] **T.12** `helios traces prune --older-than DAYS [--dry-run]` for each backend, skipping
  pinned traces and printing what it deletes; `health` and `helios check` report the oldest unpinned
  trace's age and warn past a threshold ("is pruning scheduled?"). No retention setting. — 0.5d

## T2 Export and release (2)

- [ ] **T.13** OpenTelemetry exporter, `helios-serve[otel]`: a trace is an OTel trace and each step
  a span, using the GenAI and database semantic conventions where they fit, with the same
  question and SQL rules as the store (T.3). An addition to a `TraceStore`, not a replacement:
  `show_trace` reads from the store. — 1d
- [ ] **T.14** Docs and release: a tracing guide (what is recorded, never rows, the question
  modes, keys and rotation, retention is the deployer's, pin, the backends' layouts, OTel), the
  README, and **0.4.0** with the breaking change (`question` required) in the changelog. — 1d
  *(Then: Horus pins 0.4.0 and reinstalls `~/daedalus-helios`; see Horus `docs/CROSS-REPO.md`.)*

Total 15.25 days.

## Later

- **Result cache** (its own track, not scheduled): a hot tier in memory and a cold tier on disk,
  keyed by T.1's execution fingerprint. Per caller by default (row filters and masks differ per
  user in `impersonate` and `token` modes; sharing only for `service` connections); exact
  invalidation by Iceberg snapshot; relative times ("last 24 hours") resolved to absolute ones
  before keying. The cold tier holds data, so it is a governed store in its own right: encrypted,
  marked with the highest classification it holds, purged. Steps then record `cache: miss | hot |
  cold`, and the result hash shows a cached answer matches the warehouse's.
