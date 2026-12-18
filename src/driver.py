#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml"]
# ///
"""envbuild CLI -- the loop, the budgets, and the teardown.

The agent drives this: it calls `init`, authors an EnvSpec, then alternates
`attempt` and `patch` until a verdict. Everything deterministic lives here;
the model only does the two things a model is actually needed for -- synthesising
the first spec and picking a repair when the rule table has nothing to say.

The loop invariants this enforces (the difference between a loop that converges
and one that thrashes):

  * retain best-so-far -- a repair that lowers the rung rolls back
  * forbid repeated (failure_class, action, arg) triples -- per job, dies with it
  * one action per attempt -- a second `patch` before an `attempt` is refused
  * every exit path writes a verdict -- a job that ends without one is the single
    failure mode that corrupts the dataset
  * teardown in `finally` -- containers, volumes, images, build cache

Usage:
  envbuild init     --repo DIR [--annotation PATH] [--model-id ID]
  envbuild spec     --job-id ID --set-spec FILE
  envbuild attempt  --job-id ID
  envbuild patch    --job-id ID --action ACTION [--arg ARG] [--why TEXT]
  envbuild reverify --job-id ID
  envbuild verdict  --job-id ID --status STATUS [--reason TEXT]
  envbuild inspect  --job-id ID
  envbuild render   (--job-id ID | --spec FILE)
"""

from __future__ import annotations

import argparse
import configparser
import dataclasses
import datetime as dt
import difflib
import json
import os
import re
import subprocess
import sys
import time
import tomllib
import urllib.request
import uuid

import yaml
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import baseselect                                    # noqa: E402
import classify as classify_mod                      # noqa: E402
import evidence as evidence_mod
import examples as examples_mod                      # noqa: E402
import ladder as ladder_mod                          # noqa: E402
import logs as logs_mod                              # noqa: E402
import memory as memory_mod                          # noqa: E402
import normalize                                     # noqa: E402
import patch as patch_mod                            # noqa: E402
import record                                        # noqa: E402
import resolve as resolve_mod                        # noqa: E402
from builder import K8sBuilder                      # noqa: E402
import builder as builder_mod                        # noqa: E402
from errors import InfraError                        # noqa: E402
from envspec import EnvSpec, MountContract, render   # noqa: E402
import k8s                                           # noqa: E402
import live as live_mod                              # noqa: E402
from verifier import K8sVerifier                     # noqa: E402

SKILL_DIR = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------- config
def load_config(path: str | None) -> configparser.ConfigParser:
    """config.ini next to the skill, with env-var overrides for the endpoints
    that differ between the compose stack and the cluster."""
    cfg = configparser.ConfigParser()
    cfg.read_dict({
        "builder": {"registry_push": "docker.io/mismplatform",
                    "insecure_registry": "false",
                    "flat_registry": "true",
                    "namespace": "",
                    "kaniko_image": "gcr.io/kaniko-project/executor:v1.23.2",
                    "docker_config_secret": "envbuild-registry-auth",
                    "kubeconfig": "",
                    "token": "",
                    "api_server": "",
                    "work_pvc": "envbuild-work",
                    "work_mount": "/work",
                    "models_pvc": "irods-pvc",
                    "models_mount": "/models",
                    "cache_repo": ""},
        "verifier": {"memory": ""},
        "budgets": {"max_attempts": "5", "wall_clock_s": "1200",
                    "build_timeout_s": "600", "verify_timeout_s": "180",
                    "l3_timeout_s": "600", "l3_timeout_max_s": "1800",
                    "entry_check_budget_s": "14400",
                    "max_infra_retries": "2",
                    "max_image_bytes": str(8 * 1024 ** 3),
                    "max_context_bytes": str(256 * 1024 ** 2)},
        "run": {"run_id": "", "harness_image": "", "agent_model": "", "agent_provider": ""},
        "paths": {"outputs": str(SKILL_DIR / "outputs")},
    })
    cfg.read([str(SKILL_DIR / "config.ini")] + ([path] if path else []))
    for env, (sec, key) in {
        "ENVBUILD_REGISTRY_PUSH": ("builder", "registry_push"),
        "ENVBUILD_REGISTRY_INSECURE": ("builder", "insecure_registry"),
        "ENVBUILD_REGISTRY_FLAT": ("builder", "flat_registry"),
        "ENVBUILD_KANIKO_NAMESPACE": ("builder", "namespace"),
        "ENVBUILD_KANIKO_KUBECONFIG": ("builder", "kubeconfig"),
        # Deliberately membership, not truthiness: an empty value is a real
        # setting here -- it is how an in-cluster run says "use the
        # ServiceAccount", overriding whatever config.ini carries.
        "ENVBUILD_K8S_TOKEN": ("builder", "token"),
        "ENVBUILD_K8S_API_SERVER": ("builder", "api_server"),
        "ENVBUILD_WORK_PVC": ("builder", "work_pvc"),
        "ENVBUILD_WORK_MOUNT": ("builder", "work_mount"),
        "ENVBUILD_MODELS_PVC": ("builder", "models_pvc"),
        "ENVBUILD_MODELS_MOUNT": ("builder", "models_mount"),
        "ENVBUILD_CACHE_REPO": ("builder", "cache_repo"),
        "ENVBUILD_OUTPUTS": ("paths", "outputs"),
        # Run provenance, stamped on every row. Set by the Job manifest / the
        # harness; a host-driven run leaves them empty and the rows say so.
        "ENVBUILD_RUN_ID": ("run", "run_id"),
        "ENVBUILD_HARNESS_IMAGE": ("run", "harness_image"),
        "AI_MODEL": ("run", "agent_model"),
        "AI_PROVIDER": ("run", "agent_provider"),
    }.items():
        if env in os.environ:
            cfg.set(sec, key, os.environ[env])
    return cfg


def run_provenance(cfg) -> dict:
    """Which run produced a row. The first corpus mixed three passes (local
    BuildKit, AKS before and after the renderer fix) in one attempts.jsonl with
    nothing on the row to tell them apart; RESULTS.md had to reconstruct passes
    from log filenames."""
    return {
        "run_id": cfg.get("run", "run_id"),
        "harness_image": cfg.get("run", "harness_image"),
        "agent_model": cfg.get("run", "agent_model"),
        "agent_provider": cfg.get("run", "agent_provider"),
        # The agent runtime is part of what a pass measures: pi 0.99 -> 1.0.4
        # changed a provider id and killed a whole pass. Set by the entrypoint.
        "agent_runtime": os.environ.get("AI_RUNTIME_VERSION", ""),
        "kaniko_image": cfg.get("builder", "kaniko_image"),
        "cache_repo": cfg.get("builder", "cache_repo"),
    }


# Model ids are `<scheme>:<path>` (`mism:model/mbmm`, `bench:mbmm`, `local:repo`).
# The first corpus has four rows whose model_id is an LLM model name because the
# agent passed the wrong value; a shape check at init is cheaper than four
# unreadable rows.
_MODEL_ID = re.compile(r"^[a-z][a-z0-9]*:[A-Za-z0-9._/\-]+$")


# ---------------------------------------------------------------- state
def job_dir(cfg, job_id: str) -> Path:
    return Path(cfg.get("paths", "outputs")) / "jobs" / job_id


def load_state(cfg, job_id: str) -> dict:
    p = job_dir(cfg, job_id) / "state.json"
    if not p.exists():
        die(f"no such job: {job_id} (expected {p})")
    return json.loads(p.read_text())


def save_state(cfg, state: dict) -> None:
    d = job_dir(cfg, state["job_id"])
    d.mkdir(parents=True, exist_ok=True)
    (d / "state.json").write_text(json.dumps(state, indent=2, sort_keys=True))


def die(msg: str, code: int = 2, **extra):
    emit({"ok": False, "error": msg, **extra})
    sys.exit(code)


def emit(obj: dict) -> None:
    """Single machine-readable line-set on stdout: the agent reads this."""
    print(json.dumps(obj, indent=2, sort_keys=True, default=str))


def git_rev(repo: str) -> str:
    """The other half of the approval unit. A code change invalidates
    verification but not the build, which is what makes reverify cheap."""
    try:
        # -c safe.directory=* : a host bind-mount is owned by another uid inside
        # the container, and git refuses such a repo by default. Read-only command.
        out = subprocess.run(["git", "-c", "safe.directory=*", "-C", repo,
                              "rev-parse", "HEAD"],
                             capture_output=True, text=True, timeout=30, check=False)
        return out.stdout.strip() or "unknown"
    except (OSError, subprocess.TimeoutExpired):
        return "unknown"


def preflight(cfg, state) -> dict:
    """Prove the substrate works before spending a build on finding out.

    A missing RBAC rule or an unreachable API server is a deployment fault.
    Discovering it *after* a ten-minute build costs an attempt of the budget and,
    worse, writes a row saying the model failed for reasons nobody can
    reconstruct.
    """
    checks = {}
    checks["pods"] = make_builder(cfg, state).check_builder()
    checks["logs"] = make_verifier(cfg, state).check_cluster()
    return checks


def _die_infra(cfg, state, exc: Exception) -> None:
    """Infra fault: close the job, tear down, and write NO attempt row.

    The verdict still gets written -- every exit path writes one -- but with
    status "error", so it is filterable out of the corpus instead of masquerading
    as a model failure.
    """
    try:
        if not state.get("closed"):
            _write_verdict(cfg, state, "error", f"infrastructure unavailable: {exc}")
    finally:
        try:
            make_verifier(cfg, state).cleanup(state["job_id"])
            make_builder(cfg, state).cleanup(state["job_id"])
        except InfraError:
            pass                       # cannot clean up through a dead daemon
    die(str(exc), code=4, job_id=state["job_id"], verdict="error",
        attempt_recorded=False,
        note="No attempt row written: this is a deployment fault, not a model failure.")


def builder_id(cfg) -> str:
    """What actually built the image, for the attempt record. The pinned Kaniko
    tag: two corpus passes built by different executor versions stay
    distinguishable instead of silently merging into one."""
    return "kaniko " + cfg.get("builder", "kaniko_image").rsplit(":", 1)[-1]


def make_client(cfg, state):
    """One Kubernetes credential, resolved the same way for both seams.

    Namespace left empty in config means "whatever namespace this pod runs in",
    which is the right default once the agent is itself a pod -- it cannot be
    wrong, and it needs no configuration.
    """
    return k8s.Client.resolve(
        namespace=cfg.get("builder", "namespace") or None,
        token=cfg.get("builder", "token") or None,
        api_server=cfg.get("builder", "api_server") or None,
        kubeconfig=cfg.get("builder", "kubeconfig") or None,
        workdir=job_dir(cfg, state["job_id"]),
    )


def make_builder(cfg, state) -> K8sBuilder:
    """The one `Builder`. See builder.py's module docstring for why Kaniko, and
    why the context travels on a volume rather than through the API."""
    b = K8sBuilder(
        job_id=state["job_id"],
        client=make_client(cfg, state),
        registry=cfg.get("builder", "registry_push"),
        work_pvc=cfg.get("builder", "work_pvc"),
        work_mount=cfg.get("builder", "work_mount"),
        models_pvc=cfg.get("builder", "models_pvc"),
        models_mount=cfg.get("builder", "models_mount"),
        kaniko_image=cfg.get("builder", "kaniko_image"),
        docker_config_secret=cfg.get("builder", "docker_config_secret"),
        insecure_registry=cfg.getboolean("builder", "insecure_registry"),
        flat_registry=cfg.getboolean("builder", "flat_registry"),
        cache_repo=cfg.get("builder", "cache_repo"),
        labels={"io.envbuild.model_id": state["model_id"],
                "io.envbuild.code_revision": state.get("code_revision", "unknown"),
                "io.envbuild.run_id": cfg.get("run", "run_id")},
        resources=builder_mod.resources_from_config(cfg, "builder", builder_mod.BUILD_RESOURCES),
    )
    b.attempt = state["attempt"]          # keep image tags aligned with attempts
    return b


def make_verifier(cfg, state) -> K8sVerifier:
    return K8sVerifier(
        job_id=state["job_id"],
        client=make_client(cfg, state),
        work_pvc=cfg.get("builder", "work_pvc"),
        work_mount=cfg.get("builder", "work_mount"),
        models_pvc=cfg.get("builder", "models_pvc"),
        models_mount=cfg.get("builder", "models_mount"),
        code_ref=state["repo"],
        docker_config_secret=cfg.get("builder", "docker_config_secret"),
        memory=cfg.get("verifier", "memory") or None,
    )


def make_live(cfg, state) -> "live_mod.LiveSession":
    """The job's scratch container (live.py). Its session record lives in the
    job state, because every CLI call is a new process."""
    return live_mod.LiveSession(
        job_id=state["job_id"], client=make_client(cfg, state),
        live=state.setdefault("live", {}),
        work_pvc=cfg.get("builder", "work_pvc"), work_mount=cfg.get("builder", "work_mount"),
        models_pvc=cfg.get("builder", "models_pvc"), models_mount=cfg.get("builder", "models_mount"),
        code_ref=state["repo"],
        resources=builder_mod.resources_from_config(cfg, "builder", builder_mod.BUILD_RESOURCES),
        pull_secret=cfg.get("builder", "docker_config_secret"))


