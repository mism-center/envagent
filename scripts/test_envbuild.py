#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml", "pip", "setuptools"]  # pip/setuptools: the H11 L1-probe check imports them; a uv env has neither
# ///
"""Offline regression suite: renderer, every typed action, classifier rules,
normaliser goldens, evidence scan, record guards.

No Docker, no network, no framework -- plain asserts, run it directly:

    uv run scripts/test_envbuild.py

Milestones 2, 3 and 5 of the plan are entirely covered here, which is why they
can proceed while the compose stack is still being sorted.
"""

from __future__ import annotations

import io
import json
import re
import shutil
import os
import sys
import time
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import baseselect                                     # noqa: E402
import classify                                       # noqa: E402
import driver                                         # noqa: E402
driver._pypi_json = lambda _name: None                # the suite is offline: the index has no opinion
import resolve                                        # noqa: E402
resolve._uv = lambda _reqs, _py: (-1, "offline")     # ...and neither has the resolver
import evidence                                       # noqa: E402
import ladder                                         # noqa: E402
import normalize                                      # noqa: E402
import patch                                          # noqa: E402
import record                                         # noqa: E402
import verifier                                      # noqa: E402
import builder                                       # noqa: E402
import k8s                                           # noqa: E402
import registry                                      # noqa: E402
from builder import K8sBuilder, match_step            # noqa: E402
from errors import InfraError                        # noqa: E402
from envspec import EnvSpec, MountContract, render     # noqa: E402
import envspec as envspec_mod                         # noqa: E402

FIXTURES = ROOT / "fixtures"
PASSED: list[str] = []


def check(label):
    """Decorator that runs the test immediately and records its label."""
    def wrap(fn):
        fn()
        PASSED.append(label)
        return fn
    return wrap


def spec(**kw) -> EnvSpec:
    base = {"base_image": "python:3.11-slim", "base_digest": "sha256:" + "a" * 64,
            "pkg_specs": ["numpy<2"], "apt_packages": ["libxml2-dev"]}
    base.update(kw)
    return EnvSpec(**base)


class FakeClient:                              # pylint: disable=unused-argument
    """A cluster that records what it was asked to create and answers canned.

    The whole Kubernetes surface is five calls, so faking it is five methods --
    which is itself the argument for the surface being that small.
    """

    def __init__(self, namespace="envbuild", allow=True, exit_code=0, logs=""):
        self.namespace = namespace
        self.allow = allow
        self.exit_code = exit_code
        self.logs = logs
        self.created: list[dict] = []
        self.deleted: list[str] = []

    def can_i(self, verb, resource):
        return self.allow

    def create_pod(self, manifest):
        self.created.append(manifest)
        return manifest

    def delete_pod(self, name, grace_seconds=0):
        self.deleted.append(name)

    def pod_log(self, name, container, tail_bytes=200_000):
        return self.logs

    def wait_terminated(self, name, container, deadline, poll_s=2.0):
        return self.exit_code, ""


def mk_builder(job_id="job-abc", registry_push="registry:5000", client=None, **kw):
    return K8sBuilder(job_id, client or FakeClient(), registry_push,
                      work_pvc="envbuild-work", work_mount="/work", **kw)


def mk_verifier(job_id="job-abc", client=None, **kw):
    kw.setdefault("work_pvc", "envbuild-work")
    kw.setdefault("work_mount", "/work")
    kw.setdefault("models_pvc", "models")
    kw.setdefault("models_mount", "/models")
    kw.setdefault("code_ref", "/models/mbmm/1.0")
    return verifier.K8sVerifier(job_id, client or FakeClient(), **kw)


# ---------------------------------------------------------------- renderer
@check("renderer: fixed layer order")
def _render_order():
    s = spec(env_vars={"MPLBACKEND": "Agg"}, pre_install=["echo pre"], post_install=["echo post"])
    kinds = [st.kind for st in render(s).steps]
    # LABEL is last on purpose: changing a label must never invalidate a cached layer.
    assert kinds == ["from", "env", "apt", "bootstrap", "cmd", "pkg", "cmd", "mkdir", "workdir",
                     "label"], kinds


@check("renderer: base is always digest-pinned, never a bare tag")
def _render_pinned():
    text = render(spec()).text
    assert "FROM python:3.11-slim@sha256:" in text
    assert "\nFROM python:3.11-slim\n" not in text


@check("renderer: mounted mode bakes no ENTRYPOINT and copies no code")
def _render_mounted():
    text = render(spec(entrypoint=["python", "run.py"])).text
    assert "ENTRYPOINT" not in text and "COPY" not in text


@check("renderer: installed mode copies, installs, and may bake an entrypoint")
def _render_installed():
    text = render(spec(install_mode="installed", entrypoint=["python", "run.py"])).text
    assert "COPY . /model" in text
    assert "pip install /model" in text
    assert 'ENTRYPOINT ["python", "run.py"]' in text


@check("renderer: apt sorted+deduped, pkg order preserved")
def _render_dedupe():
    s = spec(apt_packages=["zlib1g-dev", "libxml2-dev", "zlib1g-dev"],
             pkg_specs=["scipy", "numpy<2", "scipy"])
    text = render(s).text
    assert text.index("libxml2-dev") < text.index("zlib1g-dev")
    assert text.count("zlib1g-dev") == 1
    assert text.index("scipy") < text.index("numpy<2")      # declared order kept
    assert text.count("scipy") == 1


@check("renderer: extra_path lands in PYTHONPATH (R_LIBS for R)")
def _render_extra_path():
    s = spec(mount=MountContract(extra_path=("/model/src",)))
    assert "PYTHONPATH=/model/src" in render(s).text
    r = spec(pkg_manager="renv", mount=MountContract(extra_path=("/model/R",)))
    assert "R_LIBS=/model/R" in render(r).text


@check("renderer: no cache mount ever targets an install prefix")
def _render_cache_safety():
    # A cache mount's contents are not committed into the image. Pointing one at
    # a library / site-packages / conda-pkgs path yields an image that builds
    # green and has nothing installed in it.
    prefixes = ("/usr/local/lib/R", "/usr/lib/R", "site-packages",
                "/opt/conda/pkgs", "/opt/conda/lib")
    for manager in ("pip", "conda", "mamba", "renv", "pkg"):
        for mode in ("mounted", "installed"):
            text = render(spec(pkg_manager=manager, install_mode=mode,
                               pkg_specs=["deSolve"])).text
            for instruction in text.splitlines():
                if "type=cache" not in instruction:
                    continue
                target = instruction.split("target=", 1)[1].split(",")[0].split()[0]
                assert not any(pre in target for pre in prefixes), \
                    f"{manager}/{mode}: cache mount targets an install prefix: {target}"


@check("renderer: R base packages are never handed to install.packages")
def _render_r_base():
    # DESCRIPTION lists stats/graphics/grDevices under Imports. install.packages()
    # errors on them, so an unfiltered spec fails every R build on its first line.
    s = spec(pkg_manager="renv", apt_packages=[],
             pkg_specs=["stats", "graphics", "grDevices", "deSolve"])
    text = render(s).text
    assert "deSolve" in text
    for base in ("stats", "graphics", "grDevices"):
        assert f'"{base}"' not in text, f"{base} reached install.packages"
    # All-base means there is nothing to install: emit no package step at all.
    bare = render(spec(pkg_manager="renv", apt_packages=[], pkg_specs=["stats"])).text
    assert "install.packages" not in bare
    # Python is untouched by the filter.
    assert "'numpy<2'" in render(spec(apt_packages=[])).text


@check("renderer: R downloads land in the cached dir, not the library")
def _render_r_destdir():
    text = render(spec(pkg_manager="renv", pkg_specs=["deSolve"])).text
    assert 'destdir="/root/.cache/R"' in text
    assert "mkdir -p /root/.cache/R" in text


@check("envspec: a malformed agent-supplied base_digest is rejected, not built")
def _spec_digest_guard():
    good = spec().to_dict()
    assert EnvSpec.from_dict(good).base_digest == good["base_digest"]
    for bad in ("sha256:" + "f" * 65, "sha256:" + "a" * 63, "sha256:nothex", "deadbeef"):
        try:
            EnvSpec.from_dict({**good, "base_digest": bad})
        except ValueError:
            continue
        raise AssertionError(f"accepted malformed digest {bad!r}")
    # empty stays legal: that is what makes the driver resolve it from base_image
    assert EnvSpec.from_dict({**good, "base_digest": ""}).base_digest == ""


@check("renderer: emits no BuildKit-only syntax Kaniko silently mis-executes")
def _render_kaniko_portable():
    # Both halves of the mbmm regression found on the AKS/Kaniko benchmark pass,
    # plus the two directives Kaniko reads as plain comments.
    # 1. Heredoc RUN: Kaniko runs the delimiter as the command and the step
    #    no-ops, so every pre/post_install repair silently did nothing.
    # 2. Cache-mount target: Kaniko ignores --mount and never creates the
    #    directory, so R's destdir= is handed a path that does not exist.
    text = render(spec(pkg_manager="renv", pkg_specs=["deSolve"],
                       apt_packages=["libxml2-dev"],
                       pre_install=["mkdir -p /root/.cache/R"],
                       post_install=["echo done"])).text
    assert "<<'ENVBUILD'" not in text and "<<ENVBUILD" not in text and not re.search(r"^ENVBUILD$", text, re.M), text
    assert "--mount=" not in text, text          # BuildKit-only; Kaniko ignores it
    assert "# syntax=" not in text, text         # selects a BuildKit frontend
    # Every RUN opens with its step marker, then the script proper.
    assert "field=pre_install' \\\n && set -eux \\\n && mkdir -p /root/.cache/R" in text, text
    # the cache dir is created before anything is told to write into it
    run = next(r for r in text.split("\nRUN ") if "destdir=" in r)
    assert run.index("mkdir -p /root/.cache/R") < run.index("destdir="), run


@check("renderer: deterministic and hash is text-independent")
def _render_deterministic():
    a, b = spec(), spec()
    assert render(a).text == render(b).text
    assert a.hash() == b.hash()
    assert spec(pkg_specs=["numpy<2", "scipy"]).hash() != a.hash()


@check("envspec: JSON round-trip is lossless")
def _roundtrip():
    s = spec(mount=MountContract(extra_path=("/a", "/b")), env_vars={"X": "1"})
    assert EnvSpec.from_dict(json.loads(json.dumps(s.to_dict()))).hash() == s.hash()


# ---------------------------------------------------------------- actions
def rendered_diff(before: EnvSpec, action: str, arg: str = "") -> tuple[str, str]:
    after = patch.apply(before, action, arg).spec
    return render(before).text, render(after).text


@check("action ADD_APT_PKG: appends one apt package")
def _a_apt():
    b, a = rendered_diff(spec(), "ADD_APT_PKG", "libhdf5-dev")
    assert "libhdf5-dev" not in b and "libhdf5-dev" in a


@check("action ADD_PKG: appends one package spec")
def _a_pkg():
    b, a = rendered_diff(spec(), "ADD_PKG", "scipy>=1.10")
    assert "scipy" not in b and "'scipy>=1.10'" in a


@check("action PIN_PKG: replaces the existing entry, does not duplicate")
def _a_pin():
    after = patch.apply(spec(pkg_specs=["numpy<2"]), "PIN_PKG", "numpy==1.26.4").spec
    assert after.pkg_specs == ["numpy==1.26.4"]
    try:
        patch.apply(spec(), "PIN_PKG", "numpy")            # no constraint
        raise AssertionError("PIN_PKG accepted a bare name")
    except patch.PatchError:
        pass


@check("action UNPIN_PKG: strips the constraint, keeps the name")
def _a_unpin():
    after = patch.apply(spec(pkg_specs=["numpy<2", "scipy"]), "UNPIN_PKG", "numpy").spec
    assert after.pkg_specs == ["numpy", "scipy"]


@check("action CHANGE_INTERPRETER_VERSION: keeps the flavour, clears the digest")
def _a_interp():
    r = patch.apply(spec(), "CHANGE_INTERPRETER_VERSION", "3.10")
    assert r.spec.base_image == "python:3.10-slim" and r.needs_digest and not r.spec.base_digest


@check("action CHANGE_BASE_IMAGE: replaces the base, clears the digest")
def _a_base():
    r = patch.apply(spec(), "CHANGE_BASE_IMAGE", "ubuntu:24.04")
    assert r.spec.base_image == "ubuntu:24.04" and r.needs_digest


@check("action SWITCH_INSTALLER: changes the install command and cache mount")
def _a_installer():
    import dataclasses as _dc
    conda_base = _dc.replace(spec(), base_image="mambaorg/micromamba:1.5@sha256:" + "b" * 64)
    b, a = rendered_diff(conda_base, "SWITCH_INSTALLER", "mamba")
    assert "pip install" in b and "micromamba install -y -n base" in a
    # On a base that has no mamba the switch is refused and names the base to use (hold-out, biosimulators_tellurium).
    try:
        patch.apply(spec(), "SWITCH_INSTALLER", "mamba")
        raise AssertionError("mamba on a slim base must be refused")
    except patch.PatchError as e:
        assert "CHANGE_BASE_IMAGE mambaorg/micromamba" in str(e), e


@check("action SWITCH_INSTALL_MODE: adds COPY + install")
def _a_mode():
    b, a = rendered_diff(spec(), "SWITCH_INSTALL_MODE", "installed")
    assert "COPY" not in b and "COPY . /model" in a


@check("action SET_ENV_VAR: adds an ENV line")
def _a_env():
    b, a = rendered_diff(spec(), "SET_ENV_VAR", "MPLBACKEND=Agg")
    assert "MPLBACKEND" not in b and "ENV MPLBACKEND=Agg" in a


@check("action ADD_PRE_INSTALL_CMD: renders before the package step")
def _a_pre():
    a = render(patch.apply(spec(), "ADD_PRE_INSTALL_CMD", "echo hi").spec).text
    # Match the package step specifically -- the bootstrap layer also says "pip install".
    assert a.index("echo hi") < a.index("pip install 'numpy<2'"), \
        "pre_install must precede the package install"


@check("action FIX_MOUNT_CONTRACT: extra_path appends, other fields replace")
def _a_mount():
    s = patch.apply(spec(), "FIX_MOUNT_CONTRACT", "extra_path=/model/src").spec
    assert s.mount.extra_path == ("/model/src",)
    s2 = patch.apply(s, "FIX_MOUNT_CONTRACT", "extra_path=/model/lib").spec
    assert s2.mount.extra_path == ("/model/src", "/model/lib")
    s3 = patch.apply(spec(), "FIX_MOUNT_CONTRACT", "workdir=/model/sim").spec
    assert s3.mount.workdir == "/model/sim" and "WORKDIR /model/sim" in render(s3).text


@check("action ESCALATE: leaves the spec untouched")
def _a_escalate():
    s = spec()
    assert patch.apply(s, "ESCALATE").spec.hash() == s.hash()


@check("actions: patch never mutates the input spec (best-so-far rollback depends on it)")
def _a_immutable():
    s = spec()
    before = s.hash()
    patch.apply(s, "ADD_APT_PKG", "cmake")
    patch.apply(s, "FIX_MOUNT_CONTRACT", "extra_path=/x")
    assert s.hash() == before


@check("actions: every action in the enum is implemented")
def _a_coverage():
    args = {"ADD_APT_PKG": "cmake", "ADD_PKG": "scipy", "PIN_PKG": "numpy==1.0",
            "UNPIN_PKG": "numpy", "CHANGE_INTERPRETER_VERSION": "3.12",
            "CHANGE_BASE_IMAGE": "ubuntu:24.04", "SWITCH_INSTALLER": "renv", "REMOVE_PKG": "numpy",
            "SWITCH_INSTALL_MODE": "installed", "SET_ENV_VAR": "A=b",
            "ADD_PRE_INSTALL_CMD": "echo x", "FIX_MOUNT_CONTRACT": "workdir=/w",
            "NPM_INSTALL_DIR": "/usr/local/lib/python3.12/site-packages/pkg/node_bridge",
            "SET_ENTRYPOINT": "python run.py --steps 10", "SET_L3_TIMEOUT": "1200", "ESCALATE": ""}
    assert set(args) == set(patch.ACTIONS)
    import dataclasses as _dc
    r_base = _dc.replace(spec(), base_image="rocker/r-ver:4.4.1@sha256:" + "c" * 64)
    for action, arg in args.items():
        patch.apply(r_base if action == "SWITCH_INSTALLER" else spec(), action, arg)


# ---------------------------------------------------------------- classify
@check("classify: header -> deterministic apt package")
def _c_header():
    c = classify.classify("fatal error: libxml/parser.h: No such file or directory")
    assert (c.failure_class, c.action, c.arg) == ("MISSING_SYSTEM_LIB", "ADD_APT_PKG", "libxml2-dev")
    c2 = classify.classify("fatal error: sundials/sundials_nvector.h: No such file")
    assert c2.arg == "libsundials-dev", c2.arg


@check("classify: rung disambiguates ModuleNotFoundError (the mounting split)")
def _c_rung():
    txt = "ModuleNotFoundError: No module named 'mypkg'"
    assert classify.classify(txt, rung="L1", local_modules={"mypkg"}).failure_class == "MISSING_DEPENDENCY"
    assert classify.classify(txt, rung="L2", local_modules={"mypkg"}).failure_class == "IMPORT_PATH_ERROR"
    assert classify.classify(txt, rung="L2", local_modules=set()).failure_class == "MISSING_DEPENDENCY"


@check("classify: import name mapped to its PyPI distribution")
def _c_alias():
    c = classify.classify("ModuleNotFoundError: No module named 'sklearn'", rung="L1")
    assert c.arg == "scikit-learn"


@check("classify: compiled submodule beats the generic module rule")
def _c_build_mode():
    c = classify.classify("ModuleNotFoundError: No module named 'mypkg._ext'",
                          rung="L2", local_modules={"mypkg"})
    assert (c.failure_class, c.action, c.arg) == ("BUILD_MODE_MISMATCH", "SWITCH_INSTALL_MODE", "installed")


@check("classify: dotted submodule miss is a version break, not a missing pkg")
def _c_dotted_submodule():
    # "pint.quantity" missing means pint itself imported fine -- the installed
    # version just lacks that internal module. Re-adding pint is a no-op and
    # gets the repair loop stuck (this is exactly what happened on the
    # vivarium-chemotaxis benchmark job).
    c = classify.classify("ModuleNotFoundError: No module named 'pint.quantity'", rung="L1")
    assert (c.failure_class, c.action, c.arg) == ("ABI_MISMATCH", "PIN_PKG", "pint")


@check("ladder: vivarium-core's import probe name is vivarium, not vivarium_core")
def _c_vivarium_probe():
    # Real bench failure: dist.replace("-", "_") guessed "vivarium_core", so L1
    # reported the installed distribution as a missing module forever.
    import ladder
    s = spec(pkg_specs=["vivarium-core==0.0.34"])
    assert ladder.import_names(s) == ["vivarium"]


@check("ladder: opencv-python and ipython probe as cv2 / IPython")
def _c_probe_aliases():
    # Real bench failures: dist.replace("-", "_") guessed "opencv_python" and
    # "ipython" (lowercase), both wrong -- L1 reported installed, working
    # distributions as permanently missing.
    import ladder
    assert ladder.import_names(spec(pkg_specs=["opencv-python==4.9.0"])) == ["cv2"]
    assert ladder.import_names(spec(pkg_specs=["ipython"])) == ["IPython"]


@check("classify: the rest of the table fires on representative stderr")
def _c_table():
    cases = {
        "ERROR: ResolutionImpossible: for help visit": "DEP_RESOLUTION_CONFLICT",
        "ERROR: No matching distribution found for numpy==999.999.999": "DEP_RESOLUTION_CONFLICT",
        "error: command '/usr/bin/gcc' failed with exit code 1": "COMPILE_ERROR",
        "unable to execute 'gcc': No such file or directory": "COMPILE_ERROR",
        "ImportError: /usr/lib/libx.so: undefined symbol: _ZN5boost": "ABI_MISMATCH",
        "Error in library(deSolve) : there is no package called 'deSolve'": "MISSING_DEPENDENCY",
        "PermissionError: [Errno 13] Permission denied: '/outputs/run.csv'": "MOUNT_CONTRACT_ERROR",
        "ENVBUILD_NO_OUTPUT: nothing written to /outputs": "MOUNT_CONTRACT_ERROR",
        "ENVBUILD_ENTRYPOINT_MISSING: /model/run.py": "ENTRYPOINT_UNKNOWN",
        "ENVBUILD_TIMEOUT: exceeded 600s": "TIMEOUT",
        "MATLAB Runtime is required": "UNSUPPORTED_TOOLCHAIN",
        "License file not found; set GUROBI_HOME": "LICENSE_REQUIRED",
    }
    for text, expected in cases.items():
        got = classify.classify(text, rung="L3").failure_class
        assert got == expected, f"{text!r}: expected {expected}, got {got}"


@check("classify: unmatched stderr falls back to the LLM, not to a wrong class")
def _c_unknown():
    c = classify.classify("something nobody has seen before", rung="L0")
    assert c.failure_class == "UNKNOWN" and c.classified_by == "llm" and c.routes_to == "llm"


@check("classify: every class has a routing entry")
def _c_routing():
    assert {"MISSING_SYSTEM_LIB", "IMPORT_PATH_ERROR", "UNKNOWN"} <= set(classify.ROUTING)
    # Every rule must produce a class the routing table knows about.
    for rule_name, _pat, _handler in classify.RULES:
        assert rule_name


# ---------------------------------------------------------------- normalize
@check("normalize: golden -- same failure from two runs shares a signature")
def _n_golden():
    a = ("#8 12.34 gcc -I/tmp/pip-build-abc123/src -o /tmp/x.o\n"
         "  fatal error: libxml/parser.h: No such file or directory, line 42\n"
         "  error: command '/usr/bin/gcc' failed with exit code 1 at 2026-08-27T10:00:01Z\n")
    b = ("#8 88.01 gcc -I/tmp/pip-build-zzz999/src -o /tmp/x.o\n"
         "  fatal error: libxml/parser.h: No such file or directory, line 7\n"
         "  error: command '/usr/bin/gcc' failed with exit code 1 at 2026-09-02T22:13:55Z\n")
    assert normalize.signature(a) == normalize.signature(b)


@check("normalize: different failures do not collide")
def _n_distinct():
    assert normalize.signature("fatal error: zlib.h: No such file") != \
           normalize.signature("fatal error: libxml/parser.h: No such file")


@check("normalize: strips paths, hashes, versions, timestamps, addresses")
def _n_subs():
    out = normalize.normalize_line(
        "at /usr/lib/python3.11/site-packages/x.py line 12: sha 9f2caa1b3d4e5f60718293, "
        "numpy 1.26.4 at 0xdeadbeef 2026-08-27T10:00:01Z")
    for leaked in ("site-packages", "9f2caa1b3d4e", "1.26.4", "0xdeadbeef", "2026-08-27"):
        assert leaked not in out, f"{leaked} survived: {out}"


@check("normalize: prefers signal lines over log tail")
def _n_signal():
    noisy = "\n".join([f"progress {i}" for i in range(200)] + ["fatal error: zlib.h missing"])
    assert normalize.salient_lines(noisy) == ["fatal error: zlib.h missing"]


# ---------------------------------------------------------------- evidence
@check("evidence: scans a fixture and finds its own modules")
def _e_scan():
    ev = evidence.scan(FIXTURES / "import_path_error")
    assert "mypkg" in ev["local_modules"], ev["local_modules"]
    assert ev["languages"].get("python", 0) >= 2


@check("evidence: local_module_paths knows src/ from flat layout")
def _e_local_module_paths():
    # import_path_error is a src/ layout fixture; installed_mode is flat
    # (the package sits directly at repo root). Same fact _local_modules always
    # computed to find the name -- now it survives instead of being thrown away,
    # which is what lets a mount-path repair be computed instead of guessed
    # (see the tumor-tcell / vivarium-chemotaxis IMPORT_PATH_ERROR jobs).
    src_ev = evidence.scan(FIXTURES / "import_path_error")
    assert src_ev["local_module_paths"]["mypkg"] == "src", src_ev["local_module_paths"]
    flat_ev = evidence.scan(FIXTURES / "installed_mode")
    assert flat_ev["local_module_paths"]["mypkg"] == "", flat_ev["local_module_paths"]


@check("draft_spec: mount.extra_path is seeded from local_module_paths, not guessed later")
def _d_draft_spec_mount():
    digest = "sha256:" + "a" * 64
    src_ev = evidence.scan(FIXTURES / "import_path_error")
    src_spec = driver.draft_spec(src_ev, {}, baseselect.select(src_ev), digest, "v0.24.0")
    assert src_spec.mount.extra_path == ("/model/src",), src_spec.mount.extra_path

    # The installed_mode fixture drafts `installed`: the package comes from
    # site-packages, so code_path must NOT be seeded onto the import path (H12b).
    flat_ev = evidence.scan(FIXTURES / "installed_mode")
    flat_choice = baseselect.select(flat_ev); assert flat_choice.install_mode == "installed", flat_choice
    flat_spec = driver.draft_spec(flat_ev, {}, flat_choice, digest, "v0.24.0")
    assert flat_spec.mount.extra_path == (), flat_spec.mount.extra_path


@check("evidence: install_mode guessed from compiled-extension evidence")
def _e_mode():
    assert baseselect.guess_install_mode(evidence.scan(FIXTURES / "installed_mode"))[0] == "installed"
    assert baseselect.guess_install_mode(evidence.scan(FIXTURES / "import_path_error"))[0] == "mounted"


