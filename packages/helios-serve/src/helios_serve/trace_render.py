"""Pictures of a trace (trace burndown T.9): SVG, Mermaid and HTML, each a pure function of
the trace document (``helios_serve.trace_view.trace_document``), so any client can show one
with no processing: an SVG is an image, Mermaid is text a Markdown viewer draws, and the HTML
page is self-contained (no script or font from a network: it works air-gapped).

The SVG has no dependencies: text is measured by an average character width, so the output
is the same on every machine (the golden-file tests depend on it). Each step is a card: an
inferred step (attached by session, not by a passed trace id) has a dashed border; a failed
one is red, a refused one amber. The rows inside follow the question to the answer:
question, matches, request, model path (the fact and the tables it joins, drawn as a small
layered graph), SQL, and the result, with whether it can still be re-checked (its snapshots
still exist).

``TRACE_APP`` is the MCP Apps view (``ui://helios/trace``): a shell that shows whichever
picture a ``show_trace`` result carries, for a host that runs MCP Apps.
"""
from __future__ import annotations

import html
from collections.abc import Mapping, Sequence
from typing import Any

TRACE_APP_URI = "ui://helios/trace"

# ---------------------------------------------------------------------------- shared text
WIDTH = 960
PAD = 24
CARD_X = PAD
CARD_W = WIDTH - 2 * PAD
LABEL_X = CARD_X + 52
TEXT_X = LABEL_X + 92
TEXT_W = CARD_X + CARD_W - 16 - TEXT_X
LINE = 18
CHAR = 7.0          # average width of a 13px sans-serif character
MONO = 7.3          # 12px monospace
MAX_SQL_LINES = 14
MAX_MATCHES = 8

COLORS = {"bg": "#fafaf9", "card": "#ffffff", "text": "#1c1917", "muted": "#78716c", "line": "#d6d3d1",
          "accent": "#2563eb", "fact": "#b45309", "dim": "#0f766e", "ok": "#15803d", "rejected": "#b45309",
          "error": "#b91c1c", "pin": "#7c3aed"}
OUTCOME = {"ok": "ok", "rejected": "refused", "error": "failed"}


def _wrap(text: str, width: int) -> list[str]:
    """``text`` in lines of at most ``width`` characters, broken at spaces where possible."""
    lines: list[str] = []
    for paragraph in str(text).splitlines() or [""]:
        line = ""
        for word in paragraph.split(" "):
            while len(word) > width:                 # a word longer than a line: cut it
                if line:
                    lines.append(line)
                    line = ""
                lines.append(word[:width])
                word = word[width:]
            candidate = f"{line} {word}" if line else word
            if len(candidate) > width:
                lines.append(line)
                line = word
            else:
                line = candidate
        lines.append(line)
    return lines


def _short(text: str, width: int) -> str:
    return text if len(text) <= width else text[:max(width - 1, 0)] + "…"


def _ms(value: float | None) -> str:
    if value is None:
        return "?"
    return f"{value / 1000:.1f} s" if value >= 1000 else f"{value:.0f} ms"


def _filter(item: Any) -> str:
    if not isinstance(item, Mapping):
        return str(item)
    column = item.get("column") or item.get("field") or "?"
    op = item.get("op", "?")
    if "value" not in item:
        return f"{column} {op}"
    value = item["value"]
    shown = ", ".join(map(repr, value)) if isinstance(value, list) else repr(value) if isinstance(value, str) else value
    return f"{column} {op} {shown}"


def question_line(question: Mapping[str, Any] | None) -> str:
    if not question or not question.get("stated"):
        return "No question was stated (the trace began with a call that takes none)."
    if question.get("withheld"):
        return "Question withheld: this server keeps only a keyed hash of it."
    return f"“{question.get('text')}”"


