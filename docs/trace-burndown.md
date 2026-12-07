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
  asynchronously, dropped and counted when the queue is full, never slowing a query.
  *(2026-12-04)*
- [x] **TD.8** One store technology, independent of the data source: SQL through SQLAlchemy, as
  the model registry is (SQLite at `<data_dir>/state/traces.db` by default, PostgreSQL for shared
  or multi-replica deployments), plus in-memory for tests. Not the warehouse Helios queries: the
  next deployment may be any engine Helios supports, or several; warehouses are often read-only
  to Helios; and writing traces would need an identity of its own beside the callers'. A team
  that wants traces in its lakehouse, SIEM or observability stack routes OpenTelemetry there
  (T.13). The `TraceStore` protocol and its conformance suite stay, so a plugin can add a
  backend. *(2026-12-04; replaces the lakehouse backend, T.7)*

## T0 Records and store (7.5)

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
  T.6 must pass; `Stores.traces` and a `traces` component in `health`, degraded once
  anything was dropped or lost. Tests: `test_trace_store.py`, `test_serve_health.py`.)*
- [x] **T.3** Recording, and choosing where traces go. A `[trace]` section in helios.toml (and
  `HELIOS_TRACE__*`): `store` (`none`, `memory`; `sqlite` and SQL URLs with T.6) and
  `export` (`otel` with T.13) chosen independently, so a deployment can keep traces, emit
  OpenTelemetry only, do both, or neither; `question_storage`; the HMAC keys and which is current.
  `Stores.from_settings` builds the tracer from it. A write-only `TraceSink` protocol, which
  `TraceStore` extends with reads. Then `@audited` records a step per tool call (tool, started,
  duration, outcome, linkage, request, matches for `search_semantics`, model revision, compiled
  fact, joins, dialect and SQL, the execution fingerprint, row count, truncated, columns, result
  HMAC, error code), never failing the tool. A call that states a question starts a trace; one that
  doesn't joins the caller's latest trace within ten minutes (inferred), else starts one with no
  question. In `hmac` and `none` modes the SQL's literals and the filters' values are replaced by
  placeholders and the fingerprint is keyed: `WHERE callsign = 'AFL538'` says what was asked as
  plainly as the question does. A test asserts that no row value reaches any store. — 2d
  *(Done 2026-12-04: `TraceSettings` (`[trace]`), `helios_serve.tracing` (`Tracer`,
  `tracer_from_settings`, `observe`), `TraceSink` and `trace_store_for` in helios-cortex. A tool
  reports what it decided with `observe(...)` (model and revision from `_resolve`, dialect and
  identity mode from `run_query`), collected by `@audited` through a context variable, so tool
  results did not change. Linking within one process; across processes it needs T.4's explicit
  `trace_id`. `QuestionRecord.absent()` for a trace no question started; `TraceStep.sql_text`.
  `export = ["otel"]` and stores other than `memory` are refused with the item that brings them.
  Tests: `test_tracing.py` (14).)*
- [x] **T.4** Linking (TD.2): `trace_id` returned and accepted; `question` required on the three
  tools (breaking); `Caller` gains an optional `session_id` for the inferred fallback; a step whose
  question differs from its trace's first question is flagged. — 1d *(Then: Daedalus passes the
  MCP session id.)*
  *(Done 2026-12-04. Every tool takes an optional `trace_id` and every traced result returns
  one; `question` is required on `compile_query` and `run_query` (`question_required` when blank)
  and optional on `query_values` and the facade's `compile`/`query`, which trace a program's call.
  A passed trace id joins, unless it is malformed or known here to be another caller's (each
  step records its `owner`, so T.8 can check ids that came from other processes). Without one, a
  call joins the caller's latest trace in its session (`Caller.session_id`) when recent and
  asking the same question (half the shorter question's words shared, compared as hashed words),
  else starts a trace: the question is the trace boundary. `question_drift` flags a different
  question on a passed trace. Steps are numbered by start microsecond, so replicas interleave in
  order. Tests: `test_tracing.py` (22), `test_traces.py`, and the helios-mcp, helios-semantic and
  integration tests updated for the required question.)*