@check("evidence: grouped annotation dependencies flatten to requirements")
def _e_grouped_deps():
    # The real biomodel-annotator schema groups deps. Iterating that mapping as a
    # list yields the GROUP NAMES -- pkg_specs became ["runtime","optional","system"].
    ex = {"dependencies": {
              "runtime": [{"name": "deSolve", "version_constraint": None},
                          {"name": "jsonlite", "version_constraint": ">=1.8"}],
              "optional": [{"name": "testthat", "version_constraint": ">=3.0.0"}],
              "system": [{"name": "libxml2-dev", "version_constraint": None}]},
          "language": {"name": "R", "version_constraint": ">=4.0"}}
    runtime, system = evidence.annotation_deps(ex)
    assert runtime == ["deSolve", "jsonlite>=1.8"], runtime   # optional (Suggests) dropped
    assert system == ["libxml2-dev"], system
    assert evidence.language_version(ex["language"]) == ">=4.0"
    # A flat list of bare strings must still work.
    assert evidence.annotation_deps({"dependencies": ["numpy<2"]})[0] == ["numpy<2"]


@check("baseselect: an R version floor does not become the rocker tag")
def _b_r_floor():
    ev = {"languages": {"r": 3}, "compiled": {}, "ci": [], "markers": {},
          "r": {"deps": [], "r_version": "4.0", "r_version_raw": "R (>= 4.0)"}}
    assert baseselect.select(ev).base_image == "rocker/r-ver:4.4.1"
    ev["r"]["r_version_raw"] = "R (4.3.1)"          # an actual pin is honoured
    ev["r"]["r_version"] = "4.3.1"
    assert baseselect.select(ev).base_image == "rocker/r-ver:4.3.1"


@check("baseselect: an R package installs, it does not mount")
def _b_r_package():
    ev = {"languages": {"r": 3}, "compiled": {}, "ci": [],
          "markers": {"DESCRIPTION": "DESCRIPTION", "NAMESPACE": "NAMESPACE"},
          "r": {"deps": [], "is_package": True, "r_version_raw": "R (>= 4.0)"}}
    assert baseselect.select(ev).install_mode == "installed"


@check("evidence: annotation subset read from a plain YAML")
def _e_annotation():
    ann = evidence.read_annotation(FIXTURES / "import_path_error" / "annotation.yaml")
    assert ann["entry_points"][0]["command"] == "python run.py"
    assert ann["language"] == "python"


@check("baseselect: the table picks the documented base per language")
def _b_table():
    assert baseselect.select({"languages": {"python": 3}, "python": {}, "ci": [],
                              "compiled": {}}).base_image.startswith("python:")
    assert baseselect.select({"languages": {}, "r": {"deps": [], "r_version": "4.3.1"},
                              "ci": [], "compiled": {}}).base_image == "rocker/r-ver:4.3.1"
    assert baseselect.select({"languages": {}, "conda": {"file": "environment.yml"},
                              "ci": [], "compiled": {}}).pkg_manager == "mamba"
    assert baseselect.select({"languages": {}, "ci": [], "compiled": {}}).base_image == "ubuntu:24.04"


@check("baseselect: a green CI python-version outranks a requires-python floor")
def _b_ci():
    ev = {"languages": {"python": 1}, "compiled": {},
          "python": {"requires_python": ">=3.8", "sources": []},
          "ci": [{"file": "ci.yml", "python_versions": ["3.10"], "apt": [], "runs": []}]}
    assert baseselect.select(ev).base_image == "python:3.10-slim"


# ---------------------------------------------------------------- builder / ladder
@check("builder: a logged instruction maps back to the EnvSpec field that produced it")
def _bd_map():
    steps = render(spec()).steps
    # Kaniko echoes the rendered instruction flattened onto one line.
    apt = match_step("RUN apt-get update && apt-get install -y "
                     "--no-install-recommends libxml2-dev", steps)
    assert (apt.kind, apt.field) == ("apt", "apt_packages")
    pkg = match_step("RUN mkdir -p /root/.cache/pip && pip install 'numpy<2'", steps)
    assert (pkg.kind, pkg.field) == ("pkg", "pkg_specs")
    # Nothing close enough must not be forced onto some step anyway.
    assert match_step("LABEL nothing=here", steps) is None


@check("ladder: entry point derived from file, module and bare-script commands")
def _l_entry():
    assert ladder.entry_from_command("python run_sim.py --n 10") == {"kind": "file", "value": "run_sim.py"}
    assert ladder.entry_from_command("python -m pkg.main") == {"kind": "module", "value": "pkg.main"}
    assert ladder.entry_from_command("vivarium-run")["kind"] == "none"


@check("ladder: L1 probes the right import names")
def _l_imports():
    mods = ladder.import_names(spec(pkg_specs=["scikit-learn", "PyYAML", "numpy<2", "pip"]))
    assert mods == ["numpy", "sklearn", "yaml"], mods


@check("ladder: the file-output gate is opt-in from the annotation")
def _l_expect_outputs():
    # A console-only entry point must be able to reach L3. Demanding files makes
    # L3 unreachable and sends the loop after FIX_MOUNT_CONTRACT repairs that
    # cannot work -- MBMM's example script is pure cat/print.
    ann = evidence.read_annotation(FIXTURES / "bad_output_path" / "annotation.yaml")
    assert ann["entry_points"][0]["default_output_location"] == "outputs"
    plain = evidence.read_annotation(FIXTURES / "import_path_error" / "annotation.yaml")
    assert not plain["entry_points"][0]["default_output_location"]


@check("ladder: CRAN names keep their case, PyPI names normalise")
def _l_r_case():
    # Lowercasing turned library(deSolve) into library(desolve) and failed L1 for
    # every R model against an image that was actually correct.
    r = ladder.import_names(spec(pkg_manager="renv",
                                 pkg_specs=["deSolve", "Matrix", "MASS", "stats"]))
    assert r == ["MASS", "Matrix", "deSolve"], r      # base `stats` not probed
    # Python still normalises: PyPI is case-insensitive.
    assert ladder.import_names(spec(pkg_specs=["PyYAML", "scikit-learn"])) == \
        ["sklearn", "yaml"]


@check("ladder: verify_timeout_s reaches every rung, not just L3")
def _l_timeout_reaches_all_rungs():
    # L1 and L2 used to hardcode 180s, so raising the budget moved L3 alone and
    # an L1 timeout could not be configured away at all. Record every timeout
    # the ladder hands the verifier, and assert the budget is what arrives.
    seen = []

    class _Recorder:
        def run(self, _image, _code, _cmd, _mount, timeout_s, **_kw):
            seen.append(timeout_s)
            return verifier.RunResult(True, 0, "ok", "")

        def outputs_listing(self):
            return []

    ladder.climb(_Recorder(), "img@sha256:" + "a" * 64, "code-vol", spec(),
                 {"kind": "file", "value": "run.py"}, ["python", "run.py"], 451)
    assert seen == [451, 451, 451], seen


@check("ladder: rung ordering is what best-so-far rollback compares")
def _l_rungs():
    assert ladder.rung_index("L3") > ladder.rung_index("L1") > ladder.rung_index("L0")
    assert ladder.rung_index("") == -1


# ---------------------------------------------------------------- infra faults
@check("infra: a k8s error surfaces its Status reason, not a raw body")
def _i_status():
    import urllib.error
    body = json.dumps({"kind": "Status", "reason": "Forbidden",
                       "message": 'pods is forbidden: User "sa" cannot create '
                                  'resource "pods" in namespace "envbuild"'}).encode()
    exc = urllib.error.HTTPError("u", 403, "Forbidden", {}, io.BytesIO(body))
    msg = k8s.Client._status_message("POST", "/api/v1/pods", exc)
    # The operator needs the missing rule named. "HTTP 403" alone does not.
    assert "Forbidden" in msg and "cannot create" in msg, msg


@check("infra: builder preflight raises InfraError instead of building blind")
def _i_builder():
    # The Role is missing the rule. Die here, not after a ten-minute build.
    b = mk_builder(client=FakeClient(allow=False))
    try:
        b.check_builder()
        raise AssertionError("a refused access review did not raise")
    except InfraError as exc:
        # Must name the file that actually fixes it -- deploy/rbac.yaml was a
        # plausible-looking path that has never existed.
        assert "deploy/envbuild.yaml" in str(exc), exc


@check("infra: no cluster credential at all is an InfraError naming every option")
def _i_no_cred():
    saved = k8s._SA_DIR
    k8s._SA_DIR = Path("/nonexistent/serviceaccount")
    try:
        k8s.Client.resolve(namespace="envbuild")
        raise AssertionError("missing credential did not raise")
    except InfraError as exc:
        for hint in ("ENVBUILD_K8S_TOKEN", "ServiceAccount", "kubeconfig"):
            assert hint in str(exc), exc
    finally:
        k8s._SA_DIR = saved


@check("infra: auth precedence is explicit token, then ServiceAccount, then kubeconfig")
def _i_auth_order():
    saved = k8s._SA_DIR
    tmp = Path(tempfile.mkdtemp())
    try:
        sa = tmp / "sa"
        sa.mkdir()
        (sa / "token").write_text("sa-token")
        (sa / "ca.crt").write_text("")
        (sa / "namespace").write_text("from-sa")
        k8s._SA_DIR = sa

        # An explicit token outranks a mounted ServiceAccount.
        c = k8s.Client.resolve(token="explicit", api_server="https://api.example")
        assert c.token == "explicit" and c.api_server == "https://api.example"

        # With no explicit token, the ServiceAccount wins -- and supplies the
        # namespace, which is why in-cluster needs no configuration at all.
        c = k8s.Client.resolve()
        assert c.token == "sa-token" and c.namespace == "from-sa"
        assert c.api_server == "https://kubernetes.default.svc"

        # The kubelet rotates the projected token; a long wait must send the
        # new one, not the one read at start (hold-out 6b: viva-munk, 401).
        (sa / "token").write_text("rotated")
        seen = {}
        def fake_open(req, **kw):
            seen["auth"] = req.get_header("Authorization")
            raise OSError("stop here")
        saved_open, k8s.urllib.request.urlopen = k8s.urllib.request.urlopen, fake_open
        try:
            c.api("GET", "/version")
        except Exception:
            pass
        finally:
            k8s.urllib.request.urlopen = saved_open
        assert seen.get("auth") == "Bearer rotated", seen
    finally:
        k8s._SA_DIR = saved
        shutil.rmtree(tmp, ignore_errors=True)


@check("infra: an exec-plugin kubeconfig is refused with a reason, not half-used")
def _i_exec_kubeconfig():
    saved = k8s._SA_DIR
    k8s._SA_DIR = Path("/nonexistent/serviceaccount")
    tmp = Path(tempfile.mkdtemp())
    try:
        kc = tmp / "kubeconfig"
        kc.write_text(json.dumps({          # JSON is valid YAML
            "current-context": "c",
            "contexts": [{"name": "c", "context": {"cluster": "k", "user": "u"}}],
            "clusters": [{"name": "k", "cluster": {"server": "https://api.example"}}],
            "users": [{"name": "u", "user": {"exec": {"command": "kubelogin"}}}],
        }))
        try:
            k8s.Client.resolve(kubeconfig=str(kc))
            raise AssertionError("exec-plugin kubeconfig was accepted")
        except InfraError as exc:
            # Running a helper binary is the shape being removed; say so.
            assert "credential plugin" in str(exc), exc
    finally:
        k8s._SA_DIR = saved
        shutil.rmtree(tmp, ignore_errors=True)


@check("builder: nested registry keeps the job id in the path, flat folds it into the tag")
def _k8s_naming():
    b = mk_builder()
    b.attempt = 3
    assert b._image_name() == "registry:5000/envbuild/job-abc:a3"

    b2 = mk_builder(registry_push="docker.io/mismplatform", flat_registry=True)
    b2.attempt = 3
    assert b2._image_name() == "docker.io/mismplatform/envbuild:job-abc-a3"


@check("k8s: an object name always ends on an alphanumeric, whatever it is built from")
def _k8s_object_name():
    # The real failure: a UUID model id truncated onto a trailing dash, which the
    # API server rejects with one error for the name and one for every label that
    # carries it. Anything the caller hands us gets folded down, not trusted.
    label = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?$")
    for job_id in ("825c3a4f-dec1-4085-a1ae-495d043b1d5a",   # the one that broke
                   "job-2026-09-15-a1b2",                     # the ordinary case
                   "mism:model/1a2b3c",                       # colon and slash
                   "UPPER_CASE_ID",                           # caps, underscore
                   "x" * 80,                                  # longer than the limit
                   "---",                                     # nothing usable at all
                   ""):
        name = k8s.object_name("envbuild", job_id, "a1")
        assert label.match(name), name
        assert len(name) <= 63, (len(name), name)
    # Still unique per call -- two attempts must not collide on one pod name.
    assert k8s.object_name("envbuild", "j", "a1") != k8s.object_name("envbuild", "j", "a1")


@check("k8s: ENVBUILD_POD_SCHEDULING reaches every created pod; unset changes nothing; a typo fails loudly")
def _k8s_pod_scheduling():
    import os   # local: resolve-explore adds a module-level one; keep the merge clean
    # A real Client with api() stubbed: create_pod is where the merge happens, so
    # the FakeClient the builder/verifier checks use would test nothing here.
    c = k8s.Client("https://x", "default")
    c.api = lambda method, path, body=None, **_: body
    pod = {"kind": "Pod", "spec": {"restartPolicy": "Never"}}
    tol = [{"key": "workload", "operator": "Equal", "value": "apps", "effect": "NoSchedule"}]
    sel = {"kubernetes.azure.com/agentpool": "apppool110"}
    saved = os.environ.pop("ENVBUILD_POD_SCHEDULING", None)
    try:
        # Unset: the manifest goes out exactly as built (laptops, other clusters).
        assert c.create_pod(pod)["spec"] == {"restartPolicy": "Never"}
        os.environ["ENVBUILD_POD_SCHEDULING"] = json.dumps({"tolerations": tol, "nodeSelector": sel})
        sent = c.create_pod(pod)["spec"]
        assert sent == {"restartPolicy": "Never", "tolerations": tol, "nodeSelector": sel}, sent
        assert pod["spec"] == {"restartPolicy": "Never"}, "caller's manifest was mutated"
        # A typo'd key would be dropped by the API server and the pod would land
        # on the wrong pool without a word. It must stop the run instead.
        for bad in ('{"nodeselector": {}}', "not json", "[]"):
            os.environ["ENVBUILD_POD_SCHEDULING"] = bad
            try:
                c.create_pod(pod)
                raise AssertionError(f"{bad!r} did not raise")
            except InfraError:
                pass
    finally:
        os.environ.pop("ENVBUILD_POD_SCHEDULING", None)
        if saved is not None:
            os.environ["ENVBUILD_POD_SCHEDULING"] = saved


