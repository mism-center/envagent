---
name: envbuild
description: Turn a registered computational model (a git repo plus an approved annotation YAML) into a verified execution environment — a digest-pinned dependency image pushed to a registry, a verification level (L0–L3), and a complete record of every attempt made to get there. Runs a search-with-verification loop: synthesize a structured EnvSpec, build it with Kaniko, climb the verification ladder, classify the failure, apply exactly one typed repair, repeat until verified or out of budget. Use whenever a user asks to build, containerize, dockerize, reproduce, or verify the execution environment for a model or repo — including "make this repo runnable", "build an image for this model", "does this model actually run", "why won't this install", or "reverify this after the code changed". Trusted-corpus repos only.
---

# envbuild

Building an environment is **search with verification**, so the loop is the
product; the Dockerfile is just the current candidate.

You do two things a model is actually needed for — synthesize the first
`EnvSpec`, and pick a repair when the rule table has nothing to say. Everything
else (scanning, rendering, building, ladder-climbing, rule classification,
budgets, records, teardown) is deterministic code in `src/`, driven through one
CLI. Do not reimplement any of it in ad-hoc bash.

## Scope — read this before anything else

**Trusted repos only.** Phase 0 executes model code in verification containers
with no meaningful sandbox. It is for a hand-picked corpus (vivarium-chemotaxis,
MBMM, ~20 others). **Refuse unknown or public sources**: if the user points you
at a repo they did not vouch for, say so and stop. This constraint is not a
formality — it is the reason no isolation layer was built yet.

Out of scope, on purpose: memory across jobs, L4 reference-trace comparison, the
MISM queue, gVisor, ephemeral namespaces, image scanning, in-cluster execution.
Other people own those; this skill leaves the seams clean for them.

## What it produces

1. A dependency image, pushed to the registry and addressed **by digest**.
2. A verification level: L0 (builds) → L1 (deps import) → L2 (code mounts and
   resolves) → L3 (a short run writes outputs). L4 is always null in Phase 0.
3. `outputs/attempts.jsonl` and `outputs/verdicts.jsonl` — one row per attempt,
   one per job, on every exit path.

**The image is a dependency stack, not a model.** Model code is mounted at run
time, not baked in, so many models can share one image. The consequence: the
approval unit is the pair *(image digest, code revision)*.

## Locating the CLI

`src/driver.py` ships **inside this skill's directory**, which is not your
working directory. Your harness tells you where that is (the skill's `location=`
attribute, or a "References are relative to `<dir>`" line). Use that `<dir>`:

```bash
SKILL_DIR=<the directory containing this SKILL.md>
envbuild() { uv run "$SKILL_DIR/src/driver.py" "$@"; }
```

`uv run` resolves the one dependency (PyYAML) inline via PEP 723 — no install
step. If `uv` is unavailable, use `python3` with PyYAML present. Do not `find`
the filesystem for the script; the path is already known.

## Modes

| Mode | Trigger | What you do |
|---|---|---|
| `init` | "set this up", the first half of a run | scan, pick a base, draft a spec |
| `run` | the default — "build an image for this model" | the full loop to a verdict |
| `inspect` | "what happened on job X" | `envbuild inspect`, then read the rows |
| `replay` | "show me the Dockerfile for attempt 2" | `envbuild render`, read `Dockerfile.aN` |

`reverify` is a fifth path, for "the code changed but the deps did not" — it
replays L2–L3 against the existing image and skips the expensive part entirely.

---

## The run workflow

### Step 0 — Preconditions

Confirm the repo is corpus-trusted. Then run the substrate check — the CLI does
it for you, and it is one access review rather than a build:

```bash
envbuild init ...        # preflights before it does anything expensive
```

**You have no cluster tools and do not need any.** There is no `kubectl` and no
`docker` in this image. Builds and verification runs are pods the CLI creates
over the Kubernetes API, as a ServiceAccount that can create pods and read their
logs and nothing else. It has **no `pods/exec`** — if you catch yourself wanting
a shell inside a running container, the answer is a rung, not a shell.

