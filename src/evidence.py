"""Non-LLM repo scan -> evidence.json, plus the annotation-YAML reader.

Everything here is deterministic: no model call, no network. The output is the
sole input to base selection and the main input to spec synthesis, so it needs
to be cheap enough to run on every job and boring enough to trust.

The CI-workflow extractor is deliberately prominent: a passing `test.yml` is a
*verified* install sequence on a known OS, which makes it the highest-value file
in most repos.
"""

from __future__ import annotations

import json
import os
import re
import tomllib
from pathlib import Path

import yaml

import examples as examples_mod

# Files whose mere presence tells us something. Kept flat so the scan is one pass.
MARKERS = [
    "README.md", "README.rst", "README.txt", "LICENSE", "CITATION.cff",
    "pyproject.toml", "setup.py", "setup.cfg", "requirements.txt", "Pipfile",
    "environment.yml", "environment.yaml", "conda.yaml", "poetry.lock",
    "Dockerfile", "docker-compose.yml", "compose.yaml", "Makefile", "CMakeLists.txt",
    ".python-version", "runtime.txt", "package.json",
    "Project.toml", "Manifest.toml", "DESCRIPTION", "NAMESPACE", "renv.lock",
    "Snakefile", "nextflow.config", "manifest.xml",
]

# Never scanned: VCS metadata, caches, virtualenvs, and the result dirs that
# make a 3 MB repo look like a 900 MB one.
IGNORE_DIRS = {
    ".git", ".hg", ".svn", "__pycache__", ".mypy_cache", ".pytest_cache",
    ".ruff_cache", ".tox", ".venv", "venv", "env", "node_modules", ".ipynb_checkpoints",
    "build", "dist", ".eggs", "site-packages", ".idea", ".vscode",
    "out", "outputs", "output", "results", "result", "figures", "figs",
}
IGNORE_SUFFIXES = {".pyc", ".pyo", ".so", ".o", ".a", ".dylib", ".class"}

LANG_EXT = {
    ".py": "python", ".ipynb": "python", ".pyx": "python",
    ".R": "r", ".r": "r", ".Rmd": "r",
    ".jl": "julia", ".m": "matlab", ".c": "c", ".cpp": "cpp", ".cc": "cpp",
    ".f90": "fortran", ".xml": "xml", ".sbml": "sbml", ".cellml": "cellml",
    ".bngl": "bngl", ".nml": "neuroml", ".mod": "neuron", ".hoc": "neuron",
}

_REQ_LINE = re.compile(r"^\s*([A-Za-z0-9][\w.\-]*\s*(?:\[[^\]]+\])?\s*[=<>!~]*[^#;]*)")
_APT_LINE = re.compile(r"apt(?:-get)?\s+install[^\n&|;]*", re.IGNORECASE)


def _walk(root: Path):
    """Yield every non-ignored file under root, as (relative Path, size)."""
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in IGNORE_DIRS and not d.startswith(".git")]
        for fn in filenames:
            p = Path(dirpath) / fn
            if p.suffix in IGNORE_SUFFIXES:
                continue
            try:
                yield p.relative_to(root), p.stat().st_size
            except OSError:
                continue


def _read(path: Path, limit: int = 200_000) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")[:limit]
    except OSError:
        return ""


def _apt_from(text: str) -> list[str]:
    """Pull package names out of any `apt-get install ...` line."""
    out = []
    for chunk in _APT_LINE.findall(text):
        for tok in chunk.split()[2:]:
            # skip flags, pinned versions, line continuations and the verb itself
            if tok.startswith("-") or "=" in tok or tok in ("install", "apt", "apt-get", "\\"):
                continue
            out.append(tok)
    return sorted(set(out))


def _parse_requirements(text: str) -> list[str]:
    deps = []
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line or line.startswith("-"):
            continue
        m = _REQ_LINE.match(line)
        if m:
            deps.append(m.group(1).strip())
    return deps


