"""The trace renderers (trace burndown T.9): SVG, Mermaid and HTML, each a pure function of
the trace document, pinned by golden files. To accept a deliberate change to a picture:

    HELIOS_UPDATE_GOLDEN=1 uv run pytest packages/helios-serve/tests/test_trace_render.py

and look at the files in tests/golden before committing them."""
import os
import re
from pathlib import Path
from xml.etree import ElementTree

import pytest

from helios_cortex.traces import QuestionRecord, Trace, TraceHeader, TraceStep
from helios_serve.trace_render import APPS, TRACE_APP, TRACE_APP_URI, render_html, render_mermaid, render_svg
from helios_serve.trace_view import trace_document

from trace_sample import T0, sample_document

GOLDEN = Path(__file__).with_name("golden")
RENDERERS = {"trace.svg": render_svg, "trace.mmd": render_mermaid, "trace.html": render_html}


@pytest.mark.parametrize("name", sorted(RENDERERS))
def test_each_picture_matches_its_golden_file(name):
    rendered = RENDERERS[name](sample_document())
    golden = GOLDEN / name
    if os.environ.get("HELIOS_UPDATE_GOLDEN"):
        golden.write_text(rendered, encoding="utf-8")
    assert rendered == golden.read_text(encoding="utf-8"), f"{name} changed; see this module's docstring to accept it"


def test_the_svg_is_well_formed_and_draws_what_the_trace_says():
    svg = render_svg(sample_document())
    root = ElementTree.fromstring(svg)
    assert root.tag.endswith("svg") and root.get("width") == "960"
    text = " ".join(t.text or "" for t in root.iter("{http://www.w3.org/2000/svg}text"))
    for expected in ("search_semantics", "joined by session (inferred)", "horus_dev_views.aircraft_positions",
                     "invalid_semantic_query", "re-checkable: yes, approximately", "Held by auditor"):
        assert expected in text
    assert svg.count('stroke-dasharray="6 4"') == 1                     # the one inferred step
    assert "<script" not in svg


def test_expired_snapshots_and_withheld_questions_are_said_plainly():
    expired = render_svg(sample_document(verifiable=False))
    assert "re-checkable: no; its snapshots have expired" in expired
    unknown = render_svg(sample_document(verifiable=None))
    assert "re-checkable" not in unknown
    withheld = sample_document()
    withheld["question"] = {"stated": True, "withheld": True, "text": None, "digest": "k1:" + "0" * 64}
    assert "Question withheld" in render_svg(withheld) and "Question withheld" in render_mermaid(withheld)


def test_text_from_a_caller_is_escaped_everywhere():
    hostile = '<script>alert("x")</script> & "quotes" --> end'
    header = TraceHeader(trace_id="t-" + "e" * 32, owner="mallory", started_at=T0, question=QuestionRecord(text=hostile))
    step = TraceStep(trace_id=header.trace_id, seq=1, tool="run_query", started_at=T0, outcome="error",
                     error_code="query_unavailable", request={"metrics": [hostile]})
    document = trace_document(Trace(header, (step,)))
    svg, page, mermaid = render_svg(document), render_html(document), render_mermaid(document)
    ElementTree.fromstring(svg)                                          # still well-formed XML
    for out in (svg, page):
        assert "<script>alert" not in out and "&lt;script&gt;" in out
    labels = re.findall(r'\["(.*)"\]', mermaid)
    assert labels and all('"' not in label and "<script" not in label for label in labels)


def test_the_renderers_are_pure():
    document = sample_document()
    before = repr(document)
    assert render_svg(document) == render_svg(document)
    render_html(document), render_mermaid(document)
    assert repr(document) == before


def test_an_empty_trace_still_draws():
    header = TraceHeader(trace_id="t-" + "f" * 32, owner=None, started_at=T0, question=QuestionRecord.absent())
    svg = render_svg(trace_document(Trace(header)))
    assert "No steps were recorded." in svg and "No question was stated" in svg


def test_the_apps_view_loads_nothing_from_a_network():
    assert APPS == {TRACE_APP_URI: TRACE_APP}
    assert "ui/initialize" in TRACE_APP and "ui/notifications/tool-result" in TRACE_APP
    assert not re.search(r"(src|href)=\"https?:", TRACE_APP + render_html(sample_document()))
    assert 'sandbox=""' not in TRACE_APP and 'setAttribute("sandbox", "")' in TRACE_APP   # the page runs no script