Cluster setup is an operator's job, done once, from `deploy/envbuild.yaml` plus
two Secrets (`envbuild-registry-auth`, `envbuild-llm`). If preflight reports a
missing RBAC rule, an unreachable API server or a missing claim, say so and write
an `error` verdict — do not try to work around it. `error` is for the substrate
only; see the status table under Step 5.

### Step 1 — `init`

```bash
envbuild init --repo /workspace/repo \
              --annotation /workspace/repo/metadata-package \
              --model-id mism:model/1a2b3c
```

`--annotation` accepts a biomodel-annotator `metadata-package/` directory or a
single YAML. It is optional but changes the quality of everything downstream: it
supplies the entry point, the declared dependencies and the expected outputs.
Without it the loop can still reach L1, but L2/L3 need an entry point.

Read the printed `evidence_summary`, `base_choice`, `annotation`, and
`draft_spec`. Note `job_id` — every later command needs it.

**If `spec_source` is `memory`**, this model verified before and `draft_spec`
*is that verified spec* (`memory.job_id` says which job; `memory.same_revision`
whether the code changed since). Do not re-synthesize it: go straight to Step 3
and run `envbuild attempt` on it as-is. It is still a draft — every rung runs —
but it turns a four-attempt search into one attempt. Only if that attempt fails
do you start repairing, from the failure it shows; `draft_from_evidence` is the
spec `init` would have drafted without memory, for `envbuild spec --set-spec`
if the remembered one is clearly stale (e.g. the repo now declares a different
interpreter). `--no-memory` on `init` skips recall; `envbuild forget --model-id`
drops a remembered spec that has gone wrong.

If `annotation_findings` lists `vcs_dependency_installed`, git-sourced
dependencies are rendered as `name @ git+url@sha` and the image gets `git`;
treat them like any other spec entry. `vcs_dependency` (path/workspace/url
sources) still cannot be installed: expect `UNKNOWN_DISTRIBUTION` and escalate.

### Step 2 — Synthesize the EnvSpec

**Read `specs/synthesis.md` now.** Write the spec as JSON and install it:

```bash
envbuild spec --job-id "$JOB" --set-spec /tmp/spec.json
```

You emit a structured object, never Dockerfile text. If the draft is already
right, install it unchanged and say so — do not churn it to look busy.

### Step 3 — Rehearse live, then attempt

```bash
envbuild attempt --job-id "$JOB" --live     # rehearsal: scratch container, not charged
envbuild attempt --job-id "$JOB"            # the clean build the verdict rests on
```

**Search with `--live`.** It runs the same steps and the same ladder inside one
scratch container kept for the job, and re-runs only the steps a repair changed
— a round is seconds to a few minutes instead of a full image build, and it
costs no attempt. Loop `--live` → `patch` (Step 4) → `--live` until it reaches
L3 or stops making progress.

**Then run the clean `attempt`.** A live pass is a rehearsal, not a result: the
container has the network on and carries everything earlier rounds installed.
Only the clean attempt (fresh image, network-denied ladder) can be `verified`;
the driver refuses a `verified` verdict without one. If the clean attempt fails
where the rehearsal passed, that difference is the finding — repair it and
attempt again (charged). If `--live` is refused or unavailable, use plain
`attempt`; nothing else changes.

Do not spend the live rounds to avoid closing: when the documented example
cannot run for a reason no typed action fixes, close with that reason — after
one clean `attempt` of the current spec. Every verdict, `failed` and
`escalated` included, rests on a clean attempt; the driver refuses to close
straight from a rehearsal.

Exit 0 means L3 was reached (rehearsed, with `--live`; verified, without).
Non-zero means read the result:

- `failed_rung` — where it broke (`L0` build, `L1` image, `L2` mount, `L3` run)
- `failed_step` — index, kind and **EnvSpec field** of the failing instruction
- `classification` — the rule table's verdict, with `classified_by`
- `suggested_action` — present when a rule resolved both class and argument
- `attempts_left`, `seconds_left`, `forbidden`