def _undeclared_imports(root: Path, files: list[str], declared: list[str], lock: dict | None,
                        vcs: dict | None = None) -> dict:
    """{module: pypi distribution} for third-party imports inside the repo's own
    importable packages (directories with `__init__.py`; tests excluded) that
    no declared dependency and no lockfile entry provides. Scripts, notebooks
    and examples are not scanned: their imports are optional by nature
    (`scripts/ec2_cluster.py` importing boto3 is not a model dependency).
    Module -> distribution uses classify.MODULE_PYPI, falling back to the name.
    """
    import ast
    import sys as _sys
    from classify import MODULE_PYPI
    stdlib = set(getattr(_sys, "stdlib_module_names", ()))
    norm = lambda n: re.sub(r"[-_.]+", "-", n).lower()
    have = {norm(re.split(r"[\[<>=!~;\s@]", d, 1)[0]) for d in declared if d}
    if lock and lock.get("versions"):
        have |= {norm(k) for k in lock["versions"]}
    files = [Path(f).as_posix() for f in files]          # host scan may carry backslashes
    pkg_dirs = {str(Path(f).parent.as_posix()) for f in files if Path(f).name == "__init__.py"}
    pkg_dirs = {d for d in pkg_dirs if not re.search(r"(^|/)(tests?|testing|examples?|docs?|scripts?)(/|$)", d)}
    # Anything importable from the repo root is local: package dirs, plain
    # top-level dirs (`from scripts.x import ...`), top-level modules.
    # Anything the repo could put on sys.path is local: every package dir,
    # every directory name, every module stem *anywhere* in the tree. The
    # hold-out pass pinned `SpreadsheetDataReader` (c302/SpreadsheetDataReader.py,
    # imported bare after a sys.path tweak) and `ConnPlotter` (a vendored
    # module) as PyPI distributions; neither exists there.
    local = ({Path(d).name for d in pkg_dirs}
             | {part for f in files for part in Path(f).parts[:-1]}
             | {Path(f).stem for f in files if Path(f).suffix == ".py"})
    # Modules the declared/locked distributions provide under another name
    # (cv2 <- opencv-python OR opencv-python-headless; PIL <- pillow; yaml <- pyyaml).
    provided = set()
    for mod, dist in MODULE_PYPI.items():
        if norm(dist) in have:
            provided.add(mod)
    if any(h.startswith("opencv-") for h in have):
        provided.add("cv2")
    # A module whose name shares a distinctive token with a declared or
    # VCS-sourced distribution is taken as provided by it: `neuroml` by
    # pyNeuroML, `WormNeuroAtlasReader` by WormNeuroAtlas, `pbg_parsimony` by
    # the git-sourced viva-parsimony. Distribution -> module names are not
    # knowable without installing, and a wrong PyPI guess costs an L0 attempt.
    generic = {"pbg", "viva", "vivarium", "py", "python", "lib", "core", "api", "utils", "tools"}
    def tokens(n):
        return {t for t in re.split(r"[-_.]+", n.lower()) if len(t) >= 4 and t not in generic}
    dist_names = [norm(re.split(r"[\[<>=!~;\s@]", d, 1)[0]) for d in declared if d] + list(vcs or {})
    dist_tokens = [tokens(d) for d in dist_names]
    def provided_by_name(top):
        t, n = tokens(top), norm(top)
        return any((t & dt) or (len(n) >= 5 and (n in d or d in n)) for d, dt in zip(dist_names, dist_tokens))

    # Guarded imports are optional by construction: inside `try:` (the except
    # branch handles their absence) or under `if __name__ == "__main__":`.
    def guarded_lines(tree):
        lines = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Try):
                for b in node.body:
                    lines.update(range(b.lineno, (b.end_lineno or b.lineno) + 1))
            elif isinstance(node, ast.If) and "__main__" in ast.dump(node.test):
                for b in node.body:
                    lines.update(range(b.lineno, (b.end_lineno or b.lineno) + 1))
        return lines

    out: dict[str, str] = {}
    for f in files:
        if not f.endswith(".py") or not any(f.startswith(d + "/") for d in pkg_dirs):
            continue
        if re.search(r"(^|/)(tests?|conftest)", f):
            continue
        try:
            tree = ast.parse(_read(root / f))
        except (SyntaxError, ValueError):
            continue
        skip = guarded_lines(tree)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                names = [node.module]
            else:
                continue
            if node.lineno in skip:
                continue
            for n in names:
                top = n.split(".")[0]
                if top in stdlib or top in local or top in provided or top.startswith("_"):
                    continue
                if provided_by_name(top):
                    continue
                dist = MODULE_PYPI.get(top, top)
                if norm(dist) not in have and norm(top) not in have:
                    out[top] = dist
    return out


def _norm_name(n: str) -> str:
    return re.sub(r"[-_.]+", "-", n).lower()


