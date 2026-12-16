"""Tests for .github/scripts/release_version.py (semver bump from PR titles).

Plain asserts, no framework -- same style as scripts/test_envbuild.py. Stdlib
only, so the release job runs it on the runner's python3:

    python3 .github/scripts/test_release_version.py

Lives under .github/ rather than scripts/ because the skill zip and the harness
image both ship all of scripts/, and release tooling is not part of the skill.
"""

from __future__ import annotations

import contextlib
import io
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import release_version as rv  # noqa: E402

PASSED: list[str] = []


def check(label):
    """Decorator that runs the test immediately and records its label."""
    def wrap(fn):
        fn()
        PASSED.append(label)
        return fn
    return wrap


def _git(cwd: str, *args: str) -> None:
    """Run git quietly in ``cwd`` with a throwaway identity (CI has none set)."""
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=cwd, check=True, capture_output=True,
    )


@check("bump_from_title: feat -> minor, fix/perf -> patch, ! or BREAKING CHANGE -> major, else no release")
def _bump_table():
    cases = {
        "feat: add header rule": "minor",
        "feat(classify): add header rule": "minor",
        "fix: digest not cleared": "patch",
        "perf(logs): decode once": "patch",
        "feat!: initial release": "major",
        "fix(patch)!: rename action": "major",
        "refactor: BREAKING CHANGE drop alias": "major",
        "docs: refresh guide": None,
        "chore: bump deps": None,
        "ci: add release pipeline": None,
        "Update stuff": None,                   # not conventional
        "Feat: capitalised type": None,         # type must be lowercase
        "feat:missing space": None,
        "feature: unknown type": None,
        "  feat: surrounding whitespace  ": "minor",
    }
    for title, expected in cases.items():
        assert rv.bump_from_title(title) == expected, (title, rv.bump_from_title(title))


@check("is_conventional: only allowed lowercase types pass")
def _conventional():
    for title, ok in {"docs: refresh guide": True, "feat(api)!: x": True,
                      "Update stuff": False, "feature: x": False}.items():
        assert rv.is_conventional(title) is ok, title


@check("next_version: one component increments, lower ones reset; bad input raises")
def _next_version():
    for (cur, bump), want in {("0.0.0", "major"): "1.0.0", ("0.1.0", "patch"): "0.1.1",
                              ("0.1.7", "minor"): "0.2.0", ("1.4.2", "major"): "2.0.0"}.items():
        assert rv.next_version(cur, bump) == want, (cur, bump)
    for cur, bump in (("0.1", "minor"), ("1.0.0", "huge")):
        try:
            rv.next_version(cur, bump)
        except ValueError:
            continue
        raise AssertionError(f"{cur!r}/{bump!r} did not raise")


@check("latest_version: no tags -> 0.0.0; version sort (1.10 > 1.9); non-semver tags skipped")
def _latest_version():
    with tempfile.TemporaryDirectory() as repo:
        _git(repo, "init", "-q")
        _git(repo, "commit", "-q", "--allow-empty", "-m", "root")
        assert rv.latest_version(repo) == "0.0.0"
        for tag in ("v1.9.0", "v1.10.0", "rev4.20", "v2.0.0-rc1", "vnext"):
            _git(repo, "tag", tag)
        assert rv.latest_version(repo) == "1.10.0", rv.latest_version(repo)


@check("CLI: check exits 0/1/2; next emits version= for no-release and X.Y.Z off the latest tag")
def _cli():
    err = io.StringIO()
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
        assert rv.main(["check", "feat: x"]) == 0
        assert rv.main(["check", "Update stuff"]) == 1
        assert rv.main(["bogus"]) == 2
        assert rv.main(["bump", "feat: x"]) == 2    # metadata-schema's verb; no version file here
    assert "Conventional Commit" in err.getvalue()

    with tempfile.TemporaryDirectory() as repo:
        _git(repo, "init", "-q")
        _git(repo, "commit", "-q", "--allow-empty", "-m", "root")
        _git(repo, "tag", "v1.2.3")
        output = Path(repo) / "gh_output"
        old_cwd, old_out = os.getcwd(), os.environ.get("GITHUB_OUTPUT")
        os.chdir(repo)
        os.environ["GITHUB_OUTPUT"] = str(output)
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                assert rv.main(["next", "docs: x"]) == 0
                assert rv.main(["next", "fix: x"]) == 0
                assert rv.main(["next", "feat!: x"]) == 0
        finally:
            os.chdir(old_cwd)
            if old_out is None:
                os.environ.pop("GITHUB_OUTPUT", None)
            else:
                os.environ["GITHUB_OUTPUT"] = old_out
        assert output.read_text() == "version=\nversion=1.2.4\nversion=2.0.0\n", output.read_text()


@check("pack_skill.sh packs exactly what harness/Dockerfile copies into /opt/skills/envbuild")
def _zip_matches_image():
    # The zip and the image are one skill at one version; a path added to one
    # and not the other ships two different skills under the same number.
    root = Path(__file__).resolve().parents[2]
    dockerfile = (root / "harness" / "Dockerfile").read_text(encoding="utf-8")
    image = {m.group(1).rstrip("/") for m in
             re.finditer(r"^COPY\s+(\S+)\s+/opt/skills/envbuild/", dockerfile, re.M)}
    pack = (root / ".github" / "scripts" / "pack_skill.sh").read_text(encoding="utf-8")
    zipped = set(re.search(r"^paths=\(([^)]*)\)", pack, re.M).group(1).split())
    assert image and image == zipped, f"image-only: {image - zipped}, zip-only: {zipped - image}"


if __name__ == "__main__":
    for line in PASSED:
        print(f"  ok  {line}")
    print(f"\n{len(PASSED)} checks passed")