### Step 4 — Repair, exactly once

If `suggested_action` is present, apply it directly. Otherwise **read
`specs/repair.md` and `specs/failure_taxonomy.md`**, classify it yourself, and
pick one action from `specs/remediation_actions.md`:

```bash
envbuild patch --job-id "$JOB" --action ADD_APT_PKG --arg libxml2-dev \
               --classified-by llm --failure-class MISSING_SYSTEM_LIB \
               --why "the apt step could not find libxml/parser.h"
```

Then go back to Step 3 (`--live` while searching). **One action per attempt or
live round** — the driver refuses a second
patch and logs the discard. The driver also enforces forbidden-triple rejection
and best-so-far rollback; when it rejects something, that is information, not an
obstacle to route around.

### Step 5 — Verdict, always

Every exit path writes a verdict. Do not end a job without one:

```bash
envbuild verdict --job-id "$JOB" --status verified
envbuild verdict --job-id "$JOB" --status failed   --reason "annotation declares no entry point"
envbuild verdict --job-id "$JOB" --status escalated --reason "MATLAB toolchain"
envbuild verdict --job-id "$JOB" --status error    --reason "cluster unreachable"
```

A `verified` close first runs every other annotated entry point on the verified
image and records each in `entry_point_results` (no rebuild, no repair; a failed
extra entry does not change the status). Nothing to do — just expect it to take
as long as those runs.

`verdict` also tears down: any pods this job created, and its scratch directory
on the work claim.
Budget exhaustion writes its own verdict and tears down for you. If anything
crashes mid-run, call `verdict --status error` before you stop.

**Which status.** The status is the dataset's label, so it has to mean one thing:

| status | when |
|---|---|
| `verified` | L3 passed (the driver wrote `best.rung == L3`) |
| `failed` | the model's example did not pass and the attempts are spent — a build that will not build, an example that outran `l3_timeout_max_s` (`TIMEOUT` at L3 **is** `failed`, not `error`), a runtime error in the model |
| `escalated` | no typed repair applies: an unsupported toolchain, a git-sourced dependency this revision cannot install, a repo defect the loop must not paper over |
| `error` | the **substrate** failed — only after an `INFRA_UNAVAILABLE` attempt or a driver/cluster fault. The driver refuses `error` after a non-infra attempt. |

**`UNKNOWN_DISTRIBUTION`** (pip: `No matching distribution found for X (from
versions: none)` with no network fault) means the index has no project named X.
`init` reports where each name came from (`annotation_findings`:
`vcs_dependency`, `undeclared_imports`). An import-name guess → `REMOVE_PKG X`
(the rule supplies it). A git-sourced dependency the draft left out (an optional
group; `optional_groups_skipped`) that the example imports → `ADD_PKG <name>`:
the driver renders it as the git reference the repo declares. A path/workspace
sibling → `escalated` with the source in the reason; do not try to
`pip install git+…` through `ADD_PRE_INSTALL_CMD`. A declared dependency that truly does not exist → check
the spelling against the repo's own files once, then `REMOVE_PKG` with a reason
or `escalated`.

### Step 6 — Report

Tell the user, in this order:

1. Verified level reached, and the image digest + code revision if any.
2. The attempt-by-attempt path: failure class → action → result. Short.
3. Anything routed back to them (a missing entry point, a licence, missing data).
4. **Any failure you classified because no rule matched** — the stderr pattern,
   the class, the action. That is a candidate rule for `src/classify.py`, and
   growing that table is the main output of the corpus run.

---

## Reference files

Read on demand, not up front:

| File | When |
|---|---|
| `specs/synthesis.md` | Step 2, always |
| `specs/repair.md` | Step 4, whenever a rule did not fully resolve the failure |
| `specs/failure_taxonomy.md` | Step 4, to assign a class |
| `specs/remediation_actions.md` | Step 4, to pick an action and its argument |
| `specs/base_selection.md` | when a base choice or `install_mode` looks wrong |
| `specs/record_schema.md` | when reading `outputs/*.jsonl`, or answering the infra team |
| `specs/success_criteria.md` | when the entry point looks wrong, before `SET_ENTRYPOINT`; when writing the verdict reason for a corrected job |

## Rules that are not negotiable

- **Trusted corpus only.** Refuse unknown sources.
- **Never write Dockerfile text.** Emit an `EnvSpec`; the renderer owns the layers.
- **Never bake `ENTRYPOINT`, `CMD`, or model code into a mounted-mode image.**
- **Never pass an existing Dockerfile through.** It is evidence, not a template.
- **Never use a bare tag as a base.** Digest or nothing.
- **One typed action per attempt**, with a `--why`.
- **Never patch a substrate failure.** `INFRA_UNAVAILABLE` (`routes_to:
  "infra"`, `charged: false`) means DNS, a registry or an index was down. The
  attempt was not charged; re-run `envbuild attempt` with the same spec. The
  driver refuses `patch` until a real attempt has run.
- **`ADD_PRE_INSTALL_CMD` prepares the environment; it never makes a probe
  pass.** Writing into `site-packages`, editing `/etc/hosts`, or installing a
  package through the shell is refused. If the L1 probe is wrong about an
  import name, that is a bug to report in the summary, not something to shim
  around inside the image.
- **Success is the repo's example running, not the annotation's entry.**
  `init` prints `examples`, `annotation_findings` and the `command` it chose
  (with `entrypoint_source`). If L2/L3 shows the chosen example is wrong,
  `SET_ENTRYPOINT` to a listed example or another annotated entry point — grounded or it is refused, two per
  job — and say why. Never invent an entry point. See `specs/success_criteria.md`.
- **A run must show its work.** An L3 whose `l3_claim` starts with `weak` (a
  usage banner, or exit 0 with no output and no files) cannot close `verified`;
  the driver refuses it. Make the example print or write its result, pick
  another documented example, or close failed/escalated saying so.
- **The lockfile is part of the result.** After L1 the attempt result carries
  `lockfile` (what the image actually contains, hashed). Quote its `sha256` in
  the verdict reason for a `verified` job.
- **Every job ends in a verdict.** A job that ends without one is the single
  failure mode that corrupts the dataset.
- **Never guess a version.** Before any `PIN_PKG name==X`, run
  `envbuild versions --job-id <id> --pkg name` (free, no attempt): it lists what
  the index offers this job's interpreter and the newest version per interpreter.
  A pin the index does not have is refused without charge.
- **The resolver has already looked.** `init` resolves the draft against the
  index before you see it: it may have moved the interpreter
  (`interpreter_from_resolution`), added the toolchain for a package with no
  wheel (`source_build_expected`), or dropped a name the index does not have
  (`requirement_not_on_index`). `unresolvable_requirements` in the findings
  means the draft is proven uninstallable: fix `pkg_specs` with `envbuild spec`
  before the first attempt. A `spec` or `patch` that makes the requirements
  provably unresolvable is refused without charge, with the resolver's reason.
- **Read `error_lines` before `stderr_tail`.** The attempt result carries the
  failure-naming lines of the *whole* log; the tail is often only pip's summary
  ("Failed to build X") with the cause hundreds of lines above it.
- **`ADD_PKG` on an L2 import failure requires justification.** If the missing
  module is in `evidence.local_modules`, the mount is wrong and installing a
  same-named PyPI package ships a container that runs the wrong code.

## Available scripts

- **`src/driver.py`** — the whole CLI: `init`, `spec`, `attempt`, `patch`,
  `reverify`, `verdict`, `inspect`, `render`. Run via `uv run`. `--help` on any
  subcommand.
- **`scripts/test_envbuild.py`** — the offline regression suite (renderer, every
  typed action, classifier rules, normaliser goldens). No Docker required. Run it
  after touching anything in `src/`.