def _parse_lockfile(root: Path) -> dict | None:
    """First lockfile found -> {"kind", "file", "versions": {normalised name: version}}.

    uv.lock / poetry.lock (TOML `[[package]]`), Pipfile.lock (JSON), and a
    requirements.txt whose every line is `==`-pinned (pip-compile output).
    renv.lock is reported but not used for pinning yet: R installs need
    `remotes::install_version`, which the renderer does not emit.
    """
    def full(path, cap=8 * 1024 * 1024):
        # `_read` caps at 200 KB for scan speed; a uv.lock is routinely bigger
        # and a truncated TOML parses as nothing.
        try:
            return path.read_text(encoding="utf-8", errors="replace")[:cap]
        except OSError:
            return ""

    def toml_packages(path):
        try:
            data = tomllib.loads(full(path))
        except Exception:
            return None
        pk = [p for p in data.get("package", []) if isinstance(p, dict) and p.get("name")]
        versions = {_norm_name(p["name"]): str(p["version"]) for p in pk if p.get("version")}
        # Where each locked package comes from. Only `registry` entries are
        # pip-installable by name; git/path/editable/virtual ones are the
        # project itself or a sibling checked out from VCS.
        sources = {}
        for p in pk:
            src = p.get("source") or {}
            if isinstance(src, dict) and src:
                kind = next(iter(src)); sources[_norm_name(p["name"])] = f"{kind}:{src[kind]}"
        # Who needs whom, for the git closure (driver.transitive_git_sources).
        graph = {_norm_name(p["name"]): sorted({_norm_name(d["name"]) for d in p.get("dependencies") or []
                                                 if isinstance(d, dict) and d.get("name")}) for p in pk}
        return versions, sources, graph

    for name in ("uv.lock", "poetry.lock"):
        if (root / name).exists():
            v = toml_packages(root / name)
            if v and v[0]:
                return {"kind": name.split(".")[0], "file": name, "versions": v[0], "sources": v[1], "graph": v[2]}
    if (root / "Pipfile.lock").exists():
        try:
            data = json.loads(full(root / "Pipfile.lock"))
            v = {_norm_name(k): str(spec.get("version", "")).lstrip("=")
                 for sec in ("default", "develop") for k, spec in (data.get(sec) or {}).items()
                 if isinstance(spec, dict) and spec.get("version")}
            if v:
                return {"kind": "pipfile", "file": "Pipfile.lock", "versions": v}
        except Exception:
            pass
    for req in sorted(root.glob("requirements*.txt")):
        lines = [ln.split("#")[0].strip() for ln in _read(req).splitlines()]
        lines = [ln for ln in lines if ln and not ln.startswith("-")]
        if lines and all("==" in ln for ln in lines):
            v = {_norm_name(re.split(r"[\[=<>!~;\s]", ln, 1)[0]): ln.split("==", 1)[1].split(";")[0].strip()
                 for ln in lines}
            return {"kind": "requirements-pinned", "file": req.name, "versions": v}
    if (root / "renv.lock").exists():
        try:
            data = json.loads(full(root / "renv.lock"))
            v = {k: str(p.get("Version")) for k, p in (data.get("Packages") or {}).items() if p.get("Version")}
            return {"kind": "renv", "file": "renv.lock", "versions": v, "usable": False}
        except Exception:
            pass
    return None


def _pep440(spec: str) -> str:
    """Poetry's caret/tilde shorthand as a PEP 440 range: `^7.1.0` -> `>=7.1.0,<8`,
    `~1.2` -> `>=1.2,<1.3`. pip was handed `docker^7.1.0` verbatim in the
    hold-out pass and the agent spent two attempts on it."""
    s = spec.strip()
    m = re.fullmatch(r"([\^~])\s*(\d+)(?:\.(\d+))?(?:\.(\d+))?", s)
    if not m:
        return s
    op, maj, mi, pa = m.group(1), int(m.group(2)), m.group(3), m.group(4)
    low = ".".join(x for x in (str(maj), mi, pa) if x is not None)
    if op == "^":
        if maj > 0 or mi is None:
            high = f"{maj + 1}"
        elif int(mi) > 0 or pa is None:
            high = f"0.{int(mi) + 1}"
        else:
            high = f"0.0.{int(pa) + 1}"
    else:
        high = f"{maj}.{int(mi) + 1}" if mi is not None else f"{maj + 1}"
    return f">={low},<{high}"


_HEAVY_GROUP = re.compile(r"^(gpu|cuda|rocm|mpi|hpc|sim|simulation|simulators?|backends?|full|all|complete|heavy|"
                          r"accel|jax|torch|tensorflow|tf|cluster|dask|ray|cloud|aws|gcp|azure|s3|slurm|docs?|lint|typing)$", re.I)