@check("builder: pod name is a valid, unique k8s object name")
def _k8s_pod_name():
    b = mk_builder(job_id="job-2026-09-14-a10a")
    b.attempt = 2
    name = b._pod_name()
    assert len(name) <= 63, name
    assert re.match(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?$", name), name
    assert name != b._pod_name()          # two calls, two different names


@check("builder: a Kaniko log line maps back to the EnvSpec field")
def _k8s_step_match():
    # Real captured Kaniko output shape (v1.23.2): ANSI-colored INFO line
    # echoing the rendered instruction verbatim, no "Step N/M" header.
    rendered = render(spec())
    pkg_step = next(s for s in rendered.steps if s.kind == "pkg")
    # Kaniko flattens a multi-line rendered instruction onto one INFO line,
    # same as the real captured output did.
    flattened = " ".join(pkg_step.instruction.splitlines())
    logs = "\n".join([
        "\x1b[36mINFO\x1b[0m[0001] Retrieving image manifest python:3.11-slim",
        f"\x1b[36mINFO\x1b[0m[0014] {flattened}",
        "ERROR: Could not find a version that satisfies the requirement",
        "error building image: error building stage: failed to execute command",
    ])
    step = builder.match_kaniko_step(logs, rendered.steps)
    assert step is not None and step.index == pkg_step.index, step


@check("config: an empty env override clears a config.ini value, not just unset")
def _cfg_empty_override():
    # deploy/agent-job.yaml sets ENVBUILD_K8S_TOKEN="" to mean "use the
    # ServiceAccount this pod already has". If empty did not beat config.ini,
    # an in-cluster run would try a stale token instead.
    import os
    import driver
    os.environ["ENVBUILD_K8S_TOKEN"] = ""
    try:
        cfg = driver.load_config(None)
        assert cfg.get("builder", "token") == ""
    finally:
        del os.environ["ENVBUILD_K8S_TOKEN"]


@check("infra: InfraError is not a classifiable failure")
def _i_not_classified():
    # Belt and braces: if one ever reaches the classifier, it must not be dressed
    # up as a repairable model failure with a confident action.
    c = classify.classify('pods is forbidden: User "system:serviceaccount:envbuild:'
                          'envbuild" cannot create resource "pods"', rung="L1")
    assert c.action is None, c


@check("builder: the build pod needs nothing that requires pods/exec")
def _k8s_build_manifest():
    # This is the security result of the whole design, so it is asserted rather
    # than described: one container, no init containers, no sidecar. Anything
    # that reappears here means bytes are moving through the API again, which
    # means the Role needs pods/exec back.
    b = mk_builder()
    b.attempt = 1
    pod = b._pod_manifest("p", "reg/envbuild/j:a1", "/workspace/context", 600)
    spec = pod["spec"]
    assert len(spec["containers"]) == 1, spec["containers"]
    assert "initContainers" not in spec, spec
    assert spec["automountServiceAccountToken"] is False
    assert spec["activeDeadlineSeconds"] == 600
    # Kaniko still writes the digest; the agent reads it off the shared volume.
    args = spec["containers"][0]["args"]
    assert any(a.startswith("--digest-file=") for a in args), args
    assert any(a == "--context=dir:///workspace/context" for a in args), args


@check("builder: the rendered Dockerfile reaches the pod on the work claim")
def _k8s_build_writes_dockerfile():
    tmp = Path(tempfile.mkdtemp())
    try:
        client = FakeClient(exit_code=1, logs="INFO[0003] RUN pip install 'numpy<2'\nERROR")
        b = K8sBuilder("job-abc", client, "registry:5000",
                       work_pvc="envbuild-work", work_mount=str(tmp))
        res = b.build(spec(), "", 600)
        written = (tmp / "job-abc" / "a1" / "Dockerfile").read_text()
        assert written == res.dockerfile and written.startswith("# generated by envbuild")
        # The pod mounts exactly that attempt's directory, so two attempts of the
        # same job cannot read each other's Dockerfile.
        mount = res and client.created[0]["spec"]["containers"][0]["volumeMounts"][0]
        assert mount["subPath"] == "job-abc/a1", mount
        assert client.deleted == [client.created[0]["metadata"]["name"]]
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


@check("verifier: the verify pod is unprivileged, tokenless and network-denied")
def _k8s_verify_manifest():
    tmp = Path(tempfile.mkdtemp())
    try:
        v = mk_verifier(work_mount=str(tmp))
        pod = v._pod_manifest("p", "reg@sha256:x", "/models/mbmm/1.0", ["python", "run.py"],
                              MountContract(), 300, network=False, env={"A": "1"})
        spec_, meta = pod["spec"], pod["metadata"]
        # Model code must not be handed a cluster credential.
        assert spec_["automountServiceAccountToken"] is False
        assert "serviceAccountName" not in spec_
        # `--network none`, as a label the deny-all NetworkPolicy selects.
        assert meta["labels"]["envbuild.io/network"] == "deny"
        sec = spec_["containers"][0]["securityContext"]
        assert sec["allowPrivilegeEscalation"] is False
        assert sec["capabilities"]["drop"] == ["ALL"]
        # Source is mounted read-only: a model cannot rewrite the corpus.
        code = next(m for m in spec_["containers"][0]["volumeMounts"]
                    if m["mountPath"] == MountContract().code_path)
        # Artifacts are laid out <model_id>/<version>/, so the subPath is both
        # segments -- mounting just "mbmm" would verify the wrong version.
        assert code["readOnly"] is True and code["subPath"] == "mbmm/1.0", code
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


@check("verifier: network=True drops the deny label, and L1 mounts no code")
def _k8s_verify_network_and_l1():
    tmp = Path(tempfile.mkdtemp())
    try:
        v = mk_verifier(work_mount=str(tmp))
        on = v._pod_manifest("p", "img", "/models/mbmm/1.0", ["true"], MountContract(),
                             300, network=True, env=None)
        # A pod no policy selects gets traffic; that is what "network on" means.
        assert "envbuild.io/network" not in on["metadata"]["labels"]
        l1 = v._pod_manifest("p", "img", "", ["true"], MountContract(), 300,
                             network=False, env=None)
        paths = [m["mountPath"] for m in l1["spec"]["containers"][0]["volumeMounts"]]
        # L1 proves the image alone. Mounting code here would destroy the rung.
        assert MountContract().code_path not in paths, paths
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


@check("verifier: a pod log is reported as stderr, because k8s merges the streams")
def _k8s_verify_run():
    tmp = Path(tempfile.mkdtemp())
    try:
        client = FakeClient(exit_code=1, logs="ModuleNotFoundError: No module named 'scipy'")
        v = mk_verifier(client=client, work_mount=str(tmp))
        res = v.run("img", "", ["python", "-c", "1"], MountContract(), 300)
        assert not res.ok and res.exit_code == 1
        # The classifier reads stderr; a merged stream in stdout would be invisible.
        assert "ModuleNotFoundError" in res.stderr and res.stdout == ""
        assert classify.classify(res.stderr, rung="L1").failure_class == "MISSING_DEPENDENCY"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


@check("registry: a repository is not mistaken for a host")
def _reg_parse():
    # `mismplatform/envbuild` parsing as host `mismplatform` is how you spend an
    # afternoon, so the host rule is asserted in both directions.
    assert registry.parse_ref("python:3.11-slim") == (
        "registry-1.docker.io", "library/python", "3.11-slim")
    assert registry.parse_ref("mismplatform/envbuild:job-a1") == (
        "registry-1.docker.io", "mismplatform/envbuild", "job-a1")
    assert registry.parse_ref("registry:5000/envbuild/job/x:a2") == (
        "registry:5000", "envbuild/job/x", "a2")
    assert registry.parse_ref("ghcr.io/org/repo@sha256:" + "a" * 64) == (
        "ghcr.io", "org/repo", "sha256:" + "a" * 64)


@check("registry: image size sums the config and every layer")
def _reg_size():
    saved = registry.manifest
    registry.manifest = lambda image, timeout_s=120: (
        "sha256:" + "b" * 64,
        {"mediaType": "application/vnd.oci.image.manifest.v1+json",
         "config": {"size": 7}, "layers": [{"size": 100}, {"size": 2000}]})
    try:
        assert registry.image_size("x:1") == 2107
    finally:
        registry.manifest = saved


@check("registry: an unreadable manifest is None, never a crashed build")
def _reg_size_soft():
    saved = registry.manifest
    def boom(image, timeout_s=120):
        raise registry.RegistryError("401")
    registry.manifest = boom
    try:
        # A missing size must not fail a build that otherwise succeeded.
        assert registry.image_size("x:1") is None
    finally:
        registry.manifest = saved


# ---------------------------------------------------------------- record
@check("record: an incomplete row raises instead of corrupting the dataset")
def _r_guard():
    with tempfile.TemporaryDirectory() as d:
        try:
            record.append_attempt(d, {"job_id": "j", "attempt": 1})
            raise AssertionError("incomplete attempt row accepted")
        except record.RecordError:
            pass
        try:
            record.write_verdict(d, {"job_id": "j", "status": "maybe"})
            raise AssertionError("invalid status accepted")
        except record.RecordError:
            pass


@check("record: complete rows append and read back")
def _r_roundtrip():
    with tempfile.TemporaryDirectory() as d:
        row = {k: None for k in record.ATTEMPT_REQUIRED}
        row.update(model_id="m", job_id="j", attempt=1)
        record.append_attempt(d, row)
        record.append_attempt(d, row)
        assert len(record.read_jsonl(Path(d) / "attempts.jsonl")) == 2
        v = {k: None for k in record.VERDICT_REQUIRED}
        v.update(model_id="m", job_id="j", status="verified")
        assert record.write_verdict(d, v)["status"] == "verified"


# ---------------------------------------------------------------- rev 3: logs / infra / probe / lock
# Every check below is a shape taken from outputs/attempts.jsonl of the first
# corpus run (7 models, 176 attempts). See the review that motivated them for
# the counts; the short version is that 111 rows were UNKNOWN and 51 of those
# were network outages the classifier never saw.
import base64                                          # noqa: E402
import logs                                            # noqa: E402


def _rawjson(*texts: str) -> str:
    """A BuildKit --progress=rawjson frame carrying `texts` as log payloads."""
    entries = [{"vertex": "sha256:" + "0" * 64, "stream": 2,
                "data": base64.b64encode(t.encode()).decode()} for t in texts]
    return json.dumps({"logs": entries})


@check("logs: base64 payloads inside BuildKit rawjson frames are unwrapped")
def _lg_rawjson():
    raw = "\n".join([
        json.dumps({"vertexes": [{"digest": "sha256:" + "1" * 64, "name": "[stage-0 3/7] RUN pip install"}]}),
        _rawjson("WARNING: Retrying (Retry(total=4)) after connection broken by "
                 "'NewConnectionError(...)': /simple/numpy/\n",
                 "ERROR: Could not find a version that satisfies the requirement numpy "
                 "(from versions: none)\n",
                 "ERROR: No matching distribution found for numpy\n"),
    ])
    text = logs.decode(raw)
    assert '"data"' not in text and "vertexes" not in text, text
    assert "No matching distribution found for numpy" in text, text
    assert logs.decode(text) == text, "decode must be idempotent"


@check("logs: a rawjson frame truncated mid-line still yields its intact payloads")
def _lg_truncated():
    frame = _rawjson("Temporary failure resolving 'deb.debian.org'\n", "second payload\n")
    cut = frame[: frame.rfind('"data"') + 40]           # chop inside the last payload
    text = logs.decode(cut)
    assert "Temporary failure resolving" in text, text


@check("logs: Kaniko ANSI + INFO[t] prefixes are stripped, duplicate lines collapse")
def _lg_kaniko():
    raw = ("\x1b[36mINFO\x1b[0m[0014] RUN pip install numpy\n"
           "\x1b[36mINFO\x1b[0m[0015] Taking snapshot of full filesystem...\n"
           "WARNING: retry\nWARNING: retry\nWARNING: retry\n"
           "error building image: exit status 1\n")
    text = logs.decode(raw)
    assert text.splitlines()[0] == "RUN pip install numpy", text
    assert text.count("WARNING: retry") == 1, text
    assert "\x1b" not in text


@check("logs: tail() decodes BEFORE cutting, so the real error survives an 8 KB window")
def _lg_tail():
    noise = json.dumps({"vertexes": [{"digest": "sha256:" + "2" * 64, "name": "x" * 200}]})
    raw = _rawjson("fatal error: libxml/parser.h: No such file or directory\n") + "\n" + \
        "\n".join([noise] * 60)
    assert "libxml/parser.h" not in raw[-8000:]          # the old behaviour lost it
    assert "libxml/parser.h" in logs.tail(raw, 8000)


@check("classify: network/registry outages are INFRA_UNAVAILABLE and route to 'infra'")
def _c_infra():
    cases = [
        # The five shapes the corpus actually contained.
        "WARNING: Retrying (Retry(total=0, connect=None, read=None, redirect=None, status=None)) "
        "after connection broken by 'NewConnectionError('<pip._vendor.urllib3.connection."
        "HTTPSConnection object at 0x7f>: Failed to establish a new connection: [Errno -3] "
        "Temporary failure in name resolution')': /simple/numpy/\n"
        "ERROR: Could not find a version that satisfies the requirement numpy (from versions: none)\n"
        "ERROR: No matching distribution found for numpy",
        "W: Failed to fetch http://deb.debian.org/debian/dists/bookworm/InRelease "
        "Temporary failure resolving 'deb.debian.org'\n"
        "W: Some index files failed to download. They have been ignored, or old ones used instead.\n"
        "E: Unable to locate package graphviz",
        "Warning: unable to access index for repository https://cloud.r-project.org/src/contrib:\n"
        "  cannot open URL 'https://cloud.r-project.org/src/contrib/PACKAGES'\n"
        "Warning message:\npackage 'deSolve' is not available for this version of R",
        "error building image: GET https://index.docker.io/v2/library/python/manifests/3.11-slim: "
        "TOOMANYREQUESTS: You have reached your pull rate limit; toomanyrequests",
        "Failed to pull image: ErrImagePull",
    ]
    for stderr in cases:
        c = classify.classify(stderr)
        assert c.failure_class == "INFRA_UNAVAILABLE", (c, stderr[:80])
        assert c.routes_to == "infra" and c.classified_by == "rule", c
        assert c.action is None, "infra failures have no spec repair"
    # ... and wrapped in a rawjson stream, exactly as the corpus recorded them.
    c = classify.classify(_rawjson(cases[0]))
    assert c.failure_class == "INFRA_UNAVAILABLE", c


@check("classify: 'from versions: none' is never an UNPIN_PKG (rev 3) and never an outage by itself (hold-out 1)")
def _c_none_versions():
    # UNPIN_PKG on this text was the single most damaging false repair in the
    # corpus: it stripped the author's exact `vivarium-core==1.6.0` to fix DNS.
    # Rev 3 then over-corrected to INFRA_UNAVAILABLE, and the hold-out pass
    # closed 7 jobs as `error` on names that simply do not exist on PyPI.
    # Without a network marker the text means "no such project": no unpin,
    # no infra retry -- a typed UNKNOWN_DISTRIBUTION for the agent to act on.
    c = classify.classify("ERROR: Could not find a version that satisfies the requirement "
                          "vivarium-core==1.6.0 (from versions: none)\n"
                          "ERROR: No matching distribution found for vivarium-core==1.6.0")
    assert c.failure_class == "UNKNOWN_DISTRIBUTION" and c.action != "UNPIN_PKG", c
    # A real conflict lists what the index *did* have.
    c = classify.classify("ERROR: Could not find a version that satisfies the requirement "
                          "numpy==999 (from versions: 1.26.4, 2.0.0)\n"
                          "ERROR: No matching distribution found for numpy==999")
    assert (c.failure_class, c.action) == ("DEP_RESOLUTION_CONFLICT", "UNPIN_PKG"), c


@check("classify: a missing shared library maps soname -> Debian runtime package")
def _c_soname():
    # 17 corpus rows, all UNKNOWN: opencv wheels link libGL/libxcb/libgthread
    # that -slim bases do not ship. The old `build_mode` regex wanted `.so:` and
    # would have routed to SWITCH_INSTALL_MODE -- wrong on both counts.
    for so, pkg in [("libxcb.so.1", "libxcb1"), ("libGL.so.1", "libgl1"),
                    ("libgthread-2.0.so.0", "libglib2.0-0")]:
        c = classify.classify(f"somemod: ImportError: {so}: cannot open shared object file: "
                              f"No such file or directory", rung="L1")
        assert (c.failure_class, c.action, c.arg) == ("MISSING_SYSTEM_LIB", "ADD_APT_PKG", pkg), c
    # cv2 is a known family: one action names all of it (rev 4.1).
    c = classify.classify("cv2: ImportError: libxcb.so.1: cannot open shared object file", rung="L1")
    assert c.arg == classify.SONAME_BUNDLE["cv2"], c
    # Unmapped soname: class only, so the agent picks the package.
    c = classify.classify("ImportError: libfoo.so.9: cannot open shared object file")
    assert (c.failure_class, c.action) == ("MISSING_SYSTEM_LIB", None), c
    # The model's own compiled extension failing under mounted mode is still a
    # build-mode problem, not an apt problem.
    c = classify.classify("ImportError: /model/mypkg/_ext.cpython-311-x86_64-linux-gnu.so: "
                          "cannot open shared object file", rung="L2")
    assert (c.failure_class, c.action) == ("BUILD_MODE_MISMATCH", "SWITCH_INSTALL_MODE"), c


@check("classify: numpy-2 removed attributes are an ABI_MISMATCH with a deterministic pin")
def _c_numpy2():
    c = classify.classify("pint: AttributeError: module 'numpy' has no attribute 'cumproduct'", rung="L1")
    assert (c.failure_class, c.action, c.arg) == ("ABI_MISMATCH", "PIN_PKG", "numpy<2"), c


@check("classify: R install failures split into not-available / build-failed / network")
def _c_r_install():
    c = classify.classify("Warning message:\npackage 'deSolve' is not available for this version of R")
    assert (c.failure_class, c.arg) == ("MISSING_DEPENDENCY", "deSolve"), c
    c = classify.classify("ERROR: compilation failed for package 'Rcpp'\n"
                          "installation of package 'Rcpp' had non-zero exit status")
    assert (c.failure_class, c.arg) == ("COMPILE_ERROR", "Rcpp"), c


@check("classify: R CMD INSTALL naming a missing Import is MISSING_DEPENDENCY -> ADD_PKG")
def _c_r_dependency():
    c = classify.classify("ERROR: dependency ‘deSolve’ is not available for package ‘mbmm’\n"
                          "* removing ‘/usr/local/lib/R/site-library/mbmm’", rung="L0")
    assert (c.failure_class, c.action, c.arg) == ("MISSING_DEPENDENCY", "ADD_PKG", "deSolve"), c


@check("classify: a base with no interpreter is BASE_IMAGE_MISMATCH -> CHANGE_BASE_IMAGE")
def _c_no_interpreter():
    # 8 corpus rows: ubuntu:24.04 chosen for a repo whose language the scan
    # missed, then the pip bootstrap ran `python` on an image without one.
    c = classify.classify("/bin/sh: 1: python: not found", rung="L0")
    assert (c.failure_class, c.action, c.arg) == ("BASE_IMAGE_MISMATCH", "CHANGE_BASE_IMAGE", "python:3.11-slim"), c
    c = classify.classify("/bin/sh: 1: Rscript: not found")
    assert c.arg == "rocker/r-ver:4.4.1", c


@check("classify: a malformed image reference is SPEC_INVALID, not UNKNOWN")
def _c_spec_invalid():
    c = classify.classify("error building image: could not parse reference: rocker/r-ver:4.4.1@sha256:f3ef")
    assert c.failure_class == "SPEC_INVALID" and c.routes_to == "retry", c


@check("classify: the L1 probe's 'distribution not installed' is MISSING_DEPENDENCY -> ADD_PKG")
def _c_dist_missing():
    c = classify.classify("scipy: PackageNotFoundError: distribution 'scipy' is not installed", rung="L1")
    assert (c.failure_class, c.action, c.arg) == ("MISSING_DEPENDENCY", "ADD_PKG", "scipy"), c


@check("classify: ROUTING and the taxonomy spec agree on every class")
def _c_routing_spec():
    spec_text = (ROOT / "specs" / "failure_taxonomy.md").read_text(encoding="utf-8")
    for cls in classify.ROUTING:
        assert f"`{cls}`" in spec_text, f"{cls} is in ROUTING but not in specs/failure_taxonomy.md"


@check("renderer: every RUN opens with a step marker naming index, kind and field")
def _r_markers():
    rendered = render(spec(pre_install=["echo pre"]))
    for st in rendered.steps:
        if st.instruction.startswith("RUN "):
            m = envspec_mod._STEP_MARKER_RE.search(st.instruction)
            assert m and (int(m.group(1)), m.group(2), m.group(3)) == (st.index, st.kind, st.field), st
        else:
            assert "::envbuild::" not in st.instruction, st


@check("builder: the last step marker in a log attributes the failure, whatever the executor printed")
def _bd_marker_attr():
    rendered = render(spec())
    pkg = next(s for s in rendered.steps if s.kind == "pkg")
    apt = next(s for s in rendered.steps if s.kind == "apt")
    # No instruction echo at all -- only the markers the commands themselves
    # printed, as an executor that swallows its own echo would leave behind.
    text = "\n".join([f"::envbuild::step={apt.index} kind=apt field=apt_packages",
                      "Get:1 http://deb.debian.org bookworm InRelease",
                      f"::envbuild::step={pkg.index} kind=pkg field=pkg_specs",
                      "ERROR: No matching distribution found for numpy<2"])
    st = builder.match_kaniko_step(text, rendered.steps)
    assert st is not None and (st.index, st.field) == (pkg.index, "pkg_specs"), st
    # And through a rawjson stream, where the first corpus run saw nothing.
    st = builder.match_kaniko_step(_rawjson(text), rendered.steps)
    assert st is not None and st.index == pkg.index, st


@check("renderer: bootstrap is pinned, pip caches are off, labels render last")
def _r_hygiene():
    text = render(spec(), labels={"io.envbuild.model_id": "bench:mbmm"}).text
    for pin in envspec_mod.BOOTSTRAP_PINS:
        assert pin in text, pin
    assert "pip install --upgrade pip setuptools wheel" not in text
    assert "PIP_NO_CACHE_DIR=1" in text and "PYTHONDONTWRITEBYTECODE=1" in text
    assert text.rstrip().splitlines()[-1].strip().startswith("io.envbuild.") or \
        "LABEL" in text.rstrip().splitlines()[-1], text
    assert "io.envbuild.model_id=bench:mbmm" in text
    # Labels never enter the spec hash: same spec, same layers, different job.
    assert spec().hash() == spec().hash()
    a = render(spec(), labels={"io.envbuild.job": "a"}).steps
    b = render(spec(), labels={"io.envbuild.job": "b"}).steps
    assert [s.instruction for s in a[:-1]] == [s.instruction for s in b[:-1]]


@check("renderer: the spec's own env_vars beat the hygiene defaults")
def _r_env_override():
    text = render(spec(env_vars={"PIP_NO_CACHE_DIR": "0"})).text
    assert "PIP_NO_CACHE_DIR=0" in text and "PIP_NO_CACHE_DIR=1" not in text


@check("ladder: L1 receives distribution names and resolves modules inside the image")
def _l_dists():
    s = spec(pkg_specs=["scikit-learn", "PyYAML", "numpy<2", "pip", "vivarium-core==0.0.34"])
    assert ladder.dist_names(s) == ["numpy", "pyyaml", "scikit-learn", "vivarium-core"]
    calls = []

    class Rec:
        def run(self, image_ref, code_ref, cmd, mount, timeout_s, env=None, **kw):
            calls.append(env)
            return verifier.RunResult(True, 0, "L1 ok")
    ladder.run_l1(Rec(), "img@sha256:x", s, 60)
    env = calls[0]
    assert env["ENVBUILD_DISTS"] == "numpy,pyyaml,scikit-learn,vivarium-core", env
    # The table's guess rides along, per dist, for metadata that names no module.
    assert "vivarium-core=vivarium" in env["ENVBUILD_MODS"] and "pyyaml=yaml" in env["ENVBUILD_MODS"]
    assert "packages_distributions" in env["ENVBUILD_PROBE"]
    assert "ENVBUILD_LOCK_BEGIN" in env["ENVBUILD_PROBE"]


@check("ladder: the L1 probe runs against this interpreter and emits a parseable lockfile")
def _l_probe_local():
    # Execute the probe payload in-process, the way the runner does in the pod,
    # against distributions this test environment certainly has.
    import io as _io
    import contextlib
    import os as _os
    env = {"ENVBUILD_DISTS": "pyyaml,definitely-not-a-real-dist", "ENVBUILD_MODS": "pyyaml=yaml"}
    out, err = _io.StringIO(), _io.StringIO()
    saved = dict(_os.environ)
    _os.environ.update(env)
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                exec(ladder._L1_PROBE, {"os": _os})
            except SystemExit as e:
                assert e.code == 1
    finally:
        _os.environ.clear()
        _os.environ.update(saved)
    assert "PackageNotFoundError: distribution 'definitely-not-a-real-dist' is not installed" in err.getvalue(), err.getvalue()
    assert "yaml" not in err.getvalue(), "an installed dist must resolve its module from metadata"
    # Now the passing case, which must print the lock block.
    _os.environ["ENVBUILD_DISTS"] = "pyyaml"
    out = _io.StringIO()
    try:
        with contextlib.redirect_stdout(out):
            exec(ladder._L1_PROBE, {"os": _os})
    finally:
        _os.environ.clear()
        _os.environ.update(saved)
    lock = ladder.parse_lockfile(out.getvalue())
    assert lock and lock["format"] == "pip" and lock["sha256"].startswith("sha256:"), lock
    assert any(e.startswith("pyyaml==") for e in lock["entries"]), lock["entries"][:5]


@check("ladder: climb records the lockfile from L1 stdout")
def _l_lock_in_notes():
    class V:
        code_ref = "/models/m/1.0"

        def run(self, image_ref, code_ref, cmd, mount, timeout_s, env=None, **kw):
            probe = (env or {}).get("ENVBUILD_PROBE", "")
            if "ENVBUILD_DISTS" in probe:       # L1
                return verifier.RunResult(True, 0, "L1 ok\nENVBUILD_LOCK_BEGIN pip\nnumpy==1.26.4\nENVBUILD_LOCK_END\n")
            return verifier.RunResult(False, 1, "", "ENVBUILD_ENTRYPOINT_MISSING: /model/run.py")

        def outputs_listing(self):
            return []
    res = ladder.climb(V(), "img", "/models/m/1.0", spec(), {"kind": "file", "value": "run.py"},
                       "python run.py", 60)
    assert res.reached == "L1" and res.notes["lockfile"]["entries"] == ["numpy==1.26.4"], res.notes


@check("patch: ADD_PRE_INSTALL_CMD refuses the shims and workarounds the corpus produced")
def _p_pre_install_guard():
    # Verbatim (trimmed) from attempts.jsonl action_taken.arg.
    refused = [
        "python -c 'import site; open(site.getsitepackages()[0] + \"/ipython.py\", \"w\")"
        ".write(\"from IPython import *\\n\")'",
        "mkdir -p /usr/local/lib/python3.9/site-packages/opencv_python && printf '%s\\n' "
        "'from cv2 import *' > /usr/local/lib/python3.9/site-packages/opencv_python/__init__.py",
        "echo '151.101.0.223 pypi.org files.pythonhosted.org' >> /etc/hosts",
        "Rscript -e 'install.packages(\"deSolve\", repos=\"https://cloud.r-project.org\")'",
        "pip install https://files.pythonhosted.org/packages/source/v/vivarium-cell/vivarium-cell-0.0.23.tar.gz",
        "ln -s /usr/bin/python3 /usr/local/bin/python",
    ]
    for cmd in refused:
        assert patch.forbidden_pre_install(cmd), cmd
        try:
            patch.apply(spec(), "ADD_PRE_INSTALL_CMD", cmd)
            raise AssertionError(f"accepted: {cmd}")
        except patch.PatchError:
            pass
    # Legitimate environment preparation still goes through.
    for cmd in ["mkdir -p /root/.cache/R", "pip config set global.timeout 120",
                "printf 'Acquire::Retries \"5\";\\n' > /etc/apt/apt.conf.d/80-retries",
                "mkdir -p /model && ln -s /model/biomodels/coreClock/dat /model/dat"]:
        assert patch.forbidden_pre_install(cmd) is None, cmd
        patch.apply(spec(), "ADD_PRE_INSTALL_CMD", cmd)


@check("driver: infra-failed attempts are not charged against the budget")
def _d_infra_budget():
    cfg = driver.load_config(None)
    st = {"attempt": 4, "infra_retries": 2, "infra_seconds": 900.0,
          "started_at": __import__("time").time() - 1000, "closed": False}
    assert driver.charged_attempts(st) == 2
    assert driver._budget_check(cfg, st) is None, "2 charged of 5, 100 s net of infra"
    st["infra_retries"] = 0
    assert driver._budget_check(cfg, st) is None
    st["attempt"] = 5
    assert "attempt budget" in driver._budget_check(cfg, st)


@check("driver: the attempt deadline is derived from the pod budgets, not a magic number")
def _d_deadline():
    cfg = driver.load_config(None)
    d = driver.attempt_deadline_s(cfg)
    assert d == (cfg.getint("budgets", "build_timeout_s") + 2 * cfg.getint("budgets", "verify_timeout_s")
                 + cfg.getint("budgets", "l3_timeout_max_s") + 180)
    assert d < 36000, "the 10-hour attempt in the first corpus must be impossible to record as anything but TIMEOUT"


@check("driver: model ids must look like <scheme>:<path>")
def _d_model_id():
    ok = ["mism:model/mbmm", "bench:tumor-tcell", "local:repo_name"]
    bad = ["gpt-5.6-luna", "anthropic/claude-opus-4-5", "mbmm", ""]
    for m in ok:
        assert driver._MODEL_ID.match(m), m
    for m in bad:
        assert not driver._MODEL_ID.match(m), m


@check("driver: run provenance is read from the environment onto every row")
def _d_provenance():
    import os as _os
    _os.environ.update({"ENVBUILD_RUN_ID": "run-42", "AI_MODEL": "some/model", "ENVBUILD_CACHE_REPO": ""})
    try:
        cfg = driver.load_config(None)
        prov = driver.run_provenance(cfg)
        assert prov["run_id"] == "run-42" and prov["agent_model"] == "some/model", prov
        assert prov["kaniko_image"].startswith("gcr.io/kaniko-project/executor:"), prov
    finally:
        for k in ("ENVBUILD_RUN_ID", "AI_MODEL", "ENVBUILD_CACHE_REPO"):
            _os.environ.pop(k, None)


@check("builder: Kaniko layer cache is off by default and on when a cache repo is configured")
def _bd_cache_flag():
    off = mk_builder()._pod_manifest("p", "img:t", "/workspace/context", 60)
    args = off["spec"]["containers"][0]["args"]
    assert "--cache=false" in args and not any(a.startswith("--cache-repo") for a in args)
    on = mk_builder(cache_repo="docker.io/mismplatform/envbuild-cache")._pod_manifest("p", "img:t", "/workspace/context", 60)
    args = on["spec"]["containers"][0]["args"]
    assert "--cache=true" in args and "--cache-repo=docker.io/mismplatform/envbuild-cache" in args


@check("record: rev-3 rows carry provenance, charge and lockfile fields")
def _r_rev3_fields():
    for k in ("run", "charged", "lockfile_sha256"):
        assert k in record.ATTEMPT_REQUIRED, k
    for k in ("run", "charged_attempts", "lockfile_sha256"):
        assert k in record.VERDICT_REQUIRED, k


# ---------------------------------------------------------------- rev 4: repo examples / annotation corrections
# Success is "the container runs the example the repo itself provides". These
# checks build small repos on disk in the shapes the 7-model corpus has.
import yaml                                            # noqa: E402
import examples                                        # noqa: E402


def _repo(tree: dict[str, str]) -> Path:
    root = Path(tempfile.mkdtemp(prefix="envbuild-ex-"))
    for rel, text in tree.items():
        f = root / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text, encoding="utf-8")
    return root


def _files(root: Path) -> list[str]:
    return [p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()]


@check("examples: README run lines are discovered, install lines and prose are not")
def _ex_readme():
    root = _repo({
        "README.md": "Install:\n```bash\npip install -e .\n```\nRun the quick demo:\n```python\n"
                     "uv run python sim/run_demo.py --steps 10\n$ pytest -m 'not slow'\n```\n"
                     "Then python is great. Reproduce the paper:\n```\npython scripts/reproduce_paper.py\n```\n",
        "sim/run_demo.py": "print('hi')\n", "scripts/reproduce_paper.py": "pass\n",
        "tests/test_x.py": "def test_a(): pass\n", "pytest.ini": "[pytest]\nmarkers = slow\n",
    })
    ex = examples.discover(root, _files(root))
    cmds = [e["command"] for e in ex]
    assert "python sim/run_demo.py --steps 10" in cmds, cmds          # `uv run` stripped: the image is the env
    assert "pytest -m 'not slow'" in cmds, cmds
    assert not any(c.startswith("pip") for c in cmds), cmds
    assert not any("python is great" in c for c in cmds), cmds
    tiers = {e["command"]: e["tier"] for e in ex}
    assert tiers["python scripts/reproduce_paper.py"] == "full", tiers
    assert tiers["python sim/run_demo.py --steps 10"] == "smoke", tiers
    assert ex[0]["source"] == "README.md", "README order is the author's ranking"


@check("examples: a documented script that no longer exists is not an example")
def _ex_missing_file():
    root = _repo({"README.md": "```\npython gone.py\npython here.py\n```\n", "here.py": ""})
    cmds = [e["command"] for e in examples.discover(root, _files(root))]
    assert cmds == ["python here.py"], cmds


@check("examples: inst/examples and testthat are discovered for an R package; infra scripts are skipped")
def _ex_r_layout():
    root = _repo({"DESCRIPTION": "Package: mbmm\n", "inst/examples/01_demo.R": "cat('x')\n",
                  "tests/testthat.R": "library(testthat)\n", "tests/testthat/test-a.R": "",
                  "scripts/ec2_cluster.py": "", "scripts/build_and_push_image.py": ""})
    cmds = [e["command"] for e in examples.discover(root, _files(root))]
    assert "Rscript inst/examples/01_demo.R" in cmds, cmds
    assert "Rscript -e 'testthat::test_local()'" in cmds, cmds
    assert not any("ec2" in c or "push" in c for c in cmds), cmds


@check("examples: structural candidates are the fallback when nothing is documented")
def _ex_structure_fallback():
    root = _repo({"biomodels/coreClock/run_clock_model.py": "import numpy as np\n"
                  "params = np.loadtxt('dat/params.txt')\n", "biomodels/coreClock/dat/params.txt": "1\n"})
    ex = examples.discover(root, _files(root), candidates=["biomodels\\coreClock\\run_clock_model.py"])
    assert ex == [{"command": "python biomodels/coreClock/run_clock_model.py", "source": "structure",
                   "tier": "smoke", "file": "biomodels/coreClock/run_clock_model.py", "placeholders": False}], ex


@check("examples: derive_workdir fires only for script-relative data paths (circadian-clock)")
def _ex_workdir():
    root = _repo({"biomodels/coreClock/run_clock_model.py": "import numpy as np\n"
                  "y0 = np.loadtxt(\"dat/y0.txt\")\n", "biomodels/coreClock/dat/y0.txt": "0\n",
                  "pkg/main.py": "open('data/root.csv')\n", "data/root.csv": "a\n",
                  "pkg/nodata.py": "print(1)\n"})
    assert examples.derive_workdir(root, "biomodels/coreClock/run_clock_model.py") == "biomodels/coreClock"
    assert examples.derive_workdir(root, "pkg/main.py") is None, "resolves from the root already"
    assert examples.derive_workdir(root, "pkg/nodata.py") is None
    assert examples.derive_workdir(root, None) is None


@check("examples: check_annotation flags the corpus's actual annotation defects")
def _ex_findings():
    root = _repo({"README.md": "```\npython chemotaxis/experiments/paper_experiments.py 7b\n```\n",
                  "chemotaxis/experiments/paper_experiments.py": "", "inst/examples/01.R": ""})
    ex = examples.discover(root, _files(root))
    ann = {"entry_points": [
        {"command": "R"},                                                       # mbmm
        {"command": "GAMA GUI: open HybridTB.gaml"},                            # hybrid-model-tb
        {"command": "python chemotaxis/processes/gone.py"},                     # file missing
        {"command": "python chemotaxis/experiments/paper_experiments.py <EXPERIMENT>"},  # placeholder
    ]}
    codes = {(f["code"], f["entry"]): f for f in examples.check_annotation(root, ann, ex)}
    assert ("not_a_command", "R") in codes
    assert ("not_a_command", "GAMA GUI: open HybridTB.gaml") in codes
    assert ("file_missing", "python chemotaxis/processes/gone.py") in codes
    ph = codes[("placeholder_args", "python chemotaxis/experiments/paper_experiments.py <EXPERIMENT>")]
    assert ph["suggestion"] == "python chemotaxis/experiments/paper_experiments.py 7b", ph
    assert not any(c == "headline_missing" for c, _ in codes), "the headline's file IS among the entries"
    # No entry points at all, but the repo has examples.
    f = examples.check_annotation(root, {}, ex)
    assert f and f[0]["code"] == "no_entry_points" and f[0]["suggestion"]