- [x] **T.5** Snapshot ids per table read. Spike first: read them from Iceberg's metadata tables
  before the query, or pin the query to them (`FOR VERSION AS OF`), which makes the run
  reproducible by construction. Trino first; an engine without snapshots records none. — 1d
  *(Done 2026-12-04, [ADR 0002](adr/0002-trace-snapshots.md): both, per connection
  (`snapshots = "off" | "record" | "pin"`, default off; read only for traced queries).
  `Engine.snapshots()` / `Engine.pin()` as an engine capability (None by default); Trino reads
  Iceberg's `$history` as the caller and follows views to their tables. A query is pinned
  (`FOR VERSION AS OF`) only when every table it names is versioned: views can't be pinned
  through, so Horus (views) records. `ExecutionFingerprint.pinned`; `pins_data` only when pinned.
  A failed lookup never fails the query. Tests: `test_trino_engine.py` (stub coordinator),
  `test_tracing.py`. Still to check on a live Trino: `$history`, `FOR VERSION AS OF`, views.)*
- [x] **T.6** The SQL store (TD.8), through SQLAlchemy like the registry: `[trace] store =
  "sqlite"` (the file `<data_dir>/state/traces.db`) or a SQLAlchemy URL (PostgreSQL through the
  `postgres` extra). Tables `traces`, `trace_steps`, `trace_sql` (SQL text once per fingerprint)
  and the pin columns, with a `day` column indexed for retention (PostgreSQL may partition on it);
  migrations as the registry's; the schema documented as a contract a deployer's retention job can
  rely on. Passes `TraceStoreConformance`. Docs: one process per SQLite file (and SQLite on a
  network filesystem only with one writer); PostgreSQL for more. — 2d
  *(Done 2026-12-04: `helios_cortex.trace_sql.SqlTraceStore` with its own Alembic migrations
  (`helios_trace_version`). Tables `helios_traces`, `helios_trace_steps` and `helios_trace_sql`,
  prefixed like the registry's so they can share a database; `day` indexed on traces and steps;
  `execution_key` indexed for the result cache; no foreign key from steps to traces, since a step
  may be written first. Writes are insert-if-absent (`ON CONFLICT DO NOTHING`), so retried
  batches change nothing; `list` computes status and step counts in SQL. `store = "sqlite"`
  resolves to `<data_dir>/state/traces.db` and is upgraded by itself; PostgreSQL is left to
  `helios traces upgrade` (new command; `current` shows the version), and until then writes fail
  as `TraceStoreNotReady`, counted by the writer and shown in `health`. SQLite runs in WAL mode
  with a busy timeout. The contract and a retention SQL example: [trace-store.md](trace-store.md).
  Tests: `test_trace_sql.py` (conformance on a SQLite file, in-memory SQLite and PostgreSQL 17,
  every field round-tripped, retention by day skipping pins), `test_cli.py`, `test_tracing.py`.)*
- [ ] ~~**T.7** Lakehouse backend in helios-cloudera~~ — **Cut 2026-12-04** (TD.8): it tied
  Helios to one kind of data source, needed Kafka, a Flink job and a read-your-writes buffer for
  its minute of lag, and wrote to a warehouse that may be read-only. Traces reach a lake through
  OpenTelemetry instead.

## T1 Viewing (4.75)

