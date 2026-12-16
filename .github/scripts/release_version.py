"""Semver release helper driven by Conventional Commit PR titles.

Used by .github/workflows/release.yml and .github/workflows/pr-title.yml.
Stdlib only so it runs on the runner's system Python without installs.

Ported from ../metadata-schema/.github/scripts/release_version.py with one
deliberate difference: there is no version file. The version lives only in the
git tag (and the zip name and image tag derived from it), so the release commits
nothing back to main and main never drifts from develop.

Usage:
    python3 .github/scripts/release_version.py check "<pr title>"
        Exit 1 if the title is not a Conventional Commit.
    python3 .github/scripts/release_version.py next "<pr title>"
        Compute the bump from the title and apply it to the latest vX.Y.Z tag
        (0.0.0 when there is none). Emit ``version=X.Y.Z`` to $GITHUB_OUTPUT,
        or ``version=`` when the title triggers no release.

Title -> bump:
    <type>!: ...  or "BREAKING CHANGE" anywhere  -> major
    feat: ...                                    -> minor
    fix: ... / perf: ...                         -> patch
    any other allowed type                       -> no release
"""

from __future__ import annotations

import os
import re
import subprocess
import sys

# Every Conventional Commit type we accept in a PR title.
ALLOWED_TYPES = frozenset(
    {"feat", "fix", "perf", "refactor", "docs", "test", "ci", "build", "chore", "style", "revert"}
)

# type, optional (scope), optional "!", then ": " and a non-space description.
TITLE_RE = re.compile(r"^(?P<type>[a-z]+)(?:\([^)]*\))?(?P<bang>!)?: \S")
SEMVER_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")

# Base version when the repo has no release tag yet: the first `feat!:` gives 1.0.0.
INITIAL_VERSION = "0.0.0"


def is_conventional(title: str) -> bool:
    """True if the title starts with an allowed Conventional Commit type."""
    match = TITLE_RE.match(title.strip())
    return match is not None and match.group("type") in ALLOWED_TYPES


def bump_from_title(title: str) -> str | None:
    """Map a PR title to "major" / "minor" / "patch", or None for no release."""
    title = title.strip()
    match = TITLE_RE.match(title)
    if not match or match.group("type") not in ALLOWED_TYPES:
        return None
    if match.group("bang") or "BREAKING CHANGE" in title:
        return "major"
    if match.group("type") == "feat":
        return "minor"
    if match.group("type") in ("fix", "perf"):
        return "patch"
    return None


def next_version(current: str, bump: str) -> str:
    """Apply a semver bump to X.Y.Z, resetting the lower components."""
    match = SEMVER_RE.match(current)
    if not match:
        raise ValueError(f"Not a plain X.Y.Z version: {current!r}")
    major, minor, patch = (int(part) for part in match.groups())
    if bump == "major":
        return f"{major + 1}.0.0"
    if bump == "minor":
        return f"{major}.{minor + 1}.0"
    if bump == "patch":
        return f"{major}.{minor}.{patch + 1}"
    raise ValueError(f"Unknown bump: {bump!r}")


def latest_version(cwd: str | None = None) -> str:
    """Highest vX.Y.Z tag in the repo at ``cwd``, without the "v"; 0.0.0 if none.

    git sorts by version (``-v:refname``) so v1.10.0 beats v1.9.0. Tags that are
    not plain vX.Y.Z (e.g. a hand-made ``v1.0.0-rc1``) are skipped, not parsed.
    The workflow checks out with fetch-depth 0, which brings every tag along.
    """
    out = subprocess.run(
        ["git", "tag", "-l", "v*", "--sort=-v:refname"],
        cwd=cwd, check=True, capture_output=True, text=True,
    ).stdout
    for tag in out.split():
        if SEMVER_RE.match(tag[1:]):
            return tag[1:]
    return INITIAL_VERSION


def _set_output(name: str, value: str) -> None:
    """Emit a step output for GitHub Actions (stdout when run locally)."""
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a", encoding="utf-8") as handle:
            handle.write(f"{name}={value}\n")
    print(f"{name}={value}")


def main(argv: list[str]) -> int:
    """CLI entry point; returns the process exit code."""
    if len(argv) != 2 or argv[0] not in ("check", "next"):
        print(__doc__, file=sys.stderr)
        return 2
    command, title = argv

    if command == "check":
        if is_conventional(title):
            print(f"OK: {title!r} -> {bump_from_title(title) or 'no release'}")
            return 0
        print(
            f"PR title {title!r} is not a Conventional Commit.\n"
            f"Use '<type>[(scope)][!]: <description>' with type in: "
            f"{', '.join(sorted(ALLOWED_TYPES))}.\n"
            "Examples: 'feat(classify): add header rule', 'fix: digest not cleared', "
            "'feat!: initial release'.",
            file=sys.stderr,
        )
        return 1

    # command == "next"
    bump = bump_from_title(title)
    if bump is None:
        print(f"No release: title {title!r} has no feat/fix/perf/breaking trigger.")
        _set_output("version", "")
        return 0
    current = latest_version()
    new = next_version(current, bump)
    print(f"{bump} bump: {current} -> {new}")
    _set_output("version", new)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