@check("examples: grounded() accepts documented examples and existing scripts, refuses the rest")
def _ex_grounded():
    root = _repo({"README.md": "```\npytest -m 'not slow'\n```\n", "tests/test_a.py": "",
                  "run.py": "", "pytest.ini": "[pytest]\nmarkers = slow\n"})
    ex = examples.discover(root, _files(root))
    assert examples.grounded(root, "pytest -m 'not slow'", ex) is None
    assert examples.grounded(root, "python run.py --steps 5", ex) is None
    assert examples.grounded(root, "python nope.py", ex)
    assert examples.grounded(root, "python run.py <N>", ex)
    assert examples.grounded(root, "R", ex)
    assert examples.grounded(root, "some_console_script --flag", ex), "no script, not documented"


@check("driver: choose_entry prefers a runnable annotation entry, else the repo's smoke example")
def _d_choose_entry():
    ev = {"examples": [{"command": "python scripts/reproduce.py", "tier": "full", "source": "README.md",
                        "placeholders": False},
                       {"command": "pytest", "tier": "smoke", "source": "tests", "placeholders": False}]}
    ann = {"entry_points": [{"command": "R"}, {"command": "Rscript inst/examples/01.R"}]}
    findings = [{"code": "not_a_command", "entry": "R"}]
    cmd, src, corr = driver.choose_entry(ann, ev, findings)
    assert (cmd, src, corr) == ("Rscript inst/examples/01.R", "annotation", None)
    ann = {"entry_points": [{"command": "R"}]}
    cmd, src, corr = driver.choose_entry(ann, ev, findings)
    # Decision 2026-10-07: a test suite never counts as the example, so a README
    # script tiered `full` (the only documented run) is chosen before `pytest`.
    assert (cmd, src) == ("python scripts/reproduce.py", "repo_example") and corr["was"] == "R" and corr["outcome"] == "pending", corr
    ev["examples"].pop(0)                              # nothing documented but the tests
    assert driver.choose_entry(ann, ev, findings)[0] == "pytest"
    cmd, src, corr = driver.choose_entry({}, {"examples": []}, [])
    assert (cmd, src, corr) == ("", "none", None)


@check("driver: init records entry source, findings and the workdir correction")
def _d_init_corrections():
    root = _repo({"biomodels/coreClock/run_clock_model.py": "import numpy as np\n"
                  "y0 = np.loadtxt(\"dat/y0.txt\")\n", "biomodels/coreClock/dat/y0.txt": "0\n",
                  "metadata-package/execution.yaml":
                      "execution:\n  language: python\n  entry_points:\n"
                      "    - command: python biomodels/coreClock/run_clock_model.py\n"})
    outdir = Path(tempfile.mkdtemp(prefix="envbuild-out-"))
    cfg = driver.load_config(None)
    cfg.set("paths", "outputs", str(outdir))
    saved = baseselect.resolve_digest
    baseselect.resolve_digest = lambda img: "sha256:" + "d" * 64
    try:
        import io as _io, contextlib
        buf = _io.StringIO()
        ns = type("A", (), {"repo": str(root), "annotation": None, "model_id": "bench:clock", "job_id": "job-t-clock"})
        with contextlib.redirect_stdout(buf):
            driver.cmd_init(ns, cfg)
    finally:
        baseselect.resolve_digest = saved
    st = driver.load_state(cfg, "job-t-clock")
    assert st["entrypoint_source"] == "annotation" and st["command"] == "python biomodels/coreClock/run_clock_model.py"
    assert st["spec"]["mount"]["workdir"] == "/model/biomodels/coreClock", st["spec"]["mount"]
    wd = [c for c in st["annotation_corrections"] if c["field"] == "mount.workdir"]
    assert wd and wd[0]["applied_by"] == "init" and wd[0]["outcome"] == "pending", st["annotation_corrections"]
    assert any(f["code"] == "needs_workdir" for f in st["annotation_findings"])
    out = json.loads(buf.getvalue())
    assert out["entrypoint_source"] == "annotation" and out["annotation_corrections"] == st["annotation_corrections"]


@check("driver: correction outcomes follow the rung; unverified ones never reach the patch file")
def _d_correction_outcomes():
    def st(*outs):
        return {"annotation_corrections": [{"field": "f", "was": "a", "now": "b", "outcome": o} for o in outs]}
    s = st("pending"); driver.resolve_corrections(s, "L3", True, None)
    assert s["annotation_corrections"][0]["outcome"] == "verified"
    s = st("pending"); driver.resolve_corrections(s, "L2", False, "RUNTIME_ERROR")
    assert s["annotation_corrections"][0]["outcome"] == "helped"
    s = st("pending"); driver.resolve_corrections(s, "L1", False, "ENTRYPOINT_UNKNOWN")
    assert s["annotation_corrections"][0]["outcome"] == "rejected"
    s = st("pending"); driver.resolve_corrections(s, "L0", False, "UNKNOWN")
    assert s["annotation_corrections"][0]["outcome"] == "pending", "L0 says nothing about the entry"
    s = st("pending", "helped"); fin = driver.finalize_corrections(s)
    assert [c["outcome"] for c in fin] == ["unverified", "helped"]
    outdir = Path(tempfile.mkdtemp(prefix="envbuild-out-"))
    cfg = driver.load_config(None); cfg.set("paths", "outputs", str(outdir))
    state = {"job_id": "job-t-p", "model_id": "bench:x", "code_revision": "abc", "annotation_path": None,
             "annotation_findings": []}
    assert driver.write_annotation_patch(cfg, state, [{"field": "f", "now": "b", "outcome": "rejected"}]) is None
    path = driver.write_annotation_patch(cfg, state, fin)
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))["annotation_patch"]
    assert doc["schema"] == "envbuild-annotation-patch/1" and len(doc["changes"]) == 1
    assert doc["changes"][0]["outcome"] == "helped"


@check("patch: SET_ENTRYPOINT sets the spec's entrypoint and is in the enum")
def _p_set_entrypoint():
    r = patch.apply(spec(), "SET_ENTRYPOINT", "python run.py --steps 10")
    assert r.spec.entrypoint == ["python", "run.py", "--steps", "10"] and not r.needs_digest
    try:
        patch.apply(spec(), "SET_ENTRYPOINT", "")
        raise AssertionError("empty accepted")
    except patch.PatchError:
        pass


@check("driver: L3 gets its own timeout, sized by the annotation when it says so")
def _d_l3_timeout():
    cfg = driver.load_config(None)
    st = {"command": "python run.py", "annotation": {"entry_points": [{"command": "python run.py"}]}}
    assert driver.l3_timeout_s(cfg, st) == cfg.getint("budgets", "l3_timeout_s") == 600
    st["annotation"]["entry_points"][0]["expected_runtime_s"] = 400
    assert driver.l3_timeout_s(cfg, st) == 660                     # 1.5x + 60 s
    st["annotation"]["entry_points"][0]["expected_runtime_s"] = 100000
    assert driver.l3_timeout_s(cfg, st) == cfg.getint("budgets", "l3_timeout_max_s")
    assert driver.attempt_deadline_s(cfg) > cfg.getint("budgets", "l3_timeout_max_s")


@check("ladder: the lockfile is found when the verifier returns a merged log stream (K8s)")
def _l_lock_merged_stream():
    class V:
        def run(self, image_ref, code_ref, cmd, mount, timeout_s, env=None, **kw):
            probe = (env or {}).get("ENVBUILD_PROBE", "")
            if "ENVBUILD_DISTS" in probe:
                # K8sVerifier shape: stdout empty, everything in stderr.
                return verifier.RunResult(True, 0, "", "L1 ok: 3 distributions probed\nENVBUILD_LOCK_BEGIN pip\nnumpy==1.26.4\npint==0.19.2\nENVBUILD_LOCK_END\n")
            return verifier.RunResult(False, 1, "", "ENVBUILD_ENTRYPOINT_MISSING: x")

        def outputs_listing(self):
            return []
    res = ladder.climb(V(), "img", "/models/m/1.0", spec(), {"kind": "file", "value": "run.py"}, "python run.py", 60)
    assert res.notes["lockfile"] and res.notes["lockfile"]["entries"] == ["numpy==1.26.4", "pint==0.19.2"], res.notes


@check("ladder: climb passes l3_timeout_s to L3 only and records it")
def _l_l3_timeout():
    seen = []

    class V:
        def run(self, image_ref, code_ref, cmd, mount, timeout_s, env=None, **kw):
            seen.append(timeout_s)
            probe = (env or {}).get("ENVBUILD_PROBE", "")
            if "ENVBUILD_DISTS" in probe:
                return verifier.RunResult(True, 0, "ENVBUILD_LOCK_BEGIN pip\nnumpy==1.0\nENVBUILD_LOCK_END")
            return verifier.RunResult(True, 0, "ok")

        def outputs_listing(self):
            return ["out.csv"]
    res = ladder.climb(V(), "img", "/models/m/1.0", spec(), {"kind": "file", "value": "run.py"},
                       "python run.py", 60, l3_timeout_s=900)
    assert res.reached == "L3" and seen == [60, 60, 900], seen
    assert res.notes["l3_timeout_s"] == 900


@check("record: rev-4 fields are required on rows")
def _r_rev4_fields():
    for k in ("entrypoint_used", "entrypoint_source"):
        assert k in record.ATTEMPT_REQUIRED and k in record.VERDICT_REQUIRED, k
    assert "annotation_corrections" in record.VERDICT_REQUIRED


# ---------------------------------------------------------------- rev 4.1: what the first live pass (aks-rev4-1) taught
# Every shape below is the actual error text of a job in that pass.

@check("ladder: a relative script is anchored to code_path when workdir moves (chemotaxis a4, spatio-flux a2, clock a1)")
def _l_resolve_command():
    import dataclasses as _dc
    m0 = MountContract()
    mv = _dc.replace(m0, workdir="/outputs")
    assert ladder.resolve_command("python chemotaxis/processes/x.py", m0) == ["python", "chemotaxis/processes/x.py"]
    assert ladder.resolve_command("python chemotaxis/processes/x.py", mv) == ["python", "/model/chemotaxis/processes/x.py"]
    assert ladder.resolve_command("python -u scripts/run.py cfg.py", mv) == ["python", "-u", "/model/scripts/run.py", "cfg.py"]
    assert ladder.resolve_command("Rscript inst/examples/01.R", _dc.replace(m0, workdir="/model/x")) == ["Rscript", "/model/inst/examples/01.R"]
    assert ladder.resolve_command("python -m pytest tests", mv) == ["python", "-m", "pytest", "tests"]
    assert ladder.resolve_command("python /model/scripts/x.py", mv) == ["python", "/model/scripts/x.py"]
    assert ladder.resolve_command("pytest -m 'not slow'", mv) == ["pytest", "-m", "not slow"]
    # and run_l3 uses it
    seen = {}

    class V:
        def run(self, image_ref, code_ref, cmd, mount, timeout_s, **kw):
            seen["cmd"] = cmd
            return verifier.RunResult(True, 0, "", "")

        def outputs_listing(self):
            return []
    ladder.run_l3(V(), "img", "/models/m/1.0", EnvSpec(**{**spec().to_dict(), "mount": mv}) if False else
                  _dc.replace(spec(), mount=mv), "python biomodels/coreClock/run_clock_model.py", 60)
    assert seen["cmd"] == ["python", "/model/biomodels/coreClock/run_clock_model.py"], seen


@check("examples: grounded() accepts the in-container absolute form (spatio-flux, chemotaxis refusals)")
def _ex_grounded_abs():
    root = _repo({"scripts/reproduce.py": ""})
    assert examples.grounded(root, "python /model/scripts/reproduce.py", []) is None
    assert examples.grounded(root, "python /model/scripts/gone.py", []) == "scripts/gone.py does not exist in the repo"
    assert "outside /model" in examples.grounded(root, "python /opt/x.py", [])
    assert examples.grounded(root, "python /code/scripts/reproduce.py", [], code_path="/code") is None


@check("classify: pip's Requires-Python hint -> CHANGE_INTERPRETER_VERSION, not UNPIN (tumor-tcell a1)")
def _c_requires_python():
    text = ("ERROR: Ignored the following versions that require a different python version: "
            "1.5.7 Requires-Python >=3.9, <3.12; 1.6.0 Requires-Python >=3.9, <3.12\n"
            "ERROR: Could not find a version that satisfies the requirement vivarium-core==1.6.0 "
            "(from versions: 0.0.1, 1.5.6)\nERROR: No matching distribution found for vivarium-core==1.6.0")
    c = classify.classify(text, rung="L0")
    assert (c.failure_class, c.action, c.arg) == ("DEP_RESOLUTION_CONFLICT", "CHANGE_INTERPRETER_VERSION", "3.11"), c
    # no hint -> the old behaviour
    c = classify.classify("ERROR: Could not find a version that satisfies the requirement foo==9 (from versions: 1.0)\n"
                          "ERROR: No matching distribution found for foo==9")
    assert (c.action, c.arg) == ("UNPIN_PKG", "foo==9"), c
    assert classify.requires_python_pick(">=3.9, <3.12") == "3.11"
    assert classify.requires_python_pick(">=3.12") == "3.13"
    assert classify.requires_python_pick("<3.6") is None


@check("classify: a cv2 soname miss names the whole opencv runtime family (tumor-tcell a2-a4)")
def _c_soname_bundle():
    c = classify.classify("cv2 (from opencv-python): ImportError: libGL.so.1: cannot open shared object file: "
                          "No such file or directory", rung="L1")
    assert c.action == "ADD_APT_PKG" and c.arg == classify.SONAME_BUNDLE["cv2"], c
    c = classify.classify("lxml (from lxml): ImportError: libxml2.so.2: cannot open shared object file", rung="L1")
    assert c.arg == "libxml2", c
    # patch stores a family one package per entry and dedupes against it
    r = patch.apply(spec(), "ADD_APT_PKG", "libgl1 libglib2.0-0 libxcb1")
    assert r.spec.apt_packages[-3:] == ["libgl1", "libglib2.0-0", "libxcb1"]
    try:
        patch.apply(r.spec, "ADD_APT_PKG", "libgl1")
        raise AssertionError("dup accepted")
    except patch.PatchError:
        pass
    try:
        patch.apply(spec(), "ADD_APT_PKG", "rm -rf /")
        raise AssertionError("shell accepted")
    except patch.PatchError:
        pass


@check("classify: 'cannot import name' at L3 is ABI_MISMATCH on the dependent's dist (tumor-tcell a5)")
def _c_cannot_import_name():
    c = classify.classify("ImportError: cannot import name 'Quantity' from 'vivarium.core.serialize' "
                          "(/usr/local/lib/python3.8/site-packages/vivarium/core/serialize.py)", rung="L3", exit_code=1)
    assert (c.failure_class, c.action, c.arg) == ("ABI_MISMATCH", "PIN_PKG", "vivarium-core"), c


@check("classify: a toolchain named as a package is UNSUPPORTED_TOOLCHAIN (hybrid-model-tb)")
def _c_unsupported_tool():
    c = classify.classify("Error in library(GAMA) : there is no package called ‘GAMA’", rung="L1")
    assert (c.failure_class, c.routes_to) == ("UNSUPPORTED_TOOLCHAIN", "dead-letter"), c
    c = classify.classify("Error in library(deSolve) : there is no package called ‘deSolve’", rung="L1")
    assert (c.failure_class, c.arg) == ("MISSING_DEPENDENCY", "deSolve"), c


@check("driver: draft_spec drops toolchain 'dependencies' and init records the finding")
def _d_dropped_deps():
    ev = {"python": {}, "r": {"deps": ["deSolve", "GAMA Platform1.8", "ggplot2"]}, "system_hints": {"apt": []},
          "local_module_paths": {}, "local_modules": [], "files": [], "language": "r"}
    ann = {"language": "r", "declared_deps": ["deSolve", "GAMA Platform1.8"]}
    choice = baseselect.select(ev, ann)
    s = driver.draft_spec(ev, ann, choice, "sha256:" + "a" * 64, "kaniko")
    assert "GAMA Platform1.8" not in s.pkg_specs and "deSolve" in s.pkg_specs, s.pkg_specs
    assert driver.draft_spec.dropped_deps == ["GAMA Platform1.8"]


# ---------------------------------------------------------------- rev 4.2: what the second live pass (aks-rev4-2) taught

@check("classify: mount_denied repairs by WHERE the write went (chemotaxis vs spatio-flux)")
def _c_mount_denied_path_aware():
    # file-relative write into the code mount -> mount the writable volume there
    c = classify.classify("OSError: [Errno 30] Read-only file system: '/model/out/processes'", rung="L3", exit_code=1)
    assert (c.action, c.arg) == ("FIX_MOUNT_CONTRACT", "output_path=/model/out"), c
    # cwd-relative write -> writable copy
    c = classify.classify("OSError: [Errno 30] Read-only file system: 'studies/reference_demo_x2y2/charts'", rung="L3", exit_code=1)
    assert c.arg == "writable_copy=true", c
    # the output mount itself: no canned argument
    c = classify.classify("PermissionError: [Errno 13] Permission denied: '/outputs/x'", rung="L3", exit_code=1)
    assert (c.failure_class, c.arg) == ("MOUNT_CONTRACT_ERROR", None), c
    # a different code_path is honoured
    c = classify.classify("OSError: [Errno 30] Read-only file system: '/code/out/x'", rung="L3", exit_code=1,
                          mount={"code_path": "/code", "workdir": "/code"})
    assert c.arg == "output_path=/code/out", c


@check("classify: a cwd-relative file missing after a workdir move is a writable-copy repair; otherwise MISSING_DATA_FILE")
def _c_cwd_relative_missing():
    txt = "FileNotFoundError: [Errno 2] No such file or directory: './investigations/spatio-flux-test-suite/investigation.yaml'"
    c = classify.classify(txt, rung="L3", exit_code=1, mount={"code_path": "/model", "workdir": "/outputs"})
    assert (c.failure_class, c.action, c.arg) == ("MOUNT_CONTRACT_ERROR", "FIX_MOUNT_CONTRACT", "writable_copy=true"), c
    c = classify.classify(txt, rung="L3", exit_code=1, mount={"code_path": "/model", "workdir": "/model"})
    assert (c.failure_class, c.routes_to) == ("MISSING_DATA_FILE", "submitter"), c
    # an absolute /model path is the older rule's business, not this one's
    c = classify.classify("FileNotFoundError: [Errno 2] No such file or directory: '/model/data/x.csv'", rung="L3", exit_code=1)
    assert c.failure_class == "MOUNT_CONTRACT_ERROR" and c.rule == "mount_missing_dir", c


@check("mount: writable_copy is a contract field, patchable, default off, round-trips")
def _m_writable_copy():
    import dataclasses as _dc
    assert MountContract().writable_copy is False
    assert MountContract.from_dict({"code_path": "/model"}).writable_copy is False      # pre-4.2 state.json
    r = patch.apply(spec(), "FIX_MOUNT_CONTRACT", "writable_copy=true")
    assert r.spec.mount.writable_copy is True and r.spec.mount.workdir == "/model"
    assert EnvSpec.from_dict(r.spec.to_dict()).mount.writable_copy is True
    try:
        patch.apply(r.spec, "FIX_MOUNT_CONTRACT", "writable_copy=true")
        raise AssertionError("no-op accepted")
    except patch.PatchError:
        pass
    try:
        patch.apply(spec(), "FIX_MOUNT_CONTRACT", "writable_copy=maybe")
        raise AssertionError("garbage accepted")
    except patch.PatchError:
        pass
    # the rendered image does not change: this is a run-time contract
    assert render(spec()).text == render(_dc.replace(spec(), mount=r.spec.mount)).text


@check("ladder: writable_copy runs L3 from a copy of the code, relative command intact")
def _l_writable_copy():
    import dataclasses as _dc
    seen = {}

    class V:
        def run(self, image_ref, code_ref, cmd, mount, timeout_s, **kw):
            seen["cmd"] = cmd
            return verifier.RunResult(True, 0, "", "")

        def outputs_listing(self):
            return []
    s = _dc.replace(spec(), mount=_dc.replace(MountContract(), writable_copy=True))
    ladder.run_l3(V(), "img", "/models/m/1.0", s, "python scripts/reproduce.py", 60)
    c = seen["cmd"]
    assert c[:2] == ["sh", "-c"] and c[3:7] == ["/model", "/scratch/model", "/scratch/model", "/outputs"], c
    assert c[7:] == ["python", "scripts/reproduce.py"], c          # workdir == code_path: not anchored
    assert 'cp -a "$0"/. "$1"/' in c[2] and 'cd "$2"' in c[2] and '"$@"; rc=$?' in c[2]
    # rev 4.7: what the run created inside the copy is carried to output_path
    # (aks-rev4-7: 19 studies reproduced, failed for "no output")
    assert '-newer "$m"' in c[2] and 'cp -p "$1" "$0/$1"' in c[2] and 'exit $rc' in c[2]
    # workdir inside the code tree follows the copy; the script anchors to the copy
    s = _dc.replace(spec(), mount=_dc.replace(MountContract(), writable_copy=True, workdir="/model/biomodels/coreClock"))
    ladder.run_l3(V(), "img", "/models/m/1.0", s, "python biomodels/coreClock/run.py", 60)
    c = seen["cmd"]
    assert c[5] == "/scratch/model/biomodels/coreClock" and c[7:] == ["python", "/scratch/model/biomodels/coreClock/run.py"], c


# ---------------------------------------------------------------- rev 4.3: what the third live pass (aks-rev4-3) taught

@check("evidence: a repo lockfile is read in full and reported (spatio-flux uv.lock, 268 KB)")
def _e_lockfile():
    pad = "\n".join(f'[[package]]\nname = "filler-{i}"\nversion = "0.{i}"\n' for i in range(6000))   # > 200 KB
    root = _repo({"uv.lock": 'version = 1\n[[package]]\nname = "Process_Bigraph"\nversion = "1.4.12"\n\n'
                             '[[package]]\nname = "bigraph-schema"\nversion = "1.3.2"\n\n' + pad})
    lk = evidence._parse_lockfile(root)
    assert lk and lk["kind"] == "uv" and lk["versions"]["process-bigraph"] == "1.4.12", lk and lk["kind"]
    assert len(lk["versions"]) == 6002
    root = _repo({"requirements.txt": "numpy==1.26.4\nscipy==1.10.1  # pinned\n"})
    lk = evidence._parse_lockfile(root)
    assert lk["kind"] == "requirements-pinned" and lk["versions"] == {"numpy": "1.26.4", "scipy": "1.10.1"}, lk
    root = _repo({"requirements.txt": "numpy>=1.20\nscipy\n"})
    assert evidence._parse_lockfile(root) is None, "a floor is not a lock"
    root = _repo({"renv.lock": '{"Packages": {"deSolve": {"Version": "1.40"}}}'})
    lk = evidence._parse_lockfile(root)
    assert lk["kind"] == "renv" and lk["usable"] is False and lk["versions"] == {"deSolve": "1.40"}
    assert evidence._parse_lockfile(_repo({"README.md": "x"})) is None


@check("driver: draft_spec pins declared deps to the repo lockfile, keeps extras, respects explicit pins")
def _d_lock_pins():
    ev = {"python": {"declared_deps": ["process-bigraph[ray]", "bigraph-schema", "numpy==1.26.4", "cobra>=0.29"],
                     "requires_python": ">=3.11,<3.13", "sources": ["pyproject.toml"], "scripts": []},
          "r": {}, "conda": {}, "system_hints": {"apt": []}, "local_module_paths": {}, "local_modules": [],
          "files": ["pyproject.toml", "uv.lock"], "language": "python",
          "lockfile": {"kind": "uv", "file": "uv.lock",
                       "versions": {"process-bigraph": "1.4.12", "bigraph-schema": "1.3.2", "numpy": "2.4.0", "cobra": "0.30.0"}}}
    ann = {"language": "python"}
    choice = baseselect.select(ev, ann)
    s = driver.draft_spec(ev, ann, choice, "sha256:" + "a" * 64, "kaniko")
    assert s.pkg_specs == ["process-bigraph[ray]==1.4.12", "bigraph-schema==1.3.2", "numpy==1.26.4", "cobra==0.30.0"], s.pkg_specs
    assert len(driver.draft_spec.lock_pins) == 3, driver.draft_spec.lock_pins
    # an R renv.lock is reported but not applied (renderer cannot pin R yet)
    ev2 = {**ev, "python": {}, "r": {"deps": ["deSolve"], "r_version": "4.4.1"}, "language": "r", "files": ["DESCRIPTION"],
           "lockfile": {"kind": "renv", "file": "renv.lock", "versions": {"deSolve": "1.40"}, "usable": False}}
    ann2 = {"language": "r", "declared_deps": ["deSolve"]}
    s2 = driver.draft_spec(ev2, ann2, baseselect.select(ev2, ann2), "sha256:" + "a" * 64, "kaniko")
    assert s2.pkg_specs == ["deSolve"] and driver.draft_spec.lock_pins == [], (s2.pkg_specs, driver.draft_spec.lock_pins)


# ---------------------------------------------------------------- rev 4.4: what the fourth live pass (aks-rev4-4) taught

