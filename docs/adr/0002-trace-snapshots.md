# ADR 0002: Which data a traced query read (snapshots)

- **Status:** Accepted, 2026-12-04
- **Deciders:** Helios owner
- **Burn-down task:** T.5 (`docs/trace-burndown.md`)

## Context

A trace keeps a keyed hash of every result, never the rows (TD.4). The hash proves what an
agent was shown only if someone can re-run the query on the same data later. So a trace must
say which version of each table the query read. A result cache keyed on the execution
fingerprint needs the same thing.

Helios can't assume what it queries. Some engines version their tables (Trino and Spark on
Iceberg or Delta). Most don't (DuckDB files, PostgreSQL, Impala on Hive tables). The first
host, Horus, queries Trino **views** (`horus_dev_views.*`) over one Iceberg table.

There are two ways to learn the version:

1. **Record:** read each table's current snapshot just before the query (Iceberg's `$history`)
   and store it. One cheap metadata read per table. But a commit can land between the read and
   the query, so the snapshot may be the one just before what the query actually read. Horus's
   lake commits about every 60 seconds, so this happens occasionally.
2. **Pin:** read the snapshots the same way, then rewrite the query to read exactly them
   (`FOR VERSION AS OF <id>` on each table). The traced SQL then re-runs on exactly the same
   data by construction, and the fingerprint is exact.

## Decision

1. **A capability of the engine, not of Helios.** `Engine.snapshots(tables, caller=)` returns
   `Snapshots(tables={table: snapshot id}, pinnable=...)`, or None for an engine without table
   versions (the default). `Engine.pin(sql, snapshots)` adds `FOR VERSION AS OF` with SQLGlot.
   Trino implements both for Iceberg. Other engines record nothing, and their traces say so.
2. **Chosen per connection:** `[connections.<name>] snapshots = "off" | "record" | "pin"`,
   default `off`. Snapshots are read only for traced queries, so tracing off costs no round
   trips.
3. **Pin when the query allows it, otherwise record.** A query is pinnable only when every table
   it names is itself versioned. `FOR VERSION AS OF` can't reach through a view, so a query on a
   view records the snapshots of the view's own tables (the definition is followed three views
   deep) and runs unpinned. `ExecutionFingerprint.pinned` says which happened. `pins_data` is
   true only for a pinned query, so a cache never trusts a recorded snapshot as exact.
4. **Snapshots are evidence, not a precondition.** If the lookup fails (not Iceberg, no access,
   a metadata error), the query runs as compiled and the step records no snapshots.
5. **Read as the caller.** In `impersonate` and `token` modes the metadata reads run as the
   caller, like the query, so a trace never reveals a table's history to someone who couldn't
   read the table.

## Consequences

- With `pin`, the SQL a tool returns includes `FOR VERSION AS OF`. That is the honest SQL: it
  is what ran.
- Horus queries views, so it gets `record`: what the data was, approximate across a commit. It
  can become exact by pointing its model at the Iceberg table with query-backed datasets (H.5),
  which compile the view's filter as a subquery over a pinnable table.
- Each traced query costs one metadata read per table (and one per view to resolve it). Three
  tables cost about three short queries on Trino.
- Snapshots outlive their usefulness when a table's snapshots expire (Horus keeps 7 days). After
  that a pinned query can't re-run, and T.9 shows "verifiable until" from whether the snapshot
  still exists.
- **To check on a live Trino before relying on it:** `$history` and `FOR VERSION AS OF` behave
  as documented on the host's Trino version, and a view can't be time-travelled. The tests use a
  stub coordinator.