def _parse_pyproject(path: Path) -> dict:
    try:
        data = tomllib.loads(_read(path))
    except (tomllib.TOMLDecodeError, ValueError):
        return {}
    proj = data.get("project", {})
    poetry = data.get("tool", {}).get("poetry", {})
    deps = list(proj.get("dependencies") or [])
    # Optional groups are included (the example may need `demo`/`viz`), except
    # ones whose name says "heavy alternative backend": membrane-actin's `sim`
    # extra (pymem3dg + readdy, compiled against netcdf/cmake) cost three build
    # attempts for a demo that skips them when absent. Skipped groups are
    # recorded so the agent can ADD_PKG from them when L3 says so.
    skipped_groups = {}
    for gname, group in (proj.get("optional-dependencies") or {}).items():
        if _HEAVY_GROUP.search(gname):
            skipped_groups[gname] = list(group)
        else:
            deps.extend(group)
    if not deps and poetry.get("dependencies"):
        deps = [k if v in ("*", None) else f"{k}{_pep440(v)}" if isinstance(v, str) else k
                for k, v in poetry["dependencies"].items() if k.lower() != "python"]
    # Dependencies that do not come from the index: `[tool.uv.sources]`
    # (git/path/url) and Poetry's `{git = ...}` tables. pip cannot install
    # these by name; the classifier needs to know which names those are.
    vcs = {}
    for k, v in (data.get("tool", {}).get("uv", {}).get("sources") or {}).items():
        if isinstance(v, dict) and any(s in v for s in ("git", "path", "url", "workspace")):
            if v.get("git"):
                ref = v.get("rev") or v.get("tag") or v.get("branch")
                vcs[_norm_name(k)] = str(v["git"]) + (f"#{ref}" if ref else "")
            else:
                vcs[_norm_name(k)] = ("path:" + str(v["path"])) if v.get("path") else ("url:" + str(v["url"])) if v.get("url") else "workspace"
    for k, v in (poetry.get("dependencies") or {}).items():
        if isinstance(v, dict) and any(s in v for s in ("git", "path", "url")):
            if v.get("git"):
                ref = v.get("rev") or v.get("tag") or v.get("branch")
                vcs[_norm_name(k)] = str(v["git"]) + (f"#{ref}" if ref else "")
            else:
                vcs[_norm_name(k)] = ("path:" + str(v["path"])) if v.get("path") else "url:" + str(v["url"])
    return {
        "requires_python": proj.get("requires-python") or poetry.get("python"),
        "deps": deps,
        "name": proj.get("name") or poetry.get("name"),
        "vcs_sources": vcs,
        "optional_groups_skipped": skipped_groups,
        "build_requires": (data.get("build-system") or {}).get("requires") or [],
        "scripts": list((proj.get("scripts") or {}).keys()),
    }


def _parse_conda(path: Path) -> dict:
    try:
        data = yaml.safe_load(_read(path)) or {}
    except yaml.YAMLError:
        return {}
    deps, pip = [], []
    for d in data.get("dependencies") or []:
        if isinstance(d, dict):
            pip.extend(d.get("pip") or [])
        else:
            deps.append(str(d))
    return {"channels": data.get("channels") or [], "deps": deps, "pip": pip}


def _parse_description(text: str) -> dict:
    """R DESCRIPTION: Depends/Imports/LinkingTo, minus the R version constraint
    itself. LinkingTo (BH, Rcpp, RcppEigen) must be installed before
    `R CMD INSTALL` compiles the package -- hold-out: epidemics."""
    fields, cur = {}, None
    for line in text.splitlines():
        if re.match(r"^\S+:", line):
            cur, _, val = line.partition(":")
            fields[cur.strip()] = val.strip()
        elif cur and line.startswith((" ", "\t")):
            fields[cur] += " " + line.strip()
    pkgs, rver, rver_raw = [], None, None
    suggests: list[str] = []
    for key in ("Depends", "Imports", "LinkingTo", "Suggests"):
        for item in re.split(r",\s*", fields.get(key, "")):
            item = item.strip()
            if not item:
                continue
            if item.startswith("R ") or item == "R":
                m = re.search(r"[\d.]+", item)
                rver, rver_raw = (m.group(0) if m else rver), item
            elif key == "Suggests":
                suggests.append(re.split(r"\s*\(", item)[0])
            else:
                pkgs.append(re.split(r"\s*\(", item)[0])
    # Keep the raw constraint: `R (>= 4.0)` is a floor nobody tested against, not
    # a target. baseselect needs the operator to tell those apart -- the same trap
    # `requires-python` sets on the Python side.
    # Suggests are not installed by default (they are not runtime deps) but an
    # entry that runs the tests needs them; driver.runner_deps adds them then.
    return {"deps": sorted(set(pkgs)), "suggests": sorted(set(suggests) - set(pkgs)),
            "r_version": rver, "r_version_raw": rver_raw,
            "is_package": bool(fields.get("Package"))}


