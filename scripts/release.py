"""Release Helios packages: bump the version, commit, tag, and (with --push) push.

    python scripts/release.py helios-serve 0.2.1            # one package; nothing is pushed
    python scripts/release.py helios-cortex 0.3.0 --require # and the others now need >=0.3.0 of it
    python scripts/release.py all 0.3.0 --push              # every package at 0.3.0, pushed
    python scripts/release.py all 0.3.0 --dry-run           # say what would change; change nothing

Pushing the tag `helios-<package>/vX.Y.Z` is what publishes: the `publish` job of
.github/workflows/helios.yml runs the tests, builds that package and uploads it to PyPI.
A version on PyPI is permanent (it can be yanked, never replaced), so the script refuses a
version that is not above the current one, a tag that exists, a dirty working tree and any
branch but main, and runs the packaging tests on the bumped files before it commits. Without --push it stops after the local commit and tags, which
`git reset --hard HEAD~1` and `git tag -d` undo.

`all` releases the six packages together and raises every Helios requirement between them
to the new version. For one package, `--require` raises the other packages' requirement on
it; do that when they rely on something new in it (and release them too).

Standard library only.
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# Dependencies first: a package is tagged after everything it requires.
ORDER = ("helios-cortex", "helios-model", "helios-serve", "helios-cloudera", "helios-mcp", "helios-semantic")
# Run on the bumped files before anything is committed: every package's own packaging test
# (versions, requirements, extras) and the release metadata. CI runs the full suite on the tag.
RELEASE_CHECKS = ("packages/helios-model/tests/test_model_package.py",
                  "packages/helios-serve/tests/test_serve_package.py", "packages/helios-mcp/tests/test_mcp_package.py",
                  "packages/helios-semantic/tests/test_semantic_package.py", "tests/integration/test_integration_release_metadata.py")
# X.Y.Z, optionally a pre-release (0.3.0rc1) or development release (0.3.0.dev2).
VERSION = re.compile(r"^(\d+)\.(\d+)\.(\d+)(?:(a|b|rc)(\d+))?(?:\.dev(\d+))?$")


class ReleaseError(Exception):
    pass


def version_key(version: str) -> tuple:
    """Orders versions as PEP 440 does, for the forms VERSION accepts."""
    match = VERSION.match(version)
    if not match:
        raise ReleaseError(f"{version!r} is not a version like 0.3.0, 0.3.0rc1 or 0.3.0.dev1")
    major, minor, patch, phase, number, dev = match.groups()
    if phase:
        pre = ({"a": 0, "b": 1, "rc": 2}[phase], int(number))
    else:   # 0.3.0.dev1 comes before every pre-release of 0.3.0; 0.3.0 itself after them all
        pre = (-1, 0) if dev is not None else (3, 0)
    return (int(major), int(minor), int(patch), pre, 0 if dev is not None else 1, int(dev or 0))


def pyproject(package: str, root: Path = ROOT) -> Path:
    return root / "packages" / package / "pyproject.toml"


def current_version(package: str, root: Path = ROOT) -> str:
    return tomllib.loads(pyproject(package, root).read_text())["project"]["version"]


def set_version(text: str, version: str) -> str:
    """``text`` (a pyproject.toml) with its project version replaced."""
    new, count = re.subn(r'(?m)^version = "[^"]+"$', f'version = "{version}"', text)
    if count != 1:
        raise ReleaseError(f"expected one `version = \"...\"` line, found {count}")
    return new


def raise_requirement(text: str, package: str, version: str) -> str:
    """``text`` with every lower bound on ``package`` (with or without extras) set to ``version``."""
    return re.sub(rf'("{re.escape(package)}(?:\[[a-z0-9,_-]+\])?>=)[^",;]+', rf"\g<1>{version}", text)


def plan(target: str, version: str, *, require: bool = False, root: Path = ROOT) -> tuple[list[str], dict[Path, str]]:
    """The packages to release, in order, and each changed pyproject.toml's new text."""
    version_key(version)
    packages = list(ORDER) if target == "all" else [target]
    if target != "all" and target not in ORDER:
        raise ReleaseError(f"{target!r} is not a package; choose one of {', '.join(ORDER)} or all")
    for package in packages:
        have = current_version(package, root)
        if version_key(version) <= version_key(have):
            raise ReleaseError(f"{package} is at {have}; {version} is not above it")
    texts = {pyproject(p, root): pyproject(p, root).read_text() for p in ORDER}
    new = dict(texts)
    for package in packages:
        new[pyproject(package, root)] = set_version(new[pyproject(package, root)], version)
    if target == "all" or require:
        for path in new:
            for package in packages:
                new[path] = raise_requirement(new[path], package, version)
    return packages, {path: text for path, text in new.items() if text != texts[path]}