def _matches(observed: Mapping[str, Any]) -> list[str]:
    matches = observed.get("matches") or []
    shown = [f"{m.get('kind', '?')} {m.get('name') or m.get('column') or m.get('table') or '?'}"
             for m in matches[:MAX_MATCHES] if isinstance(m, Mapping)]
    if len(matches) > MAX_MATCHES:
        shown.append(f"and {len(matches) - MAX_MATCHES} more")
    return shown


def _request(request: Mapping[str, Any]) -> list[str]:
    out = []
    for key in ("metrics", "dimensions"):
        if request.get(key):
            out.append(f"{key}: " + ", ".join(map(str, request[key])))
    if request.get("filters"):
        out.append("filters: " + "; ".join(_filter(f) for f in request["filters"]))
    for key in ("name", "limit", "dialect", "model", "column"):
        if request.get(key) is not None:
            out.append(f"{key}: {request[key]}")
    return out


def _snapshots(execution: Mapping[str, Any]) -> str | None:
    snapshots = execution.get("snapshots") or {}
    if not snapshots:
        return None
    tables = ", ".join(f"{t} @ {s}" for t, s in sorted(snapshots.items()))
    how = "pinned (FOR VERSION AS OF)" if execution.get("pinned") else "recorded just before the query"
    return f"snapshots: {tables}, {how}"


def recheck_line(execution: Mapping[str, Any]) -> str | None:
    """Whether the result can still be re-checked against its data."""
    verifiable = execution.get("verifiable")
    if verifiable is True:
        exact = "exactly" if execution.get("pins_data") else "approximately (a commit may have landed in between)"
        return f"re-checkable: yes, {exact}; its snapshots still exist"
    if verifiable is False:
        return "re-checkable: no; its snapshots have expired"
    return None


def _result(step: Mapping[str, Any]) -> list[str]:
    result = step.get("result") or {}
    execution = step.get("execution") or {}
    out = []
    if result:
        count = result.get("row_count", 0)
        rows = f"{count} row{'s' if count != 1 else ''}" + (", cut off at the limit" if result.get("truncated") else "")
        out.append(rows)
        columns = [c.get("name") for c in result.get("columns") or [] if isinstance(c, Mapping)]
        if columns:
            out.append("columns: " + ", ".join(map(str, columns)))
    if execution:
        out.append(f"ran as: {execution.get('identity')}")
        for line in (_snapshots(execution), recheck_line(execution)):
            if line:
                out.append(line)
    if result.get("digest"):
        out.append(f"result hash: {_short(str(result['digest']), 24)} (the rows are never stored)")
    return out


def _sql_lines(step: Mapping[str, Any], width: int) -> list[str]:
    sql = (step.get("sql") or {}).get("text")
    if not sql:
        return []
    lines = [part for line in str(sql).splitlines() for part in _wrap(line, width)]
    if len(lines) > MAX_SQL_LINES:
        lines = lines[:MAX_SQL_LINES - 1] + [f"… {len(lines) - MAX_SQL_LINES + 1} more lines"]
    return lines


def step_summary(step: Mapping[str, Any]) -> str:
    """One line for a step: what it found or did."""
    observed = step.get("observed") or {}
    result = step.get("result") or {}
    if step.get("error_code"):
        return f"{OUTCOME.get(step.get('outcome', ''), step.get('outcome'))}: {step['error_code']}"
    if result:
        return f"{result.get('row_count', 0)} rows"
    if observed.get("matches") is not None:
        return f"{len(observed['matches'])} matches"
    if observed.get("fact"):
        return f"compiled on {observed['fact']}"
    return OUTCOME.get(step.get("outcome", ""), str(step.get("outcome")))