# ---------------------------------------------------------------- init
# uv.lock writes `https://host/org/repo.git?branch=main#<sha>` / `?rev=<x>#<sha>`;
# pyproject gives `https://host/org/repo#<branch>`. The fragment wins over the query.
_GIT_SRC = re.compile(r"^(?:git:)?(?:git\+)?(https?://[^\s#@?]+?)(?:\.git)?(?:\?[^#\s]*)?(?:[#@]([\w./\-]+))?$")


def git_direct_ref(name: str, source: str | None) -> str | None:
    """`https://github.com/org/repo#<sha>` (uv.lock) or
    `https://github.com/org/repo` (pyproject `{git = ...}`) -> `git+https://github.com/org/repo@<sha>`.
    None for path/workspace/url sources, which pip cannot install from a mount."""
    if not source or source.startswith(("path:", "workspace", "url:", "editable", "virtual", "directory")):
        return None
    m = _GIT_SRC.match(source.strip())
    if not m or not re.search(r"github\.com|gitlab\.com|bitbucket\.org|codeberg\.org|\.git$", source):
        return None
    url, ref = m.group(1), m.group(2)
    return f"git+{url}" + (f"@{ref}" if ref else "")


def declared_source_arg(arg: str, vcs_deps: dict) -> str:
    """ADD_PKG `pbg_mem3dg` -> `pbg-mem3dg @ git+https://...@<sha>` when the repo
    declares that name from git (an optional group the draft left out, say).
    Without this the bare name goes to the index, which either has nothing or has
    a same-named project that is not what the repo declared -- the substitution
    that made passes 4-5 look better than they were. Anything else is returned
    unchanged.
    ponytail: the added package's own git sources are not followed (M7 runs at
    draft time only); pip names the next one at L0 if there is one."""
    if not re.fullmatch(r"[A-Za-z0-9][\w.\-]*", arg or ""):
        return arg
    key = _dist_key(arg)
    ref = git_direct_ref(key, (vcs_deps or {}).get(key))
    return f"{key} @ {ref}" if ref else arg


def _pypi_json(name: str):
    """PyPI's JSON for a project, None on any failure (the caller then knows nothing)."""
    try:
        with urllib.request.urlopen(urllib.request.Request(
                f"https://pypi.org/pypi/{_dist_key(name)}/json", headers={"User-Agent": "envbuild/0"}), timeout=15) as r:
            return json.loads(r.read(20_000_000))
    except Exception:
        return None


def index_versions(name: str) -> dict:
    """{python minor: [versions the index offers that interpreter, oldest first]}, {} when unknown.
    A version counts for an interpreter when one of its files' `requires_python`
    admits it (or says nothing) and the file is not yanked.
    ponytail: minor-level only and blind to wheel tags -- an sdist-only release
    counts as installable. Enough to refuse a version that does not exist."""
    data = _pypi_json(name)
    out = {p: [] for p in classify_mod._PY_LADDER}
    for ver, files in ((data or {}).get("releases") or {}).items():
        pys = set()
        for f in files or []:
            if not f.get("yanked"):
                rp = f.get("requires_python")
                pys.update(classify_mod.py_satisfying(rp) if rp else classify_mod._PY_LADDER)
        for p in pys:
            out[p].append(ver)
    def key(v):
        return [int(x) if x.isdigit() else -1 for x in re.split(r"[.+\-]", re.sub(r"(\d)([a-z])", r"\1.\2", v))]
    return {p: sorted(vs, key=key) for p, vs in out.items() if vs}


def _spec_python(spec) -> str | None:
    m = re.match(r"python:(\d+\.\d+)", spec.base_image or "")
    return m.group(1) if m else None


def _fetch_pyproject(ref: str) -> str:
    """`git+https://github.com/org/repo@ref` -> that ref's pyproject.toml text, "" on any failure.
    ponytail: GitHub raw only; other hosts need a shallow clone, add when a repo needs one."""
    m = re.match(r"git\+https://github\.com/([\w.\-]+)/([\w.\-]+?)(?:\.git)?(?:@([\w./\-]+))?$", ref)
    if not m:
        return ""
    url = f"https://raw.githubusercontent.com/{m.group(1)}/{m.group(2)}/{m.group(3) or 'HEAD'}/pyproject.toml"
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "envbuild/0"}), timeout=20) as r:
            return r.read(400_000).decode("utf-8", "replace")
    except Exception:
        return ""


def transitive_git_sources(direct: dict, lock: dict, fetch, max_fetch: int = 24) -> dict:
    """Git sources a git dependency itself needs: {name: (direct ref, via)}.

    pip follows a dependency's *metadata*; a name whose only source is the
    dependency's own `[tool.uv.sources]` is invisible to it (hold-out 6b:
    `vivarium-workbench` needs `viva-basic-processes` / `viva-marketplace`, four
    repos stopped at L0 on `No matching distribution`). uv applies those sources,
    which is how the authors' environments resolve. Two grounded places to read
    them, in order:
      1. the model's lockfile -- every git package reachable from a direct git
         dependency, at the sha the author resolved;
      2. no lock entry: the dependency's pyproject at its ref, recursively --
         only names it lists in `project.dependencies`, so its dev-only and
         path sources stay out.
    Nothing here is guessed: a name with no declared git source is left to pip.
    """
    out: dict = {}
    graph, lsrc = lock.get("graph") or {}, lock.get("sources") or {}
    queue, seen, fetched = [(n, r, n) for n, r in direct.items()], set(direct), 0
    while queue:
        name, ref, via = queue.pop(0)
        if name in graph:                                   # 1. the lockfile knows this package
            for child in graph[name]:
                if child in seen:
                    continue
                seen.add(child)
                cref = git_direct_ref(child, lsrc.get(child)) if str(lsrc.get(child, "")).startswith("git:") else None
                if cref:
                    out[child] = (cref, via)
                queue.append((child, cref or "", child if cref else via))
            continue
        if not ref or fetched >= max_fetch:
            continue
        fetched += 1                                        # 2. ask the dependency itself
        try:
            data = tomllib.loads(fetch(ref) or "")
        except Exception:
            continue
        needs = {_dist_key(patch_mod.req_name(d) or "") for d in (data.get("project") or {}).get("dependencies") or [] if isinstance(d, str)}
        for k, v in (((data.get("tool") or {}).get("uv") or {}).get("sources") or {}).items():
            child = _dist_key(k)
            if child in seen or child not in needs or not (isinstance(v, dict) and v.get("git")):
                continue
            r = v.get("rev") or v.get("tag") or v.get("branch")
            cref = git_direct_ref(child, str(v["git"]) + (f"#{r}" if r else ""))
            if cref:
                seen.add(child)
                out[child] = (cref, name)
                queue.append((child, cref, child))
    return out