def tag_of(package: str, version: str) -> str:
    return f"{package}/v{version}"


def git(*args: str, root: Path = ROOT) -> str:
    done = subprocess.run(["git", *args], cwd=root, capture_output=True, text=True)
    if done.returncode:
        raise ReleaseError(f"git {' '.join(args)}: {done.stderr.strip() or done.stdout.strip()}")
    return done.stdout.strip()


def check_repository(packages: list[str], version: str, root: Path = ROOT) -> None:
    if git("status", "--porcelain", "--untracked-files=no", root=root):
        raise ReleaseError("the working tree has uncommitted changes; commit or stash them first")
    branch = git("rev-parse", "--abbrev-ref", "HEAD", root=root)
    if branch != "main":
        raise ReleaseError(f"releases are cut from main, not {branch}")
    for package in packages:
        if git("tag", "--list", tag_of(package, version), root=root):
            raise ReleaseError(f"the tag {tag_of(package, version)} already exists")


def release(target: str, version: str, *, require: bool = False, push: bool = False, dry_run: bool = False,
            check: bool = True, root: Path = ROOT, log=print) -> list[str]:
    """Bump, lock, commit and tag; push when asked. Returns the tags, in the order they are pushed."""
    packages, changes = plan(target, version, require=require, root=root)
    tags = [tag_of(package, version) for package in packages]
    for path in changes:
        log(f"  {path.relative_to(root)}")
    if dry_run:
        log(f"would commit, tag {', '.join(tags)}" + (" and push" if push else "") + "; nothing changed")
        return tags
    check_repository(packages, version, root)
    for path, text in changes.items():
        path.write_text(text)
    lock = subprocess.run(["uv", "lock"], cwd=root, capture_output=True, text=True)   # uv.lock records the versions
    if lock.returncode:
        git("checkout", "--", *[str(p) for p in changes], root=root)
        raise ReleaseError(f"uv lock failed, nothing committed: {lock.stderr.strip()[-400:]}")
    if check:   # the tests that read versions and requirements: a bump that breaks them is never tagged
        log("running the release checks (packaging tests)")
        tests = subprocess.run(["uv", "run", "pytest", "-q", "-p", "no:cacheprovider", *RELEASE_CHECKS], cwd=root,
                               capture_output=True, text=True)
        if tests.returncode:
            git("checkout", "--", "uv.lock", *[str(p) for p in changes], root=root)
            raise ReleaseError("the release checks failed, nothing committed:\n" + tests.stdout.strip()[-1500:])
    what = f"all packages {version}" if target == "all" else f"{target} {version}"
    git("add", "uv.lock", *[str(p) for p in changes], root=root)
    git("commit", "-m", f"Release {what}", root=root)
    for tag in tags:
        git("tag", tag, root=root)
    log(f"committed and tagged: {', '.join(tags)}")
    if not push:
        log("not pushed. To publish: git push origin main && " + " && ".join(f"git push origin {t}" for t in tags))
        return tags
    git("push", "origin", "main", root=root)
    for tag in tags:   # one push per tag: each starts its own publish run
        git("push", "origin", tag, root=root)
        log(f"pushed {tag}")
    log("the publish job uploads each package once its tests pass; watch the Actions tab")
    return tags


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Release Helios packages: bump, commit, tag and optionally push.")
    parser.add_argument("package", help=f"one of {', '.join(ORDER)}, or all")
    parser.add_argument("version", help="the new version, for example 0.3.0")
    parser.add_argument("--require", action="store_true", help="raise the other packages' requirement on this one to the new version")
    parser.add_argument("--push", action="store_true", help="push main and the tags, which publishes")
    parser.add_argument("--dry-run", action="store_true", help="say what would change and change nothing")
    parser.add_argument("--no-check", action="store_true", help="skip the packaging tests before committing")
    options = parser.parse_args(argv)
    try:
        release(options.package, options.version, require=options.require, push=options.push, dry_run=options.dry_run,
                check=not options.no_check)
    except ReleaseError as exc:
        print(f"release: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