def _parse_ci(root: Path) -> list[dict]:
    """Extract the install sequence a green CI run already proved works."""
    out = []
    wf_dir = root / ".github" / "workflows"
    for wf in sorted(wf_dir.glob("*.y*ml")) if wf_dir.is_dir() else []:
        try:
            data = yaml.safe_load(_read(wf)) or {}
        except yaml.YAMLError:
            continue
        runs, pyvers, images, oses = [], [], [], []
        for job in (data.get("jobs") or {}).values():
            if not isinstance(job, dict):
                continue
            if job.get("runs-on"):
                oses.append(str(job["runs-on"]))
            if isinstance(job.get("container"), (str, dict)):
                c = job["container"]
                images.append(c if isinstance(c, str) else c.get("image", ""))
            for step in job.get("steps") or []:
                if not isinstance(step, dict):
                    continue
                if step.get("run"):
                    runs.append(str(step["run"]).strip())
                uses = str(step.get("uses") or "")
                if "setup-python" in uses:
                    v = (step.get("with") or {}).get("python-version")
                    pyvers.extend([str(v)] if not isinstance(v, list) else [str(x) for x in v])
        out.append({
            "file": str(wf.relative_to(root)), "runs": runs[:40],
            "python_versions": sorted(set(pyvers)), "containers": images,
            "runs_on": sorted(set(oses)), "apt": _apt_from("\n".join(runs)),
        })
    return out


def _local_modules(root: Path) -> dict[str, tuple[str, bool]]:
    """Top-level importable names the repo itself defines, mapped to
    (containing directory relative to repo root -- "" means root itself, is a
    real package).

    This is what stops the loop from "fixing" an IMPORT_PATH_ERROR by installing
    a same-named package off PyPI (see classify.module_not_found) -- and, since
    it now records *where* a module lives and not just *that* it exists, what
    lets a mount-path repair be computed instead of guessed one repo at a time
    (see driver.draft_spec). A flat layout (the module directly under root) and
    a `src/` layout need different fixes; this is the one scan that knows which.

    The package flag matters because only a package is something an entry file
    can be *nested inside of* -- a bare top-level script never needs its own
    directory added to the path on its behalf, it's already wherever it is.
    """
    mods: dict[str, tuple[str, bool]] = {}
    for rel in ("", "src"):
        base = root / rel if rel else root
        if not base.is_dir():
            continue
        for child in base.iterdir():
            if child.name in IGNORE_DIRS or child.name.startswith("."):
                continue
            name, is_pkg = None, False
            if child.is_dir() and (child / "__init__.py").exists():
                name, is_pkg = child.name, True
            elif child.suffix == ".py" and child.stem != "setup":
                name, is_pkg = child.stem, False
            if name and name not in mods:      # first hit wins: root before src/
                mods[name] = (rel, is_pkg)
    return mods