# ---------------------------------------------------------------------------- SVG
class _Canvas:
    def __init__(self) -> None:
        self.parts: list[str] = []

    def text(self, x: float, y: float, value: str, cls: str = "t", fill: str | None = None,
             anchor: str | None = None) -> None:
        extra = (f' style="fill:{fill}"' if fill else "") + (f' text-anchor="{anchor}"' if anchor else "")
        self.parts.append(f'<text x="{x:g}" y="{y:g}" class="{cls}"{extra}>{html.escape(value)}</text>')

    def rect(self, x: float, y: float, w: float, h: float, *, fill: str, stroke: str | None = None,
             radius: float = 6, dashed: bool = False, width: float = 1) -> None:
        stroke_attr = f' stroke="{stroke}" stroke-width="{width:g}"' if stroke else ""
        dash = ' stroke-dasharray="6 4"' if dashed else ""
        self.parts.append(f'<rect x="{x:g}" y="{y:g}" width="{w:g}" height="{h:g}" rx="{radius:g}" '
                          f'fill="{fill}"{stroke_attr}{dash}/>')

    def line(self, x1: float, y1: float, x2: float, y2: float, stroke: str, width: float = 1.5) -> None:
        self.parts.append(f'<line x1="{x1:g}" y1="{y1:g}" x2="{x2:g}" y2="{y2:g}" stroke="{stroke}" '
                          f'stroke-width="{width:g}"/>')

    def circle(self, x: float, y: float, r: float, fill: str) -> None:
        self.parts.append(f'<circle cx="{x:g}" cy="{y:g}" r="{r:g}" fill="{fill}"/>')


def _model_path(canvas: _Canvas, x: float, y: float, fact: str, joins: Sequence[str]) -> float:
    """The fact and the tables it joins, as two layers: the fact on the left, each join to
    its right, a line to each. Returns the height used."""
    box_h = 24
    gap = 8
    fact_w = min(len(fact) * MONO + 20, 300)
    rows = max(len(joins), 1)
    height = rows * box_h + (rows - 1) * gap
    fact_y = y + (height - box_h) / 2
    join_x = x + fact_w + 70
    for i, join in enumerate(joins):
        join_y = y + i * (box_h + gap)
        canvas.line(x + fact_w, fact_y + box_h / 2, join_x, join_y + box_h / 2, COLORS["accent"], 2)
        join_w = min(len(join) * MONO + 20, TEXT_X + TEXT_W - join_x)
        canvas.rect(join_x, join_y, join_w, box_h, fill=COLORS["card"], stroke=COLORS["dim"], radius=4, width=1.5)
        canvas.text(join_x + 10, join_y + 16, _short(join, int((join_w - 20) / MONO)), "mono", fill=COLORS["dim"])
    canvas.rect(x, fact_y, fact_w, box_h, fill=COLORS["card"], stroke=COLORS["fact"], radius=4, width=2)
    canvas.text(x + 10, fact_y + 16, _short(fact, int((fact_w - 20) / MONO)), "mono", fill=COLORS["fact"])
    return height


def _rows(step: Mapping[str, Any]) -> list[tuple[str, str, list[str]]]:
    """The rows of a step's card: (label, kind, lines). ``path`` rows are drawn, not written."""
    width = int(TEXT_W / CHAR)
    rows: list[tuple[str, str, list[str]]] = []
    question = step.get("question")
    if question:
        line = question_line(question)
        if step.get("question_drift"):
            line += " (differs from the trace's first question)"
        rows.append(("question", "t", _wrap(line, width)))
    observed = step.get("observed") or {}
    if observed.get("matches") is not None:
        matches = _matches(observed)
        rows.append(("matches", "t", _wrap(", ".join(matches) if matches else "none", width)))
    request = _request(step.get("request") or {})
    if request:
        rows.append(("request", "t", [w for line in request for w in _wrap(line, width)]))
    if observed.get("fact"):
        rows.append(("model path", "path", [observed["fact"], *observed.get("joins", [])]))
    sql = _sql_lines(step, int(TEXT_W / MONO))
    if sql:
        rows.append(("sql", "mono", sql))
    result = _result(step)
    if result:
        rows.append(("result", "t", [w for line in result for w in _wrap(line, width)]))
    if step.get("error_code"):
        rows.append(("error", "err", [str(step["error_code"])]))
    return rows