def _dist_key(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


_APT_NAME = re.compile(r"[a-z0-9][a-z0-9+.\-]+")    # Debian policy 5.6.1


def draft_spec(ev: dict, ann: dict, choice, digest: str, builder_version: str) -> EnvSpec:
    """A first spec from evidence alone. The agent refines it per specs/synthesis.md.

    Declared deps win over scanned ones when the annotation has them: the
    annotation was human-reviewed, requirements.txt was not.
    """
    deps = list(ann.get("declared_deps") or []) or list(ev.get("python", {}).get("declared_deps") or [])
    if choice.pkg_manager in ("renv", "pkg"):
        deps = list(ann.get("declared_deps") or []) or list((ev.get("r") or {}).get("deps") or [])
    if choice.pkg_manager == "mamba":
        deps = list((ev.get("conda") or {}).get("deps") or deps)
    # The annotation's `system` list names tools, and not every tool is a Debian
    # package (`CopasiSE`, explore-sbml-1). apt names are lowercase; anything
    # else fails the whole build at L0 and no typed action removes an apt
    # package, so it is dropped here and reported like any other dropped dep.
    sys_deps = list(ann.get("system_deps") or [])
    bad_apt = [d for d in sys_deps if not _APT_NAME.fullmatch(str(d))]
    apt = set([d for d in sys_deps if d not in bad_apt] + list(ev["system_hints"]["apt"]))
    c = ev.get("compiled") or {}
    if choice.pkg_manager == "pip" and choice.install_mode == "installed" and (
            c.get("ext_modules") or c.get("pyx") or c.get("build_requires_compiler")):
        # The project builds native code and slim bases ship no compiler. The
        # evidence already says so; do not spend an attempt rediscovering it
        # (viva-cpm, viva-biofilm: `linker cc not found`).
        apt.add("build-essential")
    apt = sorted(apt)
    # Honour the author's lockfile: every declared dependency it resolves gets
    # its locked version, extras kept, other constraints replaced. Direct deps
    # only -- pip then resolves the transitive closure against the pins, which
    # keeps the spec readable (11 pins, not 123) and every pin attributable.
    lock = ev.get("lockfile") or {}
    draft_spec.lock_pins = []
    # Names pip cannot fetch from the index by name: git/path/url sources in
    # pyproject and non-registry entries in the lockfile. They stay in the spec
    # (the declaration is real) but are never version-pinned, and the classifier
    # learns their origin so an L0 `No matching distribution` names the cause.
    vcs = dict((ev.get("python") or {}).get("vcs_sources") or {})
    for key, src in (lock.get("sources") or {}).items():
        if not src.startswith("registry:"):
            # The lockfile's source carries the resolved sha; it overrides the
            # pyproject's branch/tag form of the same git source.
            if src.startswith("git:") or key not in vcs:
                vcs[key] = src
    draft_spec.vcs_deps = vcs
    # M1: a git source becomes a PEP 508 direct reference pip can install:
    # `name @ git+https://host/org/repo@<sha>`. The sha comes from the lockfile
    # (`source = { git = "...#<sha>" }`), else a branch/tag from pyproject, else
    # the default branch -- recorded as `vcs_unpinned` so the record says the
    # build is not reproducible until a lockfile pins it. Path/workspace/url
    # sources still cannot be installed from a mounted repo and escalate.
    draft_spec.vcs_installed, draft_spec.vcs_unpinned = {}, []
    rewritten = []
    for d in deps:
        key = re.sub(r"[-_.]+", "-", patch_mod.req_name(d) or "").lower() if isinstance(d, str) else ""
        ref = git_direct_ref(key, vcs.get(key)) if key in vcs else None
        if ref:
            extras = re.search(r"\[[^\]]*\]", d)
            rewritten.append(f"{patch_mod.req_name(d)}{extras.group(0) if extras else ''} @ {ref}")
            draft_spec.vcs_installed[key] = ref
            tail = ref.split("git+", 1)[1]
            if "@" not in tail or not re.fullmatch(r"[0-9a-f]{7,40}", tail.rsplit("@", 1)[1]):
                draft_spec.vcs_unpinned.append(key)      # branch/tag or nothing: not a reproducible build
        else:
            rewritten.append(d)
    deps = rewritten
    # ...and the git sources those dependencies need themselves (see
    # transitive_git_sources). Appended as direct references of their own: pip
    # accepts a user-supplied URL for a name a dependency requires bare.
    draft_spec.vcs_transitive = {}
    if draft_spec.vcs_installed and choice.pkg_manager == "pip":
        have = {_dist_key(patch_mod.req_name(d) or "") for d in deps if isinstance(d, str)}
        for key, (ref, via) in transitive_git_sources(dict(draft_spec.vcs_installed), lock, _fetch_pyproject).items():
            if key in have:
                continue
            deps.append(f"{key} @ {ref}")
            draft_spec.vcs_installed[key] = ref
            draft_spec.vcs_transitive[key] = via
            if not re.fullmatch(r"[0-9a-f]{7,40}", ref.rsplit("@", 1)[-1]):
                draft_spec.vcs_unpinned.append(key)
    draft_spec.pkg_origin = {}
    for d in deps:
        key = re.sub(r"[-_.]+", "-", patch_mod.req_name(d) or "").lower() if isinstance(d, str) else ""
        if key:
            draft_spec.pkg_origin[key] = (f"git:{draft_spec.vcs_installed[key]} (needed by {draft_spec.vcs_transitive[key]})" if key in draft_spec.vcs_transitive
                                          else f"git:{draft_spec.vcs_installed[key]}" if key in draft_spec.vcs_installed
                                          else f"vcs:{vcs[key]}" if key in vcs
                                          else ("annotation" if ann.get("declared_deps") else "declared"))
    if choice.pkg_manager == "pip" and lock.get("versions") and lock.get("usable", True):
        pinned = []
        for d in deps:
            name = patch_mod.req_name(d) if isinstance(d, str) else ""
            key = re.sub(r"[-_.]+", "-", name).lower() if name else ""
            if key and key in lock["versions"] and "==" not in d and key not in vcs and " @ " not in d:
                extras = re.search(r"\[[^\]]*\]", d)
                new_d = f"{name}{extras.group(0) if extras else ''}=={lock['versions'][key]}"
                draft_spec.lock_pins.append((d, new_d))
                draft_spec.pkg_origin[key] = "lock"
                d = new_d
            pinned.append(d)
        deps = pinned
    # Third-party modules the package's own code imports that nothing declares
    # and the lockfile does not know (spatio-flux: `import xarray` inside
    # write_run_zarr; 14 min into L3 -> ModuleNotFoundError). A fact about the
    # code, so it goes into the draft; cmd_init reports `undeclared_imports`.
    draft_spec.undeclared = []
    if choice.pkg_manager == "pip":
        have = {re.sub(r"[-_.]+", "-", (patch_mod.req_name(d) or "")).lower() for d in deps if isinstance(d, str)}
        for mod, dist in sorted(((ev.get("python") or {}).get("undeclared_imports") or {}).items()):
            key = re.sub(r"[-_.]+", "-", dist).lower()
            if key not in have:
                have.add(key)
                deps.append(dist)
                draft_spec.undeclared.append((mod, dist))
                draft_spec.pkg_origin[key] = "undeclared"
    # A local module living directly at repo root or under src/ needs that
    # directory on the import path -- the entry point's own file is often
    # nested a few levels below it, so relying on "the entry file's own
    # directory" (ladder.py's L2 probe) is not enough. Evidence already knows
    # which of the two it is (evidence._local_modules); seed it here instead of
    # waiting for the L2 failure + a repair attempt to rediscover the same fact
    # per repo.
    # L3 runs in a writable copy of the code by default. A read-only code mount
    # is the platform's property, not the model's: an author runs the example
    # in a checkout they can write to, and nearly every example that reached L3
    # then spent one attempt on `Read-only file system` (tumor-tcell, mgen,
    # c302, cpm, amici, biofilm, yalla). The models claim itself stays
    # read-only; the copy is per-pod and what the run wrote is harvested.
    mount = MountContract(writable_copy=True)
    local_dirs = sorted(set((ev.get("local_module_paths") or {}).values()))
    if choice.install_mode == "installed":
        # Installed mode: the package comes from site-packages; code_path on the
        # import path would shadow it (H12b). Local modules outside the
        # installed package are a SWITCH_INSTALL_MODE/extra_path repair later,
        # with evidence, not a draft default.
        local_dirs = []
    if local_dirs:
        mount = MountContract(**{
            **mount.to_dict(),
            "extra_path": tuple(
                mount.code_path if not d else f"{mount.code_path}/{d}" for d in local_dirs
            ),
        })
    # An annotation "dependency" that is a whole toolchain (`GAMA Platform1.8`)
    # or otherwise not a package spec would render as `install.packages("GAMA")`
    # and send the loop chasing MISSING_DEPENDENCY. Drop it here; cmd_init turns
    # `draft_spec.dropped_deps` into a finding the agent and the record can see.
    keep, dropped = [], []
    for d in deps:
        name = patch_mod.req_name(d) if isinstance(d, str) else ""
        if (not isinstance(d, str) or (" " in d.strip() and " @ " not in d)      # `name @ git+url` is a valid PEP 508 spec
                or classify_mod.UNSUPPORTED_TOOLS.match(name or d)):
            dropped.append(d)
        else:
            keep.append(d)
    deps = keep
    draft_spec.dropped_deps = dropped + bad_apt

    return EnvSpec(
        base_image=choice.base_image,
        base_digest=digest,
        pkg_manager=choice.pkg_manager,
        install_mode=choice.install_mode,
        apt_packages=apt,
        pkg_specs=deps,
        env_vars={},
        mount=mount,
        entrypoint=[],
        builder_version=builder_version,
    )


def resolve_corrections(state: dict, reached: str, ok: bool, failure_class: str | None) -> None:
    """A pending annotation correction is judged by the rung it was meant to
    fix. `verified` when L3 passes; `helped` when the run got past L2 (the
    entry exists and its imports resolve) but L3 failed for a reason that may
    well be the environment's; `rejected` only when the corrected entry itself
    was found missing. Anything else stays pending -- an L1 failure says
    nothing about the entry -- and the verdict closes leftovers as
    `unverified`. Rejected and unverified corrections stay on the record (a
    wrong guess is data) but never reach the patch file."""
    for c in state.get("annotation_corrections") or []:
        if c.get("outcome") != "pending":
            continue
        if ok:
            c["outcome"] = "verified"
        elif failure_class == "ENTRYPOINT_UNKNOWN":
            c["outcome"] = "rejected"
        elif ladder_mod.rung_index(reached) >= ladder_mod.rung_index("L2"):
            c["outcome"] = "helped"


_TESTS_CMD = re.compile(r"^\s*(pytest|py\.test|python3? -m pytest|make\s+(test|check)|R CMD check|"
                        r"Rscript -e ['\"]?(testthat|devtools)::|npm test|julia .*Pkg\.test|tox|nox)\b")


_TEST_RUNNER = re.compile(r"^\s*(pytest|py\.test|python3? -m pytest|tox|nox|make (test|check)|R CMD check|"
                          r"Rscript -e ['\"]?(testthat|devtools)::|julia .*Pkg\.test|npm test|cargo test)\b")


def is_test_runner(command: str) -> bool:
    return bool(_TEST_RUNNER.search(command or ""))


def runner_deps(command: str, pkg_manager: str, ev: dict) -> list[tuple[str, str]]:
    """Packages the entry command itself requires: the test runner it names,
    and for an R test entry the DESCRIPTION's Suggests (that is what tests
    import). Returned as (spec, origin) pairs."""
    out: list[tuple[str, str]] = []
    c = command or ""
    if pkg_manager == "pip":
        if re.search(r"(^|\s)(pytest|py\.test)\b|-m pytest\b", c):
            out.append(("pytest", "entry: pytest runner"))
        if re.search(r"(^|\s)(tox|nox)\b", c):
            out.append((c.split()[0], "entry: runner"))
    if pkg_manager in ("renv", "pkg"):
        if "testthat" in c or "devtools::test" in c or "R CMD check" in c:
            out.append(("testthat", "entry: testthat runner"))
            for s in (ev.get("r") or {}).get("suggests") or []:
                out.append((s, "entry: DESCRIPTION Suggests (test entry)"))
        if "devtools::" in c:
            out.append(("devtools", "entry: devtools runner"))
        if "knitr::purl" in c:
            out.append(("knitr", "entry: vignette runner"))
            for s in (ev.get("r") or {}).get("suggests") or []:
                out.append((s, "entry: DESCRIPTION Suggests (vignette entry)"))
    return out


def resolve_first(spec: EnvSpec, requires_python: str | None, findings: list[dict]) -> EnvSpec:
    """Ask the resolver what a build would otherwise have to discover (see
    resolve.py): move the draft to an interpreter its requirements resolve on,
    add the toolchain when a requirement ships no wheel, and say so when no
    interpreter resolves. pip on a python:* base only; anything else is
    returned untouched."""
    py = _spec_python(spec)
    if spec.pkg_manager != "pip" or not py:
        return spec
    others = [v for v in reversed(classify_mod.py_satisfying(requires_python or "")) if v != py]
    for _ in range(4):
        best, res = resolve_mod.best_python(spec.pkg_specs, [py] + others)
        # A direct requirement with no release at all on the index (covasim
        # lists the stdlib's `distutils`; one attempt per trial, 3 of 3) can
        # not be installed by anyone: the `no_matching_dist` repair, for free.
        gone = re.search(r"there are no versions of (\S+) and you require \1\b", res["problem"] or "")
        if not gone:
            break
        spec.pkg_specs = [s for s in spec.pkg_specs
                          if resolve_mod._key(resolve_mod._NAME.match(s).group(1)) != resolve_mod._key(gone.group(1))]
        findings.append({"code": "requirement_not_on_index", "entry": None, "suggestion": None,
                         "detail": f"{gone.group(1)} has no release on the index and was left out of pkg_specs"})
    if best and best != py:
        spec = patch_mod.apply(spec, "CHANGE_INTERPRETER_VERSION", best).spec
        findings.append({"code": "interpreter_from_resolution", "entry": None, "suggestion": best,
                         "detail": f"the requirements do not resolve cleanly on Python {py}; they do on {best}"})
    # ponytail: "no wheel" is read as "needs a compiler". False for a pure-Python
    # sdist (c302 `bibtexparser`, viva-mgen `unum`): ~200 MB and a minute of
    # build, never an attempt. Listing the sdist's members (.c/.pyx/CMakeLists,
    # no build) would make it exact if image size ever matters.
    if res["needs_build"] and "build-essential" not in spec.apt_packages:
        spec.apt_packages = sorted(set(spec.apt_packages) | {"build-essential"})
        findings.append({"code": "source_build_expected", "entry": None, "suggestion": "build-essential",
                         "detail": "no wheel on the index for this interpreter, so pip will compile: "
                                   + ", ".join(res["needs_build"]) + "; build-essential added"})
    if res["ok"] is False:
        findings.append({"code": "unresolvable_requirements", "entry": None, "suggestion": None,
                         "detail": "the resolver proves these requirements cannot be installed together on any "
                                   "candidate interpreter; fix pkg_specs before the first attempt: " + res["problem"]})
    return spec


def resolution_refusal(before: EnvSpec, after: EnvSpec) -> str | None:
    """Why a spec change must not be built, or None. Only a change that turns
    a resolvable (or unknown) requirement set into a proven-unresolvable one is
    refused: a spec that was already broken may still need this repair."""
    py = _spec_python(after)
    if after.pkg_manager != "pip" or not py or \
            (after.pkg_specs == before.pkg_specs and after.base_image == before.base_image):
        return None
    res = resolve_mod.check(after.pkg_specs, py)
    if res["ok"] is not False:
        return None
    pb = _spec_python(before)
    if before.pkg_manager == "pip" and pb and resolve_mod.check(before.pkg_specs, pb)["ok"] is False:
        return None
    return res["problem"]


def follows_through(last: dict, action: str) -> bool:
    """Is this patch a repair of the regressed spec (keep it) rather than a new
    idea for the best one (roll back)? See the rollback comment in `cmd_patch`."""
    return last.get("reached") == "L0" and action == "ADD_APT_PKG"


def entry_tier(command: str, source: str | None, examples: list[dict] | None = None,
               code_path: str = "/model") -> str:
    """'headline' for the annotation's/README's example, 'tests' for a test
    suite, 'helper' for a maintenance script the agent moved to. Only headline
    is the repo's example; the other two prove the image and nothing more."""
    if not command:
        return "none"
    if _TESTS_CMD.search(command) or is_test_runner(command) or re.search(r"(^|[\s/])tests?/", command):
        return "tests"
    # Only an agent's own choice is second-guessed: the annotation is human-reviewed.
    if source == "agent" and examples_mod.helper_reason(command, examples or [], code_path):
        return "helper"
    return "headline"


def choose_entry(ann: dict, ev: dict, findings: list[dict]) -> tuple[str, str, dict | None]:
    """The command L3 runs, where it came from, and a correction record if the
    annotation's own entry was not usable.

    Order: the annotation's first entry that is a real command with an existing
    script and no placeholders (`annotation`); otherwise the repo's first smoke
    example (`repo_example`), recorded as a correction of the annotation. The
    annotation is human-reviewed, so it wins whenever it is runnable; the point
    is only that `R` and `GUI: open X` do not get to burn the budget.
    """
    bad = {f["entry"] for f in findings if f["code"] in ("not_a_command", "file_missing", "placeholder_args")}
    entries = [e.get("command") or "" for e in (ann.get("entry_points") or [])]
    for cmd in entries:
        if cmd and cmd not in bad:
            return cmd, "annotation", None
    # A test runner (`pytest`, `testthat::test_local()`) proves the environment,
    # not the example (decision 2026-10-07): it is chosen only when the repo
    # documents no script to run. viva-mgen's README has both; `pytest` came
    # first and the run verified on tests only.
    usable = [e for e in (ev.get("examples") or []) if not e.get("placeholders")]
    smokes = [e for e in usable if e["tier"] == "smoke"]
    # "Documents" means the root README or an examples/ layout -- see
    # examples.auto_choosable for what does not qualify and why.
    scripts = [e for e in usable if not is_test_runner(e["command"]) and examples_mod.auto_choosable(e)]
    # Order: a presented smoke script; a presented `full` one (viva-mgen's only
    # documented run is `.../fig2-growth/sims/run.py`, which the name hint tiers
    # as full -- still the example, and L3 has its own budget); the test suite;
    # then whatever is left.
    smoke = (next((e for e in scripts if e["tier"] == "smoke"), None) or (scripts[0] if scripts else None)
             or next((e for e in smokes if is_test_runner(e["command"])), None) or (smokes[0] if smokes else None))
    if smoke:
        return smoke["command"], "repo_example", {
            "field": "entry_points[0].command", "was": entries[0] if entries else None,
            "now": smoke["command"], "evidence": f"repo example ({smoke['source']})",
            "applied_by": "init", "outcome": "pending"}
    return (entries[0] if entries else ""), ("annotation" if entries else "none"), None


def _template(entry: dict) -> str:
    """What the annotator wrote for an entry, blanks and all."""
    return entry.get("command_template") or entry.get("command") or ""


def primary_entry(ann_eps: list[dict], command: str) -> tuple[int | None, dict]:
    """Which annotated entry `command` runs, and the value bound to each of its
    blanks: an entry whose (filled) command is exactly `command` first, else
    the first template `command` instantiates (`examples.bind`), else
    `(None, {})` -- a repo example, a test suite, an unannotated command.
    Exact first, so a generic `python <SCRIPT>` listed early cannot claim a run
    of a later, concrete entry. The verdict carries both, so the registry marks
    that entry verified instead of listing the filled string as a second one."""
    eps = ann_eps or []
    exact = [i for i, e in enumerate(eps) if command and (e.get("command") or "") == command]
    for i in exact + [i for i in range(len(eps)) if i not in exact]:
        b = examples_mod.bind(_template(eps[i]), command or "")
        if b is not None:
            return i, b
    return None, {}


def entry_corrections(ann_eps: list[dict], was: str | None, now: str, evidence: str) -> list[dict]:
    """The proposal a SET_ENTRYPOINT makes against the annotation.

    A run of an annotated template that only fills its blanks proposes the
    values of the blanks that had no default --
    `entry_points[i].arguments[END_TIME].default: null -> 10` -- and nothing
    for a default the agent merely overrode (it was not wrong). Proposing the
    filled string as a new `command` would throw the parameterisation away and
    leave the annotation unrunnable as written. Anything else proposes itself
    as the entry's command, as before."""
    i, binds = primary_entry(ann_eps, now)
    base = {"evidence": evidence, "applied_by": "agent", "outcome": "pending"}
    if i is not None and examples_mod.blanks_only(_template(ann_eps[i]), now):
        e = ann_eps[i]
        return [{"field": f"entry_points[{i}].arguments[{h}].default",
                 "was": a.get("default") if a else None, "now": binds[h], **base}
                for h, a in examples_mod.hole_args(_template(e), e.get("arguments") or [])
                if a is None or a.get("default") in (None, "")]
    return [{"field": f"entry_points[{i or 0}].command", "was": was, "now": now, **base}]


def cmd_init(args, cfg) -> None:
    repo = str(Path(args.repo).resolve())
    # H30: the Job names its repo in MODEL_REPO. When that checkout was missing,
    # the agent ran `init` on a *different* model's directory under the requested
    # model id (voided aks-holdout-6, biosimulators_tellurium) -- a verdict about
    # the wrong code. Judgement cannot be trusted with this; refuse it here.
    want = os.environ.get("MODEL_REPO")
    if want and str(Path(want).resolve()) != repo:
        die(f"--repo {repo} is not this job's MODEL_REPO ({want}); a job builds the repo it was "
            f"launched for and nothing else. If MODEL_REPO is missing, stop and report it.")
    if not Path(repo).is_dir():
        die(f"--repo is not a directory: {repo}")
    if args.model_id and not _MODEL_ID.match(args.model_id):
        die(f"--model-id {args.model_id!r} is not <scheme>:<path> (e.g. mism:model/mbmm, "
            f"bench:mbmm). This is the model's registry id, not the LLM model name.")
    job_id = args.job_id or f"job-{dt.datetime.now():%Y-%m-%d}-{uuid.uuid4().hex[:4]}"
    max_ctx = cfg.getint("budgets", "max_context_bytes")

    # biomodel-annotator writes `metadata-package/` INSIDE the model's own
    # directory, so when no --annotation is given, look there before giving up.
    # Without an annotation there is no entry point, which caps the whole job at
    # L1 -- too expensive a consequence for a forgotten flag.
    ann_path, ann_auto = args.annotation, False
    if not ann_path and (Path(repo) / "metadata-package").is_dir():
        ann_path, ann_auto = str(Path(repo) / "metadata-package"), True
    ev = evidence_mod.scan(repo, max_bytes=max_ctx)
    ann = evidence_mod.read_annotation(ann_path) if ann_path else {}
    choice = baseselect.select(ev, ann)
    try:
        digest = baseselect.resolve_digest(choice.base_image)
    except RuntimeError as exc:
        die(str(exc), code=4)

    spec = draft_spec(ev, ann, choice, digest, builder_id(cfg))
    draft_from_evidence = spec.to_dict()

    # Cross-job memory: if this model verified before, start from that spec.
    # Still a draft -- the ladder climbs from L0 -- but it turns a four-attempt
    # search into one attempt, and makes the result independent of which
    # repair the agent happens to pick first. `--no-memory` disables it.
    spec_source, recalled = "evidence", None
    if not getattr(args, "no_memory", False) and os.environ.get("ENVBUILD_NO_MEMORY") != "1":
        recalled = memory_mod.recall(cfg.get("paths", "outputs"), args.model_id or f"local:{Path(repo).name}")
    if recalled:
        try:
            mspec = EnvSpec.from_dict(recalled["spec"])
            mspec.builder_version = builder_id(cfg)
            spec, spec_source = mspec, "memory"
        except Exception as exc:                       # a stale schema is not a reason to fail init
            recalled = {"error": f"unreadable memory entry: {exc}"}

    # The annotation's entry points, judged against what the repo itself ships.
    # Findings are deterministic and cost nothing; an unusable entry is replaced
    # by the repo's own smoke example and the replacement is recorded as a
    # correction *proposal* -- the annotation file is never edited.
    findings = examples_mod.check_annotation(repo, ann, ev.get("examples") or [])
    for d in getattr(draft_spec, "dropped_deps", None) or []:
        tool = classify_mod.UNSUPPORTED_TOOLS.match(str(d))
        findings.append({"code": "unsupported_tool_dependency" if tool else "not_a_package_spec",
                         "entry": str(d), "suggestion": None,
                         "detail": ("names a toolchain no Phase 0 base provides; if the model needs it, "
                                    "the honest verdict is escalated (UNSUPPORTED_TOOLCHAIN)" if tool
                                    else "not a package spec (or, from `system`, not a Debian package name); dropped from the draft")})
    if getattr(draft_spec, "lock_pins", None):
        findings.append({"code": "lockfile_honoured", "entry": (ev.get("lockfile") or {}).get("file"),
                         "suggestion": None,
                         "detail": f"{len(draft_spec.lock_pins)} declared dependencies pinned to the repo's "
                                   f"lockfile: " + ", ".join(n for _, n in draft_spec.lock_pins[:8])})
    if getattr(draft_spec, "vcs_installed", None):
        findings.append({"code": "vcs_dependency_installed", "entry": None, "suggestion": None,
                         "detail": "git-sourced dependencies rendered as pinned direct references: "
                                   + ", ".join(f"{k} <- {v}" for k, v in list(draft_spec.vcs_installed.items())[:6])
                                   + ("; UNPINNED (no sha in any lockfile; build not reproducible): "
                                      + ", ".join(draft_spec.vcs_unpinned) if draft_spec.vcs_unpinned else "")})
    left = {k: v for k, v in (getattr(draft_spec, "vcs_deps", None) or {}).items() if k not in (getattr(draft_spec, "vcs_installed", None) or {})}
    if left:
        findings.append({"code": "vcs_dependency", "entry": None, "suggestion": None,
                         "detail": "declared from a path/workspace/url source, not the package index; this revision "
                                   "cannot install it -- expect UNKNOWN_DISTRIBUTION at L0 and escalate: "
                                   + ", ".join(f"{k} <- {v}" for k, v in list(left.items())[:6])})
    skipped = (ev.get("python") or {}).get("optional_groups_skipped") or {}
    if skipped:
        findings.append({"code": "optional_groups_skipped", "entry": None, "suggestion": None,
                         "detail": "heavy/alternative-backend extras left out of the draft; ADD_PKG from them only "
                                   "when L2/L3 asks (a git-sourced name is installed from its declared source): " + "; ".join(f"[{g}] {', '.join(v[:6])}" for g, v in skipped.items())})
    if getattr(draft_spec, "undeclared", None):
        findings.append({"code": "undeclared_imports", "entry": None, "suggestion": None,
                         "detail": "the package imports modules no dependency list or lockfile declares; "
                                   "added to pkg_specs unpinned: "
                                   + ", ".join(f"{m} ({d})" for m, d in draft_spec.undeclared)})
    command, entry_source, correction = choose_entry(ann, ev, findings)
    corrections = [correction] if correction else []
    if not command and recalled and recalled.get("command"):
        command, entry_source = recalled["command"], "memory"
    entry = ladder_mod.entry_from_command(command)
    # The runner the entry needs is a dependency nobody declares: `pytest`
    # (installed mode baked `ENTRYPOINT ["pytest"]` into an image with no
    # pytest -> StartError 128, c302), `testthat` (epidemics and epimodel each
    # spent an attempt on `ADD_PKG testthat`). For an R test entry the
    # DESCRIPTION's Suggests are what the tests import; add them too.
    for dep, origin in runner_deps(command, spec.pkg_manager, ev):
        if dep not in spec.pkg_specs and dep not in draft_spec.pkg_origin:
            spec.pkg_specs = list(spec.pkg_specs) + [dep]
            draft_spec.pkg_origin[re.sub(r"[-_.]+", "-", dep).lower()] = origin
            findings.append({"code": "runner_dependency_added", "entry": command, "suggestion": dep,
                             "detail": f"{dep} added to pkg_specs: {origin}"})
    if spec_source == "evidence":
        spec = resolve_first(spec, (ev.get("python") or {}).get("requires_python"), findings)
        if not spec.base_digest:
            try:
                spec.base_digest = digest = baseselect.resolve_digest(spec.base_image)
            except RuntimeError as exc:
                die(str(exc), code=4)
    # A script that opens files relative to its own directory needs that
    # directory as workdir. Derivable here, so derive it here -- circadian-clock
    # spent four jobs rediscovering this at L3.
    wd = examples_mod.derive_workdir(repo, entry.get("value") if entry.get("kind") == "file" else None)
    if wd and spec.mount.workdir == spec.mount.code_path:
        spec.mount = dataclasses.replace(spec.mount, workdir=f"{spec.mount.code_path}/{wd}")
        corrections.append({"field": "mount.workdir", "was": spec.mount.code_path,
                            "now": spec.mount.workdir, "evidence": f"{entry['value']} opens files relative to {wd}/",
                            "applied_by": "init", "outcome": "pending"})

    state = {
        "job_id": job_id,
        "model_id": args.model_id or f"local:{Path(repo).name}",
        "repo": repo,
        "annotation_path": ann_path,
        "annotation": ann,
        "code_revision": git_rev(repo),
        "started_at": time.time(),
        "attempt": 0,
        "spec": spec.to_dict(),
        "spec_source": spec_source,
        "memory": ({"job_id": recalled.get("job_id"), "run_id": recalled.get("run_id"),
                    "code_revision": recalled.get("code_revision"),
                    "same_revision": recalled.get("code_revision") == git_rev(repo),
                    "charged_attempts_then": recalled.get("charged_attempts")}
                   if recalled and "spec" in recalled else recalled),
        "draft_from_evidence": draft_from_evidence,
        "entry": entry,
        "command": command,
        "entrypoint_source": entry_source,
        "entrypoint_changes": 0,
        "annotation_findings": findings,
        "annotation_corrections": corrections,
        # Only assert "wrote files" when the model record says where it writes.
        "expect_outputs": bool((ann.get("entry_points") or [{}])[0]
                              .get("default_output_location")),
        "best": {"rung": None, "spec": None, "image_ref": None, "image_digest": None},
        "forbidden": [],
        "patched_since_attempt": True,       # the draft counts as the first spec
        "closed": False,
        "local_modules": ev.get("local_modules") or [],
        "pkg_origin": getattr(draft_spec, "pkg_origin", {}),
        # every non-index source the repo declares, installed or not: `patch`
        # reads it so a later ADD_PKG of one of these names uses that source
        "vcs_deps": getattr(draft_spec, "vcs_deps", {}),
        "source_tops": ev.get("source_tops") or [],
        "examples": ev.get("examples") or [],
        # The project's own interpreter constraint, for CHANGE_INTERPRETER_VERSION.
        "requires_python": (ev.get("python") or {}).get("requires_python"),
    }
    d = job_dir(cfg, job_id)
    d.mkdir(parents=True, exist_ok=True)
    (d / "evidence.json").write_text(json.dumps(ev, indent=2))
    save_state(cfg, state)

    emit({
        "ok": True, "job_id": job_id, "model_id": state["model_id"],
        "code_revision": state["code_revision"],
        "evidence_file": str(d / "evidence.json"),
        "annotation_path": ann_path,
        "annotation_autodetected": ann_auto,
        "evidence_summary": {
            "languages": ev["languages"], "markers": sorted(ev["markers"]),
            "declared_deps": (ev.get("python", {}).get("declared_deps") or [])[:40],
            "system_hints": ev["system_hints"]["apt"],
            "local_modules": ev["local_modules"],
            "entrypoint_candidates": ev["entrypoint_candidates"],
            "ci_files": [c["file"] for c in ev["ci"]],
            "compiled": ev["compiled"], "oversize": ev["oversize"],
        },
        "base_choice": {"base_image": choice.base_image, "pkg_manager": choice.pkg_manager,
                        "install_mode": choice.install_mode, "reason": choice.reason,
                        "base_digest": digest},
        "annotation": ann,
        "entry": entry,
        "command": command,
        "entrypoint_source": entry_source,
        # What the repo says to run, and how the annotation compares. If the
        # annotation's entry was unusable the command above is already the
        # repo's smoke example; `annotation_corrections` says so.
        "examples": (ev.get("examples") or [])[:12],
        "annotation_findings": findings,
        "annotation_corrections": corrections,
        "draft_spec": spec.to_dict(),
        "spec_source": spec_source,
        "memory": state["memory"],
        "draft_from_evidence": draft_from_evidence if spec_source == "memory" else None,
        "memory_note": (None if spec_source != "memory" else
                        f"This spec verified for this model in job {state['memory']['job_id']} "
                        f"({state['memory']['charged_attempts_then']} attempts then). Run `envbuild attempt` as-is first. "
                        "If it fails, patch from there; `envbuild spec --set-spec` with `draft_from_evidence` resets to the evidence draft."),
        "warning": (None if command else
                    "No runnable entry point in the annotation or the repo: this job cannot "
                    "pass L2. Supply --annotation, or expect ENTRYPOINT_UNKNOWN."),
        "next": ("Review the draft against specs/synthesis.md. Write the final spec "
                 f"with `envbuild spec --job-id {job_id} --set-spec FILE`, "
                 "then `envbuild attempt`."),
    })


def cmd_spec(args, cfg) -> None:
    state = load_state(cfg, args.job_id)
    data = json.loads(Path(args.set_spec).read_text(encoding="utf-8"))
    spec = EnvSpec.from_dict(data)
    if not spec.base_digest:
        try:
            spec.base_digest = baseselect.resolve_digest(spec.base_image)
        except RuntimeError as exc:
            die(str(exc), code=4)
    spec.builder_version = builder_id(cfg)
    why = resolution_refusal(EnvSpec.from_dict(state["spec"]), spec)
    if why:
        die(f"spec refused, nothing was changed: its requirements cannot be resolved. {why}", code=3)
    old = render(EnvSpec.from_dict(state["spec"])).text
    state["spec"] = spec.to_dict()
    state["patched_since_attempt"] = True
    save_state(cfg, state)
    emit({"ok": True, "job_id": state["job_id"], "envspec_hash": spec.hash(),
          "diff": _diff(old, render(spec).text), "dockerfile": render(spec).text})


# ---------------------------------------------------------------- attempt
def _diff(old: str, new: str) -> str:
    return "".join(difflib.unified_diff(old.splitlines(True), new.splitlines(True),
                                        "before", "after"))


def charged_attempts(state) -> int:
    """Attempts that count against the budget: infra-failed ones do not."""
    return state["attempt"] - int(state.get("infra_retries") or 0)


def budget_elapsed(state) -> float:
    """Wall clock spent SEARCHING: net of time lost to the substrate and of time
    the model's own example spent running at L3. spatio-flux's reproduction
    runs ~13 min; two L3 attempts consumed the 20-min budget before the agent
    could apply the one-line repair the classifier had already named. L3 is
    bounded separately by `l3_timeout_s`."""
    return (time.time() - state["started_at"]
            - float(state.get("infra_seconds") or 0.0)
            - float(state.get("l3_seconds") or 0.0)
            # verdict-time runs of the other entries: not search either
            - float(state.get("entry_check_seconds") or 0.0))


def l3_timeout_s(cfg, state) -> int:
    """How long the example may run. L1/L2 are probes and share
    `verify_timeout_s`; L3 executes the model's own example, which the
    annotation may size (`entry_points[].expected_runtime_s`, honoured up to
    `l3_timeout_max_s`) and otherwise gets `l3_timeout_s`. A fixed three-minute
    L3 made TIMEOUT the modal verdict for simulation models."""
    ann_eps = (state.get("annotation") or {}).get("entry_points") or []
    declared = next((e.get("expected_runtime_s") for e in ann_eps
                     if e.get("command") == state.get("command") and e.get("expected_runtime_s")), None)
    default = cfg.getint("budgets", "l3_timeout_s")
    mx = cfg.getint("budgets", "l3_timeout_max_s")
    override = (state.get("spec") or {}).get("l3_timeout_s")
    if override:
        return min(int(override), mx)
    if not declared:
        return default
    return min(int(float(declared) * 1.5) + 60, mx)


def build_timeout_s(cfg, spec) -> int:
    """The build budget, per package manager. `build_timeout_s` is the pip
    figure; R (CRAN from source when no binary exists) and conda (solver) get
    `build_timeout_<manager>_s` when set, else a multiplier. Hold-out passes
    1-5 recorded five R builds as TIMEOUT at the pip budget."""
    base = cfg.getint("budgets", "build_timeout_s")
    key = f"build_timeout_{spec.pkg_manager}_s"
    if cfg.has_option("budgets", key):
        return cfg.getint("budgets", key)
    return base * {"renv": 3, "pkg": 3, "conda": 2, "mamba": 2}.get(spec.pkg_manager, 1)


def attempt_deadline_s(cfg, spec=None) -> int:
    """Ceiling for one attempt end to end: the build pod, two probe pods, the
    L3 run at its maximum, and slack for scheduling, log fetch and registry
    reads. The pods' own `activeDeadlineSeconds` bound the containers; this
    bounds the *driver's* view of the attempt, so a 36 000 s row (seen once,
    under the old local backend) is recorded as TIMEOUT rather than as whatever
    the log said."""
    return ((build_timeout_s(cfg, spec) if spec is not None else cfg.getint("budgets", "build_timeout_s"))
            + 2 * cfg.getint("budgets", "verify_timeout_s")
            + cfg.getint("budgets", "l3_timeout_max_s") + 180)


def _budget_check(cfg, state) -> str | None:
    if state.get("closed"):
        return "job already closed; start a new one"
    if charged_attempts(state) >= cfg.getint("budgets", "max_attempts"):
        return f"attempt budget exhausted ({charged_attempts(state)} attempts)"
    elapsed = budget_elapsed(state)
    if elapsed > cfg.getfloat("budgets", "wall_clock_s"):
        return f"wall-clock budget exhausted ({elapsed:.0f}s)"
    return None


def _finish_budget(cfg, state, reason: str) -> None:
    """Budget exhaustion is an exit path, so it writes a verdict like any other."""
    _write_verdict(cfg, state, "budget_exhausted", reason)
    die(reason, code=5, job_id=state["job_id"], verdict="budget_exhausted")


def _live_unavailable(cfg, state, exc: Exception) -> None:
    """The scratch container is a convenience. Losing it must not close the
    job the way a failed build substrate does: the clean path still works."""
    save_state(cfg, state)
    die(f"the live container is unavailable ({exc}). Nothing was charged. Continue with "
        f"`envbuild attempt --job-id {state['job_id']}` (a clean build), or retry --live once.", code=3)


def classify_failure(state: dict, spec: EnvSpec, stderr: str, rung: str,
                     exit_code: int | None, l3_timeout: int | None = None):
    """One classifier call with the job's context, shared by `attempt` and the
    verdict-time entry checks so a failure class means the same in both."""
    return classify_mod.classify(stderr, rung=rung,
                                 local_modules=state.get("local_modules") or (),
                                 exit_code=exit_code, mount=spec.mount.to_dict(),
                                 install_mode=spec.install_mode,
                                 requires_python=state.get("requires_python"),
                                 pkg_origin=state.get("pkg_origin") or {},
                                 source_tops=state.get("source_tops") or (),
                                 python_version=(re.search(r":(\d+\.\d+)", spec.base_image)
                                                 or [None, None])[1],
                                 l3_timeout_s=l3_timeout)


def cmd_attempt(args, cfg) -> None:
    state = load_state(cfg, args.job_id)
    blocked = _budget_check(cfg, state)
    if blocked:
        _finish_budget(cfg, state, blocked)

    try:
        preflight(cfg, state)
    except InfraError as exc:
        _die_infra(cfg, state, exc)

    spec = EnvSpec.from_dict(state["spec"])
    # --live: the same build-and-climb, against the job's scratch container
    # (live.py). It is a rehearsal: not an attempt, not charged, no image, and
    # never the basis of a verdict. Only its wall clock is spent.
    live = bool(getattr(args, "live", False))
    if live:
        max_live = cfg.getint("budgets", "max_live_rounds", fallback=20)
        if int(state.get("live_rounds") or 0) >= max_live:
            die(f"live rounds exhausted ({max_live}). Run `envbuild attempt --job-id "
                f"{state['job_id']}` on the spec as it stands, or close the job.", code=3)
        state["live_rounds"] = int(state.get("live_rounds") or 0) + 1
        builder = verifier = make_live(cfg, state).climb_with(spec)
    else:
        state["attempt"] += 1
        builder, verifier = make_builder(cfg, state), make_verifier(cfg, state)
    attempt_no = state["attempt"]
    started = time.time()

    # ---- L0 -----------------------------------------------------------
    # The build context is a path, not a tar: the build pod mounts the same
    # models claim this process reads, so there is nothing to ship.
    try:
        build = builder.build(spec, state["repo"], build_timeout_s(cfg, spec))
    except InfraError as exc:
        if live:
            _live_unavailable(cfg, state, exc)
        state["attempt"] -= 1                 # the attempt never happened
        _die_infra(cfg, state, exc)
    (job_dir(cfg, state["job_id"]) / (f"Dockerfile.live{state['live_rounds']}" if live
                                      else f"Dockerfile.a{attempt_no}")).write_text(build.dockerfile)

    lad = ladder_mod.LadderResult(reached="L0" if build.ok else "L0")
    rung_failed, stderr, exit_code = "L0", build.stderr, None
    outputs: list[str] = []

    if build.ok:
        # ---- L1-L3 ------------------------------------------------------
        try:
            # Read off the registry manifest, so the size ceiling is checked
            # against a real number before anything executes.
            build.image_bytes = verifier.image_size(build.image_ref)
            if build.image_bytes and build.image_bytes > cfg.getint("budgets", "max_image_bytes"):
                _finish_budget(cfg, state,
                               f"image size {build.image_bytes} exceeds max_image_bytes")
            lad = ladder_mod.climb(verifier, build.image_ref, verifier.code_ref, spec,
                                   state["entry"], state["command"],
                                   cfg.getint("budgets", "verify_timeout_s"),
                                   start=args.start,
                                   expect_outputs=bool(state.get("expect_outputs")),
                                   l3_timeout_s=l3_timeout_s(cfg, state))
        except InfraError as exc:
            # This is what turned a working L0 into an `UNKNOWN` corpus row: the
            # substrate was unreachable, which says nothing about the model.
            if live:
                _live_unavailable(cfg, state, exc)
            state["attempt"] -= 1
            _die_infra(cfg, state, exc)
        except (RuntimeError, ValueError) as exc:
            lad = ladder_mod.LadderResult(reached="L0", failed_at="L1",
                                          stderr=f"verifier error: {exc}", exit_code=1)
        rung_failed = lad.failed_at or lad.reached
        stderr, exit_code, outputs = lad.stderr, lad.exit_code, lad.outputs

    reached = lad.reached if build.ok else "L0"
    ok = build.ok and lad.failed_at is None
    duration = time.time() - started

    # ---- classify ------------------------------------------------------
    cls = None
    if not ok:
        cls = classify_failure(state, spec, stderr, rung_failed, exit_code,
                               (lad.notes or {}).get("l3_timeout_s") if build.ok else None)
        if (not build.ok and duration >= build_timeout_s(cfg, spec) - 5
                and cls.failure_class == "UNKNOWN"):
            # A Kaniko pod killed at activeDeadlineSeconds leaves no deadline
            # text in its log (hold-out: epimodel, 602 s and 601 s, both
            # recorded UNKNOWN). The duration says what the log cannot.
            cls = classify_mod.Classification("TIMEOUT", classified_by="rule", rule="build_deadline",
                                              evidence=f"build ran {duration:.0f}s >= build_timeout_s "
                                                       f"{cfg.getint('budgets', 'build_timeout_s')}s; "
                                                       f"the image did not finish compiling")
            cls.routes_to = classify_mod.ROUTING["TIMEOUT"]
        if duration > attempt_deadline_s(cfg, spec) and cls.failure_class in ("UNKNOWN", "INFRA_UNAVAILABLE"):
            # The attempt outlived every deadline it was given. Whatever the log
            # says, the row must say TIMEOUT.
            cls = classify_mod.Classification("TIMEOUT", classified_by="rule", rule="attempt_deadline",
                                              evidence=f"attempt ran {duration:.0f}s > "
                                                       f"{attempt_deadline_s(cfg, spec)}s")
            cls.routes_to = classify_mod.ROUTING["TIMEOUT"]
    infra = bool(cls and cls.routes_to == "infra")

    # ---- lockfile -------------------------------------------------------
    # What the image actually contains, read by the L1 probe from inside it.
    # The spec pins the base; this pins everything above it, and it is what a
    # `verified` verdict refers to.
    lock = (lad.notes or {}).get("lockfile") if build.ok and not live else None
    if lock:
        (job_dir(cfg, state["job_id"]) / f"lockfile.a{attempt_no}.txt").write_text(
            f"# {lock['format']} {lock['sha256']}\n" + "\n".join(lock["entries"]) + "\n")

    row = {
        "model_id": state["model_id"], "job_id": state["job_id"], "attempt": attempt_no,
        "install_mode": spec.install_mode, "base_image": spec.base_image,
        "base_digest": spec.base_digest, "builder_version": spec.builder_version,
        "envspec_hash": spec.hash(),
        "ladder_reached": reached,
        "failed_step_index": build.failed_step_index,
        "failed_step_kind": build.failed_step_kind,
        "failed_step_field": build.failed_step_field,
        "error_signature": normalize.signature(stderr) if not ok else None,
        # Decoded before truncation: the tail of the *readable* log, not of a
        # progress stream with the error base64-encoded somewhere in the middle.
        "error_raw": logs_mod.tail(stderr, 8000) if not ok else "",
        "failure_class": cls.failure_class if cls else None,
        "classified_by": cls.classified_by if cls else None,
        "classifier_rule": cls.rule if cls else None,
        "action_taken": None,                    # filled by the next `patch`
        "next_ladder": "L0" if not ok else "L4",
        "duration_s": round(duration, 2),
        "image_bytes": build.image_bytes,
        "cache_hits": build.cache_hits,
        "vertices_total": build.vertices_total,
        "tokens": 0,                             # the agent does the LLM work, not this process
        "code_revision": state["code_revision"],
        "image_digest": build.image_digest,
        "outputs_written": outputs,
        "failed_rung": None if ok else rung_failed,
        "lockfile_sha256": lock["sha256"] if lock else None,
        "lockfile_format": lock["format"] if lock else None,
        # What L3 actually ran and where it came from -- `annotation`,
        # `repo_example` (the annotation's entry was unusable), or `agent`
        # (SET_ENTRYPOINT). Success is defined against the repo's example, so
        # this is what a verified verdict refers to.
        "entrypoint_used": state.get("command") or None,
        "entrypoint_source": state.get("entrypoint_source"),
        # "memory" on attempt 1 means the spec came from a prior verified job for
        # this model; the scorer separates verified-from-memory from verified-by-search.
        "spec_source": state.get("spec_source", "evidence") if attempt_no == 1 else "search",
        "l3_timeout_s": (lad.notes or {}).get("l3_timeout_s") if build.ok else None,
        # Which L3 was proved (wrote outputs / stdout only / `weak: usage banner`).
        "l3_claim": (lad.notes or {}).get("l3_claim") if build.ok else None,
        # False when the substrate failed: the row is kept (the corpus should
        # show how often infra fails) but it does not count against the budget
        # and is not a model failure. Filter on it before reading histograms.
        "charged": not infra,
        "run": run_provenance(cfg),
    }
    if live:
        # Kept beside the job, out of attempts.jsonl: that corpus is one row
        # per image build, and every reader of it (score, reclassify, memory)
        # counts rows as builds.
        with (job_dir(cfg, state["job_id"]) / "live.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({**row, "live_round": state["live_rounds"],
                                 "steps_run": build.vertices_total, "steps_reused": build.cache_hits}) + "\n")
    else:
        record.append_attempt(cfg.get("paths", "outputs"), row)

    if build.ok and (lad.notes or {}).get("l3_seconds"):
        state["l3_seconds"] = float(state.get("l3_seconds") or 0.0) + float(lad.notes["l3_seconds"])
        if ok and spec.l3_timeout_s and not live:
            # The example needed more than the smoke budget and then passed:
            # the annotation should say how long it runs. Measured, not guessed.
            observed = int(lad.notes["l3_seconds"])
            state.setdefault("annotation_corrections", []).append({
                "field": "entry_points[0].expected_runtime_s", "was": None, "now": observed,
                "evidence": f"L3 killed at {cfg.getint('budgets', 'l3_timeout_s')} s; passed in {observed} s "
                            f"with l3_timeout_s={spec.l3_timeout_s}",
                "applied_by": "patch", "outcome": "verified"})

    # ---- infra plane -----------------------------------------------------
    # (A live round that hits the substrate is simply re-run: it was never
    # charged, so there is no retry budget to keep.)
    if infra and not live:
        state["infra_retries"] = int(state.get("infra_retries") or 0) + 1
        state["infra_seconds"] = float(state.get("infra_seconds") or 0.0) + duration
        state["last"] = {"attempt": attempt_no, "reached": reached, "ok": False,
                         "failure_class": cls.failure_class, "failed_rung": rung_failed,
                         "image_ref": None, "image_digest": None, "infra": True}
        # A retry re-runs the SAME spec: nothing about it is implicated.
        state["patched_since_attempt"] = True
        save_state(cfg, state)
        retries_left = cfg.getint("budgets", "max_infra_retries") - state["infra_retries"]
        if retries_left < 0:
            _write_verdict(cfg, state, "error",
                           f"infrastructure unavailable after {state['infra_retries']} retries: "
                           f"{cls.evidence[:200]}")
            die("infrastructure unavailable; job closed with an error verdict", code=4,
                job_id=state["job_id"], verdict="error", classification=cls.to_dict())
        emit({
            "ok": False, "job_id": state["job_id"], "attempt": attempt_no,
            "ladder_reached": reached, "failed_rung": rung_failed,
            "classification": cls.to_dict(), "charged": False,
            "infra_retries_left": retries_left,
            "stderr_tail": logs_mod.tail(stderr, 2000),
            "next": ("The SUBSTRATE failed (network, registry, package index, scheduling) -- "
                     "not the spec. This attempt was not charged. Do NOT patch: no EnvSpec "
                     "field is implicated. Wait a moment and re-run "
                     f"`envbuild attempt --job-id {state['job_id']}` with the same spec."),
        })
        sys.exit(3)

    # ---- best-so-far ----------------------------------------------------
    # A live round has no image, so it can never be the best: `best` is what
    # the verdict reports and what a rollback restores.
    best = state["best"]
    if not live and ladder_mod.rung_index(reached) > ladder_mod.rung_index(best.get("rung") or ""):
        state["best"] = {"rung": reached, "spec": spec.to_dict(),
                         "image_ref": build.image_ref, "image_digest": build.image_digest,
                         "lockfile_sha256": lock["sha256"] if lock else None}
    state["last"] = {"attempt": attempt_no, "reached": reached, "ok": ok,
                     "failure_class": cls.failure_class if cls else None,
                     "failed_rung": None if ok else rung_failed,
                     "image_ref": build.image_ref, "image_digest": build.image_digest, "live": live,
                     "l3_claim": row["l3_claim"]}
    state["patched_since_attempt"] = False
    if not live:
        resolve_corrections(state, reached, ok, cls.failure_class if cls else None)
    save_state(cfg, state)

    out = {
        "ok": ok, "job_id": state["job_id"], "attempt": attempt_no,
        "ladder_reached": reached, "failed_rung": row["failed_rung"],
        "failed_step": {"index": build.failed_step_index, "kind": build.failed_step_kind,
                        "field": build.failed_step_field},
        "image_ref": build.image_ref, "image_digest": build.image_digest,
        "image_bytes": build.image_bytes, "cache_hits": build.cache_hits,
        "vertices_total": build.vertices_total,
        "duration_s": row["duration_s"], "outputs_written": outputs,
        "error_signature": row["error_signature"],
        "stderr_tail": logs_mod.tail(stderr, 4000),
        # from the whole log, not the tail: the cause is often far above it
        "error_lines": [] if ok else logs_mod.key_lines(stderr),
        "lockfile": {"format": lock["format"], "sha256": lock["sha256"],
                     "entries": len(lock["entries"]),
                     "file": str(job_dir(cfg, state["job_id"]) / f"lockfile.a{attempt_no}.txt")}
                    if lock else None,
        "attempts_left": cfg.getint("budgets", "max_attempts") - charged_attempts(state),
        "seconds_left": round(cfg.getfloat("budgets", "wall_clock_s") - budget_elapsed(state)),
    }
    if live:
        out.update({"live": True, "live_round": state["live_rounds"], "charged": False,
                    "steps_run": build.vertices_total, "steps_reused": build.cache_hits,
                    "live_rounds_left": max_live - state["live_rounds"]})
    if ok:
        out["l3_claim"] = row["l3_claim"]
        out["next"] = attempt_next(state["job_id"], live, row["l3_claim"])
    else:
        out["classification"] = cls.to_dict()
        out["forbidden"] = state["forbidden"]
        if cls.routes_to == "retry" and cls.action:
            out["suggested_action"] = {"type": cls.action, "arg": cls.arg}
            out["next"] = ("Rule matched. Apply it with `envbuild patch --job-id "
                           f"{state['job_id']} --action {cls.action}"
                           + (f" --arg '{cls.arg}'" if cls.arg else "") + "`.")
        elif cls.routes_to == "retry":
            out["next"] = ("Rule matched the class but not an argument. Read "
                           "specs/repair.md and choose one typed action.")
        elif cls.routes_to == "infra":
            out["next"] = "The substrate failed, not the spec. Re-run the same command."
        elif cls.routes_to == "llm":
            out["next"] = ("No rule matched -- classify per specs/failure_taxonomy.md and "
                           "repair per specs/repair.md, then `envbuild patch ... "
                           "--classified-by llm --failure-class CLASS`. "
                           "Every LLM fallback is a candidate rule for classify.py.")
        else:
            out["next"] = (f"Class {cls.failure_class} routes to '{cls.routes_to}'. "
                           f"Close with `envbuild verdict --job-id {state['job_id']} "
                           f"--status {'escalated' if cls.routes_to == 'dead-letter' else 'failed'}"
                           f" --reason ...`.")
    emit(out)
    sys.exit(0 if ok else 1)