def scan(root: str | Path, max_bytes: int = 256 * 1024 * 1024) -> dict:
    """Walk the repo once and return everything base selection and synthesis need."""
    root = Path(root).resolve()
    files, total = [], 0
    for rel, size in _walk(root):
        files.append(str(rel))
        total += size

    local_mods = _local_modules(root)
    ev: dict = {
        "root": str(root),
        "file_count": len(files),
        "total_bytes": total,
        # Top-level directories (and root files) that hold source. A mount
        # repair must never put a volume over one of these: output_path=/model/demo
        # hid viva-simbio's demo/demo_report.py behind an empty emptyDir.
        "source_tops": sorted({Path(f).as_posix().split("/")[0] for f in files
                               if Path(f).suffix in (".py", ".R", ".r", ".jl", ".m", ".c", ".cpp", ".h", ".rs", ".sh", ".yaml", ".yml", ".json", ".xml")}),
        "oversize": total > max_bytes,
        "max_bytes": max_bytes,
        "top_level": sorted({f.split("/")[0] for f in files})[:80],
        "markers": {m: m for m in MARKERS if (root / m).exists()},
        "languages": {},
        "local_modules": sorted(local_mods),
        "local_module_paths": {n: rel for n, (rel, is_pkg) in local_mods.items() if is_pkg},
        "python": {}, "r": {}, "julia": {}, "conda": {},
        "system_hints": {"apt": [], "from_dockerfile": [], "from_ci": []},
        "ci": _parse_ci(root),
        "compiled": {},
        "entrypoint_candidates": [],
        "dockerfiles": [],
    }

    for f in files:
        lang = LANG_EXT.get(Path(f).suffix)
        if lang:
            ev["languages"][lang] = ev["languages"].get(lang, 0) + 1

    # ---- python ----
    py: dict = {"declared_deps": [], "sources": [], "requires_python": None, "scripts": [],
                "vcs_sources": {}, "project_name": None}
    # Declaration precedence. pyproject/setup.py are the project's own
    # statement; requirements files are an environment's, and a pip freeze
    # under tests/ is somebody's workstation (hold-out: covasim's
    # tests/requirements_frozen.txt carried ConnPlotter, PyNEST and 80 pins
    # from a NEST install). Root requirements*.txt are merged only when the
    # project declares nothing; subdirectory and frozen files are recorded as
    # `ignored_requirements` and never merged.
    req_root = sorted(root.glob("requirements*.txt"))
    req_sub = sorted(root.glob("*/requirements*.txt"))
    frozen = re.compile(r"(^|/)(tests?|ci|docs?)/|fro?zen|freeze|lock", re.I)
    py["ignored_requirements"] = [str(r.relative_to(root)).replace("\\", "/") for r in req_root + req_sub
                                  if frozen.search(str(r.relative_to(root)).replace("\\", "/"))]
    req_root = [r for r in req_root if str(r.relative_to(root)) not in py["ignored_requirements"]]
    if (root / "pyproject.toml").exists():
        pp = _parse_pyproject(root / "pyproject.toml")
        py["declared_deps"].extend(pp.get("deps", []))
        py["requires_python"] = pp.get("requires_python")
        py["scripts"] = pp.get("scripts", [])
        py["build_requires"] = pp.get("build_requires", [])
        py["vcs_sources"] = pp.get("vcs_sources", {})
        py["optional_groups_skipped"] = pp.get("optional_groups_skipped", {})
        py["project_name"] = pp.get("name")
        py["sources"].append("pyproject.toml")
    if (root / ".python-version").exists():
        py["requires_python"] = py["requires_python"] or _read(root / ".python-version").strip()
    setup_py = _read(root / "setup.py") if (root / "setup.py").exists() else ""
    if setup_py:
        py["sources"].append("setup.py")
        for m in re.finditer(r"install_requires\s*=\s*\[(.*?)\]", setup_py, re.S):
            py["declared_deps"].extend(re.findall(r"['\"]([^'\"]+)['\"]", m.group(1)))
    if not py["declared_deps"]:
        for req in req_root:
            py["declared_deps"].extend(_parse_requirements(_read(req)))
            py["sources"].append(str(req.relative_to(root)))
        if not py["declared_deps"]:
            for req in [r for r in req_sub if str(r.relative_to(root)).replace("\\", "/") not in py["ignored_requirements"]]:
                py["declared_deps"].extend(_parse_requirements(_read(req)))
                py["sources"].append(str(req.relative_to(root)))
    py["declared_deps"] = sorted(set(py["declared_deps"]))
    ev["python"] = py
    # The author's own resolution, when they committed one. spatio-flux shipped
    # a uv.lock pinning process-bigraph 1.4.12; three passes resolved 1.8.4 and
    # died on the API drift. A lockfile is the highest-value dependency evidence
    # a repo can carry -- higher than requirements.txt, which is aspiration.
    ev["lockfile"] = _parse_lockfile(root)
    vcs_all = dict(py.get("vcs_sources") or {})
    for key, src in ((ev["lockfile"] or {}).get("sources") or {}).items():
        if not src.startswith("registry:"):
            vcs_all.setdefault(key, src)
    py["undeclared_imports"] = _undeclared_imports(root, files, py["declared_deps"], ev["lockfile"], vcs_all)

    # ---- conda / R / julia ----
    for name in ("environment.yml", "environment.yaml", "conda.yaml"):
        if (root / name).exists():
            ev["conda"] = {"file": name, **_parse_conda(root / name)}
            break
    if (root / "DESCRIPTION").exists():
        ev["r"] = _parse_description(_read(root / "DESCRIPTION"))
    if (root / "Project.toml").exists():
        try:
            proj = tomllib.loads(_read(root / "Project.toml"))
            ev["julia"] = {"deps": sorted((proj.get("deps") or {}).keys()),
                           "version": (proj.get("compat") or {}).get("julia")}
        except (tomllib.TOMLDecodeError, ValueError):
            ev["julia"] = {}

    # ---- compiled-extension evidence (drives the install_mode guess) ----
    ev["compiled"] = {
        "ext_modules": bool(re.search(r"ext_modules|Extension\(|cythonize\(", setup_py)),
        "build_requires_compiler": any(
            re.match(r"(cython|pybind11|numpy|scikit-build|meson|maturin)", d, re.I)
            for d in py.get("build_requires", [])),
        "pyx": [f for f in files if f.endswith(".pyx")][:20],
        "c_sources": [f for f in files if f.endswith((".c", ".cpp", ".cc", ".f90"))][:20],
        "makefile": (root / "Makefile").exists(),
        "cmake": (root / "CMakeLists.txt").exists(),
        "editable_hint": bool(re.search(r"pip install\s+-e", setup_py + _read(root / "README.md"))),
        # The README's install line installs the PROJECT, not just its deps:
        # `pip install .`, `pip install -e .`, `uv sync`/`uv run` (which sync the
        # project into the venv), `poetry install`, `flit install`. A repo that
        # documents this often relies on being installed -- spatio-flux's
        # `allocate_core()` discovers processes over installed distributions and
        # finds nothing in mounted mode.
        "project_install_hint": bool(re.search(
            r"pip install\s+(?:-e\s+)?\.(?:\[|\s|$)|\buv (?:sync|run)\b|\bpoetry install\b|\bflit install\b|"
            r"\bpdm install\b|\bhatch (?:run|env create)\b",
            _read(root / "README.md") + _read(root / "README.rst"), re.M)) and (
            (root / "pyproject.toml").exists() or (root / "setup.py").exists()),
    }

    # ---- entrypoint candidates (structural, not documented) ----
    cands = []
    for f in files:
        p = Path(f)
        if p.suffix != ".py":
            continue
        if p.name in ("main.py", "__main__.py", "run.py") or p.name.startswith("run_"):
            cands.append(f)
        elif len(p.parts) <= 2 and "__main__" in _read(root / f, 20_000):
            cands.append(f)
    ev["entrypoint_candidates"] = sorted(set(cands))[:20]

    # ---- existing Dockerfiles: evidence only, never passed through ----
    for f in files:
        if Path(f).name.startswith("Dockerfile"):
            text = _read(root / f, 40_000)
            base = (re.search(r"^FROM\s+(\S+)", text, re.M) or [None, None])[1]
            apt = _apt_from(text)
            ev["dockerfiles"].append({"path": f, "base": base, "apt": apt})
            ev["system_hints"]["from_dockerfile"].extend(apt)
    for ci in ev["ci"]:
        ev["system_hints"]["from_ci"].extend(ci["apt"])
    ev["system_hints"]["apt"] = sorted(set(ev["system_hints"]["from_dockerfile"]
                                           + ev["system_hints"]["from_ci"]))

    # ---- what the repo itself says to run (README, tests, example dirs, CI) ----
    # This is the ground the annotation's entry points are checked against, and
    # the only thing SET_ENTRYPOINT may point at. See examples.py.
    ev["examples"] = examples_mod.discover(root, files, ev["ci"], ev["entrypoint_candidates"])
    return ev