def _row_height(kind: str, lines: list[str]) -> float:
    if kind == "path":
        joins = max(len(lines) - 1, 1)
        return joins * 24 + (joins - 1) * 8 + 6
    return len(lines) * LINE


def render_svg(document: Mapping[str, Any]) -> str:
    """The trace as an SVG image, ``WIDTH`` pixels wide and as tall as it needs."""
    canvas = _Canvas()
    y: float = PAD + 18
    canvas.text(PAD, y, "How this answer was reached", "title")
    y += 26
    for line in _wrap(question_line(document.get("question")), int(CARD_W / 7.6)):
        canvas.text(PAD, y, line, "q")
        y += 21
    revision = document.get("revision_id")
    meta = [f"model {document.get('model') or '?'}" + (f" @ {str(revision)[:12]}" if revision else ""),
            str(document.get("started_at", "")).replace("T", " ").split(".")[0].rstrip("Z") + " UTC",
            f"{OUTCOME.get(document.get('status', ''), document.get('status'))}",
            _ms(document.get("duration_ms")),
            f"{len(document.get('steps') or [])} steps",
            str(document.get("trace_id"))]
    y += 2
    canvas.text(PAD, y, " · ".join(meta), "m")
    pin = document.get("pin")
    if pin:
        y += LINE + 2
        canvas.text(PAD, y, f"Held by {pin.get('by')}: {pin.get('reason')}", "t", fill=COLORS["pin"])
    y += 22
    for number, step in enumerate(document.get("steps") or [], 1):
        rows = _rows(step)
        body = sum(_row_height(kind, lines) + 8 for _, kind, lines in rows)
        height = 40 + body + 6
        outcome = str(step.get("outcome"))
        color = COLORS.get(outcome, COLORS["muted"])
        inferred = step.get("linkage") == "inferred"
        canvas.rect(CARD_X, y, CARD_W, height, fill=COLORS["card"],
                    stroke=COLORS["error"] if outcome == "error" else COLORS["line"], dashed=inferred,
                    width=1.5 if outcome == "error" else 1)
        canvas.circle(CARD_X + 24, y + 22, 12, color)
        canvas.text(CARD_X + 24, y + 26.5, str(number), "n", anchor="middle")
        header = [_ms(step.get("duration_ms")), OUTCOME.get(outcome, outcome)]
        if inferred:
            header.append("joined by session (inferred)")
        canvas.text(LABEL_X, y + 27, str(step.get("tool")), "h")
        canvas.text(LABEL_X + len(str(step.get("tool"))) * 7.8 + 12, y + 27, " · ".join(header), "m")
        row_y = y + 40
        for label, kind, lines in rows:
            canvas.text(LABEL_X, row_y + 13, label.upper(), "l")
            if kind == "path":
                _model_path(canvas, TEXT_X, row_y, lines[0], lines[1:])
            else:
                for i, line in enumerate(lines):
                    cls = "mono" if kind == "mono" else "t"
                    canvas.text(TEXT_X, row_y + 13 + i * LINE, line, cls,
                                fill=COLORS["error"] if kind == "err" else None)
            row_y += _row_height(kind, lines) + 8
        y += height + 12
    if not document.get("steps"):
        canvas.text(PAD, y + 4, "No steps were recorded.", "m")
        y += LINE + 8
    hidden = document.get("hidden_steps") or 0
    if hidden:
        canvas.text(PAD, y + 4, f"{hidden} step(s) another caller attached to this trace are not shown.", "m")
        y += LINE + 4
    y += 4
    canvas.text(PAD, y + 8, "Recorded by Helios from what its tools observed. Row values are never kept.", "f")
    height = int(y + PAD)
    style = (f".t{{font:13px system-ui,-apple-system,'Segoe UI',sans-serif;fill:{COLORS['text']}}}"
             f".m{{font:12px system-ui,-apple-system,'Segoe UI',sans-serif;fill:{COLORS['muted']}}}"
             f".f{{font:11px system-ui,-apple-system,'Segoe UI',sans-serif;fill:{COLORS['muted']}}}"
             f".h{{font:600 14px system-ui,-apple-system,'Segoe UI',sans-serif;fill:{COLORS['text']}}}"
             f".l{{font:600 10px system-ui,-apple-system,'Segoe UI',sans-serif;fill:{COLORS['muted']};"
             f"letter-spacing:.06em}}"
             f".q{{font:italic 16px Georgia,'Times New Roman',serif;fill:{COLORS['text']}}}"
             f".title{{font:600 18px system-ui,-apple-system,'Segoe UI',sans-serif;fill:{COLORS['text']}}}"
             f".n{{font:600 12px system-ui,-apple-system,'Segoe UI',sans-serif;fill:#ffffff}}"
             f".mono{{font:12px ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;fill:{COLORS['text']}}}")
    title = html.escape(f"Trace {document.get('trace_id')}: {question_line(document.get('question'))}")
    return (f'<svg xmlns="http://www.w3.org/2000/svg" width="{WIDTH}" height="{height}" '
            f'viewBox="0 0 {WIDTH} {height}" role="img" aria-label="{title}">\n'
            f"<title>{title}</title>\n<style>{style}</style>\n"
            f'<rect width="{WIDTH}" height="{height}" fill="{COLORS["bg"]}"/>\n'
            + "\n".join(canvas.parts) + "\n</svg>\n")