# ---------------------------------------------------------------- patch
def cmd_patch(args, cfg) -> None:
    state = load_state(cfg, args.job_id)
    if state.get("closed"):
        die("job already closed")
    if state.get("patched_since_attempt"):
        # One action per attempt. A second patch is a discarded action, logged.
        die("spec already patched since the last attempt -- one action per attempt. "
            "Run `envbuild attempt` first.", code=3,
            discarded={"action": args.action, "arg": args.arg})

    last = state.get("last") or {}
    if last.get("infra"):
        # Nothing about the spec is implicated by a substrate failure. The first
        # corpus run spent 26 typed repairs on DNS outages.
        die("the last attempt failed in the SUBSTRATE (INFRA_UNAVAILABLE), not in the spec. "
            "There is nothing to patch; re-run `envbuild attempt` with the same spec.",
            code=3, discarded={"action": args.action, "arg": args.arg})
    if args.action == "ADD_PRE_INSTALL_CMD":
        bad = patch_mod.forbidden_pre_install(args.arg or "")
        if bad:
            die(f"ADD_PRE_INSTALL_CMD refused: {bad}. Free shell is for environment "
                f"preparation, not for making a probe pass. Fix the cause with a typed "
                f"action, or close the job honestly.", code=3,
                discarded={"action": args.action, "arg": args.arg})
    if args.action == "SET_ENTRYPOINT":
        # The builder may correct the annotation's entry point, but only to
        # something the repo demonstrably contains, at most twice per job, and
        # every change is recorded as a proposal against the annotation. After
        # two, the honest answer is ENTRYPOINT_UNKNOWN -> submitter, with the
        # findings attached.
        ann_eps = (state.get("annotation") or {}).get("entry_points") or []
        why = examples_mod.grounded(state["repo"], args.arg or "", state.get("examples") or [],
                                    code_path=state["spec"]["mount"]["code_path"],
                                    annotated=[e.get("command_template") or e.get("command") or "" for e in ann_eps])
        if why:
            die(f"SET_ENTRYPOINT refused: {why}", code=3,
                examples=[e["command"] for e in (state.get("examples") or [])[:10]],
                discarded={"action": args.action, "arg": args.arg})
        # Refused, not merely down-tiered: a `verified` verdict on a linter is
        # a false claim however it is labelled, and the attempt it would spend
        # is better left for an honest close.
        why = examples_mod.helper_reason(args.arg or "", state.get("examples") or [],
                                         state["spec"]["mount"]["code_path"])
        if why:
            die(f"SET_ENTRYPOINT refused: {why}. A script that exits 0 without running the "
                f"model verifies nothing. Repair the documented example, pick another "
                f"documented example, or close the job with what blocks it.", code=3,
                examples=[e["command"] for e in (state.get("examples") or [])[:10]],
                discarded={"action": args.action, "arg": args.arg})
        if int(state.get("entrypoint_changes") or 0) >= 2:
            die("SET_ENTRYPOINT refused: two entry-point changes already made in this job. "
                "Close with --status failed (ENTRYPOINT_UNKNOWN); the findings and the "
                "tried entries go back to the submitter.", code=3,
                discarded={"action": args.action, "arg": args.arg})
    failure_class = args.failure_class or last.get("failure_class") or "UNKNOWN"
    triple = [failure_class, args.action, args.arg or ""]
    if triple in state["forbidden"]:
        die(f"already tried {triple} in this job -- pick a different action", code=3,
            forbidden=state["forbidden"])

    spec = EnvSpec.from_dict(state["spec"])
    rollback = None
    best = state.get("best") or {}
    # Retain best-so-far: a repair that lowered the rung is discarded, and the
    # action that lowered it is forbidden, so the loop cannot re-walk it.
    #
    # Except when the build itself broke and this repair is a system package:
    # an apt package can only supply what that build lacked, so it is a repair
    # OF the regressed spec and means nothing on the best one. Rolling back
    # there re-opens the failure the discarded action fixed and leaves that
    # action forbidden -- viva-membrane-actin, aks-noise-8, 3 of 3 trials:
    # ADD_PKG pbg_mem3dg (L2) -> no C++ compiler (L0) -> rollback + g++ ->
    # pbg_mem3dg missing again, nothing left to try.
    if best.get("spec") and not last.get("live") and not follows_through(last, args.action) and ladder_mod.rung_index(last.get("reached") or "") \
            < ladder_mod.rung_index(best.get("rung") or ""):
        spec = EnvSpec.from_dict(best["spec"])
        rollback = f"regressed to {last.get('reached')}; rolled back to best {best['rung']}"

    try:
        arg = args.arg or ""
        pin = re.fullmatch(r"\s*([A-Za-z0-9][\w.\-]*)(?:\[[^\]]*\])?==([\w.+!\-]+)\s*", arg)
        if args.action in ("PIN_PKG", "ADD_PKG") and pin and spec.pkg_manager == "pip" and _spec_python(spec):
            # A pin the index does not have costs a whole build to find out
            # (viva-amici `amici==1.6.2`, viva-simbio `process-bigraph==0.0.66`).
            # Refused here, uncharged, with what the index does have. Unknown
            # index (offline, private package) -> no opinion.
            have = index_versions(pin.group(1))
            mine = have.get(_spec_python(spec)) or []
            if have and pin.group(2) not in mine:
                die(f"{args.action} refused: {pin.group(1)}=={pin.group(2)} is not on the index for Python "
                    f"{_spec_python(spec)}. Nothing was changed and no attempt was charged.", code=3,
                    available_for_this_python=mine[-12:],
                    newest_by_python={p: vs[-1] for p, vs in have.items()},
                    discarded={"action": args.action, "arg": args.arg})
        if args.action == "ADD_PKG":
            arg = declared_source_arg(arg, state.get("vcs_deps") or {})
        result = patch_mod.apply(spec, args.action, arg)
    except patch_mod.PatchError as exc:
        die(str(exc), code=3)

    # The general form of the pin refusal above: a repair that makes the
    # requirements provably unresolvable is not worth a build to find out.
    why = resolution_refusal(spec, result.spec)
    if why:
        die(f"{args.action} refused: with it the requirements cannot be resolved. Nothing was "
            f"changed and no attempt was charged. {why}", code=3,
            discarded={"action": args.action, "arg": args.arg})
    if result.needs_digest:
        try:
            result.spec.base_digest = baseselect.resolve_digest(result.spec.base_image)
        except RuntimeError as exc:
            die(str(exc), code=4)

    old_df = render(EnvSpec.from_dict(state["spec"])).text
    new_df = render(result.spec).text
    state["spec"] = result.spec.to_dict()
    state["forbidden"].append(triple)
    state["patched_since_attempt"] = True
    if args.action == "SET_ENTRYPOINT":
        # The entry lives in job state (L2 probe target + L3 command), not only
        # in the spec's informational `entrypoint` field.
        new_cmd = (args.arg or "").strip()
        state.setdefault("annotation_corrections", []).extend(entry_corrections(
            (state.get("annotation") or {}).get("entry_points") or [],
            state.get("command"), new_cmd, args.why or "agent"))
        state["command"] = new_cmd
        state["entry"] = ladder_mod.entry_from_command(new_cmd)
        state["entrypoint_source"] = "agent"
        state["entrypoint_changes"] = int(state.get("entrypoint_changes") or 0) + 1
        wd = examples_mod.derive_workdir(state["repo"],
                                         state["entry"].get("value") if state["entry"].get("kind") == "file" else None)
        if wd:
            spec_d = state["spec"]
            spec_d["mount"]["workdir"] = f"{spec_d['mount']['code_path']}/{wd}"
            state["annotation_corrections"].append({
                "field": "mount.workdir", "was": result.spec.mount.workdir, "now": spec_d["mount"]["workdir"],
                "evidence": f"{state['entry']['value']} opens files relative to {wd}/",
                "applied_by": "agent", "outcome": "pending"})
    save_state(cfg, state)

    # Backfill the action onto the attempt row it responds to: the record is
    # only useful if the failure and the repair sit in the same row.
    _backfill_action(cfg, state, {"type": args.action, "arg": args.arg or None,
                                  "why": args.why or "", "classified_by": "llm" if args.classified_by == "agent" else args.classified_by})

    emit({"ok": True, "job_id": state["job_id"], "action": args.action, "arg": args.arg,
          "note": result.note, "rollback": rollback,
          "envspec_hash": result.spec.hash(), "diff": _diff(old_df, new_df),
          "forbidden": state["forbidden"],
          "next": f"`envbuild attempt --job-id {state['job_id']}`"})


