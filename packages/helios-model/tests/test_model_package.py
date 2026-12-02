"""helios-model is a package of its own that depends on helios-cortex alone (burndown 5.1)."""
import json
import re
import subprocess
import sys
import tomllib
from pathlib import Path

import helios_model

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
    assert helios_model.__version__ == project["version"]
    assert project["dependencies"] == [f"helios-cortex>={cortex_bound(project['dependencies'][0])}"]


def test_importing_it_loads_no_app_code_and_no_other_helios_package():
    probe = ("import json, sys, helios_model; "
             "print(json.dumps(sorted({m.partition('.')[0] for m in sys.modules})))")
    loaded = set(json.loads(subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True,
                                           check=True).stdout))
    assert not loaded & {"apps", "helios_cloudera", "helios_serve", "helios_mcp", "helios_crawl"}