- [x] **T.8** `show_trace(trace_id?, format?)` (no id: the caller's latest) and
  `list_traces(since?, contains?, status?, limit?)`, scoped to the caller; a host hook decides who
  may see every caller's traces (an administrator or auditor). Read effect. With OpenTelemetry
  only (no store), they answer from T.13's recent buffer and say that older traces are in the
  tracing backend. — 1d
  *(Done 2026-12-04: `show_trace` and `list_traces` in `helios_serve.tools`, Read effect,
  audited but never traced (looking would otherwise become the caller's latest trace). The
  trace document (`helios_serve.trace_view.trace_document`, version 1) is what T.9's renderers
  take; `format` is `json` until they arrive. Before reading, the tools flush this process's
  writer, so the trace of the answer just given is there. Ownership is `trace_owner(caller)`:
  the username, else a short hash of a token-only caller's token (they no longer share the
  service's traces), else the service. Another caller's trace reads as missing; a step another
  caller attached from another process is hidden from the owner and counted (`hidden_steps`).
  The hook is `Stores.trace_access` (`TraceAccess`; `OwnTracesOnly` by default,
  `TraceAdministrators([...])`), which lets `show_trace` open any trace and
  `list_traces(all_callers=True)` list everyone's. `since` takes `30m`/`24h`/`7d` or an ISO time.
  Without a store the tools answer `traces_unavailable`; the OpenTelemetry-only buffer is T.13's.
  Tests: `test_trace_tools.py` (11), `test_traces.py`, `test_tool_registry.py`.)*
- [x] **T.9** Renderers, each a pure function of the trace document, with golden-file tests:
  **SVG** in pure Python with no dependencies (lanes: question, matches, request, model path, SQL,
  result; the join path as a small layered drawing; inferred steps drawn differently; "result
  verifiable until" from whether the recorded snapshot still exists), **Mermaid**, **JSON** as
  `structuredContent`, and **HTML** with its script inlined (air-gap) as an MCP Apps `ui://` resource,
  reusing `examples/viewer`'s query-path drawing. — 2.5d *(Then: Daedalus passes images, structured
  content and `ui://` resources through.)*
  *(Done 2026-12-04: `helios_serve.trace_render`: `render_svg` (pure Python, characters
  measured by an average width so the output is the same everywhere; a card per step, inferred
  steps dashed, failures red, refusals amber; the model path as fact and joins in two layers),
  `render_mermaid` (a flowchart, dotted arrows to inferred steps) and `render_html` (the SVG and
  each step's detail to open; no script, no network). `show_trace(format=)` is `svg` by default,
  or `mermaid`, `html` or `json`; the picture is in `view` (`mime_type`, `text`, `uri`) and the
  document in `trace`, which is the structured content. helios-mcp turns `view` into an MCP image,
  fenced Mermaid text or an embedded page, names the MCP Apps view in `_meta.ui.resourceUri`
  (`@tool(app=...)`), and serves `ui://helios/trace` (`text/html;profile=mcp-app`, the
  2026-01-26 handshake), a shell that shows the result's page or image. "Verifiable until" became
  **re-checkable now**: `Engine.snapshots_exist` (Trino reads `$snapshots`, as the viewer), so a step says
  yes (exactly when pinned, approximately when recorded), no (expired), or nothing when unknown;
  an expiry date isn't knowable without the table's expiry policy. The examples/viewer drawing
  needed Cytoscape from a CDN, so the model path is drawn in the SVG instead. Tests: golden files
  in `helios-serve/tests/golden` (`HELIOS_UPDATE_GOLDEN=1` to accept a change),
  `test_trace_render.py`, `test_trace_tools.py`, helios-mcp `test_mcp_tools.py`,
  `test_trino_engine.py`. Still to check with a real MCP Apps host (Claude, VS Code).)*
- [ ] **T.10** PNG as an extra, `helios-serve[png]`, so the base install has no native libraries.
  — 0.25d
- [ ] **T.11** Pin/hold: `pin_trace(trace_id, reason)` and `unpin_trace`, by the trace's owner or
  the hook's administrator; who, when and why are kept; `show_trace` shows a pin. A legal hold is a
  pin. — 0.5d
- [ ] **T.12** `helios traces prune --older-than DAYS [--dry-run]` for each backend, skipping
  pinned traces and printing what it deletes; `health` and `helios check` report the oldest unpinned
  trace's age and warn past a threshold ("is pruning scheduled?"). No retention setting. — 0.5d

## T2 Export and release (2.5)

- [ ] **T.13** OpenTelemetry, alone or beside a store (`[trace] export = ["otel"]`,
  `helios-serve[otel]`): a trace is an OTel trace and each step a span, using the GenAI and
  database semantic conventions where they fit, with the same question and SQL rules as the store
  (T.3). Configured by the standard `OTEL_EXPORTER_OTLP_*` and `OTEL_SERVICE_NAME` variables; spans
  go through OpenTelemetry's own batch processor (bounded, drops rather than blocks), not
  `TraceWriter`, and `health` reports its drops separately. With no store, each process keeps a
  small recent buffer (the last few minutes per caller, bounded) so "show me how you got that"
  still works. — 1.5d
- [ ] **T.14** Docs and release: a tracing guide (what is recorded, never rows, the question
  modes, keys and rotation, retention is the deployer's, pin, the backends' layouts, OTel), the
  README, and **0.4.0** with the breaking change (`question` required) in the changelog. Refresh
  the README badges after publishing (`docs/images/badges/*.svg` are saved copies of the shields.io
  badges, because GitHub's image proxy times out on the live ones). — 1d
  *(Then: Horus pins 0.4.0 and reinstalls `~/daedalus-helios`; see Horus `docs/CROSS-REPO.md`.)*

Total 14.75 days (T.7, 2 days, cut).

## Later

- **Result cache** (its own track, not scheduled): a hot tier in memory and a cold tier on disk,
  keyed by T.1's execution fingerprint. Per caller by default (row filters and masks differ per
  user in `impersonate` and `token` modes; sharing only for `service` connections); exact
  invalidation by Iceberg snapshot; relative times ("last 24 hours") resolved to absolute ones
  before keying. The cold tier holds data, so it is a governed store in its own right: encrypted,
  marked with the highest classification it holds, purged. Steps then record `cache: miss | hot |
  cold`, and the result hash shows a cached answer matches the warehouse's.