def _backfill_action(cfg, state, action: dict) -> None:
    """Rewrite the last attempt row so `action_taken` is not perpetually null.

    ponytail: read-modify-write of a small JSONL file. Fine at Phase 0 volume;
    if the corpus run makes attempts.jsonl large, write actions to a sidecar
    and join at analysis time instead.
    """
    path = Path(cfg.get("paths", "outputs")) / "attempts.jsonl"
    live = bool((state.get("last") or {}).get("live"))
    if live:
        # The repair answers a live round: it belongs on that row, not on the
        # last image build's.
        path = job_dir(cfg, state["job_id"]) / "live.jsonl"
    rows = record.read_jsonl(path)
    for row in reversed(rows):
        if live or (row["job_id"] == state["job_id"] and row["attempt"] == state["attempt"]):
            row["action_taken"] = action
            if action.get("classified_by"):
                row["classified_by"] = action["classified_by"]
            break
    else:
        return
    path.write_text("".join(json.dumps(r, sort_keys=True) + "\n" for r in rows))


# ---------------------------------------------------------------- reverify
def cmd_reverify(args, cfg) -> None:
    """The cheap path: only the code changed, so replay L2-L3 against the image
    that already verified. No rebuild, no L0, no L1."""
    state = load_state(cfg, args.job_id)
    ref = args.image_ref or (state.get("best") or {}).get("image_ref")
    if not ref:
        die("no image to re-verify against; run `attempt` first")
    spec = EnvSpec.from_dict((state["best"] or {}).get("spec") or state["spec"])
    verifier = make_verifier(cfg, state)
    started = time.time()
    try:
        lad = ladder_mod.climb(verifier, ref, verifier.code_ref, spec, state["entry"],
                               state["command"], cfg.getint("budgets", "verify_timeout_s"),
                               l3_timeout_s=l3_timeout_s(cfg, state),
                               start=args.start,
                               expect_outputs=bool(state.get("expect_outputs")))
    except InfraError as exc:
        _die_infra(cfg, state, exc)
    except (RuntimeError, ValueError) as exc:
        die(f"reverify failed: {exc}", code=4)
    state["code_revision"] = git_rev(state["repo"])
    # A successful reverify is the highest rung this job has reached. Without
    # this the verdict reports the pre-reverify rung and understates the result.
    if ladder_mod.rung_index(lad.reached) > ladder_mod.rung_index(
            (state.get("best") or {}).get("rung") or ""):
        state.setdefault("best", {})
        state["best"].update({"rung": lad.reached, "image_ref": ref})
        state["best"].setdefault("spec", spec.to_dict())
    state["last"] = {"attempt": state["attempt"], "reached": lad.reached,
                     "ok": lad.failed_at is None, "failure_class": None,
                     "failed_rung": lad.failed_at, "image_ref": ref,
                     "image_digest": (state.get("best") or {}).get("image_digest"),
                     "l3_claim": (lad.notes or {}).get("l3_claim")}
    save_state(cfg, state)
    emit({"ok": lad.failed_at is None, "job_id": state["job_id"],
          "image_ref": ref, "code_revision": state["code_revision"],
          "ladder_reached": lad.reached, "failed_rung": lad.failed_at,
          "duration_s": round(time.time() - started, 2),
          "stderr_tail": (lad.stderr or "")[-4000:], "outputs_written": lad.outputs})
    sys.exit(0 if lad.failed_at is None else 1)


