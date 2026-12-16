#!/usr/bin/env bash
# pack_skill.sh -- build the Claude Code skill zip for one release.
#
# Usage: bash .github/scripts/pack_skill.sh <version> <outdir>
#   -> <outdir>/envbuild-v<version>.zip, with envbuild/ as its top-level dir,
#      so unzipping into a skills dir (~/.claude/skills) installs the skill.
#
# The file set is exactly what harness/Dockerfile COPYs into
# /opt/skills/envbuild: the zip and the image are the same skill at the same
# version. Change one, change the other (CLAUDE.md cross-file table).
#
# `git archive` rather than cp+zip: it packs only *tracked* files from the
# committed tree, so __pycache__, local outputs and editor cruft cannot ship,
# and the blobs are LF whatever the checkout's autocrlf says (.gitattributes).
# The consequence: uncommitted edits are not packed -- a release is a commit.
set -euo pipefail

version="${1:?usage: pack_skill.sh <version> <outdir>}"
outdir="${2:?usage: pack_skill.sh <version> <outdir>}"
name="envbuild"

# Run from the repo root whatever the caller's cwd.
cd "$(git -C "$(dirname "${BASH_SOURCE[0]}")" rev-parse --show-toplevel)"

# Same allowlist as the Dockerfile's skill COPY lines.
paths=(SKILL.md config.ini specs src scripts fixtures)
for p in "${paths[@]}"; do
  test -e "$p" || { echo "ERROR: $p missing"; exit 1; }
done

mkdir -p "$outdir"
zip_path="$(cd "$outdir" && pwd)/${name}-v${version}.zip"
git archive --format=zip --prefix="${name}/" -o "$zip_path" HEAD -- "${paths[@]}"

# Final guard (as in biomodel-annotator): a tracked file of an unexpected kind
# under an allowlisted dir -- a notebook in src/, a stray binary in specs/ --
# fails the release instead of shipping. Directory entries end in "/".
# fixtures/ is free-form on purpose: it holds whole toy repos (.c, .csv, ...).
# No empty alternatives ("(|x)"): not every grep accepts them, and see below.
allow="^${name}/(SKILL\.md|config\.ini|specs/([^/]+\.md)?|src/([^/]+\.py)?|scripts/([^/]+\.(py|sh))?|fixtures/.*)?$"
# grep -v exits 0 = stray lines found, 1 = none, 2 = grep itself failed. An
# `|| true` here would read a broken regex as "nothing stray" and ship anything.
# List once, then grep a here-string: no pipe, so neither grep's early exit
# (-q) nor a SIGPIPE'd unzip can turn pipefail into a false verdict.
listing="$(unzip -Z1 "$zip_path")"
rc=0
bad="$(grep -Ev "$allow" <<< "$listing")" || rc=$?
case "$rc" in
  0) echo "ERROR: zip contains entries outside the skill allowlist:"
     echo "$bad"
     rm -f "$zip_path"
     exit 1 ;;
  1) ;;
  *) echo "ERROR: allowlist check failed to run (grep exit $rc)"
     rm -f "$zip_path"
     exit 1 ;;
esac
# The skill is useless without its manifest at the top of the skill dir.
grep -qx "${name}/SKILL.md" <<< "$listing" || { echo "ERROR: ${name}/SKILL.md not in zip"; rm -f "$zip_path"; exit 1; }

unzip -l "$zip_path"
echo "zip_path=$zip_path"
# Hand the path to the workflow when running under Actions.
if [ -n "${GITHUB_OUTPUT:-}" ]; then
  echo "zip_path=$zip_path" >> "$GITHUB_OUTPUT"
fi