@check("evidence/baseselect: a README that installs the project itself flips install_mode (spatio-flux)")
def _e_project_install_hint():
    root = _repo({"pyproject.toml": "[project]\nname='x'\nversion='1'\n", "README.md": "```\nuv sync\nuv run python scripts/reproduce.py\n```\n"})
    ev = evidence.scan(root)
    assert ev["compiled"]["project_install_hint"] is True
    assert baseselect.guess_install_mode(ev)[0] == "installed"
    root = _repo({"pyproject.toml": "[project]\nname='x'\nversion='1'\n", "README.md": "```\npip install -r requirements.txt\npython run.py\n```\n"})
    ev = evidence.scan(root)
    assert ev["compiled"]["project_install_hint"] is False and baseselect.guess_install_mode(ev)[0] == "mounted"
    # the phrase without a project to install is not a hint
    root = _repo({"README.md": "```\nuv run python run.py\n```\n", "run.py": ""})
    assert evidence.scan(root)["compiled"]["project_install_hint"] is False


@check("classify: plugin discovery over installed dists failing in mounted mode is BUILD_MODE_MISMATCH")
def _c_plugin_not_discovered():
    txt = "Exception: no link found at address: {'protocol': 'local', 'data': 'DynamicFBA'}"
    c = classify.classify(txt, rung="L3", exit_code=1)
    assert (c.failure_class, c.action, c.arg) == ("BUILD_MODE_MISMATCH", "SWITCH_INSTALL_MODE", "installed"), c
    c = classify.classify(txt, rung="L3", exit_code=1, install_mode="installed")
    assert (c.failure_class, c.action) == ("RUNTIME_ERROR", None), c
    c = classify.classify("stevedore.exception.NoMatches: No 'x.plugins' driver found", rung="L3", exit_code=1)
    assert c.failure_class == "BUILD_MODE_MISMATCH", c


@check("classify: the interpreter pick intersects pip's hint with the project's requires-python")
def _c_requires_python_intersect():
    txt = ("ERROR: Ignored the following versions that require a different python version: 9.12.0 Requires-Python >=3.12\n"
           "ERROR: Could not find a version that satisfies the requirement ipython==9.12.0 (from versions: 8.0.0)\n"
           "ERROR: No matching distribution found for ipython==9.12.0")
    assert classify.classify(txt, rung="L0").arg == "3.13"                                    # no project constraint
    assert classify.classify(txt, rung="L0", requires_python=">=3.11,<3.13").arg == "3.12"     # spatio-flux
    c = classify.classify(txt, rung="L0", requires_python="<3.12")
    assert (c.action, c.arg) == ("UNPIN_PKG", "ipython==9.12.0"), c                          # nothing fits: fall back


# ---------------------------------------------------------------- rev 4.5: what the fifth live pass (aks-rev4-5) taught

@check("evidence: undeclared third-party imports inside the repo's own packages (spatio-flux xarray)")
def _e_undeclared_imports():
    root = _repo({
        "pyproject.toml": "[project]\nname='sf'\nversion='1'\ndependencies=['numpy','opencv-python','pyyaml']\n",
        "sf/__init__.py": "", "sf/store.py": "import os\nimport numpy as np\nimport cv2\nimport yaml\nfrom sf.util import x\n\ndef w():\n    import xarray as xr\n",
        "sf/util.py": "from scripts.helper import y\nimport mpl_toolkits.mplot3d\n",
        "scripts/helper.py": "import boto3\n",                     # scripts are not scanned
        "tests/test_x.py": "import pytest\n", "sf/tests/__init__.py": "", "sf/tests/test_y.py": "import hypothesis\n",
    })
    ev = evidence.scan(root)
    assert ev["python"]["undeclared_imports"] == {"xarray": "xarray", "mpl_toolkits": "matplotlib"}, ev["python"]["undeclared_imports"]
    # a lockfile entry counts as declared
    root2 = _repo({"pyproject.toml": "[project]\nname='sf'\nversion='1'\ndependencies=[]\n",
                   "uv.lock": 'version=1\n[[package]]\nname="xarray"\nversion="2024.1.0"\n',
                   "sf/__init__.py": "import xarray\n"})
    assert evidence.scan(root2)["python"]["undeclared_imports"] == {}


@check("driver: draft_spec appends undeclared imports unpinned, deduplicated, with a finding")
def _d_undeclared_in_draft():
    ev = {"python": {"declared_deps": ["numpy"], "requires_python": None, "sources": [], "scripts": [],
                     "undeclared_imports": {"xarray": "xarray", "mpl_toolkits": "matplotlib", "matplotlib": "matplotlib"}},
          "r": {}, "conda": {}, "system_hints": {"apt": []}, "local_module_paths": {}, "local_modules": [],
          "files": ["pyproject.toml"], "language": "python", "lockfile": None}
    ann = {"language": "python"}
    s = driver.draft_spec(ev, ann, baseselect.select(ev, ann), "sha256:" + "a" * 64, "kaniko")
    assert s.pkg_specs == ["numpy", "matplotlib", "xarray"], s.pkg_specs
    assert [d for _, d in driver.draft_spec.undeclared] == ["matplotlib", "xarray"]


@check("driver: the wall-clock budget excludes time the model's example spent running at L3")
def _d_budget_excludes_l3():
    state = {"started_at": time.time() - 1500, "infra_seconds": 0.0, "l3_seconds": 900.0, "attempt": 3, "infra_retries": 0}
    assert 590 < driver.budget_elapsed(state) < 610, driver.budget_elapsed(state)
    state["l3_seconds"] = 0.0
    assert driver.budget_elapsed(state) > 1490


# ---------------------------------------------------------------- rev 4.6: what the sixth live pass (aks-rev4-6) taught

@check("classify: the example killed at the L3 deadline gets one typed extension; build/probe deadlines stay dead-letter")
def _c_l3_deadline():
    c = classify.classify("ENVBUILD_TIMEOUT: pod exceeded activeDeadlineSeconds", rung="L3", exit_code=137, l3_timeout_s=600)
    assert (c.failure_class, c.action, c.arg, c.routes_to) == ("TIMEOUT", "SET_L3_TIMEOUT", "1200", "retry"), c
    c = classify.classify("context deadline exceeded", rung="L0")
    assert (c.failure_class, c.action, c.routes_to) == ("TIMEOUT", None, "dead-letter"), c
    c = classify.classify("ENVBUILD_TIMEOUT", rung="L1", l3_timeout_s=600)          # a probe, not the example
    assert c.action is None, c


@check("spec/patch: SET_L3_TIMEOUT is a run-time field -- same image, different spec hash, must extend")
def _p_set_l3_timeout():
    s = spec()
    r = patch.apply(s, "SET_L3_TIMEOUT", "1200")
    assert r.spec.l3_timeout_s == 1200 and EnvSpec.from_dict(r.spec.to_dict()).l3_timeout_s == 1200
    assert render(s).text == render(r.spec).text                    # the image does not change
    assert s.hash() != r.spec.hash()                                # the attempt does
    assert EnvSpec.from_dict({k: v for k, v in s.to_dict().items() if k != "l3_timeout_s"}).l3_timeout_s is None  # old state
    for bad in ("900", "abc", "12", ""):
        try:
            patch.apply(r.spec if bad == "900" else s, "SET_L3_TIMEOUT", bad)
            raise AssertionError(f"accepted {bad!r}")
        except patch.PatchError:
            pass


@check("driver: l3_timeout_s honours the spec override, capped at l3_timeout_max_s")
def _d_l3_timeout_override():
    import configparser
    cfg = configparser.ConfigParser(); cfg.read_dict({"budgets": {"l3_timeout_s": "600", "l3_timeout_max_s": "1800"}})
    st = {"spec": {"l3_timeout_s": None}, "annotation": {}, "command": "python run.py"}
    assert driver.l3_timeout_s(cfg, st) == 600
    st["spec"]["l3_timeout_s"] = 1200
    assert driver.l3_timeout_s(cfg, st) == 1200
    st["spec"]["l3_timeout_s"] = 99999
    assert driver.l3_timeout_s(cfg, st) == 1800


# ---------------------------------------------------------------- rev 4.7: the annotation's runtime reaches L3

@check("annotation: compute.typical_runtime sizes every entry point's expected_runtime_s")
def _a_typical_runtime():
    assert evidence.typical_runtime_s({"value": 15, "unit": "minutes"}) == 900
    assert evidence.typical_runtime_s("2 hours") == 7200 and evidence.typical_runtime_s(900) == 900
    assert evidence.typical_runtime_s({"value": None, "unit": None}) is None and evidence.typical_runtime_s(None) is None
    root = _repo({"metadata-package/execution.yaml":
                  "execution:\n  language: python\n  compute:\n    typical_runtime: {value: 20, unit: minutes}\n"
                  "  entry_points:\n    - command: python a.py\n    - command: python b.py\n      expected_runtime_s: 30\n"})
    ann = evidence.read_annotation(root / "metadata-package")
    assert [e["expected_runtime_s"] for e in ann["entry_points"]] == [1200.0, 30.0], ann["entry_points"]
    import configparser
    cfg = configparser.ConfigParser(); cfg.read_dict({"budgets": {"l3_timeout_s": "600", "l3_timeout_max_s": "1800"}})
    st = {"spec": {}, "annotation": ann, "command": "python a.py"}
    assert driver.l3_timeout_s(cfg, st) == 1800          # 1200*1.5+60 capped at max
    st["command"] = "python b.py"
    assert driver.l3_timeout_s(cfg, st) == 105


# ---------------------------------------------------------------- hold-out 1: what twenty unseen repos taught
# Every text below is from a job in aks-holdout-1.

_NO_DIST = ("ERROR: Could not find a version that satisfies the requirement {x} (from versions: none)\n"
            "ERROR: No matching distribution found for {x}\n")

@check("classify H1: pip's `(from versions: none)` is not a network fault (7 of 19 hold-out jobs closed `error` on it)")
def _c_no_dist_not_infra():
    for x in ["viva-parsimony", "pbg-readdy==0.1.0", "ConnPlotter==0.7a0", "libsbml", "SuiteSparse"]:
        c = classify.classify(_NO_DIST.format(x=x), rung="L0")
        assert c.failure_class == "UNKNOWN_DISTRIBUTION" and c.routes_to == "retry", (x, c)
    # A real outage still routes to infra, even with the same pip tail.
    c = classify.classify("WARNING: Retrying ... NewConnectionError: [Errno -3] Temporary failure in name resolution\n"
                          + _NO_DIST.format(x="numpy"), rung="L0")
    assert c.failure_class == "INFRA_UNAVAILABLE" and c.routes_to == "infra", c

@check("classify H1: the origin of the missing name decides the move (undeclared -> REMOVE_PKG; vcs -> escalate; declared -> agent)")
def _c_no_dist_origin():
    origin = {"libsbml": "undeclared", "viva-parsimony": "vcs:https://github.com/vivarium-collective/viva-parsimony", "numpy": "declared"}
    c = classify.classify(_NO_DIST.format(x="libsbml"), rung="L0", pkg_origin=origin)
    assert (c.action, c.arg) == ("REMOVE_PKG", "libsbml"), c
    c = classify.classify(_NO_DIST.format(x="viva-parsimony"), rung="L0", pkg_origin=origin)
    assert c.action is None and "git/path source" in c.evidence, c
    c = classify.classify(_NO_DIST.format(x="numpy==9.9"), rung="L0", pkg_origin=origin)
    assert c.action is None and "REMOVE_PKG" in c.evidence, c

@check("action REMOVE_PKG: drops the matching spec; refuses an absent one")
def _a_remove_pkg():
    s = spec(pkg_specs=["numpy<2", "python-libsbml", "scipy"])
    r = patch.apply(s, "REMOVE_PKG", "python-libsbml")
    assert r.spec.pkg_specs == ["numpy<2", "scipy"], r.spec.pkg_specs
    try:
        patch.apply(r.spec, "REMOVE_PKG", "python-libsbml"); raise AssertionError
    except patch.PatchError:
        pass

@check("evidence H2: a module anywhere in the tree is local, not a PyPI guess (c302 SpreadsheetDataReader, covasim ConnPlotter)")
def _e_local_anywhere():
    root = _repo({"c302/__init__.py": "import SpreadsheetDataReader\nimport ConnPlotter\nimport xarray\n",
                  "c302/SpreadsheetDataReader.py": "", "data/ConnPlotter.py": "", "setup.py": "from setuptools import setup\nsetup(name='c302')\n"})
    ev = evidence.scan(root)
    und = ev["python"].get("undeclared_imports") or {}
    assert "SpreadsheetDataReader" not in und and "ConnPlotter" not in und and und.get("xarray") == "xarray", und

@check("evidence H2: libsbml imports resolve to python-libsbml")
def _e_libsbml():
    assert classify.MODULE_PYPI["libsbml"] == "python-libsbml"

@check("evidence H6: Poetry caret/tilde specs render as PEP 440 ranges (biosimulators_tellurium docker^7.1.0)")
def _e_poetry_caret():
    root = _repo({"pyproject.toml": "[tool.poetry]\nname='x'\nversion='1'\n[tool.poetry.dependencies]\npython='^3.9'\ndocker='^7.1.0'\nnumpy='~1.26'\nscipy='*'\n"})
    deps = evidence.scan(root)["python"]["declared_deps"]
    assert "docker>=7.1.0,<8" in deps and "numpy>=1.26,<1.27" in deps and "scipy" in deps, deps

@check("evidence M1: git sources in [tool.uv.sources] and uv.lock are reported, rendered as a sha-pinned direct ref, never version-pinned")
def _e_vcs_sources():
    root = _repo({"pyproject.toml": "[project]\nname='viva-mgen'\nversion='0.1'\ndependencies=['viva-parsimony','numpy']\n"
                                    "[tool.uv.sources]\nviva-parsimony = { git = 'https://github.com/vivarium-collective/viva-parsimony' }\n",
                  "uv.lock": "version = 1\n[[package]]\nname = 'viva-parsimony'\nversion = '0.1.0'\nsource = { git = 'https://github.com/vivarium-collective/viva-parsimony#abc' }\n\n"
                             "[[package]]\nname = 'numpy'\nversion = '1.26.4'\nsource = { registry = 'https://pypi.org/simple' }\n\n"
                             "[[package]]\nname = 'viva-mgen'\nversion = '0.1'\nsource = { editable = '.' }\n"})
    ev = evidence.scan(root)
    assert ev["python"]["vcs_sources"] == {"viva-parsimony": "https://github.com/vivarium-collective/viva-parsimony"}, ev["python"]["vcs_sources"]
    assert ev["lockfile"]["sources"]["viva-parsimony"].startswith("git:") and ev["lockfile"]["sources"]["viva-mgen"].startswith("editable:")
    ann = evidence.read_annotation(root / "nope")
    s = driver.draft_spec(ev, ann, baseselect.select(ev, ann), "sha256:" + "a" * 64, "kaniko")
    assert "numpy==1.26.4" in s.pkg_specs and not any(p.startswith("viva-parsimony==") for p in s.pkg_specs), s.pkg_specs
    assert "viva-parsimony @ git+https://github.com/vivarium-collective/viva-parsimony@abc" in s.pkg_specs, s.pkg_specs
    assert driver.draft_spec.pkg_origin["viva-parsimony"].startswith("git:") and driver.draft_spec.pkg_origin["numpy"] == "lock"

@check("examples H4: grounding accepts a CI glob that matches files and `Rscript -e` in an R package")
def _g_glob_and_rscript():
    root = _repo({"test_a.py": "", "tests/test_b.py": "", "DESCRIPTION": "Package: epimodel\n"})
    assert examples.grounded(root, "pytest test_*.py -n auto", []) is None
    assert examples.grounded(root, "pytest nothing_*.py", []) is not None
    assert examples.grounded(root, "Rscript -e 'testthat::test_local()'", []) is None
    root2 = _repo({"a.py": ""})
    assert examples.grounded(root2, "Rscript -e 'testthat::test_local()'", []) is not None    # not an R package


@check("evidence H2: guarded imports (try/except, __main__) and names provided by a declared or VCS dist are not PyPI guesses (c302, viva-mgen)")
def _e_guarded_and_provided():
    root = _repo({"pyproject.toml": "[project]\nname='c302'\nversion='1'\ndependencies=['pyNeuroML>=1.3', 'WormNeuroAtlas', 'viva-parsimony']\n"
                                    "[tool.uv.sources]\nviva-parsimony = { git = 'https://github.com/x/viva-parsimony' }\n",
                  "c302/__init__.py": "try:\n    import PyOpenWorm\nexcept Exception:\n    pass\nfrom neuroml import Network\n"
                                      "import WormNeuroAtlasReader\nimport pbg_parsimony\nimport pandas\nimport pylab\n"
                                      "if __name__ == '__main__':\n    import boto3\n"})
    und = evidence.scan(root)["python"]["undeclared_imports"]
    assert und == {"pandas": "pandas", "pylab": "matplotlib"}, und

@check("baseselect: one stray .R file does not make a Python repo an R model (covasim)")
def _b_not_r():
    root = _repo({"pyproject.toml": "[project]\nname='cv'\nversion='1'\ndependencies=['numpy']\n",
                  "cv/__init__.py": "import numpy\n", "cv/a.py": "", "cv/b.py": "", "misc/plot.R": "x <- 1\n"})
    ev = evidence.scan(root)
    assert baseselect.select(ev, {}).pkg_manager == "pip", baseselect.select(ev, {})

# ---------------------------------------------------------------- hold-out 2: the second layer (aks-holdout-2)

@check("envspec H12: installed mode sets PYTHONSAFEPATH so the source tree cannot shadow the installed package (viva-cpm, viva-biofilm)")
def _r_safepath():
    import dataclasses as _dc
    txt = render(_dc.replace(spec(), install_mode="installed")).text
    assert "PYTHONSAFEPATH=1" in txt, txt
    assert "PYTHONSAFEPATH" not in render(spec()).text          # mounted mode imports from the mount

@check("classify H7: a write into a directory that holds source gets writable_copy, not a volume over the code (viva-simbio)")
def _c_mount_over_source():
    txt = "PermissionError: [Errno 30] Read-only file system: '/model/demo/report.html'"
    c = classify.classify(txt, rung="L3", exit_code=1, mount={"code_path": "/model", "workdir": "/model"}, source_tops=["demo", "viva_simbio"])
    assert (c.action, c.arg) == ("FIX_MOUNT_CONTRACT", "writable_copy=true"), c
    c = classify.classify(txt.replace("/demo/", "/out/"), rung="L3", exit_code=1, mount={"code_path": "/model", "workdir": "/model"}, source_tops=["demo"])
    assert c.arg == "output_path=/model/out", c

@check("evidence H7: source_tops lists the top-level dirs holding source")
def _e_source_tops():
    root = _repo({"demo/demo_report.py": "", "pkg/__init__.py": "", "data/x.csv": "", "setup.py": ""})
    assert evidence.scan(root)["source_tops"] == ["demo", "pkg", "setup.py"], evidence.scan(root)["source_tops"]

@check("evidence H13: a frozen requirements file under tests/ is never a declaration; root requirements only when nothing else declares (covasim)")
def _e_frozen_requirements():
    root = _repo({"pyproject.toml": "[project]\nname='cv'\nversion='1'\ndependencies=['numpy','sciris']\n",
                  "tests/requirements_frozen.txt": "ConnPlotter==0.7a0\nPyNEST==2.16.0\nidna==3.7\n", "requirements.txt": "numpy\nmatplotlib\n"})
    py = evidence.scan(root)["python"]
    assert py["declared_deps"] == ["numpy", "sciris"], py["declared_deps"]
    assert py["ignored_requirements"] == ["tests/requirements_frozen.txt"], py["ignored_requirements"]
    root2 = _repo({"requirements.txt": "numpy\nmatplotlib\n", "run.py": ""})
    assert evidence.scan(root2)["python"]["declared_deps"] == ["matplotlib", "numpy"]

@check("ladder H14: the L2 probe follows the entry's language -- a .py entry on an R base is probed with python (covid-sim)")
def _l_probe_language():
    import dataclasses as _dc
    seen = {}
    class V:
        def run(self, image_ref, code_ref, cmd, mount, timeout_s, **kw): seen["cmd"] = cmd; return ladder.RunResult(True, 0, "", "")
    s = _dc.replace(spec(), pkg_manager="renv", base_image="rocker/r-ver:4.4.1@sha256:" + "a" * 64)
    ladder.run_l2(V(), "img", "/models/m/1.0", s, {"kind": "file", "value": "data/run_sample.py"}, 60)
    assert seen["cmd"][0] == "python", seen["cmd"]
    ladder.run_l2(V(), "img", "/models/m/1.0", s, {"kind": "file", "value": "R/run.R"}, 60)
    assert seen["cmd"][0] == "Rscript", seen["cmd"]
    ladder.run_l2(V(), "img", "/models/m/1.0", spec(), {"kind": "file", "value": "scripts/a.R"}, 60)
    assert seen["cmd"][0] == "Rscript", seen["cmd"]                  # an R entry on a python base: R decides

@check("classify H15: R's plural 'dependencies ... are not available' names them all in one ADD_PKG (epidemics)")
def _c_r_plural():
    c = classify.classify("ERROR: dependencies ‘BH’, ‘Rcpp’, ‘RcppEigen’ are not available for package ‘epidemics’", rung="L0")
    assert (c.failure_class, c.action, c.arg) == ("MISSING_DEPENDENCY", "ADD_PKG", "BH Rcpp RcppEigen"), c
    s = patch.apply(spec(pkg_specs=["deSolve"]), "ADD_PKG", "BH Rcpp RcppEigen").spec
    assert s.pkg_specs == ["deSolve", "BH", "Rcpp", "RcppEigen"], s.pkg_specs
    assert patch.apply(spec(), "ADD_PKG", "scipy>=1.10").spec.pkg_specs[-1] == "scipy>=1.10"   # a constrained spec is one item

@check("evidence H15: DESCRIPTION LinkingTo packages are declared dependencies (epidemics: BH, Rcpp, RcppEigen)")
def _e_linkingto():
    root = _repo({"DESCRIPTION": "Package: epidemics\nImports:\n    deSolve\nLinkingTo:\n    BH, Rcpp,\n    RcppEigen\n", "R/a.R": ""})
    deps = evidence.scan(root)["r"]["deps"]
    assert {"BH", "Rcpp", "RcppEigen", "deSolve"} <= set(deps), deps

@check("patch H15: PIN_PKG is refused for R specs (install.packages takes names only)")
def _a_r_pin():
    import dataclasses as _dc
    s = _dc.replace(spec(pkg_specs=["BH"]), pkg_manager="renv", base_image="rocker/r-ver:4.4.1@sha256:" + "a" * 64)
    try:
        patch.apply(s, "PIN_PKG", "BH==1.75.0"); raise AssertionError
    except patch.PatchError as e:
        assert "install.packages" in str(e)

