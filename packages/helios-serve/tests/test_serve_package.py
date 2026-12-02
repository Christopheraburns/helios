"""helios-serve is a package of its own that depends on helios-cortex alone and has no
MCP dependency (burndown 6.1)."""
import json
import re
import subprocess
import sys
import tomllib
from importlib.metadata import requires
from pathlib import Path

import helios_serve

PACKAGE = Path(__file__).resolve().parents[1]


def _numbers(version):
    return tuple(int(n) for n in re.match(r"\d+\.\d+\.\d+", version).group(0).split("."))


def cortex_bound(requirement):
    """The lower bound on helios-cortex: at least 0.2.0 (PyPI's 0.1.0 is older code, 9.4) and no
    higher than helios-cortex as it is here (scripts/release.py raises it; no test pins the number)."""
    bound = re.search(r">=([0-9.]+)", requirement).group(1)
    cortex = tomllib.loads((PACKAGE.parent / "helios-cortex" / "pyproject.toml").read_text())["project"]["version"]
    assert (0, 2, 0) <= _numbers(bound) <= _numbers(cortex), requirement
    return bound


def test_the_package_reports_its_version():
    project = tomllib.loads((PACKAGE / "pyproject.toml").read_text())["project"]
    assert helios_serve.__version__ == project["version"]
    assert project["dependencies"] == [f"helios-cortex>={cortex_bound(project['dependencies'][0])}"]
    # One extra: the evaluation's LLM client (6.5), still from helios-cortex.
    assert project["optional-dependencies"] == {"eval": [f"helios-cortex[llm]>={cortex_bound(project['optional-dependencies']['eval'][0])}"]}


def test_it_installs_without_mcp_or_a_web_framework():
    """Its installed requirements, extras included: Daedalus and helios-mcp bring MCP."""
    installed = {r.split(";")[0].split("[")[0].split(">")[0].split("=")[0].split("<")[0].strip().lower()
                 for r in requires("helios-serve") or []}
    assert installed == {"helios-cortex"}


def test_importing_it_loads_no_app_code_no_mcp_and_no_other_helios_package():
    probe = ("import json, sys, helios_serve; "
             "print(json.dumps(sorted({m.partition('.')[0] for m in sys.modules})))")
    loaded = set(json.loads(subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True,
                                           check=True).stdout))
    assert not loaded & {"apps", "mcp", "fastapi", "starlette", "helios_model", "helios_cloudera",
                         "helios_mcp", "helios_crawl"}