# ---------------------------------------------------------------- verdict
def finalize_corrections(state: dict) -> list[dict]:
    """Close the books: anything still pending at verdict time was never
    exercised by a passing rung, and says so."""
    out = []
    for c in state.get("annotation_corrections") or []:
        c = dict(c)
        if c.get("outcome") == "pending":
            c["outcome"] = "unverified"
        out.append(c)
    return out


def write_annotation_patch(cfg, state, corrections: list[dict]) -> Path | None:
    """`jobs/<job>/annotation-patch.yaml`: the corrections that a passing rung
    accepted, as a diff against `metadata-package/execution.yaml` for
    biomodel-annotator (or a human) to apply. The builder never edits the
    annotation itself; it produces the evidence that lets someone else do so.
    Only `verified` and `helped` corrections qualify -- a guess that did not
    help is on the verdict row, not in the patch."""
    accepted = [c for c in corrections if c.get("outcome") in ("verified", "helped")]
    if not accepted:
        return None
    doc = {
        "annotation_patch": {
            "schema": "envbuild-annotation-patch/1",
            "model_id": state["model_id"], "job_id": state["job_id"],
            "code_revision": state.get("code_revision"),
            "source": state.get("annotation_path"),
            "changes": [{"field": c["field"], "was": c.get("was"), "now": c["now"],
                         "evidence": c.get("evidence"), "outcome": c["outcome"]} for c in accepted],
            "findings": state.get("annotation_findings") or [],
        }
    }
    path = job_dir(cfg, state["job_id"]) / "annotation-patch.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(doc, sort_keys=False, allow_unicode=True), encoding="utf-8")
    return path