# --------------------------------------------------------------------------
# Annotation YAML: the five-field subset the agent actually reads.
# Accepts either a biomodel-annotator `metadata-package/` dir or a single YAML.
# --------------------------------------------------------------------------
def _unwrap(v):
    """Annotation leaves are `{value, source, confidence}` envelopes."""
    if isinstance(v, dict) and "value" in v:
        return v["value"]
    if isinstance(v, list):
        return [_unwrap(x) for x in v]
    return v


def _dep_str(d) -> str:
    """One annotation dependency entry -> an installable requirement string.

    Entries are `{name, version_constraint, ...}`, not bare strings, and the
    constraint may be null. `deSolve` + `>=1.40` -> `deSolve>=1.40`.
    """
    d = _unwrap(d)
    if isinstance(d, str):
        return d.strip()
    if not isinstance(d, dict):
        return ""
    name = str(_unwrap(d.get("name")) or "").strip()
    con = str(_unwrap(d.get("version_constraint")) or _unwrap(d.get("version")) or "").strip()
    return f"{name}{con}" if name and con else name


def annotation_deps(ex: dict) -> tuple[list[str], list[str]]:
    """`execution.dependencies` -> (runtime requirements, system packages).

    The real biomodel-annotator schema groups them: `{runtime: [...],
    optional: [...], system: [...]}`. Iterating that mapping as a list yields the
    *group names* -- which is how `pkg_specs` ends up as ["runtime", "optional",
    "system"] and the build installs three packages that do not exist.

    `optional` is Suggests: not needed to run, so it is deliberately dropped.
    """
    deps = _unwrap(ex.get("dependencies"))
    runtime, system = [], []
    if isinstance(deps, dict):
        for group, items in deps.items():
            target = system if group == "system" else runtime
            if group == "optional":
                continue
            for item in (items or []):
                target.append(_dep_str(item))
    elif isinstance(deps, list):
        runtime = [_dep_str(d) for d in deps]
    system += [_dep_str(d) for d in (_unwrap(ex.get("system_dependencies")) or [])]
    return ([d for d in runtime if d], [d for d in system if d])