# ---------------------------------------------------------------------------- Mermaid
def _mermaid_label(lines: Sequence[str]) -> str:
    def escape(text: str) -> str:
        return text.replace("&", "#amp;").replace('"', "#quot;").replace("<", "#lt;").replace(">", "#gt;")
    wrapped = [part for line in lines for part in _wrap(str(line), 60)]
    return '"' + "<br/>".join(escape(line) for line in wrapped) + '"'


def render_mermaid(document: Mapping[str, Any]) -> str:
    """The trace as a Mermaid flowchart: the question, then each step in order. A dotted
    arrow leads to an inferred step; a query step lists its fact, joins and result."""
    out = ["flowchart TD", f"  q[{_mermaid_label([question_line(document.get('question'))])}]"]
    previous = "q"
    for number, step in enumerate(document.get("steps") or [], 1):
        node = f"s{number}"
        observed = step.get("observed") or {}
        lines = [f"{number}. {step.get('tool')} ({_ms(step.get('duration_ms'))})", step_summary(step)]
        if observed.get("fact"):
            lines.append(f"fact: {observed['fact']}")
            if observed.get("joins"):
                lines.append("joins: " + ", ".join(observed["joins"]))
        snapshots = _snapshots(step.get("execution") or {})
        if snapshots:
            lines.append(snapshots)
        recheck = recheck_line(step.get("execution") or {})
        if recheck:
            lines.append(recheck)
        out.append(f"  {node}[{_mermaid_label(lines)}]")
        arrow = "-.->|inferred|" if step.get("linkage") == "inferred" else "-->"
        out.append(f"  {previous} {arrow} {node}")
        out.append(f"  class {node} {step.get('outcome')}")
        previous = node
    out += ["  classDef ok stroke:#15803d,stroke-width:2px",
            "  classDef rejected stroke:#b45309,stroke-width:2px",
            "  classDef error stroke:#b91c1c,stroke-width:3px"]
    return "\n".join(out) + "\n"


# ---------------------------------------------------------------------------- HTML
_PAGE_STYLE = """
:root { color-scheme: light; }
body { margin: 0; padding: 16px; background: #fafaf9; color: #1c1917;
       font: 14px/1.45 system-ui, -apple-system, "Segoe UI", sans-serif; }
.picture svg { max-width: 100%; height: auto; }
details { background: #fff; border: 1px solid #e7e5e4; border-radius: 6px; margin: 8px 0; padding: 6px 10px; }
summary { cursor: pointer; font-weight: 600; }
pre { white-space: pre-wrap; font: 12px/1.5 ui-monospace, SFMono-Regular, Menlo, monospace; background: #fafaf9;
      border: 1px solid #e7e5e4; border-radius: 6px; padding: 8px; }
.muted { color: #78716c; }
"""


