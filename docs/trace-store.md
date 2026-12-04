# The trace store

Helios records each traced tool call (`docs/trace-burndown.md`) in one SQL store,
whatever data source it queries (TD.8). This page is the store's contract: what's in it, how
to choose and upgrade it, and what a retention job can rely on. Helios deletes nothing on a
schedule (TD.6), so retention is the deployer's job.

## Choosing the store

```toml
[trace]
store = "sqlite"                 # <data_dir>/state/traces.db, beside the registry
# store = "postgresql+psycopg://helios@db.example.com/helios"   # several processes or hosts
# store = "memory"               # tests: gone when the process ends
question_storage = "text"        # or "hmac" or "none" (needs keys for hmac)
```

`HELIOS_TRACE__STORE` sets the same thing. A URL may carry a password: it is kept as a secret and
never shown in logs, health output or `repr`.

- **SQLite** is for one process per file. Several threads are fine: writes take turns (WAL mode,
  a 30-second busy timeout) and the writer batches them. Use SQLite on a network filesystem only
  when one process writes.
- **PostgreSQL** (`pip install 'helios-cortex[postgres]'`) is for several processes or hosts
  tracing to one store, such as several MCP servers behind a load balancer.

Other databases SQLAlchemy supports should work. Only SQLite and PostgreSQL are tested.

## Schema versions

Migrations are Alembic's, shipped in helios-cortex, with the version kept in
`helios_trace_version`. Every table starts with `helios_`, so the store can share a database
with the registry or an application.

- **SQLite** is upgraded automatically when the server starts.
- **PostgreSQL** is upgraded by the operator, after installing a new Helios:

  ```
  helios traces upgrade     # bring the schema to this helios-cortex's version
  helios traces current     # show the version the database is at
  ```

Until a database is upgraded, every write fails with `TraceStoreNotReady`. Tools keep
answering: the writer counts the lost items, and `health` reports `traces` as degraded with
that error.

## Tables

None of the tables holds row values (TD.4).

### `helios_traces`: one row per trace

| Column | Type | Meaning |
|---|---|---|
| `trace_id` | string, key | `t-` and 32 hex digits |
| `day` | date, indexed | the UTC day the trace started: delete by it |
| `started_at` | timestamp (UTC) | |
| `owner` | string | who asked; null for the service |
| `session_id` | string | the MCP session, when the host passes one |
| `model`, `revision_id` | string | the semantic model and the revision it answered from |
| `question_stated` | boolean | false when the trace began with a call that takes no question |
| `question_text` | text | the question, in `text` mode only |
| `question_digest` | string | `key_id:hex`, a keyed HMAC-SHA-256 of the question |
| `pinned_by`, `pinned_at`, `pin_reason` | | a hold (for example a legal hold): **a retention job must skip a trace with `pinned_at` set** |

### `helios_trace_steps`: one row per tool call

Keyed by (`trace_id`, `seq`). There is no foreign key to `helios_traces`, because a step can be
written before its trace.

| Column | Meaning |
|---|---|
| `seq` | the order within the trace (the call's start in microseconds) |
| `day` | the UTC day of the call, indexed |
| `started_at`, `duration_ms`, `ends_at_ms` | when it ran |
| `tool`, `outcome` (`ok`, `rejected`, `error`), `error_code` | what was called and how it went |
| `linkage` | `explicit` (the caller passed the trace id) or `inferred` (attached by session and question) |
| `owner` | who made this call |
| `question_*`, `question_drift` | a question stated on a joined trace, and whether it differs from the first |
| `request`, `observed` | JSON: what the tool was asked, and what it decided (matches, fact, joins) |
| `sql_fingerprint`, `dialect` | the compiled SQL's fingerprint, keyed unless questions are kept as text |
| `execution`, `execution_key` | the execution fingerprint (SQL, revision, identity, snapshots, pinned) and its hash, indexed for a result cache |
| `row_count`, `truncated`, `result_columns`, `result_digest` | what came back, without the values |

### `helios_trace_sql`: each SQL text once

| Column | Meaning |
|---|---|
| `sql_fingerprint` | key; what steps refer to |
| `sql_text` | the SQL, with its literals replaced by `?` unless questions are kept as text |
| `first_day` | the day it was first seen |

## Retention

Helios gives you the tools and leaves the policy to you. To keep 30 days:

```sql
-- The steps of traces older than the cutoff (except held traces), and old steps whose trace was never written.
DELETE FROM helios_trace_steps
 WHERE trace_id IN (SELECT trace_id FROM helios_traces WHERE day < :cutoff AND pinned_at IS NULL)
    OR (day < :cutoff AND trace_id NOT IN (SELECT trace_id FROM helios_traces));
DELETE FROM helios_traces WHERE day < :cutoff AND pinned_at IS NULL;
-- SQL texts no step refers to any more.
DELETE FROM helios_trace_sql
 WHERE sql_fingerprint NOT IN (SELECT sql_fingerprint FROM helios_trace_steps
                                WHERE sql_fingerprint IS NOT NULL);
```

`helios traces prune --older-than 30d` (T.12) runs these statements for you. On PostgreSQL with
a large store, you can partition `helios_trace_steps` and `helios_traces` by `day`, which turns
deleting a day into dropping a partition. Helios doesn't create partitions itself.