def _entry_item(template: str | None, command: str | None = None, **kw) -> dict:
    """One row of the verdict's `entry_point_results`; every key always present."""
    item = {"template": template, "command": command, "bindings": {}, "primary": False,
            "status": "skipped", "failed_rung": None, "failure_class": None,
            "l3_claim": None, "reason": None, "duration_s": None}
    item.update(kw)
    return item


def _run_entry(cfg, state: dict, verifier, i: int, entry: dict, left_s: float) -> dict:
    """L2-L3 for one extra entry, against the image the verdict names. No
    rebuild and no L1: the environment is the one that already verified; only
    the command changes."""
    command, template = entry.get("command") or "", _template(entry)
    spec = EnvSpec.from_dict((state.get("best") or {}).get("spec") or state["spec"])
    probe = ladder_mod.entry_from_command(command)
    wd = examples_mod.derive_workdir(state["repo"],
                                     probe.get("value") if probe.get("kind") == "file" else None)
    if wd:
        spec.mount = dataclasses.replace(spec.mount, workdir=f"{spec.mount.code_path}/{wd}")
    verifier.outputs_leaf = f"outputs-e{i}"
    item = _entry_item(template, command, bindings=examples_mod.bind(template, command) or {})
    started = time.time()
    try:
        lad = ladder_mod.climb(verifier, state["best"]["image_ref"], verifier.code_ref, spec, probe, command,
                               cfg.getint("budgets", "verify_timeout_s"), start="L2",
                               expect_outputs=bool(entry.get("default_output_location")),
                               l3_timeout_s=max(60, min(l3_timeout_s(cfg, {**state, "command": command}),
                                                        int(left_s))))
    except InfraError as exc:
        # The substrate, not the entry: say so and move on. It never blocks the verdict.
        item.update(reason=f"infra: {exc}"[:300], duration_s=round(time.time() - started, 2))
        return item
    except (RuntimeError, ValueError) as exc:
        item.update(reason=f"verifier error: {exc}"[:300], duration_s=round(time.time() - started, 2))
        return item
    item.update(duration_s=round(time.time() - started, 2), l3_claim=(lad.notes or {}).get("l3_claim"))
    if lad.failed_at is None:
        item["status"] = "weak" if str(item["l3_claim"] or "").startswith("weak") else "verified"
        return item
    cls = classify_failure(state, spec, lad.stderr, lad.failed_at, lad.exit_code,
                           (lad.notes or {}).get("l3_timeout_s"))
    item.update(status="failed", failed_rung=lad.failed_at, failure_class=cls.failure_class,
                reason=(cls.evidence or logs_mod.tail(lad.stderr, 300))[:300])
    return item


def check_entries(cfg, state: dict, status: str) -> list[dict]:
    """Every annotated entry point, judged against the image this verdict names.

    The primary -- the entry the job's command instantiates -- is what the
    ladder already proved; it is reported, not re-run. On a `verified` close
    every other entry gets its own L2-L3 on the same image, in annotation
    order, within `entry_check_budget_s`. An entry that cannot run as written
    (not a command, missing file, a blank with no default) is `skipped` with
    the reason. Any other close runs nothing and says so.

    A failed extra entry does not change the job's status: the verdict is about
    the environment the primary proved. ponytail: no repair loop for extra
    entries -- the spec is proven for the primary, and patching it for entry 3
    could break entry 1. A job per entry is the upgrade if the corpus wants it.

    Cached in state: a verdict written twice runs nothing twice."""
    if state.get("entry_point_results") is not None:
        return state["entry_point_results"]
    eps = (state.get("annotation") or {}).get("entry_points") or []
    cmd, last = state.get("command") or "", state.get("last") or {}
    pi, binds = primary_entry(eps, cmd)
    verified = status == "verified"
    unrun = "failed" if last.get("failed_rung") else "skipped"
    primary = _entry_item(_template(eps[pi]) if pi is not None else None, cmd or None,
                          bindings=binds, primary=True, l3_claim=last.get("l3_claim"),
                          status="verified" if verified else unrun,
                          reason=None if verified else f"job closed {status}",
                          failed_rung=None if verified else last.get("failed_rung"),
                          failure_class=None if verified else last.get("failure_class"))
    unusable = {f["entry"]: f"{f['code']}: {f.get('detail')}" for f in state.get("annotation_findings") or []
                if f.get("code") in ("not_a_command", "file_missing")}
    budget = cfg.getint("budgets", "entry_check_budget_s")
    started, verifier, results = time.time(), None, []
    for i, e in enumerate(eps):
        if i == pi:
            results.append(primary)
            continue
        c = e.get("command") or ""
        blanks = ", ".join(f"<{h}>" for h, _ in examples_mod.hole_args(c, []))
        why = (f"job closed {status}" if not verified
               else unusable.get(c)
               or ((f"no default for {blanks}" if blanks else "placeholder argument")
                   if examples_mod.has_placeholder(c) else None)
               or ("entry check budget exhausted" if time.time() - started >= budget else None))
        if why:
            results.append(_entry_item(_template(e), reason=why))
            continue
        try:
            verifier = verifier or make_verifier(cfg, state)
            results.append(_run_entry(cfg, state, verifier, i, e, budget - (time.time() - started)))
        except Exception as exc:              # pylint: disable=broad-exception-caught
            # This runs inside the verdict write. An extra entry must never cost
            # the job its verdict -- that is the one failure that corrupts the dataset.
            results.append(_entry_item(_template(e), e.get("command"),
                                       reason=f"entry check error: {exc}"[:300]))
    if cmd and pi is None:
        results.insert(0, primary)
    state["entry_point_results"] = results
    state["entry_check_seconds"] = round(time.time() - started, 2)
    return results


