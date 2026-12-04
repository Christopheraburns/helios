# helios-serve

The Helios tools, as plain Python functions: list the published semantic models,
describe one, search their semantics, compile a question into SQL, run it as the
caller, and explain a column's lineage.

helios-serve depends only on helios-cortex. It has no MCP dependency and no HTTP
server: Daedalus serves the tools to shared, governed deployments, and helios-mcp
serves them over stdio to one developer's local agent.

```python
from helios_cortex import Caller
from helios_cortex.settings import Settings
from helios_serve import Stores, tools

stores = Stores.from_settings(Settings())      # the registry and the published models
alice = Caller("alice")                        # whoever the host says is asking

tools.search_semantics(alice, stores, question="revenue by region")
tools.compile_query(alice, stores, question="revenue by region", metrics=["revenue"], dimensions=["shop.customers.c_region"])
tools.run_query(alice, stores, question="revenue by region", metrics=["revenue"], dimensions=["shop.customers.c_region"])
```

Every tool is `tool(caller, stores, **arguments) -> dict`, with keyword arguments:

| Tool | What it returns |
|---|---|
| `list_models` | `{"models": [{"name", "status"}]}`: the published models the caller may see |
| `describe_model` | datasets, fields, metrics and relationships of a model (the first when `model` is omitted) |
| `search_semantics` | the datasets, fields and metrics a natural-language `question` involves |
| `describe` | one dataset, column (`database.table.column`) or metric by `name` |
| `compile_query` | SQL for `metrics`, `dimensions`, `filters`, in `dialect` (default: the model's own connection's) |
| `run_query` | the query's `columns` and `rows`, run on the model's connection as the caller |
| `explain_lineage` | a `column`'s lineage from a catalog that has it (Atlas in helios-cloudera) |
| `show_trace` | how an answer was reached: the question, matches, model path, SQL and a result summary (never rows), as a picture (`format`: `svg` by default, `mermaid`, `html`) in `view` beside the JSON document in `trace`; the caller's latest trace when `trace_id` is omitted |
| `list_traces` | the caller's traces, newest first, filtered by `since` (`24h`, or an ISO time), `contains`, `status` |

Only published models are served; an unreviewed proposal never is. A tool returns
`{"error": code, "message": ..., "retryable": ...}` for anything the caller can fix
rather than raising.

`Stores` holds what the tools read, and each part is the host's to replace:
`visibility` (which models a caller may see), `data_policy` (which queries may run;
by default only those the warehouse runs as the caller), `audit` (where a record of
each call goes, with administrator-only diagnostics for errors), `trace_access` (who
sees every caller's traces: nobody by default; `TraceAdministrators(["auditor"])`), `engines` and
`catalogs` (how a connection or a catalog is built).

## The tool registry

A server (Daedalus, helios-mcp) offers the tools from one source, the registry:

```python
from helios_serve import load_registry

registry = load_registry()
for tool in registry.tools():
    tool.name, tool.description, tool.input_schema, tool.effect   # what a server offers
registry.call("run_query", alice, stores, question="revenue?", metrics=["revenue"])     # same as tools.run_query
```

`input_schema` is JSON Schema built from the function's type hints (`Annotated[T,
"text"]` describes a parameter; a `TypedDict` is an object). It keeps to what MCP and
OpenAPI 3.0 share: an optional argument is left out of `required`, never typed `null`.
`effect` is `read` (Helios metadata only) or `query` (runs SQL on the warehouse as the
caller: `run_query` alone); no tool changes data. `registry.tools(effects={"read"})` is
a read-only metadata server.

`explain_lineage` is offered only when an installed catalog plugin has lineage (Atlas,
in helios-cloudera), so a base install lists six tools and one with helios-cloudera
seven.

Another package adds a tool by marking a function and registering it under the tool's
name:

```python
from helios_serve import tool

@tool(effect="read", description="What an agent reads to decide when to call it.")
def row_count(caller, stores, *, table: str) -> dict: ...
```

```toml
[project.entry-points."helios.tools"]
row_count = "my_package.tools:row_count"
```

## Health

`health(stores)` says whether the deployment can answer, for a host to serve wherever it
reports health (an HTTP `/healthz`, a Daedalus probe, a CLI):

```python
from helios_serve import health

health(stores)             # the model registry and the published models
health(stores, deep=True)  # also pings each warehouse connection and the catalog
# {"status": "healthy", "version": "0.1.0", "model_count": 3,
#  "components": [{"id": "registry", "label": ..., "status": "healthy", "description": ...}, ...]}
```

A component is `healthy`, `degraded` (reachable but not ready: a registry schema that
needs `helios registry upgrade`, or nothing published yet), `unavailable`, or `unknown`
(nothing configured to check). The deployment is `unavailable` when the registry or the
models are, `degraded` when any checked component is not healthy, and `healthy`
otherwise. Descriptions are fixed sentences: an exception's text never reaches the
result or the log. A deep check pings with the connection's own (service) credentials.

## Evaluation

`helios_serve.evaluation` measures how well an LLM answers questions through the tools.
A suite is a JSON list of questions, each with the SQL whose result is the right answer;
the LLM answers through the registry's tools, called directly as the caller (no MCP
server), and an answer is accurate when its last query returns the reference result.
Path metrics (tool calls, invalid and redundant calls, recovery, grounding, tokens, time)
are aggregated per LLM variant. It needs an LLM client: `pip install "helios-serve[eval]"`.

```sh
helios eval sample-suite.json                                   # a suite file: helios init --sample writes this one
helios eval sample-suite.json --candidate-model claude-opus-5-5 # compare the configured model with another
helios eval --list                                              # the suites saved in this deployment
helios eval my-suite --json                                     # a saved suite by id; the full report
```

```python
from helios_serve.evaluation import read_suite, run_evaluation

report = run_evaluation(read_suite("sample-suite.json"), stores, {"baseline": llm, "candidate": other},
                        caller=alice)
report.metrics["candidate"]["answer_accuracy"]
```

No suite ships in the package. A deployment keeps its own in `<data_dir>/state/eval-suites`
(`save_suite`, then `load_suite(id)`); the repository's `examples/eval/tpcds-v1.json` has 20
questions for a full TPC-DS warehouse. Without `--as`,
`helios eval` is one user running with the configured credentials, so it allows queries
on a service-identity connection (`single_user_policy()`); with `--as USER` the
warehouse enforces that user's access, as for any caller.


## Pictures in results

A result may carry a picture in `view`: `{"mime_type", "text", "uri"}`. `show_trace` is the
one tool that does: `image/svg+xml`, `text/vnd.mermaid` or `text/html` (a self-contained page).
A server turns it into its protocol's own content. helios-mcp makes an SVG an MCP image,
Mermaid a fenced Markdown block, and a page an embedded resource, and leaves `view` out of the
structured content. A tool marked `@tool(app="ui://...")` also has an MCP Apps view, which
`helios_serve.trace_render.APPS` holds. Renderers are pure functions of the trace document
(`helios_serve.trace_render`), so a host can draw a stored trace itself.
