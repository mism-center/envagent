# Contributing

## Branches and merges

| PR | Merge type | Title |
|---|---|---|
| feature branch → `develop` | Squash | Conventional Commit, e.g. `feat(classify): add header rule` |
| `develop` → `main` (release) | Merge commit | Conventional Commit; **decides the version bump** |

The `PR title` check fails any PR into `develop` or `main` whose title does not
match `<type>[(scope)][!]: <description>`, where `type` is one of `feat`, `fix`,
`perf`, `refactor`, `docs`, `test`, `ci`, `build`, `chore`, `style`, `revert`.

`develop` → `main` uses a merge commit, not a squash. A release commits nothing
back to `main`, so the two branches never diverge and there is no back-merge.

## Releases

Merging a PR into `main` runs `.github/workflows/release.yml`. The title of the
release PR decides the bump:

| Title | Bump | Example |
|---|---|---|
| `<type>!: …` or contains `BREAKING CHANGE` | major | `feat!: initial release` |
| `feat: …` | minor | `feat: SET_ENTRYPOINT accepts README examples` |
| `fix: …`, `perf: …` | patch | `fix: base digest not cleared on SET_BASE` |
| any other type | no release | `docs: pass report` |

The version is the latest `vX.Y.Z` tag plus that bump, starting from `0.0.0`.
No file in the repo holds a version, so you never edit one by hand.

For each release, the workflow:

1. Runs the offline suites (`scripts/test_envbuild.py` and
   `.github/scripts/test_release_version.py`).
2. Packs `envbuild-vX.Y.Z.zip` with `.github/scripts/pack_skill.sh`. The zip
   holds the same files the image ships. Unzip it into `~/.claude/skills/` to
   install the skill.
3. Builds and pushes `mismplatform/pi-envagent:X.Y.Z`.
4. Tags `vX.Y.Z` and creates a GitHub release. The release has the zip attached,
   notes that include the image digest, and generated notes.
5. Points `mismplatform/pi-envagent:latest` at the new image.

Benchmark passes pin the image by `@sha256` digest, never by `:latest` or a
version tag. The release notes give the digest.

Every push to `develop` still builds `:develop` and `:develop-<sha>`.

**If a release fails:**

- **Before the tag is pushed** (tests, zip, image): fix the cause and re-run
  the job. It recomputes the same version and overwrites the same image tag.
  A re-run uses the workflow file of the merged commit, so if the fix is to
  `release.yml` itself, land it on `develop` and open a new `develop` → `main`
  PR with the same title instead.
- **After the tag is pushed** (release or `:latest` step): do not re-run the
  job, because it would bump past the tag. Delete the tag
  (`git push origin :refs/tags/vX.Y.Z`) and re-run, or finish the remaining
  step by hand.
- **Tag already exists:** the push is refused and nothing changed in git.
  Delete the stray tag or bump past it, then re-run.

The release scripts are tested by `python3 .github/scripts/test_release_version.py`.
To check the zip locally, run `bash .github/scripts/pack_skill.sh 0.0.0-test /tmp/out`.
It packs only committed files.