def _pre(value: Any) -> str:
    import json

    text = value if isinstance(value, str) else json.dumps(value, indent=2, ensure_ascii=False, default=str)
    return f"<pre>{html.escape(text)}</pre>"


def render_html(document: Mapping[str, Any], svg: str | None = None) -> str:
    """A self-contained page: the SVG, then each step's full detail (SQL, request,
    observations, execution) to open. No script, font or style from a network."""
    picture = svg if svg is not None else render_svg(document)
    details = []
    for number, step in enumerate(document.get("steps") or [], 1):
        parts = [f"<summary>{number}. {html.escape(str(step.get('tool')))} "
                 f"<span class=\"muted\">{html.escape(step_summary(step))}</span></summary>"]
        sql = (step.get("sql") or {}).get("text")
        if sql:
            parts.append("<h4>SQL</h4>" + _pre(sql))
        for key in ("request", "observed", "execution", "result"):
            if step.get(key):
                parts.append(f"<h4>{key.capitalize()}</h4>" + _pre(step[key]))
        details.append("<details>" + "".join(parts) + "</details>")
    title = html.escape(f"Trace {document.get('trace_id')}")
    return ("<!doctype html>\n<html lang=\"en\">\n<head>\n<meta charset=\"utf-8\">\n"
            "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">\n"
            f"<title>{title}</title>\n<style>{_PAGE_STYLE}</style>\n</head>\n<body>\n"
            f"<div class=\"picture\">{picture}</div>\n" + "\n".join(details) + "\n</body>\n</html>\n")


# The MCP Apps view (ui://helios/trace). A host that runs MCP Apps loads it beside a
# show_trace call and sends it the call's result; it shows the result's HTML page, or its
# image. It loads nothing from a network.
TRACE_APP = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Helios trace</title>
<style>body { margin: 0; font: 14px system-ui, sans-serif; color: #78716c; background: #fafaf9; }
#view { padding: 16px; } img { max-width: 100%; height: auto; } iframe { border: 0; width: 100%; height: 100vh; }</style>
</head>
<body>
<div id="view">Waiting for the trace…</div>
<script>
"use strict";
(function () {
  const view = document.getElementById("view");
  let next = 1;
  const send = (message) => window.parent.postMessage(Object.assign({ jsonrpc: "2.0" }, message), "*");
  function show(result) {
    const content = (result && result.content) || [];
    const page = content.find((c) => c.type === "resource" && c.resource && /^text\\/html/.test(c.resource.mimeType || ""));
    const image = content.find((c) => c.type === "image");
    view.textContent = "";
    if (page) {
      const frame = document.createElement("iframe");
      frame.setAttribute("sandbox", "");
      frame.srcdoc = page.resource.text;
      view.style.padding = "0";
      view.append(frame);
    } else if (image) {
      const img = document.createElement("img");
      img.alt = "Helios trace";
      img.src = "data:" + image.mimeType + ";base64," + image.data;
      view.append(img);
    } else {
      const error = result && result.structuredContent && result.structuredContent.message;
      view.textContent = error || "This result has no picture of the trace.";
    }
  }
  window.addEventListener("message", (event) => {
    const message = event.data || {};
    if (message.method === "ui/notifications/tool-result") show(message.params);
    if (message.id === 1 && message.result) send({ method: "ui/notifications/initialized", params: {} });
  });
  send({ id: next++, method: "ui/initialize",
         params: { appInfo: { name: "helios-trace", version: "1" }, appCapabilities: {},
                   protocolVersion: "2026-01-26" } });
})();
</script>
</body>
</html>
"""

# Every MCP Apps view a Helios tool names (``@tool(app=...)``), by its ui:// address.
APPS = {TRACE_APP_URI: TRACE_APP}
APP_MIME_TYPE = "text/html;profile=mcp-app"