def _write_verdict(cfg, state, status: str, reason: str) -> dict:
    # Before the row: on a verified close this runs the other entries, and the
    # results are saved at once so a retried verdict does not run them again.
    entry_results = check_entries(cfg, state, status)
    save_state(cfg, state)
    best = state.get("best") or {}
    last = state.get("last") or {}
    row = {
        "model_id": state["model_id"], "job_id": state["job_id"], "status": status,
        "ladder_reached": best.get("rung") or "L0",
        "attempts": state["attempt"],
        # The approval unit is the pair (image digest, code revision): a code
        # change invalidates verification but not the build.
        "image_digest": best.get("image_digest"),
        "image_ref": best.get("image_ref"),
        "code_revision": state.get("code_revision"),
        "envspec_hash": EnvSpec.from_dict(best.get("spec") or state["spec"]).hash(),
        "failure_class": last.get("failure_class"),
        "routes_to": classify_mod.ROUTING.get(last.get("failure_class") or "", "retry"),
        "duration_s": round(time.time() - state["started_at"], 2),
        "reason": reason,
        "l4": None,                              # reference-trace comparison: Phase 0 never runs it
        "forbidden": state.get("forbidden"),
        # The approval unit grows to (image digest, lockfile, code revision):
        # the lockfile is what pins the layers the base digest does not.
        "lockfile_sha256": best.get("lockfile_sha256"),
        "infra_retries": int(state.get("infra_retries") or 0),
        "charged_attempts": charged_attempts(state),
        # duration_s is wall clock; this is the part spent building and probing.
        "search_seconds": round(budget_elapsed(state), 2),
        "l3_seconds": round(float(state.get("l3_seconds") or 0.0), 2),
        # `attempt --live` rehearsals (live.py): uncharged, so they are the
        # other half of what a verdict cost.
        "live_rounds": int(state.get("live_rounds") or 0),
        "run": run_provenance(cfg),
        # The repo-example success definition: what was run, where the command
        # came from, and every correction the builder made to the annotation's
        # reading of the repo -- with the outcome the ladder assigned it.
        "entrypoint_used": state.get("command") or None,
        "entrypoint_source": state.get("entrypoint_source"),
        # "headline" = the annotation's or README's example; "tests" = a test
        # suite the agent fell back to (`pytest`, `testthat::test_local()`,
        # `make test`). A verified-on-tests job proves the environment, not the
        # example; the scorer reports the two separately (hold-out 5: viva-yalla).
        "entrypoint_tier": entry_tier(state.get("command") or "", state.get("entrypoint_source"),
                                      state.get("examples"), state["spec"]["mount"]["code_path"]),
        "annotation_findings": state.get("annotation_findings") or [],
        "annotation_corrections": finalize_corrections(state),
        # Every annotated entry point and what became of it on this image:
        # `template` is the annotation's own text, so a consumer marks *that*
        # entry verified instead of adding the filled string as another one.
        "entry_point_results": entry_results,
        "spec_source": state.get("spec_source", "evidence"),
        "memory_job_id": (state.get("memory") or {}).get("job_id") if isinstance(state.get("memory"), dict) else None,
    }
    write_annotation_patch(cfg, state, row["annotation_corrections"])
    written = record.write_verdict(cfg.get("paths", "outputs"), row)
    if status == "verified":
        memory_mod.remember(cfg.get("paths", "outputs"), state, row)
    if (state.get("live") or {}).get("pod"):
        # Every exit path writes a verdict, so this is where the scratch
        # container ends. Best effort: its own deadline ends it otherwise.
        try:
            make_live(cfg, state).stop()
        except InfraError:
            pass
    state["closed"] = True
    save_state(cfg, state)
    return written


def attempt_next(job_id: str, live: bool, l3_claim: str | None) -> str:
    """What to do after an attempt that passed L3. It must agree with
    `verdict_refusal`: explore-sbml-3 was told "close verified" over a silent
    run that the verdict would then refuse."""
    if live:
        return ("The scratch container passes L3. That is a rehearsal, not a result: run "
                f"`envbuild attempt --job-id {job_id}` now for the clean build "
                "and the network-denied ladder the verdict rests on.")
    if str(l3_claim or "").startswith("weak"):
        return (f"L3 passed only weakly ({l3_claim}); `verified` will be refused. Make the example "
                "show its result (SET_ENTRYPOINT to a documented or annotated run that prints or "
                "writes it), or close failed/escalated with that reason.")
    return f"Verified through L3. Close the job with `envbuild verdict --job-id {job_id} --status verified`."


def verdict_refusal(status: str, state: dict) -> str | None:
    """Why this close must wait for a clean attempt, or None. Every verdict
    rests on a clean build and the network-denied ladder, never on a live
    rehearsal (live.py), which has the network on and carries every earlier
    round's installs."""
    last, job = state.get("last") or {}, state.get("job_id")
    if status == "verified" and (last.get("live") or not last.get("ok")
                                 or not (state.get("best") or {}).get("image_digest")):
        return ("status 'verified' needs a clean attempt that passed L3: the last run was "
                + ("a live rehearsal" if last.get("live") else "not a pass")
                + f". Run `envbuild attempt --job-id {job}` first.")
    if status == "verified" and str(last.get("l3_claim") or "").startswith("weak"):
        # A banner or a silent exit 0 proves the image, not the example
        # (O2; explore-sbml-2 biomd3 verified on an export that never ran).
        return (f"status 'verified' refused: L3 passed only weakly ({last['l3_claim']}). Run the "
                f"example so it shows its work (output files or printed results), pick another "
                f"documented example, or close as failed/escalated with that reason.")
    if status in ("failed", "escalated") and last.get("live"):
        # smoke-rev5.1: membrane-actin escalated from live round 7 with no image
        # ever built, recorded L0 -- a lead, not a result.
        return (f"status '{status}' after a live rehearsal needs a clean attempt of the current "
                f"spec first, so the verdict rests on a real image and the network-denied ladder. "
                f"Run `envbuild attempt --job-id {job}`, then close with what it shows.")
    return None


def cmd_verdict(args, cfg) -> None:
    state = load_state(cfg, args.job_id)
    already = state.get("closed")
    last = state.get("last") or {}
    if args.status == "error" and not already and state.get("attempt", 0) > 0 and not last.get("infra"):
        # `error` means the SUBSTRATE failed. A model whose example outran
        # l3_timeout_max_s (hold-out, viva-munk) or whose build broke is
        # `failed`; one the loop cannot help is `escalated`. The verdict is the
        # dataset's label -- an `error` here hides a real result.
        die(f"status 'error' is reserved for substrate failures; the last attempt failed with "
            f"{last.get('failure_class')} at {last.get('failed_rung')}, which is the model's or the "
            f"spec's result. Use --status failed (the example did not pass) or escalated "
            f"(no typed repair applies).", code=3)
    why = None if already else verdict_refusal(args.status, state)
    if why:
        die(why, code=3)
    try:
        row = _write_verdict(cfg, state, args.status, args.reason or "") if not already else None
    finally:
        # Teardown always runs. On a laptop, skipping this fills the disk in an
        # afternoon; in a cluster it leaks PVCs.
        if not args.keep:
            make_verifier(cfg, state).cleanup(state["job_id"])
            make_builder(cfg, state).cleanup(state["job_id"])
    patch_file = job_dir(cfg, state["job_id"]) / "annotation-patch.yaml"
    emit({"ok": True, "job_id": state["job_id"], "already_closed": bool(already),
          "verdict": row, "torn_down": not args.keep,
          # Proposed corrections to the annotation, for biomodel-annotator or a
          # human to apply. Present only when a passing rung accepted one.
          "annotation_patch": str(patch_file) if patch_file.exists() else None})


def cmd_versions(args, cfg) -> None:
    """What the index offers for a package, per interpreter -- so a pin is a fact, not a guess."""
    state = load_state(cfg, args.job_id)
    have = index_versions(args.pkg)
    py = _spec_python(EnvSpec.from_dict(state["spec"]))
    emit({"ok": bool(have), "package": _dist_key(args.pkg), "python": py,
          "available_for_this_python": (have.get(py) or [])[-20:],
          "newest_by_python": {p: vs[-1] for p, vs in have.items()},
          **({} if have else {"error": "the index did not answer or has no such project"})})


def cmd_inspect(args, cfg) -> None:
    state = load_state(cfg, args.job_id)
    rows = [r for r in record.read_jsonl(Path(cfg.get("paths", "outputs")) / "attempts.jsonl")
            if r["job_id"] == args.job_id]
    emit({"ok": True, "job_id": args.job_id, "state": {k: v for k, v in state.items()
                                                       if k not in ("annotation",)},
          "attempts": [{k: r.get(k) for k in ("attempt", "ladder_reached", "failure_class",
                                              "classified_by", "failed_step_kind",
                                              "action_taken", "duration_s")} for r in rows]})


def cmd_render(args, cfg) -> None:
    if args.spec:
        spec = EnvSpec.from_dict(json.loads(Path(args.spec).read_text(encoding="utf-8")))
    else:
        spec = EnvSpec.from_dict(load_state(cfg, args.job_id)["spec"])
    print(render(spec).text)


# ---------------------------------------------------------------- main
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="envbuild", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--config", help="extra config.ini to layer on top of the defaults")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("init", help="scan a repo, pick a base, draft an EnvSpec")
    s.add_argument("--repo", required=True)
    s.add_argument("--annotation", help="annotation YAML or a metadata-package/ dir")
    s.add_argument("--model-id")
    s.add_argument("--job-id")
    s.set_defaults(fn=cmd_init)

    s.add_argument("--no-memory", action="store_true",
                   help="draft from evidence even if a verified spec is remembered for this model")

    s = sub.add_parser("forget", help="drop the remembered verified spec for a model")
    s.add_argument("--model-id", required=True)
    s.set_defaults(fn=lambda a, c: emit({"ok": True, "forgot": memory_mod.forget(c.get("paths", "outputs"), a.model_id)}))

    s = sub.add_parser("spec", help="replace the job's EnvSpec with an agent-authored one")
    s.add_argument("--job-id", required=True)
    s.add_argument("--set-spec", required=True, help="path to an EnvSpec JSON file")
    s.set_defaults(fn=cmd_spec)

    s = sub.add_parser("attempt", help="build, push and climb the ladder once")
    s.add_argument("--job-id", required=True)
    s.add_argument("--start", default="L1", choices=("L1", "L2"))
    s.add_argument("--live", action="store_true",
                   help="rehearse in the job's scratch container: seconds per round, not charged, never a verdict")
    s.set_defaults(fn=cmd_attempt)

    s = sub.add_parser("patch", help="apply exactly one typed remediation action")
    s.add_argument("--job-id", required=True)
    s.add_argument("--action", required=True, choices=patch_mod.ACTIONS)
    s.add_argument("--arg", default="")
    s.add_argument("--why", default="", help="one line of justification, recorded")
    s.add_argument("--failure-class", help="required when you classified by LLM")
    s.add_argument("--classified-by", choices=("rule", "llm", "agent"), default="rule",
                   help="`agent` is an alias of `llm` (the taxonomy says 'agent retry')")
    s.set_defaults(fn=cmd_patch)

    s = sub.add_parser("versions", help="list the versions the package index offers, per interpreter (free)")
    s.add_argument("--job-id", required=True)
    s.add_argument("--pkg", required=True)
    s.set_defaults(fn=cmd_versions)

    s = sub.add_parser("reverify", help="replay the ladder against an existing image")
    s.add_argument("--job-id", required=True)
    s.add_argument("--image-ref")
    # L2 is the code-changed path. L1 re-walks the image checks too, which is what
    # you want after an infra fault killed verification on an image that did build.
    s.add_argument("--start", default="L2", choices=("L1", "L2"))
    s.set_defaults(fn=cmd_reverify)

    s = sub.add_parser("verdict", help="close the job (always) and tear down")
    s.add_argument("--job-id", required=True)
    s.add_argument("--status", required=True, choices=record.VALID_STATUS)
    s.add_argument("--reason", default="")
    s.add_argument("--keep", action="store_true", help="skip teardown (debugging only)")
    s.set_defaults(fn=cmd_verdict)

    s = sub.add_parser("inspect", help="show job state and its attempt rows")
    s.add_argument("--job-id", required=True)
    s.set_defaults(fn=cmd_inspect)

    s = sub.add_parser("render", help="print the Dockerfile for a spec (no Docker needed)")
    s.add_argument("--job-id")
    s.add_argument("--spec")
    s.set_defaults(fn=cmd_render)
    return p


def main(argv=None) -> None:
    args = build_parser().parse_args(argv)
    cfg = load_config(args.config)
    args.fn(args, cfg)


if __name__ == "__main__":
    main()