def language_version(lang) -> str | None:
    """The annotator writes `version_constraint`, not `version`."""
    if not isinstance(lang, dict):
        return None
    return _unwrap(lang.get("version_constraint")) or _unwrap(lang.get("version"))


_RUNTIME_UNIT_S = {"s": 1, "sec": 1, "second": 1, "seconds": 1, "min": 60, "minute": 60, "minutes": 60,
                   "h": 3600, "hr": 3600, "hour": 3600, "hours": 3600, "d": 86400, "day": 86400, "days": 86400}


def typical_runtime_s(field) -> float | None:
    """`compute.typical_runtime` -> seconds. Accepts {value, unit}, a bare
    number (seconds), or "15 min"/"2 hours"; None when absent or unparseable."""
    if isinstance(field, dict):
        # Before _unwrap: the annotation's {value, unit, source} wrapper would
        # otherwise collapse to the bare number and lose the unit.
        val, unit = _unwrap(field.get("value")), (_unwrap(field.get("unit")) or "s")
        if val in (None, ""):
            return None
        try:
            return float(val) * _RUNTIME_UNIT_S.get(str(unit).lower().rstrip("."), 1)
        except (TypeError, ValueError):
            return None
    field = _unwrap(field)
    if field in (None, ""):
        return None
    if isinstance(field, (int, float)):
        return float(field)
    m = re.match(r"\s*([\d.]+)\s*([a-zA-Z]*)", str(field))
    if not m:
        return None
    return float(m.group(1)) * _RUNTIME_UNIT_S.get(m.group(2).lower() or "s", 1)


def read_annotation(path: str | Path) -> dict:
    """-> {language, language_version, declared_deps, system_deps, entry_points,
           expected_inputs, expected_outputs}. Missing keys come back empty."""
    path = Path(path)
    docs = []
    if path.is_dir():
        for name in ("metadata.yaml", "execution.yaml"):
            if (path / name).exists():
                docs.append(yaml.safe_load(_read(path / name)) or {})
    elif path.exists():
        docs.append(yaml.safe_load(_read(path)) or {})
    merged: dict = {}
    for d in docs:
        merged.update(d if isinstance(d, dict) else {})

    ex = merged.get("execution") or {}
    io_ = merged.get("io") or {}
    runtime_deps, system_deps = annotation_deps(ex)
    # The annotation states runtime once, at model level, as
    # `execution.compute.typical_runtime: {value, unit}`. The driver sizes L3
    # per entry point (`expected_runtime_s`), so map it onto every entry that
    # does not carry its own. Until rev 4.7 nothing read either field, so no
    # annotated runtime ever reached the L3 deadline.
    typical = typical_runtime_s((ex.get("compute") or {}).get("typical_runtime"))
    entries = []
    for e in _unwrap(ex.get("entry_points")) or []:
        if not isinstance(e, dict):
            continue
        own = _unwrap(e.get("expected_runtime_s"))
        template, args = _unwrap(e.get("command")), _unwrap(e.get("arguments")) or []
        entries.append({
            "name": _unwrap(e.get("name")),
            # `<MODEL> <END_TIME>` filled from the entry's own `arguments`
            # defaults, so an annotated entry with every blank defaulted is a
            # runnable command; `command_template` keeps what the annotator wrote.
            "command": examples_mod.fill_placeholders(template, args) if isinstance(template, str) else template,
            "command_template": template,
            "arguments": args,
            "default_output_location": _unwrap(e.get("default_output_location")),
            "expected_runtime_s": float(own) if own not in (None, "") else typical,
            # The file this entry exists to run; a blank defaulting to it is
            # the record's own model, not an input (`pinned_argument`).
            "source": _unwrap(e.get("source")),
        })
    return {
        "model_name": _unwrap((merged.get("model") or {}).get("name")),
        "model_master": _unwrap((_unwrap(ex.get("model_files")) or {}).get("master")),
        "language": _unwrap((ex.get("language") or {}).get("name") if isinstance(ex.get("language"), dict)
                            else ex.get("language")),
        "language_version": language_version(ex.get("language")),
        "declared_deps": runtime_deps,
        "system_deps": system_deps,
        "entry_points": entries,
        "expected_inputs": _unwrap(io_.get("inputs")) or {},
        "expected_outputs": _unwrap(io_.get("outputs")) or [],
    }


# --------------------------------------------------------------------------
if __name__ == "__main__":          # `python evidence.py <repo>` -> evidence.json
    import sys
    print(json.dumps(scan(sys.argv[1]), indent=2))