@check("ladder H11: the L1 probe passes a distribution when any of its modules imports; an absent distribution still fails")
def _l_l1_canonical():
    import subprocess as _sp
    env = {**os.environ, "ENVBUILD_PROBE": ladder._L1_PROBE, "ENVBUILD_DISTS": "setuptools,pip,pyyaml", "ENVBUILD_MODS": "pyyaml=yaml"}
    r = _sp.run([sys.executable, "-c", ladder._RUNNER], env=env, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0 and "L1 ok: 3 distributions probed" in r.stdout, (r.returncode, r.stderr[-300:])
    env["ENVBUILD_DISTS"] = "pyyaml,no-such-dist-xyz"
    r = _sp.run([sys.executable, "-c", ladder._RUNNER], env=env, capture_output=True, text=True, timeout=120)
    assert r.returncode == 1 and "no-such-dist-xyz" in r.stderr and "yaml" not in r.stderr.split("no-such-dist-xyz")[0], r.stderr


@check("ladder O2: exit 0 on a usage banner with no outputs is recorded as a weak L3 claim; a print-only example is not")
def _l_usage_only():
    def climb_with(log):
        class V:
            def run(self, image_ref, code_ref, cmd, mount, timeout_s, **kw):
                return ladder.RunResult(True, 0, "", log)        # merged log arrives as stderr
            def outputs_listing(self): return []
        return ladder.climb(V(), "img", "/models/m/1.0", spec(), {"kind": "none", "value": ""}, "pytest -q", 60)
    weak = climb_with("usage: covasim [-h] {run,version} ...\n\noptions:\n  -h, --help\n")
    assert weak.reached == "L3" and weak.notes["l3_claim"].startswith("weak"), weak.notes
    real = climb_with("Running 2020-03-01 ( 0/60) (0.00 s)\nusage: of beds 12\n")
    assert not real.notes["l3_claim"].startswith("weak"), real.notes


@check("deploy: the agent Job pod declares resources (O5)")
def _agent_job_resources():
    import yaml as _y
    doc = _y.safe_load((ROOT / "deploy" / "agent-job.yaml").read_text(encoding="utf-8"))
    r = doc["spec"]["template"]["spec"]["containers"][0]["resources"]
    assert r["requests"]["memory"] == "1Gi" and r["limits"]["memory"] == "4Gi", r


@check("examples H28: a CI packaging step (`python3 -m build`) is not an example; a CI test run or a step running the repo's own script is (starsim)")
def _ex_ci_repo_code_only():
    root = _repo({"pkg/__init__.py": "", "pkg/demo.py": "", "scripts/run_sim.py": "", "tests/test_a.py": ""})
    ci = [{"file": ".github/workflows/x.yml", "runs": ["python3 -m build\npython -m twine check dist/*\n"
           "python scripts/run_sim.py\npython -m pkg.demo\npython3 -m pytest tests\npython tools/gone.py\n"]}]
    cmds = [e["command"] for e in examples.discover(root, _files(root), ci=ci)]
    assert "python scripts/run_sim.py" in cmds and "python -m pkg.demo" in cmds and "python3 -m pytest tests" in cmds, cmds
    assert not any("build" in c or "twine" in c or "gone" in c for c in cmds), cmds
    assert driver.is_test_runner("python3 -m pytest tests")


@check("driver H28: a CI-sourced script never outranks the test suite as the chosen entry; a README script still does")
def _d_ci_not_headline():
    ex = [{"command": "pytest", "source": "tests", "tier": "smoke", "placeholders": False},
          {"command": "python scripts/run_sim.py", "source": "ci:.github/workflows/x.yml", "tier": "smoke", "placeholders": False}]
    assert driver.choose_entry({}, {"examples": ex}, [])[0] == "pytest"
    ex.append({"command": "python demo.py", "source": "README.md", "tier": "smoke", "placeholders": False})
    assert driver.choose_entry({}, {"examples": ex}, [])[0] == "python demo.py"


@check("baseselect H28: one stray .jl in a Python repo is not a Julia model; Project.toml still decides")
def _b_stray_julia():
    import baseselect as _bs
    assert _bs.select({"languages": {"python": 111, "julia": 1}, "python": {}}).pkg_manager == "pip"
    assert _bs.select({"languages": {"python": 3, "julia": 1}, "julia": {"deps": ["Catalyst"]}}).pkg_manager == "pkg"


@check("examples H29: indented README commands are read beside fenced ones; venv creation is not an example; prose is not a command (viva-mgen, viva-cpm)")
def _ex_readme_indented():
    root = _repo({"README.md": "## Install\n\n```bash\npython -m venv .venv && source .venv/bin/activate\npytest\n```\n\n"
                  "make sure you have numpy.\n\nRun a study:\n\n    python studies/run.py\n", "studies/run.py": ""})
    cmds = [e["command"] for e in examples.discover(root, _files(root))]
    assert cmds == ["pytest", "python studies/run.py"], cmds


@check("examples H29: simple-named examples rank first in a layout dir; scripts/, nested READMEs and CI are listed but not auto-chosen over tests (covasim, viva-mgen)")
def _ex_auto_choosable():
    root = _repo({"examples/t05_change_beta_sinusoid.py": "", "examples/simple.py": "", "examples/simple.R": "", "scripts/regen_parca.py": "",
                  "data/README.md": "```\npython data/scrape.py\n```\n", "data/scrape.py": "", "tests/test_a.py": ""})
    ex = examples.discover(root, _files(root))
    assert driver.choose_entry({}, {"examples": ex}, [])[0] == "python examples/simple.py", ex
    only = [e for e in ex if not e["source"].startswith("examples")]
    assert {e["source"] for e in only} >= {"scripts", "data/README.md", "tests"}, only
    assert driver.choose_entry({}, {"examples": only}, [])[0] == "pytest", only


# ---------------------------------------------------------------- hold-out 3: H16 and H12b

@check("ladder H16: a command with no script token is not a missing entry point -- L2 is recorded as not probeable and L3 runs (c302 `pytest`, epidemics `Rscript -e`)")
def _l_bare_command():
    calls = []
    class V:
        def run(self, image_ref, code_ref, cmd, mount, timeout_s, **kw):
            calls.append(cmd); return ladder.RunResult(True, 0, "L1 ok: 0 distributions probed\nENVBUILD_LOCK_BEGIN pip\nENVBUILD_LOCK_END\n", "")
        def outputs_listing(self): return []
    res = ladder.climb(V(), "img", "/models/m/1.0", spec(), {"kind": "none", "value": ""}, "pytest -q", 60)
    assert res.failed_at is None and res.reached == "L3", (res.failed_at, res.reached, res.stderr)
    assert "not probeable" in res.notes.get("l2_claim", ""), res.notes
    assert any("pytest" in " ".join(c) for c in calls), calls             # L3 ran the command
    # Genuinely nothing to run is still ENTRYPOINT_MISSING.
    res = ladder.climb(V(), "img", "/models/m/1.0", spec(), {"kind": "none", "value": ""}, "", 60)
    assert res.failed_at == "L2" and "declares no entry point" in res.stderr

@check("envspec H12b: installed mode never renders code_path (or a dir under it) into PYTHONPATH (viva-cpm, viva-biofilm)")
def _r_installed_no_codepath():
    import dataclasses as _dc
    s = _dc.replace(spec(), install_mode="installed", mount=MountContract(extra_path=("/model", "/model/src", "/opt/extra")))
    txt = render(s).text
    assert "PYTHONPATH=/opt/extra" in txt and "/model" not in txt.split("PYTHONPATH=")[1].split()[0], txt
    txt_m = render(_dc.replace(s, install_mode="mounted")).text
    assert "PYTHONPATH=/model:/model/src:/opt/extra" in txt_m, txt_m

@check("patch H12b: SWITCH_INSTALL_MODE installed drops extra_path entries under code_path and says so")
def _a_switch_mode_strips():
    s = spec(mount=MountContract(extra_path=("/model", "/opt/extra")))
    r = patch.apply(s, "SWITCH_INSTALL_MODE", "installed")
    assert r.spec.mount.extra_path == ("/opt/extra",) and "dropped" in r.note, (r.spec.mount.extra_path, r.note)

@check("driver H12b: an installed-mode draft does not seed extra_path with code_path even when local modules exist")
def _d_installed_draft_no_extra():
    root = _repo({"pyproject.toml": "[project]\nname='x'\nversion='1'\ndependencies=['numpy']\n", "README.md": "```\npip install .\npython run.py\n```\n",
                  "x/__init__.py": "", "run.py": "import x\n", "helpers.py": ""})
    ev = evidence.scan(root); ann = evidence.read_annotation(root / "nope"); ch = baseselect.select(ev, ann)
    assert ch.install_mode == "installed", ch
    s = driver.draft_spec(ev, ann, ch, "sha256:" + "a" * 64, "kaniko")
    assert s.mount.extra_path == (), s.mount.extra_path

# ---------------------------------------------------------------- hold-out 4

@check("verifier H19: a command with an unbalanced quote is split, not a crash (catalyst-jl `julia -e '` closed error with 0 attempts)")
def _v_quote_safe():
    from verifier import quote_cmd
    assert quote_cmd("julia --project=docs/ -e '") == ["julia", "--project=docs/", "-e", "'"]
    assert examples.is_command("julia --project=docs/ -e '") is False
    assert examples.is_command("python run.py --x 'a b'") is True

@check("envspec H18: the R install step fails the build, by name, when a package did not land (epidemics: ADD_PKG testthat 'succeeded' with no testthat)")
def _r_install_fails_loud():
    import dataclasses as _dc
    s = _dc.replace(spec(), pkg_manager="renv", pkg_specs=["deSolve", "testthat"], base_image="rocker/r-ver:4.3@sha256:" + "c" * 64)
    txt = render(s).text
    assert "ENVBUILD_R_NOT_INSTALLED" in txt and "quit(status = 1)" in txt and 'installed.packages()' in txt, txt

@check("k8s/verifier H17: a container that exits non-zero with no log leaves the exit code and reason as evidence (c302 L3: exit None, empty stderr)")
def _k_exit_evidence():
    import k8s
    class C:
        def get_pod(self, name):
            return {"status": {"phase": "Failed", "containerStatuses": [{"name": "main", "state": {"terminated": {"exitCode": 137, "reason": "OOMKilled"}}}]}}
    code, note = k8s.Client.wait_terminated(C(), "p", "main", deadline=time.monotonic() + 5)
    assert code == 137 and "OOMKilled" in note and "ENVBUILD_EXIT" in note, (code, note)
    # The kubelet's message is the only place a StartError names its cause.
    class S:
        def get_pod(self, name):
            return {"status": {"containerStatuses": [{"name": "main", "state": {"terminated": {
                "exitCode": 128, "reason": "StartError",
                "message": 'failed to create containerd task: exec: "python3": executable file not found in $PATH'}}}]}}
    code, note = k8s.Client.wait_terminated(S(), "p", "main", deadline=time.monotonic() + 5)
    assert code == 128 and "StartError" in note and "executable file not found" in note, (code, note)

@check("ladder H12c: pytest in installed mode runs with --import-mode=importlib so the source tree does not shadow the package again (viva-biofilm L3)")
def _l_pytest_importlib():
    import dataclasses as _dc
    seen = {}
    class V:
        def run(self, image_ref, code_ref, cmd, mount, timeout_s, network=False, env=None):
            seen["env"] = env or {}; seen["cmd"] = cmd; return ladder.RunResult(True, 0, "", "")
        def outputs_listing(self): return []
    s = _dc.replace(spec(), install_mode="installed")
    ladder.run_l3(V(), "img", "/models/m/1.0", s, "pytest -q", 60)
    assert "--import-mode=importlib" in seen["env"].get("PYTEST_ADDOPTS", ""), seen
    ladder.run_l3(V(), "img", "/models/m/1.0", spec(), "pytest -q", 60)        # mounted: untouched
    assert "PYTEST_ADDOPTS" not in seen["env"], seen

@check("classify R2: `No module named 'tesbml'` escalates with evidence -- never ADD_PKG tesbml, and not the disproved tellurium pin (hold-out 5: 2.2.10 imports it too)")
def _c_tesbml():
    c = classify.classify("tellurium (from tellurium): ModuleNotFoundError: No module named 'tesbml'", rung="L1")
    assert (c.failure_class, c.action, c.arg) == ("UNSUPPORTED_TOOLCHAIN", "ESCALATE", None), c
    assert "tellurium" in c.evidence and "3 passes" in c.evidence

# ---------------------------------------------------------------- hold-out 5

@check("ladder H12d: under writable_copy, extra_path entries under code_path are moved into the copy (starsim: /model/tests/temp read-only while rootdir was /scratch/model)")
def _l_writable_copy_extra_path():
    import dataclasses as _dc
    seen = {}
    class V:
        def run(self, image_ref, code_ref, cmd, mount, timeout_s, network=False, env=None):
            seen["env"] = env or {}; seen["cmd"] = cmd; return ladder.RunResult(True, 0, "", "")
        def outputs_listing(self): return []
    s = _dc.replace(spec(), mount=MountContract(extra_path=("/model", "/model/src", "/opt/other"), writable_copy=True))
    ladder.run_l3(V(), "img", "/models/m/1.0", s, "pytest -q", 60)
    pp = seen["env"].get("PYTHONPATH", "")
    assert pp.split(":") == [ladder.SCRATCH + "/model", ladder.SCRATCH + "/model/src", "/opt/other"], pp
    s2 = _dc.replace(spec(), mount=MountContract(extra_path=("/opt/other",), writable_copy=True))
    ladder.run_l3(V(), "img", "/models/m/1.0", s2, "python run.py", 60)
    assert "PYTHONPATH" not in seen["env"], seen["env"]        # nothing under code_path: untouched

@check("driver/score H20: a verification on a test suite is tier 'tests' and is reported separately, not as build success (viva-yalla `pytest`)")
def _d_entry_tier():
    assert driver.entry_tier("pytest", "agent") == "tests"
    assert driver.entry_tier("Rscript -e 'testthat::test_local()'", "agent") == "tests"
    assert driver.entry_tier("make test", "agent") == "tests"
    assert driver.entry_tier("python tests/test_x.py", "agent") == "tests"
    assert driver.entry_tier("python demo/demo_report.py", "annotation") == "headline"
    assert driver.entry_tier("python studies/tumor-microenvironment/sims/run.py", "annotation") == "headline"
    assert driver.entry_tier("", None) == "none"
    # rollback: an apt repair after a broken build keeps the regressed spec; anything else rolls back
    assert driver.follows_through({"reached": "L0"}, "ADD_APT_PKG")
    assert not driver.follows_through({"reached": "L0"}, "UNPIN_PKG")
    assert not driver.follows_through({"reached": "L1"}, "ADD_APT_PKG")
    # aks-noise-8: a linter the agent moved to is not the repo's example...
    import examples as _ex
    assert driver.entry_tier("python scripts/lint-workspace.py", "agent") == "helper"
    assert driver.entry_tier("bash /model/scripts/check-no-local-paths.sh", "agent") == "helper"
    assert _ex.helper_reason("python tools/lint_all.py", [])
    assert driver.entry_tier("python demo/composite_report.py", "agent") == "headline"
    # ...unless the root README presents exactly that command as the run,
    readme = [{"command": "python scripts/run_model.py", "source": "README.md"}]
    assert driver.entry_tier("python scripts/run_model.py", "agent", readme) == "headline"
    # and a nested README does not count as the author's instruction.
    nested = [{"command": "python scripts/scrape.py", "source": "data/README.md"}]
    assert driver.entry_tier("python scripts/scrape.py", "agent", nested) == "helper"

@check("driver H30: init refuses a --repo that is not the Job's MODEL_REPO (voided hold-out 6: the agent built another model's directory under bench:biosimulators_tellurium)")
def _d_init_repo_binding():
    import types as _ty
    root, other = _repo({"run.py": "print(1)\n"}), _repo({"run.py": "print(2)\n"})
    saved = os.environ.get("MODEL_REPO")
    os.environ["MODEL_REPO"] = str(root)
    try:
        args = _ty.SimpleNamespace(repo=str(other), annotation=None, model_id="bench:m", job_id="job-h30", no_memory=True)
        try:
            driver.cmd_init(args, driver.load_config(None))
        except SystemExit as e:
            assert e.code == 2, e.code
        else:
            raise AssertionError("init accepted a repo other than MODEL_REPO")
    finally:
        os.environ.pop("MODEL_REPO", None) if saved is None else os.environ.__setitem__("MODEL_REPO", saved)

@check("score: a verdict on a tree that is not the pinned commit is void -- neither a success nor a trial (hold-out 6b: c302 verified on a checkout missing its package)")
def _s_source_mismatch():
    import score as _score
    gt = {"models": {"m": {"buildable": True, "example": "python run.py", "sha": "abc"}}}
    v = {"model_id": "bench:m", "job_id": "j", "status": "verified", "ladder_reached": "L3", "entrypoint_used": "python run.py",
         "entrypoint_tier": "headline", "lockfile_sha256": "sha256:x", "image_digest": "sha256:y", "code_revision": "unknown"}
    res = _score.score([], [v], gt, None)
    assert res["buildable_trials"] == 0 and res["void_source_mismatch"], res
    res = _score.score([], [dict(v, code_revision="abc")], gt, None)
    assert res["buildable_trials"] == 1 and not res["void_source_mismatch"], res
    # a symbolic ground-truth example (README_PY) is the harness's fixed command, not an alternate
    gt["models"]["m"]["example"] = "README_PY"
    res = _score.score([], [dict(v, code_revision="abc", entrypoint_used=examples.README_PY)], gt, None)
    assert res["success_on_alternate_example"] == 0 and res["build_success"] == 1.0, res

@check("draft: the interpreter default honours a requires-python floor; a native build gets a compiler; L3 runs in a writable copy (aks-rerun-7: cpm and biofilm each lost attempts to all three)")
def _d_draft_knows_what_the_repo_says():
    assert baseselect._python_tag({"python": {"requires_python": ">=3.12"}}, {}) == "3.12"
    assert baseselect._python_tag({"python": {"requires_python": ">=3.9"}}, {}) == "3.11"      # default already satisfies
    assert baseselect._python_tag({"python": {"requires_python": "<3.11"}}, {}) == "3.9"
    assert baseselect._python_tag({"python": {}}, {}) == "3.11"
    stale_ci = {"ci": [{"python_versions": ["3.11"]}], "python": {"requires_python": ">=3.12"}}
    assert baseselect._python_tag(stale_ci, {}) == "3.12"                                       # CI cannot overrule the project
    assert baseselect._python_tag({"ci": [{"python_versions": ["3.10"]}], "python": {"requires_python": ">=3.9"}}, {}) == "3.10"
    root = _repo({"pyproject.toml": '[build-system]\nrequires=["maturin>=1"]\nbuild-backend="maturin"\n[project]\nname="m"\nversion="0"\nrequires-python=">=3.12"\ndependencies=["numpy"]\n',
                  "m/__init__.py": "", "run.py": "import m\n"})
    ev = evidence.scan(str(root))
    choice = baseselect.select(ev, {})
    s = driver.draft_spec(ev, {}, choice, "sha256:" + "0" * 64, "kaniko")
    assert choice.base_image == "python:3.12-slim" and "build-essential" in s.apt_packages and s.mount.writable_copy, (choice, s)

@check("driver: a pin the index does not have for this interpreter is refused before it costs a build; an unknown index has no opinion (viva-amici amici==1.6.2, viva-simbio process-bigraph==0.0.66)")
def _d_index_versions():
    saved = driver._pypi_json
    driver._pypi_json = lambda _n: {"releases": {
        "1.0.0": [{"requires_python": ">=3.9"}], "1.0.1": [{"requires_python": ">=3.9"}],
        "1.2.0": [{"requires_python": ">=3.12"}], "1.10.0": [{"requires_python": ">=3.12"}], "0.9": [{"yanked": True}]}}
    try:
        have = driver.index_versions("amici")
        assert have["3.11"] == ["1.0.0", "1.0.1"] and have["3.13"][-1] == "1.10.0", have       # numeric order, not text
    finally:
        driver._pypi_json = saved
    assert driver.index_versions("amici") == {}

@check("logs: key_lines pulls the failure-naming lines from the whole log, not its tail")
def _l_key_lines():
    text = "CMake Error: No CMAKE_C_COMPILER could be found.\n" + "noise line\n" * 900 + "ERROR: Could not build wheels for amici\n"
    got = logs.key_lines(text)
    assert got[0].startswith("CMake Error") and got[-1].startswith("ERROR: Could not build") and len(got) == 2, got

@check("rules from aks-rerun-7: rustc's missing linker is the missing compiler; a build hook without npm gets nodejs+npm")
def _c_rerun7_rules():
    for txt in ("CMake Error: CMAKE_CXX_COMPILER not set, after EnableLanguage",
                "CMake Error at CMakeLists.txt:3 (project):\n  No CMAKE_C_COMPILER could be found."):
        c = classify.classify(txt + "\nERROR: Failed building wheel for pymem3dg", rung="L0")
        assert (c.action, c.arg, c.rule) == ("ADD_APT_PKG", "build-essential", "no_compiler"), c
    c = classify.classify("error: linker `cc` not found\n  = note: No such file or directory (os error 2)", rung="L0")
    assert (c.failure_class, c.action, c.arg, c.rule) == ("COMPILE_ERROR", "ADD_APT_PKG", "build-essential", "no_compiler"), c
    hook = "RuntimeError: loom bundle not built \u2014 npm not found on PATH.\nerror: metadata-generation-failed"
    c = classify.classify(hook, rung="L0")
    assert (c.action, c.arg, c.rule) == ("ADD_APT_PKG", "nodejs npm", "no_npm"), c

@check("policy 13 Nov: Node and headless Chrome are ordinary system packages; npm dependencies are baked at build time, never fetched at run time (viva-artistoo, viva-biofilm)")
def _c_policy_node_chrome():
    c = classify.classify("pbg_artistoo.runtime.NodeUnavailableError: Node.js is required to run Artistoo but `node` was not found on PATH.", rung="L3", exit_code=1)
    assert (c.action, c.arg, c.rule) == ("ADD_APT_PKG", "nodejs npm", "no_npm"), c
    msg = ("`npm` was not found on PATH to install it. Install Node.js/npm, then run `npm install` in "
           "/usr/local/lib/python3.11/site-packages/pbg_artistoo/node_bridge.")
    c = classify.classify(msg, rung="L3", exit_code=1)
    assert (c.action, c.arg) == ("NPM_INSTALL_DIR", "/usr/local/lib/python3.11/site-packages/pbg_artistoo/node_bridge"), c
    after = patch.apply(spec(), c.action, c.arg).spec
    text = render(after).text
    assert "npm install --no-audit --no-fund" in text and {"nodejs", "npm", "git"} <= set(after.apt_packages), text
    assert text.index("kind=pkg") < text.index("npm install") if "kind=pkg" in text else True
    for bad in ("relative/dir", "/a/../etc", "/x; rm -rf /"):
        try:
            patch.apply(spec(), "NPM_INSTALL_DIR", bad)
        except patch.PatchError:
            continue
        raise AssertionError(f"NPM_INSTALL_DIR accepted {bad!r}")
    c = classify.classify("ValueError: \nKaleido requires Google Chrome to be installed.\n    $ plotly_get_chrome", rung="L3", exit_code=1)
    assert (c.action, c.arg, c.rule) == ("ADD_APT_PKG", "chromium", "kaleido_chrome"), c

@check("policy 13 Nov: README python blocks and R vignettes are the repo's example -- run verbatim from the mounted repo, chosen over the test suite, never over a documented script")
def _x_readme_and_vignettes():
    import examples as _ex, subprocess as _sp, shlex as _sh
    fence = "`" * 3
    readme = f"# pkg\n{fence}sh\npip install pkg\n{fence}\n{fence}py\nimport json\nx = 2\n{fence}\ntext\n{fence}python\nprint('README_RAN', x + 1)\n{fence}\n{fence}R\nlibrary(pkg)\n{fence}\n"
    root = _repo({"README.md": readme, "pkg/__init__.py": "", "tests/test_a.py": "def test_a(): pass\n"})
    ex = _ex.discover(root, ["README.md", "pkg/__init__.py", "tests/test_a.py"])
    assert ex[0]["command"] == _ex.README_PY and _ex.auto_choosable(ex[0]), ex
    assert _ex.is_command(_ex.README_PY) and _ex.grounded(root, _ex.README_PY, ex) is None
    out = _sp.run(_sh.split(_ex.README_PY.replace("python", sys.executable, 1)), cwd=root, capture_output=True, text=True)
    assert out.returncode == 0 and "README_RAN 3" in out.stdout, out                   # both blocks, in order, one program
    cmd, src, _ = driver.choose_entry({}, {"examples": ex}, [])
    assert cmd == _ex.README_PY and driver.entry_tier(cmd, src) == "headline", (cmd, src)
    root2 = _repo({"README.md": readme + f"{fence}sh\npython demo/run.py\n{fence}\n", "demo/run.py": "print(1)\n"})
    ex2 = _ex.discover(root2, ["README.md", "demo/run.py"])
    assert driver.choose_entry({}, {"examples": ex2}, [])[0] == "python demo/run.py", ex2  # a documented script still wins
    r = _repo({"DESCRIPTION": "Package: p\nSuggests: knitr, dplyr\n", "NAMESPACE": "", "vignettes/p.Rmd": "x", "vignettes/_child.Rmd": "x",
               "tests/testthat/test-a.R": "x", "tests/testthat.R": "x"})
    exr = _ex.discover(r, ["DESCRIPTION", "vignettes/p.Rmd", "vignettes/_child.Rmd", "tests/testthat/test-a.R", "tests/testthat.R"])
    vig = _ex.vignette_command("vignettes/p.Rmd")
    assert [e["command"] for e in exr if e["source"] == "vignettes"] == [vig], exr
    assert driver.choose_entry({}, {"examples": exr}, [])[0] == vig and driver.entry_tier(vig, "repo_example") == "headline"
    assert ladder.entry_from_command(vig)["kind"] == "none" and _sh.split(vig)[:2] == ["Rscript", "-e"]
    need = dict(driver.runner_deps(vig, "renv", {"r": {"suggests": ["dplyr"]}}))
    assert "knitr" in need and "dplyr" in need, need

@check("driver: ADD_PKG of a name the repo declares from git installs that git source, not the same-named index project (aks-rerun-7: viva-membrane-actin's optional pbg-mem3dg)")
def _d_add_pkg_declared_source():
    vcs = {"pbg-mem3dg": "git:https://github.com/o/pbg-mem3dg.git#" + "e" * 40, "local-sib": "path:../sib"}
    got = driver.declared_source_arg("pbg_mem3dg", vcs)
    assert got == "pbg-mem3dg @ git+https://github.com/o/pbg-mem3dg@" + "e" * 40, got
    for same in ("scipy", "scipy>=1.10", "BH Rcpp", "local-sib"):       # index names, families, path sources: untouched
        assert driver.declared_source_arg(same, vcs) == same, same
    out = patch.apply(spec(), "ADD_PKG", got).spec.pkg_specs
    assert got in out and "@" not in [s.strip() for s in out], out      # one requirement, not split on spaces

@check("driver M7: git sources a git dependency itself needs are added as direct references -- from the lockfile's closure at its shas, else from the dependency's own [tool.uv.sources] (hold-out 6b: vivarium-workbench -> viva-basic-processes / viva-marketplace, four repos at L0)")
def _d_transitive_git():
    wb = "git+https://github.com/o/workbench@" + "a" * 40
    # 1. lockfile closure: git children at their locked sha, through a registry package too; no network
    lock = {"graph": {"workbench": ["numpy", "basic", "mid"], "mid": ["deep"], "basic": [], "deep": [], "numpy": []},
            "sources": {"workbench": "git:https://github.com/o/workbench.git?branch=main#" + "a" * 40, "numpy": "registry:https://pypi.org/simple",
                        "mid": "registry:https://pypi.org/simple",
                        "basic": "git:https://github.com/o/basic.git?branch=main#" + "b" * 40, "deep": "git:https://github.com/o/deep.git#" + "c" * 40}}
    def no_net(ref):
        raise AssertionError("the lockfile answers this; no fetch")
    got = driver.transitive_git_sources({"workbench": wb}, lock, no_net)
    assert got == {"basic": ("git+https://github.com/o/basic@" + "b" * 40, "workbench"),
                   "deep": ("git+https://github.com/o/deep@" + "c" * 40, "workbench")}, got
    # 2. no lock: the dependency's pyproject, recursively; dev-only and path sources stay out
    pages = {"git+https://github.com/o/workbench@main": """
[project]
dependencies = ["numpy", "viva-basic-processes", "viva_catalog>=1"]
[tool.uv.sources]
viva-basic-processes = { git = "https://github.com/o/basic.git", branch = "main" }
viva-catalog = { git = "https://github.com/o/marketplace.git", rev = "4e72e3b" }
devtool = { git = "https://github.com/o/devtool.git" }
sibling = { path = "../sibling" }
""", "git+https://github.com/o/basic@main": """
[project]
dependencies = ["leaf"]
[tool.uv.sources]
leaf = { git = "https://github.com/o/leaf.git", tag = "v1" }
"""}
    asked = []
    def fetch(ref):
        asked.append(ref)
        return pages.get(ref, "")
    got = driver.transitive_git_sources({"workbench": "git+https://github.com/o/workbench@main"}, {}, fetch)
    assert got == {"viva-basic-processes": ("git+https://github.com/o/basic@main", "workbench"),
                   "viva-catalog": ("git+https://github.com/o/marketplace@4e72e3b", "workbench"),
                   "leaf": ("git+https://github.com/o/leaf@v1", "viva-basic-processes")}, got
    assert "devtool" not in got and "sibling" not in got
    # a fetch that fails or returns junk adds nothing and does not raise
    assert driver.transitive_git_sources({"x": "git+https://github.com/o/x@main"}, {}, lambda r: "not [toml") == {}
    assert driver._fetch_pyproject("git+https://gitlab.com/o/x@main") == ""        # ponytail ceiling: GitHub only

# ---------------------------------------------------------------- sprint before hold-out 6

@check("classify: a toolchain's read-only object-file error at L3 is a mount-contract repair -> writable_copy (epidemics: compile_dll `can't create odin.o`)")
def _c_toolchain_readonly():
    c = classify.classify("gcc -std=gnu17 ...\nFatal error: can't create odin.o: Read-only file system\nERROR: compilation failed for package 'epidemics'",
                          rung="L3", mount={"code_path": "/model"}, source_tops=("src", "R"))
    assert (c.failure_class, c.action, c.arg) == ("MOUNT_CONTRACT_ERROR", "FIX_MOUNT_CONTRACT", "writable_copy=true"), c
    assert c.rule == "toolchain_readonly", c.rule

@check("examples H22: environment-setup lines are not commands (viva-cpm init chose `python -m venv … && source …`)")
def _e_setup_lines():
    for bad in ["python -m venv .venv && source .venv/bin/activate", "source .venv/bin/activate", ". venv/bin/activate && python run.py",
                "pip install -e .", "uv sync", "conda create -n x python=3.11", "conda activate x", "cd repo", "export FOO=1", "git clone https://x/y"]:
        assert not examples.is_command(bad), bad
    for good in ["python run.py", "pytest -q", "Rscript scripts/a.R", "python -m mypkg.cli --n 3", "uv run python demo.py"]:
        assert examples.is_command(good), good

@check("classify R3: pip `metadata-generation-failed` from a legacy sdist importing a module at setup time steps the interpreter down one rung, never ADD_PKG (c302 x2)")
def _c_legacy_sdist():
    err = ("Collecting termcolor~=1.1.0\n  Downloading termcolor-1.1.0.tar.gz\n  Preparing metadata (setup.py): finished with status 'error'\n"
           "  ModuleNotFoundError: No module named 'termcolor'\n  note: This error originates from a subprocess, and is likely not a problem with pip.\n"
           "error: metadata-generation-failed\n× Encountered error while generating package metadata.")
    c = classify.classify(err, rung="L0", python_version="3.11")
    assert (c.failure_class, c.action, c.arg) == ("DEP_RESOLUTION_CONFLICT", "CHANGE_INTERPRETER_VERSION", "3.10"), c
    c = classify.classify(err, rung="L0", python_version="3.9")
    assert (c.failure_class, c.action) == ("DEP_RESOLUTION_CONFLICT", "ESCALATE"), c
    # a plain ModuleNotFoundError without the metadata marker is still py_module
    c = classify.classify("ModuleNotFoundError: No module named 'termcolor'", rung="L1", python_version="3.11")
    assert c.rule == "py_module" and c.action == "ADD_PKG", c

@check("M1: a uv.lock git source renders as a pinned PEP 508 direct reference and the image gets git (viva-membrane-actin-composite, viva-mgen)")
def _m1_git_direct_ref():
    assert driver.git_direct_ref("pbg-mem3dg", "git:https://github.com/vivarium-collective/pbg-mem3dg.git#e71d97c1") == "git+https://github.com/vivarium-collective/pbg-mem3dg@e71d97c1"
    assert driver.git_direct_ref("viva-parsimony", "https://github.com/vivarium-collective/viva-parsimony#main") == "git+https://github.com/vivarium-collective/viva-parsimony@main"
    assert driver.git_direct_ref("x", "path:../sibling") is None and driver.git_direct_ref("x", "workspace") is None
    # uv.lock query forms seen on viva-membrane-actin-composite's sibling packages
    assert driver.git_direct_ref("x", "git:https://github.com/vc/pbg-emitters.git?branch=main#8a99539d") == "git+https://github.com/vc/pbg-emitters@8a99539d"
    assert driver.git_direct_ref("x", "git:https://github.com/vc/ic.git?rev=65c793fd#65c793fd") == "git+https://github.com/vc/ic@65c793fd"
    root = _repo({"pyproject.toml": '[project]\nname="m"\nversion="0.1"\ndependencies=["numpy","viva-parsimony","pbg-mem3dg"]\n'
                                    '[tool.uv.sources]\nviva-parsimony = { git = "https://github.com/vc/viva-parsimony", branch = "main" }\n'
                                    'pbg-mem3dg = { git = "https://github.com/vc/pbg-mem3dg.git" }\n',
                  "uv.lock": 'version = 1\n[[package]]\nname = "pbg-mem3dg"\nversion = "0.1.0"\nsource = { git = "https://github.com/vc/pbg-mem3dg.git#e71d97c1" }\n'
                             '[[package]]\nname = "numpy"\nversion = "2.1.0"\nsource = { registry = "https://pypi.org/simple" }\n',
                  "m/__init__.py": ""})
    ev = evidence.scan(root); ch = baseselect.select(ev, {})
    s = driver.draft_spec(ev, {}, ch, "sha256:" + "a" * 64, "kaniko")
    specs = {patch.req_name(x): x for x in s.pkg_specs}
    assert specs["pbg-mem3dg"] == "pbg-mem3dg @ git+https://github.com/vc/pbg-mem3dg@e71d97c1", specs
    assert specs["viva-parsimony"] == "viva-parsimony @ git+https://github.com/vc/viva-parsimony@main", specs
    assert specs["numpy"] == "numpy==2.1.0", specs                      # lock pin still applies to registry deps
    assert driver.draft_spec.vcs_unpinned == ["viva-parsimony"] and set(driver.draft_spec.vcs_installed) == {"pbg-mem3dg", "viva-parsimony"}
    assert driver.draft_spec.pkg_origin["pbg-mem3dg"].startswith("git:")
    txt = render(s).text
    assert "git" in [a for a in re.findall(r"apt-get install -y --no-install-recommends \\\n\s+([^\\]+)", txt)[0].split()], txt
    assert "'pbg-mem3dg @ git+https://github.com/vc/pbg-mem3dg@e71d97c1'" in txt, txt
    assert "git" not in render(spec()).text.split("apt-get")[-1] if "apt-get" in render(spec()).text else True

@check("classify M1: a failed git fetch is UNKNOWN_DISTRIBUTION naming the ref, not a network outage and not py_module")
def _c_git_fetch():
    c = classify.classify("Running command git clone --filter=blob:none --quiet https://github.com/vc/x /tmp/pip-install-abc\n"
                          "fatal: repository 'https://github.com/vc/x/' not found\nerror: subprocess-exited-with-error", rung="L0")
    assert c.failure_class == "UNKNOWN_DISTRIBUTION" and c.rule == "git_fetch_failed" and "vc/x" in (c.arg or ""), c
    c = classify.classify("fatal: reference is not a tree: deadbeef\n", rung="L0")
    assert c.arg == "deadbeef", c

@check("envspec M6: rocker/r-ver bases install from the P3M binary mirror for their Ubuntu release, source CRAN as fallback; other R bases source-only")
def _r_p3m():
    import envspec
    assert envspec.r_repos("rocker/r-ver:4.4.1@sha256:" + "a" * 64) == ["https://p3m.dev/cran/__linux__/jammy/latest", "https://cloud.r-project.org"]
    assert envspec.r_repos("rocker/r-ver:4.5.0") == ["https://p3m.dev/cran/__linux__/noble/latest", "https://cloud.r-project.org"]
    assert envspec.r_repos("r-base:4.4.1") == ["https://cloud.r-project.org"]
    import dataclasses as _dc
    s = _dc.replace(spec(), base_image="rocker/r-ver:4.4.1", pkg_manager="renv", pkg_specs=["deSolve", "testthat"])
    txt = render(s).text
    assert "p3m.dev/cran/__linux__/jammy" in txt and "HTTPUserAgent" in txt and "ENVBUILD_R_NOT_INSTALLED" in txt, txt

@check("driver M6: the build budget is per package manager -- R gets its own key or x3, pip the base figure; the deadline rule follows it")
def _d_build_budget():
    import configparser as _cp, dataclasses as _dc
    cfg = _cp.ConfigParser(); cfg.read_dict({"budgets": {"build_timeout_s": "600", "verify_timeout_s": "300", "l3_timeout_max_s": "1800"}})
    assert driver.build_timeout_s(cfg, spec()) == 600
    assert driver.build_timeout_s(cfg, _dc.replace(spec(), pkg_manager="renv")) == 1800
    assert driver.build_timeout_s(cfg, _dc.replace(spec(), pkg_manager="mamba")) == 1200
    cfg.set("budgets", "build_timeout_renv_s", "2400")
    assert driver.build_timeout_s(cfg, _dc.replace(spec(), pkg_manager="renv")) == 2400
    assert driver.attempt_deadline_s(cfg, _dc.replace(spec(), pkg_manager="renv")) == 2400 + 600 + 1800 + 180

@check("memory: a verified verdict is remembered per model; a failed one is not; recall returns the spec, command and L3 timeout; forget drops it")
def _mem_roundtrip():
    import memory, tempfile as _tf, dataclasses as _dc
    out = _tf.mkdtemp()
    s = _dc.replace(spec(), l3_timeout_s=1200, pkg_specs=["numpy==2.0.0"])
    state = {"model_id": "bench:x", "job_id": "job-1", "code_revision": "abc", "command": "python run.py", "entrypoint_source": "annotation",
             "best": {"rung": "L3", "spec": s.to_dict(), "image_digest": "sha256:" + "1" * 64, "lockfile_sha256": "sha256:" + "2" * 64}}
    assert memory.remember(out, state, {"status": "failed"}) is None and memory.recall(out, "bench:x") is None
    p = memory.remember(out, state, {"status": "verified", "run": {"run_id": "r1"}, "charged_attempts": 4})
    assert p and p.exists()
    e = memory.recall(out, "bench:x")
    assert e["command"] == "python run.py" and e["l3_timeout_s"] == 1200 and e["job_id"] == "job-1" and e["charged_attempts"] == 4
    assert EnvSpec.from_dict(e["spec"]).pkg_specs == ["numpy==2.0.0"]
    assert memory.recall(out, "bench:other") is None
    assert memory.forget(out, "bench:x") and memory.recall(out, "bench:x") is None

@check("driver memory: init drafts from the remembered spec (spec_source=memory), keeps the evidence draft alongside, and --no-memory ignores it")
def _d_init_memory():
    import memory, tempfile as _tf, types as _ty, dataclasses as _dc, configparser as _cp
    out = _tf.mkdtemp(); root = _repo({"run.py": "print(1)\n", "requirements.txt": "numpy\n"})
    remembered = _dc.replace(spec(), pkg_specs=["numpy==1.26.4", "scipy==1.13.0"], l3_timeout_s=900)
    memory.remember(out, {"model_id": "bench:m", "job_id": "job-prev", "code_revision": "zzz", "command": "python run.py", "entrypoint_source": "annotation",
                          "best": {"rung": "L3", "spec": remembered.to_dict(), "image_digest": None, "lockfile_sha256": None}},
                    {"status": "verified", "run": {"run_id": "r0"}, "charged_attempts": 3})
    cfg = _cp.ConfigParser(); cfg.read_dict(driver.DEFAULTS) if hasattr(driver, "DEFAULTS") else None
    cfg = driver.load_config(None) if hasattr(driver, "load_config") else cfg
    cfg.set("paths", "outputs", out)
    captured = {}
    saved_emit, saved_resolve = driver.emit, baseselect.resolve_digest
    driver.emit = lambda d: captured.update(d)
    baseselect.resolve_digest = lambda *a, **k: "sha256:" + "a" * 64
    try:
        args = _ty.SimpleNamespace(repo=str(root), annotation=None, model_id="bench:m", job_id="job-t1", no_memory=False)
        driver.cmd_init(args, cfg)
        assert captured["spec_source"] == "memory" and captured["memory"]["job_id"] == "job-prev" and captured["memory"]["same_revision"] is False
        assert captured["draft_spec"]["pkg_specs"] == ["numpy==1.26.4", "scipy==1.13.0"] and captured["draft_spec"]["l3_timeout_s"] == 900
        assert captured["draft_from_evidence"]["pkg_specs"] == ["numpy"], captured["draft_from_evidence"]["pkg_specs"]
        st = driver.load_state(cfg, "job-t1"); assert st["spec_source"] == "memory" and st["spec"]["l3_timeout_s"] == 900
        captured.clear()
        args = _ty.SimpleNamespace(repo=str(root), annotation=None, model_id="bench:m", job_id="job-t2", no_memory=True)
        driver.cmd_init(args, cfg)
        assert captured["spec_source"] == "evidence" and captured["draft_spec"]["pkg_specs"] == ["numpy"] and captured["memory"] is None
    finally:
        driver.emit, baseselect.resolve_digest = saved_emit, saved_resolve

@check("builder: the Kaniko pod declares cpu/memory/ephemeral-storage requests and limits (namespace LimitRange defaults of 256Mi kill a build); config.ini [builder] overrides per key")
def _b_resources():
    import builder as _b, configparser as _cp
    class C: namespace = "ns"
    bb = _b.K8sBuilder("job-x", C(), "reg", "pvc", "/work")
    m = bb._pod_manifest("p", "reg/envbuild:t", "/work/context", 600)
    r = m["spec"]["containers"][0]["resources"]
    assert set(r) == {"requests", "limits"} and r["limits"]["ephemeral-storage"] == _b.BUILD_RESOURCES["limits"]["ephemeral-storage"], r
    cfg = _cp.ConfigParser(); cfg.read_dict({"builder": {"limit_memory": "16Gi", "request_ephemeral": "", "limit_ephemeral": "64Gi"}})
    r2 = _b.resources_from_config(cfg, "builder", _b.BUILD_RESOURCES)
    assert r2["limits"]["memory"] == "16Gi" and r2["limits"]["ephemeral-storage"] == "64Gi" and r2["requests"]["ephemeral-storage"] == _b.BUILD_RESOURCES["requests"]["ephemeral-storage"], r2

# ---------------------------------------------------------------- rerun 6 (rev 4.14) layer

@check("ladder H24: a distribution with no top-level module (intel-cmplr-lib-rt, mkl) is not probed at L1 and passes")
def _l_no_module_dist():
    import subprocess as _sp
    env = {**os.environ, "ENVBUILD_PROBE": ladder._L1_PROBE, "ENVBUILD_DISTS": "pyyaml,no-such-dist-xyz", "ENVBUILD_MODS": "pyyaml=yaml"}
    r = _sp.run([sys.executable, "-c", ladder._RUNNER], env=env, capture_output=True, text=True, timeout=120)
    assert r.returncode == 1 and "no-such-dist-xyz" in r.stderr
    block = ladder._L1_PROBE.split("mods = top_level(dist) or")[1]
    assert re.search(r"if not mods:\s*\n(?:\s*#.*\n)*\s*continue", block), block[:400]

@check("driver H26: the entry's runner is a dependency -- `pytest` for a pytest entry (c302 StartError 128), testthat + DESCRIPTION Suggests for an R test entry (epidemics, epimodel)")
def _d_runner_deps():
    assert driver.runner_deps("pytest -q", "pip", {}) == [("pytest", "entry: pytest runner")]
    assert driver.runner_deps("python -m pytest tests", "pip", {})[0][0] == "pytest"
    assert driver.runner_deps("python run.py", "pip", {}) == []
    ev = {"r": {"suggests": ["testthat", "knitr", "socialmixr"]}}
    deps = [d for d, _ in driver.runner_deps("Rscript -e 'testthat::test_local()'", "renv", ev)]
    assert deps[0] == "testthat" and "socialmixr" in deps and "knitr" in deps, deps
    assert driver.runner_deps("Rscript scripts/run.R", "renv", ev) == []

@check("evidence: DESCRIPTION Suggests are parsed separately from Depends/Imports/LinkingTo")
def _e_suggests():
    root = _repo({"DESCRIPTION": "Package: ep\nImports: Rcpp, deSolve\nLinkingTo: Rcpp\nSuggests: testthat (>= 3.0), knitr, deSolve\n", "R/a.R": ""})
    ev = evidence.scan(root)
    assert ev["r"]["suggests"] == ["knitr", "testthat"], ev["r"]
    assert "deSolve" in ev["r"]["deps"] and "testthat" not in ev["r"]["deps"]

@check("evidence H27: heavy/alternative-backend optional groups (`sim`, `gpu`, `all`) stay out of the draft and are recorded; `dev`/`demo`/`viz` stay in")
def _e_optional_groups():
    root = _repo({"pyproject.toml": '[project]\nname="m"\nversion="0.1"\ndependencies=["numpy"]\n'
                                    '[project.optional-dependencies]\nsim=["pbg-mem3dg","pbg-readdy"]\ndemo=["plotly"]\ndev=["pytest"]\ngpu=["cupy"]\n', "m/__init__.py": ""})
    ev = evidence.scan(root); d = ev["python"]["declared_deps"]
    assert "plotly" in d and "pytest" in d and "pbg-mem3dg" not in d and "cupy" not in d, d
    assert set(ev["python"]["optional_groups_skipped"]) == {"sim", "gpu"}, ev["python"]["optional_groups_skipped"]

@check("builder: no --kaniko-dir (Kaniko deletes /kaniko, where the registry Secret is mounted read-only); a Kaniko usage banner is an infra failure, not the model's")
def _b_kaniko_dir():
    import builder as _b
    class C: namespace = "ns"
    m = _b.K8sBuilder("job-x", C(), "reg", "pvc", "/work")._pod_manifest("p", "reg/envbuild:t", "/work/context", 600)
    args = m["spec"]["containers"][0]["args"]
    assert not any(a.startswith("--kaniko-dir") for a in args), args
    c = classify.classify("Error: unlinkat //kaniko/.docker/config.json: read-only file system\nUsage:\n  executor [flags]\n  executor [command]\n", rung="L0")
    assert c.failure_class == "INFRA_UNAVAILABLE", c

@check("driver: choose_entry prefers a documented script over a test runner when both are repo examples (viva-mgen: README has `pytest` and a study run)")
def _d_choose_script_over_tests():
    ev = {"examples": [{"command": "pytest", "source": "README.md", "tier": "smoke", "placeholders": False},
                       {"command": "python workspace/studies/fig2-growth/sims/run.py", "source": "README.md", "tier": "smoke", "placeholders": False}]}
    cmd, src, corr = driver.choose_entry({}, ev, [])
    assert cmd.startswith("python workspace/") and src == "repo_example", (cmd, src)
    cmd2, _, _ = driver.choose_entry({}, {"examples": ev["examples"][:1]}, [])
    assert cmd2 == "pytest"
    assert driver.is_test_runner("Rscript -e 'testthat::test_local()'") and driver.is_test_runner("python -m pytest -q") and not driver.is_test_runner("python run.py tests/data.csv")
    assert driver.entry_tier("python -m pytest", "repo_example") == "tests" and driver.entry_tier("python run.py", "annotation") == "headline"

@check("resolve: a proof of no-solution refuses, a missing wheel adds the toolchain, anything else is no opinion; git lines are never resolved")
def _resolve_first():
    from envspec import EnvSpec
    NOVER = "  × No solution found when resolving dependencies:\n  ╰─▶ Because there is no version of amici==1.6.2 and you require\n      amici==1.6.2, we can conclude that your requirements are unsatisfiable.\n"
    NOWHEEL = ("  × No solution found when resolving dependencies:\n  ╰─▶ Because all versions of amici have no usable wheels and you require\n      amici, we can conclude\n\n"
               "hint: Wheels are required for `amici` because building from source is disabled for all packages (i.e., with `--no-build`)\n")
    seen = []
    def run(reqs, py):
        seen.append((list(reqs), py))
        if any(r.startswith("amici==1.6.2") for r in reqs): return 1, NOVER
        if any(r.startswith("amici") for r in reqs): return 1, NOWHEEL
        if "old-only" in reqs and py != "3.10": return 1, NOVER.replace("amici==1.6.2", "old-only")
        if "distutils" in reqs: return 1, "No solution found when resolving dependencies: Because there are no versions of distutils and you require distutils, we can conclude"
        return 0, ""
    r = resolve.check(["amici==1.6.2", "numpy"], "3.11", run)
    assert r["ok"] is False and "no version of amici==1.6.2" in r["problem"] and "×" not in r["problem"], r
    r = resolve.check(["amici", "numpy", "wb @ git+https://github.com/x/wb@abc", "-e .", "/model"], "3.11", run)
    assert r == {"ok": True, "needs_build": ["amici"], "problem": None}, r
    assert all("git+" not in x and x not in ("-e .", "/model") for reqs, _ in seen for x in reqs), seen
    assert resolve.check(["numpy"], "3.11", lambda *_: (2, "error: network unreachable"))["ok"] is None
    assert resolve.check(["numpy"], "3.11")["ok"] is None                      # the suite's offline stub
    assert resolve.best_python(["old-only"], ["3.12", "3.11", "3.10"], run)[0] == "3.10"
    # driver: the draft moves interpreter, gains the toolchain, and reports an unresolvable set
    old = resolve._uv
    try:
        resolve._uv = run
        f = []
        sp = driver.resolve_first(EnvSpec(base_image="python:3.12-slim", base_digest="sha256:" + "a" * 64, pkg_specs=["old-only", "amici"]), ">=3.10", f)
        assert sp.base_image == "python:3.10-slim" and sp.base_digest == "" and "build-essential" in sp.apt_packages, sp
        assert {x["code"] for x in f} == {"interpreter_from_resolution", "source_build_expected"}, f
        f = []
        sp = driver.resolve_first(EnvSpec(base_image="python:3.13-slim", base_digest="", pkg_specs=["distutils", "numpy"]), None, f)
        assert sp.pkg_specs == ["numpy"] and [x["code"] for x in f] == ["requirement_not_on_index"], (sp.pkg_specs, f)
        ok = EnvSpec(base_image="python:3.11-slim", base_digest="", pkg_specs=["numpy"])
        bad = EnvSpec(base_image="python:3.11-slim", base_digest="", pkg_specs=["numpy", "amici==1.6.2"])
        assert "amici==1.6.2" in driver.resolution_refusal(ok, bad)
        assert driver.resolution_refusal(bad, bad) is None                      # nothing about packages changed
        worse = EnvSpec(base_image="python:3.11-slim", base_digest="", pkg_specs=["amici==1.6.2"])
        assert driver.resolution_refusal(bad, worse) is None                    # already broken: do not block the repair
        conda = EnvSpec(base_image="mambaorg/micromamba:1.5", base_digest="", pkg_manager="conda", pkg_specs=["amici==1.6.2"])
        assert driver.resolution_refusal(ok, conda) is None
    finally:
        resolve._uv = old

@check("live: the scratch pod holds no credential and uses no exec; a step that succeeded is not re-run; a new base starts a new pod; a run carries the image ENV and the mounts")
def _live_session():
    import tempfile, live as _live
    _live.registry.image_shell = lambda ref: None             # offline: no registry
    from envspec import EnvSpec, MountContract
    class C(FakeClient):
        def get_pod(self, name): return {"status": {"phase": "Running"}}
    with tempfile.TemporaryDirectory() as d:
        work, models = Path(d) / "work", Path(d) / "models"
        (models / "bench-x" / "1.0").mkdir(parents=True)
        c, st = C(), {}
        s = _live.LiveSession("job-x", c, st, "wpvc", str(work), "mpvc", str(models), str(models / "bench-x" / "1.0"))
        ran, fail = [], {"needle": None}
        _orig_chmod = Path.chmod
        Path.chmod = lambda self, mode: (_ for _ in ()).throw(PermissionError(1, "Operation not permitted"))  # Azure Files
        def fake_exec(script, timeout_s):
            ran.append(script)
            bad = fail["needle"] and fail["needle"] in script
            return (1, "E: Unable to locate package nope", 1.0) if bad else (0, "", 1.0)
        s._exec = fake_exec
        dg = "sha256:" + "a" * 64
        spec = EnvSpec(base_image="python:3.12-slim", base_digest=dg, apt_packages=["git"], pkg_specs=["numpy"],
                       env_vars={"FOO": "bar baz"}, mount=MountContract(workdir="/model/demo"))
        b = s.build(spec, "", 600)
        Path.chmod = _orig_chmod
        ran = [x for x in ran if x != "true\n"]                  # the start-up handshake
        assert b.ok and b.image_ref == "live" and b.vertices_total == len(ran) >= 4, (b, len(ran))
        m = c.created[0]; ps = m["spec"]; ct = ps["containers"][0]
        # the pull secret is the kubelet's (never a volume); no token, no secret mounted
        assert ps["automountServiceAccountToken"] is False and ps["imagePullSecrets"] == [{"name": "envbuild-registry-auth"}] and ps["activeDeadlineSeconds"] > 0
        assert len(ps["containers"]) == 1 and "initContainers" not in ps
        assert all("secret" not in v for v in ps["volumes"]), ps["volumes"]
        assert ct["image"] == f"python:3.12-slim@{dg}" and ct["securityContext"]["allowPrivilegeEscalation"] is False
        # the run-time contract is mounted at its real paths, as a verification pod mounts it
        vm = {v["mountPath"]: v for v in ct["volumeMounts"]}
        assert vm["/model"]["name"] == "models" and vm["/model"]["readOnly"] is True and vm["/model"]["subPath"] == "bench-x/1.0", vm
        assert vm["/inputs"]["subPath"] == "job-x/inputs" and vm["/outputs"]["subPath"] == "job-x/outputs", vm
        # a repair that adds one apt package re-runs the apt step and nothing else
        n0 = len(ran); spec.apt_packages = ["git", "g++"]
        b = s.build(spec, "", 600)
        assert b.ok and len(ran) == n0 + 1 and "g++" in ran[-1] and b.cache_hits >= 3, (len(ran) - n0, b)
        # a failing step is reported against its spec field and is retried next round
        spec.apt_packages = ["git", "g++", "nope"]; fail["needle"] = "nope"
        b = s.build(spec, "", 600)
        assert not b.ok and (b.failed_step_kind, b.failed_step_field) == ("apt", "apt_packages") and "Unable to locate" in b.stderr, b
        fail["needle"] = None; n0 = len(ran)
        assert s.build(spec, "", 600).ok and len(ran) == n0 + 1
        # a failure at the package step still reports the steps it reused before it
        spec.pkg_specs = ["numpy", "nope-pkg"]; fail["needle"] = "nope-pkg"
        b = s.build(spec, "", 600)
        assert not b.ok and b.failed_step_kind == "pkg" and b.cache_hits == 2 and b.vertices_total == 1, b
        fail["needle"] = None; spec.pkg_specs = ["numpy"]
        # ladder runs: image ENV, per-run env, mounts as links, workdir, the command
        r = s.climb_with(spec).run("live", "/x", ["python", "demo.py", "a b"], spec.mount, 60, env={"ENVBUILD_X": "1"})
        sc = ran[-1]
        assert r.ok and "export FOO='bar baz'" in sc and "export ENVBUILD_X=1" in sc and "cd /model/demo" in sc, sc
        assert "python demo.py 'a b'" in sc and "ln -s" not in sc, sc
        # a base with a configured SHELL (micromamba) runs build steps through it, as Kaniko does
        _live.registry.image_shell = lambda ref: ["/usr/local/bin/_dockerfile_shell.sh"]
        spec.base_image = "mambaorg/micromamba:1.5"
        assert s.build(spec, "", 600).ok
        runs = [x for x in ran if "apt-get" in x]
        assert runs and "exec /usr/local/bin/_dockerfile_shell.sh '" in runs[-1], runs[-1][-300:]
        _live.registry.image_shell = lambda ref: None
        spec.base_image = "python:3.12-slim"
        # installed mode copies the source instead of linking it; the changed key starts a new pod
        spec.install_mode = "installed"
        assert s.build(spec, "", 600).ok and len(c.created) == 3
        assert any("cp -a /envbuild-src/. /model/" in x for x in ran)
        vm = {v["mountPath"]: v for v in c.created[-1]["spec"]["containers"][0]["volumeMounts"]}
        assert "/envbuild-src" in vm and "/model" not in vm, vm                 # installed: source aside, copied in
        s.cleanup("job-x")
        assert len(c.deleted) == 3 and st["pod"] is None

@check("classify: `cannot import name` from the repo's own package is never a pin of that package (pass 7, viva-mgen: PIN_PKG viva_mgen==0.1.0)")
def _c_cannot_import_own():
    txt = "ImportError: cannot import name 'fig2_growth' from 'viva_mgen.composites' (/usr/local/lib/python3.11/site-packages/viva_mgen/composites/__init__.py)"
    c = classify.classify(txt, rung="L3", local_modules=["viva_mgen"], install_mode="installed")
    assert (c.failure_class, c.action, c.rule) == ("RUNTIME_ERROR", None, "cannot_import_name"), c
    c = classify.classify(txt, rung="L3", source_tops=["viva_mgen"], install_mode="mounted")
    assert (c.failure_class, c.action) == ("IMPORT_PATH_ERROR", "FIX_MOUNT_CONTRACT"), c
    c = classify.classify(txt.replace("/usr/local/lib/python3.11/site-packages", "/model"), rung="L3",
                          local_modules=["viva_mgen"], install_mode="mounted")
    assert c.failure_class == "RUNTIME_ERROR" and c.action is None, c
    # a dependency's missing name is still a pin of the dependency
    c = classify.classify("ImportError: cannot import name 'composite_spec' from 'process_bigraph' (/usr/local/lib/python3.12/site-packages/process_bigraph/__init__.py)", rung="L2", local_modules=["viva_simbio"])
    assert (c.failure_class, c.action) == ("ABI_MISMATCH", "PIN_PKG") and c.arg.replace("_", "-") == "process-bigraph", c
    c = classify.classify(txt, rung="L1", local_modules=["viva_mgen"])
    assert (c.failure_class, c.action) == ("ABI_MISMATCH", "PIN_PKG"), c        # L1: no code mounted, so it is a dependency

@check("verdict: every close rests on a clean attempt -- never verified, failed or escalated straight from a live rehearsal")
def _d_verdict_needs_clean():
    clean_pass = {"job_id": "j", "last": {"ok": True, "live": False}, "best": {"image_digest": "sha256:x"}}
    live_pass = {"job_id": "j", "last": {"ok": True, "live": True}, "best": {"image_digest": "sha256:x"}}
    live_fail = {"job_id": "j", "last": {"ok": False, "live": True}, "best": {}}
    clean_fail = {"job_id": "j", "last": {"ok": False, "live": False}, "best": {}}
    assert driver.verdict_refusal("verified", clean_pass) is None
    assert "live rehearsal" in driver.verdict_refusal("verified", live_pass)
    assert "not a pass" in driver.verdict_refusal("verified", clean_fail)
    assert driver.verdict_refusal("escalated", live_fail) and driver.verdict_refusal("failed", live_fail)
    assert driver.verdict_refusal("escalated", clean_fail) is None and driver.verdict_refusal("failed", clean_fail) is None
    assert driver.verdict_refusal("error", live_fail) is None and driver.verdict_refusal("budget_exhausted", live_fail) is None

@check("bench: every ground-truth and manifest file parses, and each model names buildable + example (eeeac71 shipped an unparseable ground truth)")
def _bench_files_parse():
    import yaml as _y
    for f in sorted((ROOT / "bench").glob("*.yaml")):
        d = _y.safe_load(f.read_text(encoding="utf-8"))
        if "ground_truth" in f.name:
            for k, v in d["models"].items():
                assert "buildable" in v and "example" in v, (f.name, k)

# ---------------------------------------------------------------- explore-sbml-1 (annotated SBML entries)
RR = ("python -c \"import roadrunner,sys; print(roadrunner.RoadRunner(sys.argv[1]).simulate(0, "
      "float(sys.argv[2]), 1000))\" <MODEL> <END_TIME>")
RR_ARGS = [{"name": "MODEL", "default": "Malinzi2018.xml", "position": 1},
           {"name": "END_TIME", "default": 10.0, "position": 2}]

@check("examples: `sys.argv[1]` inside `python -c` code is not a placeholder; `<SLUG>` outside it is")
def _ex_placeholder_inline_code():
    assert not examples.has_placeholder("python -c \"import sys; print(sys.argv[1])\" model.xml")
    assert not examples.has_placeholder("Rscript -e 'x <- c(1,2)[1]'")
    assert examples.has_placeholder("python run.py <SLUG>") and examples.has_placeholder(RR)

@check("examples: annotated `<BLANK>`s are filled from `arguments` defaults; one without a default stays unfilled")
def _ex_fill_placeholders():
    filled = examples.fill_placeholders(RR, RR_ARGS)
    assert filled.endswith(" Malinzi2018.xml 10.0") and not examples.has_placeholder(filled), filled
    by_pos = examples.fill_placeholders("run <A> <B>", [{"name": "x", "default": 2, "position": 2},
                                                         {"name": "y", "default": 1, "position": 1}])
    assert by_pos == "run 1 2", by_pos
    assert examples.fill_placeholders(RR, [RR_ARGS[0], {"name": "END_TIME", "default": None, "position": 2}]) == RR

@check("examples: SET_ENTRYPOINT to an annotated entry is grounded, with batch flags or other blank values; an unannotated command on the same file is not (explore-sbml-1)")
def _ex_grounded_annotated():
    root = _repo({"k.ode": "", "k-octave.m": "", "Malinzi2018.xml": ""})
    ann = ["xppaut k.ode", "octave-cli k-octave.m", RR]
    assert examples.grounded(root, "octave-cli k-octave.m", [], annotated=ann) is None
    assert examples.grounded(root, "xppaut -silent k.ode", [], annotated=ann) is None
    rr = examples.fill_placeholders(RR, RR_ARGS).replace(" 10.0", " 0.05")
    assert examples.grounded(root, rr, [], annotated=ann) is None, rr
    assert examples.grounded(root, "cat k.ode", [], annotated=ann)                  # same file, not the annotated run
    assert examples.grounded(root, "xppaut -silent k.ode", [])                       # no annotation: still refused

@check("evidence: an annotated entry whose blanks all have defaults reads as a runnable command; init picks it")
def _e_annotation_filled():
    d = Path(tempfile.mkdtemp())
    (d / "execution.yaml").write_text(json.dumps({"execution": {"entry_points": [
        {"command": RR, "arguments": RR_ARGS}, {"command": "CopasiSE Malinzi2018.cps", "arguments": []}]}}))
    ann = evidence.read_annotation(d)
    ep = ann["entry_points"][0]
    assert ep["command_template"] == RR and ep["command"].endswith("Malinzi2018.xml 10.0"), ep
    root = _repo({"Malinzi2018.xml": "", "Malinzi2018.cps": ""})
    findings = examples.check_annotation(root, ann, [])
    assert not any(f["code"] == "placeholder_args" for f in findings), findings
    assert driver.choose_entry(ann, {"examples": []}, findings)[0] == ep["command"]

@check("draft_spec: an annotation `system` name that is not a Debian package (`CopasiSE`) is dropped with a finding, not handed to apt")
def _d_draft_apt_names():
    root = _repo({"model.xml": "<sbml/>"})
    ev = evidence.scan(root)
    ann = {"system_deps": ["xppaut", "CopasiSE"]}
    s = driver.draft_spec(ev, ann, baseselect.select(ev, ann), "sha256:" + "a" * 64, "kaniko")
    assert "xppaut" in s.apt_packages and "CopasiSE" not in s.apt_packages, s.apt_packages
    assert "CopasiSE" in driver.draft_spec.dropped_deps, driver.draft_spec.dropped_deps

@check("ladder + verdict: a silent exit 0 with no files is a weak L3, and `verified` is refused on any weak L3 (explore-sbml-2: an Octave export that never called main())")
def _l3_no_trace():
    from envspec import EnvSpec
    def climb_with(log, files=()):
        class V:
            def run(self, image_ref, code_ref, cmd, mount, timeout_s, **kw):
                return ladder.RunResult(True, 0, "", log)
            def outputs_listing(self): return list(files)
        sp = EnvSpec(base_image="python:3.12-slim", base_digest="sha256:" + "a" * 64)
        return ladder.climb(V(), "img", "/models/m/1.0", sp, {"kind": "none", "value": ""}, "octave-cli x.m", 60)
    silent = climb_with("  \n")
    assert silent.reached == "L3" and silent.notes["l3_claim"].startswith("weak: exit 0 with no output"), silent.notes
    assert not climb_with("t=100 C=0.547\n").notes["l3_claim"].startswith("weak")
    assert not climb_with("", files=["out/trace.csv"]).notes["l3_claim"].startswith("weak")
    st = {"job_id": "j", "best": {"image_digest": "sha256:x"},
          "last": {"ok": True, "live": False, "l3_claim": silent.notes["l3_claim"]}}
    assert "weakly" in driver.verdict_refusal("verified", st)
    assert driver.verdict_refusal("escalated", st) is None                 # an honest close stays open
    st["last"]["l3_claim"] = "ran clean; no declared file outputs to verify"
    assert driver.verdict_refusal("verified", st) is None
    # The attempt's hint agrees with the verdict (explore-sbml-3 was told "close verified" over silence).
    assert "will be refused" in driver.attempt_next("j", False, silent.notes["l3_claim"])
    assert "--status verified" in driver.attempt_next("j", False, "ran clean; no declared file outputs to verify")
    assert "rehearsal" in driver.attempt_next("j", True, None)

@check("live: a driver killed mid-round never reuses a step number already on disk (explore-sbml-2: Azure Files refused the rename)")
def _live_step_number_from_disk():
    import tempfile, threading, live as _live
    class C(FakeClient):
        def get_pod(self, name): return {"status": {"phase": "Running"}}
    with tempfile.TemporaryDirectory() as d:
        st = {"gen": 1, "n": 1, "pod": "p"}
        s = _live.LiveSession("job-x", C(), st, "wpvc", d, "mpvc", d, d)
        x = Path(d) / "job-x" / "live1"
        # state says 1, but 2 and 3 ran under a driver that died before saving: next is 4
        for f in ("in/1.sh", "out/1.rc", "in/2.sh", "out/2.log", "out/2.rc", "in/3.sh", "out/3.rc"):
            (x / f).parent.mkdir(parents=True, exist_ok=True); (x / f).write_text("0")
        def loop():                                  # the container's side: answer what arrives
            for _ in range(100):
                if (x / "in" / "4.sh").exists():
                    (x / "out" / "4.log").write_text("ok"); (x / "out" / "4.rc").write_text("0"); return
                time.sleep(0.05)
        t = threading.Thread(target=loop); t.start()
        got = s._exec("true\n", 5); t.join()
        assert got[:2] == (0, "ok") and st["n"] == 4, (got, st)

@check("k8s: every created pod is owned by the agent's pod when the downward API names it; unset adds nothing; the caller's manifest is not mutated")
def _k8s_pod_owner():
    c = k8s.Client("https://x", "default")
    c.api = lambda method, path, body=None, **_: body
    pod = {"kind": "Pod", "metadata": {"name": "envbuild-job-x-a1"}, "spec": {}}
    saved = {k: os.environ.pop(k, None) for k in ("ENVBUILD_OWNER_POD_NAME", "ENVBUILD_OWNER_POD_UID")}
    try:
        assert "ownerReferences" not in c.create_pod(pod)["metadata"]
        os.environ.update(ENVBUILD_OWNER_POD_NAME="envbuild-20261204-x-abcde", ENVBUILD_OWNER_POD_UID="1234-uid")
        sent = c.create_pod(pod)["metadata"]
        assert sent["name"] == "envbuild-job-x-a1" and sent["ownerReferences"] == [
            {"apiVersion": "v1", "kind": "Pod", "name": "envbuild-20261204-x-abcde", "uid": "1234-uid"}], sent
        assert "ownerReferences" not in pod["metadata"], "caller's manifest was mutated"
    finally:
        for k, v in saved.items():
            os.environ.pop(k, None)
            if v is not None:
                os.environ[k] = v
    import yaml as _y
    env = {e["name"]: e for e in _y.safe_load((ROOT / "deploy" / "agent-job.yaml").read_text(encoding="utf-8"))
           ["spec"]["template"]["spec"]["containers"][0]["env"]}
    assert env["ENVBUILD_OWNER_POD_NAME"]["valueFrom"]["fieldRef"]["fieldPath"] == "metadata.name"
    assert env["ENVBUILD_OWNER_POD_UID"]["valueFrom"]["fieldRef"]["fieldPath"] == "metadata.uid"

# ---------------------------------------------------------------- every entry point (mism-dev Repressilator)
# The registry listed one libroadrunner run twice: the template the annotation
# wrote (`<MODEL> <END_TIME>`, END_TIME default null) and the filled string the
# agent verified. These pin the identity (bind), the proposal (argument default,
# not a new command), the pinned-model finding, and the verdict-time entry checks.
RR_NULL = [{"name": "MODEL", "default": "BIOMD0000000012_url.xml", "position": 1},
           {"name": "END_TIME", "default": None, "position": 2}]
RR_RUN = RR.replace("<MODEL>", "BIOMD0000000012_url.xml").replace("<END_TIME>", "10")

@check("examples: bind ties a filled run to its template; batch flags are allowed; "
       "another program binds to nothing")
def _ex_bind():
    filled = examples.fill_placeholders(RR, RR_ARGS)
    assert examples.bind(RR, filled) == {"MODEL": "Malinzi2018.xml", "END_TIME": "10.0"}
    assert examples.bind(RR, RR_RUN) == {"MODEL": "BIOMD0000000012_url.xml", "END_TIME": "10"}
    assert examples.bind("xppaut k.ode", "xppaut -silent k.ode") == {}           # no blanks, flag added
    assert examples.bind("xppaut k.ode", "cat k.ode") is None                     # another program
    assert examples.bind(RR, "python -c 'print(1)'") is None                     # concrete token missing
    assert examples.blanks_only(RR, RR_RUN)
    assert not examples.blanks_only("xppaut k.ode", "xppaut -silent k.ode")

@check("examples: pinned_argument fires when a blank defaults to the record's own model file "
       "(source or model_files.master), not on an ordinary input")
def _ex_pinned_argument():
    root = _repo({"BIOMD0000000012_url.xml": "<sbml/>", "run.py": ""})
    ep = {"command": RR, "command_template": RR, "arguments": RR_NULL, "source": "BIOMD0000000012_url.xml"}
    pin = [f for f in examples.check_annotation(root, {"entry_points": [ep]}, [])
           if f["code"] == "pinned_argument"]
    assert pin and "<MODEL>" in pin[0]["detail"] and "<END_TIME>" not in pin[0]["detail"], pin
    assert pin[0]["suggestion"].endswith("BIOMD0000000012_url.xml <END_TIME>"), pin[0]["suggestion"]
    via_master = {"model_master": "BIOMD0000000012_url.xml", "entry_points": [{**ep, "source": None}]}
    assert any(f["code"] == "pinned_argument" for f in examples.check_annotation(root, via_master, []))
    plain = {"entry_points": [{"command": "python run.py <CFG>", "source": "run.py",
                               "arguments": [{"name": "CFG", "default": "a.yaml", "position": 1}]}]}
    assert not any(f["code"] == "pinned_argument" for f in examples.check_annotation(root, plain, []))
    d = Path(tempfile.mkdtemp())
    (d / "execution.yaml").write_text(json.dumps({"execution": {
        "model_files": {"master": "BIOMD0000000012_url.xml"},
        "entry_points": [{"command": RR, "arguments": RR_NULL, "source": "BIOMD0000000012_url.xml"}]}}))
    ann = evidence.read_annotation(d)
    assert ann["model_master"] == ann["entry_points"][0]["source"] == "BIOMD0000000012_url.xml", ann

@check("driver: SET_ENTRYPOINT that fills an annotated template proposes the null-default blank, "
       "not a new command")
def _d_entry_corrections():
    eps = [{"command": "python a.py"},
           {"command": RR, "command_template": RR, "arguments": RR_NULL}]
    c = driver.entry_corrections(eps, "python a.py", RR_RUN, "agent")
    assert [x["field"] for x in c] == ["entry_points[1].arguments[END_TIME].default"], c
    assert c[0]["was"] is None and c[0]["now"] == "10" and c[0]["outcome"] == "pending"
    # every blank had a default: overriding one is not a correction
    assert driver.entry_corrections([{"command": RR, "command_template": RR, "arguments": RR_ARGS}],
                                    None, RR_RUN, "agent") == []
    # a batch flag added to an annotated entry: the command, at that entry's index
    c = driver.entry_corrections([{"command": "python a.py"}, {"command": "xppaut k.ode"}],
                                 "xppaut k.ode", "xppaut -silent k.ode", "batch")
    assert [(x["field"], x["now"]) for x in c] == [("entry_points[1].command", "xppaut -silent k.ode")], c
    c = driver.entry_corrections(eps, "python a.py", "python other.py", "repo")
    assert c[0]["field"] == "entry_points[0].command", c
    # identity: an exact entry beats an earlier generic template that would also bind
    eps_g = [{"command": "python <S>"}, {"command": "python a.py"}]
    assert driver.primary_entry(eps_g, "python a.py") == (1, {})
    assert driver.primary_entry([{"command": "python <S>"}], "python b.py") == (0, {"S": "b.py"})

class _EntryClient(FakeClient):                    # pylint: disable=unused-argument
    """Exit and log depend on what the pod runs: `broken.py` fails, the rest print a result."""

    def wait_terminated(self, name, container, deadline, poll_s=2.0):
        return (1 if "broken.py" in json.dumps(self.created[-1]) else 0), ""

    def pod_log(self, name, container, tail_bytes=200_000):
        return ("Traceback (most recent call last):\nModuleNotFoundError: No module named 'scipy'"
                if "broken.py" in json.dumps(self.created[-1]) else "result 1.0")

def _entry_job(eps, command, client):
    """A verified job's state on a temp work claim, with the cluster faked."""
    root = _repo({"BIOMD0000000012_url.xml": "<sbml/>", "broken.py": "import scipy\n", "ok.py": "print(1)\n",
                  "plot.py": ""})
    work = Path(tempfile.mkdtemp(prefix="envbuild-work-"))
    cfg = driver.load_config(None)
    cfg.set("paths", "outputs", str(Path(tempfile.mkdtemp(prefix="envbuild-out-"))))
    cfg.set("builder", "work_mount", str(work))
    cfg.set("builder", "models_mount", str(root.parent))
    ann = {"entry_points": eps}
    st = {"job_id": "job-ep", "model_id": "bench:rr", "repo": str(root), "annotation": ann,
          "command": command, "spec": spec().to_dict(), "started_at": time.time(),
          "annotation_findings": examples.check_annotation(root, ann, []),
          "best": {"rung": "L3", "spec": spec().to_dict(), "image_ref": "reg/x@sha256:" + "b" * 64,
                   "image_digest": "sha256:" + "b" * 64},
          "last": {"ok": True, "failed_rung": None,
                   "l3_claim": "ran clean; no declared file outputs to verify"}}
    saved = driver.make_client
    driver.make_client = lambda _cfg, _st: client
    return cfg, st, work, saved

@check("driver: a verified close runs every other annotated entry on the verified image; "
       "the primary is reported, not re-run")
def _d_check_entries():
    eps = [{"command": RR_RUN, "command_template": RR, "arguments": RR_NULL,
            "source": "BIOMD0000000012_url.xml"},
           {"command": "python broken.py"},
           {"command": "python plot.py <OUT>", "command_template": "python plot.py <OUT>", "arguments": []},
           {"command": "python ok.py"},
           {"command": "python gone.py"}]
    client = _EntryClient()
    cfg, st, work, saved = _entry_job(eps, RR_RUN, client)
    try:
        res = driver.check_entries(cfg, st, "verified")
    finally:
        driver.make_client = saved
    assert [r["status"] for r in res] == ["verified", "failed", "skipped", "verified", "skipped"], res
    assert res[4]["reason"].startswith("file_missing: gone.py"), res[4]
    p = res[0]
    assert p["primary"] and p["template"] == RR, p
    assert p["bindings"] == {"MODEL": "BIOMD0000000012_url.xml", "END_TIME": "10"}, p
    assert res[1]["failed_rung"] in ("L2", "L3") and res[1]["failure_class"], res[1]
    assert "scipy" in res[1]["reason"], res[1]
    assert res[2]["reason"] == "no default for <OUT>" and res[2]["command"] is None, res[2]
    assert all(set(r) == set(res[0]) for r in res), "every row carries every key"
    sent = json.dumps(client.created)
    assert "roadrunner" not in sent and "plot.py" not in sent, "primary re-run or unrunnable entry run"
    for m in client.created:                   # the same isolation as any verification pod
        ps = m["spec"]
        assert ps["automountServiceAccountToken"] is False
        assert m["metadata"]["labels"].get("envbuild.io/network") == "deny"
        assert not ps.get("initContainers") and len(ps["containers"]) == 1
    subs = {vm["subPath"] for m in client.created for vm in m["spec"]["containers"][0]["volumeMounts"]
            if vm["subPath"].startswith("job-ep/outputs")}
    assert subs <= {"job-ep/outputs-e1", "job-ep/outputs-e3"} and "job-ep/outputs-e3" in subs, subs
    assert st["entry_point_results"] is res and st["entry_check_seconds"] >= 0
    n = len(client.created)
    assert driver.check_entries(cfg, st, "verified") is res, "cached"
    assert len(client.created) == n, "cached: nothing runs twice"
    # a crash in the checks is recorded on the entry, never raised into the verdict write
    st.pop("entry_point_results")
    driver.make_client = lambda _cfg, _st: (_ for _ in ()).throw(KeyError("no kubeconfig"))
    try:
        res = driver.check_entries(cfg, st, "verified")
    finally:
        driver.make_client = saved
    assert res[1]["status"] == "skipped" and res[1]["reason"].startswith("entry check error"), res[1]
    shutil.rmtree(work, ignore_errors=True)

@check("driver: any other close runs nothing; "
       "a primary the annotation does not list is reported with template null")
def _d_check_entries_unrun():
    eps = [{"command": "python ok.py"}, {"command": "python broken.py"}]
    client = _EntryClient()
    cfg, st, work, saved = _entry_job(eps, "python demo.py", client)
    st["last"] = {"ok": False, "failed_rung": "L3", "failure_class": "RUNTIME_ERROR"}
    try:
        res = driver.check_entries(cfg, st, "failed")
    finally:
        driver.make_client = saved
    assert not client.created, "a non-verified close must not run anything"
    assert res[0]["primary"] and res[0]["template"] is None and res[0]["status"] == "failed", res[0]
    assert res[0]["failure_class"] == "RUNTIME_ERROR"
    assert [(r["status"], r["reason"]) for r in res[1:]] == [("skipped", "job closed failed")] * 2, res
    v = {k: None for k in record.VERDICT_REQUIRED if k != "entry_point_results"}
    v.update(model_id="m", job_id="j", status="failed")
    try:
        record.write_verdict(str(work), v)
        raise AssertionError("verdict without entry_point_results accepted")
    except record.RecordError:
        pass
    shutil.rmtree(work, ignore_errors=True)

# ---------------------------------------------------------------- report
if __name__ == "__main__":
    for line in PASSED:
        print(f"  ok  {line}")
    print(f"\n{len(PASSED)} checks passed")
