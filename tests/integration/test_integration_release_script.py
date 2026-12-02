"""scripts/release.py: what a release changes, and what it refuses. The git half runs in a
throwaway repository; nothing here touches this checkout or a remote."""
from __future__ import annotations

import importlib.util
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("helios_release_script", ROOT / "scripts" / "release.py")
assert spec is not None and spec.loader is not None
release = importlib.util.module_from_spec(spec)
spec.loader.exec_module(release)


def test_the_order_is_every_package_dependencies_first():
    assert sorted(release.ORDER) == sorted(p.name for p in (ROOT / "packages").iterdir() if (p / "pyproject.toml").is_file())
    for position, package in enumerate(release.ORDER):
        text = release.pyproject(package).read_text()
        needs = {other for other in release.ORDER if f'"{other}' in text and other != package}
        assert needs <= set(release.ORDER[:position]), f"{package} is tagged before {needs - set(release.ORDER[:position])}"


def test_versions_are_ordered_as_pep_440_orders_them():
    ordered = ["0.2.0", "0.2.1.dev1", "0.2.1a1", "0.2.1rc1", "0.2.1rc2", "0.2.1", "0.3.0", "0.10.0", "1.0.0"]
    assert sorted(ordered, key=release.version_key) == ordered
    for bad in ("0.3", "v0.3.0", "0.3.0-rc1", "latest", ""):
        with pytest.raises(release.ReleaseError):
            release.version_key(bad)


def test_one_package_changes_only_its_version():
    packages, changes = release.plan("helios-serve", "99.0.0")
    assert packages == ["helios-serve"] and list(changes) == [release.pyproject("helios-serve")]
    text = changes[release.pyproject("helios-serve")]
    assert 'version = "99.0.0"' in text and '"helios-cortex>=99.0.0"' not in text and '"helios-cortex>=' in text
    # --require: the packages that depend on it now need the new version, extras included.
    _, changes = release.plan("helios-cortex", "99.0.0", require=True)
    semantic = changes[release.pyproject("helios-semantic")]
    assert '"helios-cortex>=99.0.0"' in semantic and '"helios-cortex[trino]>=99.0.0"' in semantic and '"helios-cortex[s3]>=99.0.0"' in semantic
    assert '"helios-model>=99.0.0"' not in semantic and 'version = "99.0.0"' not in semantic


def test_all_releases_every_package_and_raises_every_requirement():
    packages, changes = release.plan("all", "99.0.0")
    assert packages == list(release.ORDER) and set(changes) == {release.pyproject(p) for p in release.ORDER}
    for package in release.ORDER:
        text = changes[release.pyproject(package)]
        assert 'version = "99.0.0"' in text
        for line in text.splitlines():
            for other in release.ORDER:
                if f'"{other}>=' in line or (f'"{other}[' in line and ">=" in line):   # the [all] extra names extras, with no bound
                    assert line.count(">=") == line.count(">=99.0.0"), line


def test_a_release_is_refused_when_it_could_not_be_published():
    current = release.current_version("helios-serve")
    for target, version in (("helios-serve", current), ("helios-serve", "0.0.1"), ("helios-nope", "99.0.0"), ("all", "soon")):
        with pytest.raises(release.ReleaseError):
            release.plan(target, version)


@pytest.fixture
def checkout(tmp_path):
    """The packages' pyproject files in a fresh git repository on main."""
    for package in release.ORDER:
        (tmp_path / "packages" / package).mkdir(parents=True)
        shutil.copy(release.pyproject(package), release.pyproject(package, tmp_path))
    (tmp_path / "uv.lock").write_text("")
    for args in (("init", "-q", "-b", "main"), ("config", "user.email", "t@example.com"), ("config", "user.name", "t"),
                 ("add", "."), ("commit", "-q", "-m", "start")):
        subprocess.run(["git", *args], cwd=tmp_path, check=True)
    return tmp_path


def test_a_dry_run_changes_nothing(checkout):
    before = release.pyproject("helios-serve", checkout).read_text()
    lines: list[str] = []
    assert release.release("helios-serve", "99.0.0", dry_run=True, root=checkout, log=lines.append) == ["helios-serve/v99.0.0"]
    assert release.pyproject("helios-serve", checkout).read_text() == before and "nothing changed" in lines[-1]
    assert release.git("tag", "--list", root=checkout) == ""


def test_the_repository_must_be_clean_on_main_and_the_tag_new(checkout):
    release.check_repository(["helios-serve"], "99.0.0", checkout)
    release.git("tag", "helios-serve/v99.0.0", root=checkout)
    with pytest.raises(release.ReleaseError, match="already exists"):
        release.check_repository(["helios-serve"], "99.0.0", checkout)
    release.pyproject("helios-serve", checkout).write_text("changed")
    with pytest.raises(release.ReleaseError, match="uncommitted"):
        release.check_repository(["helios-cortex"], "99.0.0", checkout)
    release.git("checkout", "--", ".", root=checkout)
    release.git("checkout", "-q", "-b", "feature", root=checkout)
    with pytest.raises(release.ReleaseError, match="from main"):
        release.check_repository(["helios-cortex"], "99.0.0", checkout)
