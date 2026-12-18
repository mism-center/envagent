"""What the repo itself says to run, and how the annotation compares.

Success for envbuild is "the built container runs the example the source repo
provides". The annotation's `entry_points` are the annotator's *reading* of
that, and the first corpus showed how often the reading is off: `R` and `R -e`
recorded as commands, per-process unit scripts recorded where the README's
headline experiment should be, an entry that only works from its own directory
recorded without a workdir. Each of those cost the builder attempts and ended
in a verdict that blamed nobody.

This module does the deterministic half of fixing that:

  discover()          -- every runnable example the repo documents or lays out,
                         with a tier guess (smoke vs full) and where it came from
  check_annotation()  -- findings about the annotation's entry points, judged
                         against the repo (not a command, file missing, placeholder
                         arguments, needs a workdir, headline example not listed)
  derive_workdir()    -- the directory an entry point must run from, when its
                         source opens files by a path relative to itself
  grounded()          -- is a proposed SET_ENTRYPOINT argument something the repo
                         actually contains

The agent may then *correct* an entry point at run time with SET_ENTRYPOINT,
but only to something `grounded()` accepts, and every correction is recorded
on the verdict as a proposal against the annotation -- the builder never edits
the annotation itself. See specs/success_criteria.md.
"""

from __future__ import annotations

import collections
import re
import shlex
from pathlib import Path

# A command line that runs something. Anchored to the start of a line (after
# an optional shell prompt) so prose that merely mentions `python` is skipped.
_RUN_LINE = re.compile(
    r"^\s*(?:\$\s*|>\s*|%\s*)?"
    r"((?:uv run |poetry run |pipenv run |conda run \S+ )?"
    r"(?:python3?|Rscript|julia|pytest|R CMD BATCH|make|bash|sh|java|gama-headless\S*)\b[^\n`]*)",
    re.M,
)
# Any fence language: READMEs put shell lines in ```python blocks all the time,
# and _RUN_LINE is what decides whether a line is a command.
_FENCE = re.compile(r"```[^\n]*\n(.*?)```", re.S)
# Layout scanning skips scripts that are plainly not model examples.
_INFRA_SCRIPT = re.compile(r"ec2|aws|gcp|azure|deploy|docker|push|rsync|bake|cluster|ci\b|release|"
                           r"publish|upload|download|setup|install|build[-_]?image|export|scaffold|"
                           r"lint|format|bump", re.I)
_PLACEHOLDER = re.compile(r"<[A-Za-z_][\w ]*>|\[[\w\- ]+(?:,[\w\- ]+)*\]|\{[\w]+\}")
_INSTALL_ONLY = re.compile(r"^\s*(?:uv run |pipenv run )?(?:pip3?|python3? -m pip|python3? -m venv|uv venv|virtualenv|maturin|conda|mamba|micromamba|uv pip|"
                           r"npm|apt(?:-get)?|brew|Rscript -e ['\"]?(?:install\.packages|remotes::|devtools::)|"
                           r"R CMD INSTALL|git clone|docker|make install)\b")
_FULL_HINT = re.compile(r"reproduce|paper|figure|fig\d|all_?figures|full|benchmark|sweep|batch|train", re.I)
_SMOKE_HINT = re.compile(r"example|demo|quick|smoke|minimal|simple|tutorial|test", re.I)
_DATA_EXT = (".txt", ".csv", ".tsv", ".json", ".xml", ".sbml", ".yaml", ".yml", ".dat",
             ".npy", ".npz", ".h5", ".hdf5", ".pkl", ".rds", ".rda", ".mat", ".ini", ".toml")
# `open("dat/x.txt")`, `np.loadtxt('y0.txt')`, `read.csv("data/a.csv")`, `readRDS("m.rds")`
_REL_FILE = re.compile(r"""['"]((?![/~$]|[A-Za-z]:)[\w][\w./\-]*\.(?:%s))['"]"""
                       % "|".join(e.lstrip(".") for e in _DATA_EXT))

EXAMPLE_DIRS = ("examples", "example", "demo", "demos", "scripts", "inst/examples",
                "inst/scripts", "vignettes", "notebooks", "tutorials")
AUTO_DIRS = ("examples", "example", "demo", "demos", "inst", "tutorials", "vignettes")

# Decision 2026-11-13: what a README shows in code blocks, and what an R
# package's vignettes run, ARE the repo's example -- they are what the author
# tells a reader to type. Neither is a script on disk, so each gets a fixed
# command that runs the text exactly as shipped, read from the mounted repo:
#   - README: every ```py/```python block, in order, as one program. No
#     backticks or backslashes in the command (chr(96), chr(10)) so it survives
#     shlex and a pod arg list unchanged.
#   - vignette: knitr::purl extracts the chunks, source() runs them.
# ponytail: blocks are concatenated -- right for a README that is one session
# or independent snippets, wrong for one that shows alternatives; and purl runs
# from the repo root, not vignettes/. Split per block / setwd when a repo needs it.
README_PY = ("python -c \"import re,pathlib;exec(compile(chr(10).join(re.findall(chr(96)*3+'(?:py|python)[^'+chr(10)+']*'"
             "+chr(10)+'(.*?)'+chr(96)*3,pathlib.Path('README.md').read_text(),re.S)),'README.md','exec'))\"")
_PY_FENCE = re.compile(r"```(?:py|python)[^\n]*\n(.*?)```", re.S)


def vignette_command(path: str) -> str:
    return f"Rscript -e 'source(knitr::purl(\"{path}\", output = tempfile(fileext = \".R\"), quiet = TRUE), echo = TRUE)'"
_MAX_EXAMPLES = 40


def _tier(command: str, source: str) -> str:
    if _FULL_HINT.search(command) and not _SMOKE_HINT.search(command):
        return "full"
    if source.startswith(("tests", "inst/examples", "examples", "demo")):
        return "smoke"
    return "smoke"


def _clean(cmd: str) -> str:
    cmd = cmd.strip().rstrip("\\").strip()
    cmd = re.sub(r"\s+#.*$", "", cmd)                 # trailing comment
    cmd = re.sub(r"^(?:uv run|poetry run|pipenv run)\s+", "", cmd)  # the image *is* the env
    return cmd.strip()


def _toks(command: str) -> list[str]:
    try:
        return shlex.split(command or "")
    except ValueError:
        return (command or "").split()


def has_placeholder(command: str) -> bool:
    """A documentation blank (`<SLUG>`, `[workflow id]`) outside inline code.
    The argument of `-c`/`-e` is code, where `sys.argv[1]` is an index, not a
    blank (explore-sbml-1: the annotator's libroadrunner one-liner)."""
    t = _toks(command)
    return any(_PLACEHOLDER.search(x) for i, x in enumerate(t) if not (i and t[i - 1] in ("-c", "-e")))


_HOLE = re.compile(r"<([A-Za-z_][\w ]*)>")


def hole_args(command: str, arguments: list) -> list[tuple[str, dict | None]]:
    """Each `<BLANK>` of `command`, in order, with the positional argument that
    fills it: by name when one matches, else in position order, else None.
    One mapping shared by everything that fills or reads a blank, so
    `fill_placeholders` and the correction that records a filled value can
    never disagree about which argument a blank is."""
    holes = _HOLE.findall(command or "")
    pos = sorted((a for a in arguments or [] if isinstance(a, dict) and (a.get("position") or 0) >= 1),
                 key=lambda a: a["position"])
    by_name = {str(a.get("name")).strip("<>"): a for a in pos}
    return [(h, by_name.get(h) or (pos[i] if i < len(pos) else None)) for i, h in enumerate(holes)]


def fill_placeholders(command: str, arguments: list) -> str:
    """`... <MODEL> <END_TIME>` with the annotation's positional `arguments`
    defaults: by name when one matches, else in position order. Unchanged when
    any blank has no default -- a guessed value is worse than a refusal."""
    picks = hole_args(command, arguments)
    if not picks or any(a is None or a.get("default") in (None, "") for _, a in picks):
        return command
    for h, a in picks:
        command = command.replace(f"<{h}>", shlex.quote(str(a["default"])), 1)
    return command


def bind(template: str, command: str) -> dict | None:
    """`{BLANK: value}` when `command` is the annotated `template` run as
    written -- same program, every concrete token present in order, each
    `<BLANK>` filled -- else None. `{}` for a template with no blanks.

    This is what ties a verified run back to the entry it came from: the
    registry matched the filled string against the template and, finding no
    match, listed the same libroadrunner run twice (mism-dev Repressilator).
    `annotated_run` stays the looser grounding test (tokens in any order).

    ponytail: a blank takes the next unused token, so an extra flag inserted
    *before* a blank binds to it (`prog <F>` vs `prog -q f`). No corpus entry
    does that; skip leading `-` tokens if one ever does."""
    a, b = _toks(template), _toks(command)
    if not (a and b) or a[0] != b[0]:
        return None
    out, j = {}, 1
    for t in a[1:]:
        hole = _HOLE.fullmatch(t)
        if hole:
            if j >= len(b):
                return None
            out[hole.group(1)] = b[j]
            j += 1
            continue
        while j < len(b) and b[j] != t:          # extra tokens (batch flags) are allowed
            j += 1
        if j >= len(b):
            return None
        j += 1
    return out


def blanks_only(template: str, command: str) -> bool:
    """`command` differs from `template` only in what fills its blanks: no
    flag added, nothing dropped. Then the proposal against the annotation is
    the blank values, not a new command."""
    return bind(template, command) is not None and len(_toks(template)) == len(_toks(command))


def pinned_holes(entry: dict, master: str | None = None) -> list[str]:
    """Blanks whose default is the record's own model file -- the entry's
    `source` or `model_files.master`. That is not an input: a caller who
    passes another file is running a different model under this record's
    name. The annotation should write the file into the command."""
    own = {str(x) for x in (entry.get("source"), master) if x}
    return [h for h, a in hole_args(entry.get("command_template") or entry.get("command") or "",
                                    entry.get("arguments") or [])
            if a is not None and str(a.get("default")) in own]


def _file_token(command: str) -> str | None:
    """The script a command runs, if it names one: `python a/b.py --x` -> a/b.py."""
    try:
        toks = shlex.split(command)
    except ValueError:
        toks = command.split()
    for t in toks:
        if re.search(r"\.(py|R|r|jl|Rmd|sh|gaml)$", t) and not t.startswith("-"):
            return t
    return None


def _from_readme(root: Path, text: str, source: str) -> list[dict]:
    out = []
    fenced = _FENCE.findall(text)
    # A README with fences can still show commands as 4-space indented code
    # (viva-mgen: the study run). Outside fences only indented lines are read,
    # so prose starting with "make sure ..." is not taken for a command.
    blocks = fenced + [ln for ln in _FENCE.sub("", text).splitlines() if re.match(r"(?: {4,}|\t)\S", ln)] \
        if fenced else [text]
    for block in blocks:
        for m in _RUN_LINE.finditer(block):
            cmd = _clean(m.group(1))
            if not cmd or _INSTALL_ONLY.match(cmd):
                continue
            f = _file_token(cmd)
            if f and not (root / f).exists():
                continue                              # documented but gone; not runnable
            out.append({"command": cmd, "source": source, "tier": _tier(cmd, source),
                        "file": f, "placeholders": has_placeholder(cmd)})
    return out


def _from_layout(root: Path, files: list[str]) -> list[dict]:
    out = []
    for f in files:
        p = Path(Path(f).as_posix())
        parts = p.as_posix()
        if not any(parts.startswith(d + "/") for d in EXAMPLE_DIRS):
            continue
        if _INFRA_SCRIPT.search(p.stem):
            continue
        if p.suffix == ".py":
            if p.name.startswith(("_", "test_", "conftest")) or "__init__" in p.name:
                continue
            out.append({"command": f"python {parts}", "source": parts.split("/")[0], "tier": _tier(parts, parts),
                        "file": parts, "placeholders": False})
        elif p.suffix in (".R", ".r"):
            out.append({"command": f"Rscript {parts}", "source": parts.split("/")[0], "tier": _tier(parts, parts),
                        "file": parts, "placeholders": False})
        elif p.suffix == ".jl":
            out.append({"command": f"julia {parts}", "source": parts.split("/")[0], "tier": _tier(parts, parts),
                        "file": parts, "placeholders": False})
        elif p.suffix == ".Rmd" and parts.startswith("vignettes/") and not p.name.startswith("_") \
                and re.fullmatch(r"[\w./\-]+", parts):
            out.append({"command": vignette_command(parts), "source": "vignettes", "tier": _tier(parts, parts),
                        "file": parts, "placeholders": False})
    return out


def _from_tests(root: Path, files: list[str], readme: str) -> list[dict]:
    out = []
    has_pytests = any(Path(f).name.startswith("test_") and f.endswith(".py") for f in files)
    if has_pytests:
        # `pytest -m 'not slow'` when the repo defines the marker; plain pytest otherwise.
        cfg = "".join(_read(root / n) for n in ("pytest.ini", "pyproject.toml", "setup.cfg", "tox.ini"))
        cmd = "pytest -m 'not slow'" if re.search(r"\bslow\b", cfg + readme) else "pytest"
        out.append({"command": cmd, "source": "tests", "tier": "smoke", "file": None, "placeholders": False})
    if (root / "tests" / "testthat").is_dir() or (root / "tests" / "testthat.R").exists():
        out.append({"command": "Rscript -e 'testthat::test_local()'", "source": "tests", "tier": "smoke",
                    "file": None, "placeholders": False})
    return out


_CI_TEST = re.compile(r"^\s*(pytest|py\.test|python3? -m pytest|tox|nox|make\s+(test|check)|R CMD check|"
                      r"Rscript -e ['\"]?(testthat|devtools)::|julia .*Pkg\.test)\b")


def _runs_repo_code(cmd: str, files: list[str]) -> bool:
    """A CI step counts as an example only if it runs a test suite or the
    repo's own code. starsim's release workflow runs `python3 -m build`: it
    exits 0 in any image with `build` installed and says nothing about the
    model, yet it was chosen as the headline example and would have verified.
    """
    if _CI_TEST.match(cmd):
        return True
    posix = {f.replace("\\", "/") for f in files}
    tok = _file_token(cmd)
    if tok:
        return tok.lstrip("./") in posix
    m = re.search(r"\s-m\s+([A-Za-z_]\w*)", cmd)          # `python -m pkg.mod`: pkg must be local
    return bool(m) and any(f == m.group(1) + ".py" or f.startswith(m.group(1) + "/")
                           or f.startswith("src/" + m.group(1) + "/") for f in posix)


def _from_ci(ci: list[dict], files: list[str]) -> list[dict]:
    out = []
    for wf in ci or []:
        for step in wf.get("runs", []) or []:
            for m in _RUN_LINE.finditer(step):
                cmd = _clean(m.group(1))
                if cmd and not _INSTALL_ONLY.match(cmd) and _runs_repo_code(cmd, files):
                    out.append({"command": cmd, "source": f"ci:{Path(wf.get('file', '')).as_posix()}", "tier": "smoke",
                                "file": _file_token(cmd), "placeholders": False})
    return out


_SIMPLE_NAME = re.compile(r"simple|minimal|quick|hello|basic|demo|example", re.I)


def _layout_rank(e: dict, main_ext: str = "") -> tuple:
    """Order inside a layout directory: `simple.py` before `t05_change_beta_sinusoid.py`.
    covasim ships 30 scripts under examples/; directory order put a sinusoid
    variant first. ponytail: name hint, then depth, then length -- no parsing.
    """
    f = e.get("file") or ""
    if e["source"] not in AUTO_DIRS or not f:
        return (0, 0, 0, 0)
    # The repo's dominant language first: covasim ships simple.py and simple.R.
    return (0 if Path(f).suffix.lower() == main_ext else 1,
            0 if _SIMPLE_NAME.search(Path(f).stem) else 1, f.count("/"), len(f))


def auto_choosable(e: dict) -> bool:
    """May `init` pick this example over the test suite without a model's
    judgement? Only what the authors plainly present as the thing to run: the
    root README, or a script under examples/ demo/ tutorials/. A nested README
    (covasim data/README.md: a web scraper), scripts/ (viva-mgen: maintenance
    helpers) and CI steps (starsim: `python3 -m build`) stay listed for the
    agent to weigh, but never outrank the tests on their own.
    """
    src = e["source"]
    return bool(re.match(r"(?i)readme(\.\w+)?$", src)) or src in AUTO_DIRS


def helper_reason(command: str, examples: list[dict], code_path: str = "/model") -> str | None:
    """Why a command is a repo HELPER and not the repo's example, or None.

    aks-noise-8: with the README demo out of reach, the model twice moved the
    entry point to a script that exists and exits 0 without running the model
    (`python scripts/lint-workspace.py`, `bash scripts/check-no-local-paths.sh`)
    and closed the job `verified`. An existing file is not an example. scripts/
    is where maintenance lives (see `auto_choosable`), and `_INFRA_SCRIPT` names
    are skipped by layout discovery for the same reason -- unless the root
    README itself tells the reader to run that exact command.
    """
    c = re.sub(r"\s+", " ", (command or "").strip())
    if any(re.sub(r"\s+", " ", e["command"]) == c and re.match(r"(?i)readme(\.\w+)?$", e["source"])
           for e in examples or []):
        return None
    f = _file_token(c)
    if not f:
        return None
    rel = f[len(code_path.rstrip("/")) + 1:] if f.startswith(code_path.rstrip("/") + "/") else f
    if rel.startswith("scripts/"):
        return f"{rel} is under scripts/ (maintenance helpers) and the README does not present it as a run"
    if _INFRA_SCRIPT.search(Path(rel).stem):
        return f"{rel} is a maintenance script by name (lint/setup/deploy/...), not a model run"
    return None


def _read(path: Path, limit: int = 200_000) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")[:limit]
    except (OSError, ValueError):
        return ""


def discover(root: str | Path, files: list[str], ci: list[dict] | None = None,
             candidates: list[str] | None = None) -> list[dict]:
    """Every runnable example the repo documents or lays out, deduplicated by
    command, README first (that is the author's own ranking).

    `candidates` are evidence.scan's structural entry-point guesses (`run_*.py`,
    `main.py`); they are used only when nothing documented was found, and are
    labelled `structure` so the agent knows they carry less weight.
    """
    root = Path(root)
    readme = ""
    found: list[dict] = []
    for name in sorted(files):
        if re.match(r"(?i)readme(\.(md|rst|txt))?$", Path(name).name) and len(Path(name).parts) <= 2:
            text = _read(root / name)
            readme += text
            found += _from_readme(root, text, name)
            # After the README's own commands: a documented script outranks the snippet.
            if name == "README.md" and any(re.search(r"^\s*(?:import|from)\s+\w", b, re.M) for b in _PY_FENCE.findall(text)):
                found.append({"command": README_PY, "source": name, "tier": "smoke", "file": None, "placeholders": False})
    found += _from_tests(root, files, readme)
    found += _from_layout(root, files)
    found += _from_ci(ci or [], files)
    if not found:
        for c in candidates or []:
            c = c.replace("\\", "/")  # Path.as_posix() keeps backslashes on Linux
            interp = "Rscript" if c.endswith((".R", ".r")) else "python"
            found.append({"command": f"{interp} {c}", "source": "structure", "tier": "smoke",
                          "file": c, "placeholders": False})
    seen, out = set(), []
    for ex in found:
        key = re.sub(r"\s+", " ", ex["command"])
        if key in seen:
            continue
        seen.add(key)
        out.append(ex)
    # Smoke before full within each source; README order otherwise preserved.
    ext = collections.Counter(Path(f).suffix.lower() for f in files if Path(f).suffix.lower() in (".py", ".r", ".jl"))
    main_ext = ext.most_common(1)[0][0] if ext else ""
    out.sort(key=lambda e: (0 if e["source"].lower().startswith("readme") else 1,
                            0 if e["tier"] == "smoke" else 1) + _layout_rank(e, main_ext))
    return out[:_MAX_EXAMPLES]


def derive_workdir(root: str | Path, entry_file: str | None) -> str | None:
    """Directory (relative to the repo) an entry must run from, or None.

    Only when the script opens a file by a path that resolves relative to the
    script's own directory and NOT relative to the repo root -- that is the
    exact situation where running from `/model` fails and running from the
    script's directory works. circadian-clock's `np.loadtxt("dat/y0.txt")` is
    the corpus case.
    """
    if not entry_file:
        return None
    root = Path(root)
    script = root / entry_file
    if not script.is_file() or script.parent == root:
        return None
    text = _read(script, 100_000)
    for m in _REL_FILE.finditer(text):
        rel = m.group(1)
        if (script.parent / rel).exists() and not (root / rel).exists():
            return script.parent.relative_to(root).as_posix()
    return None


def is_command(command: str) -> bool:
    """Something a shell could run to completion -- not `R`, not `GUI: open X`,
    not a bare interpreter, not prose."""
    c = (command or "").strip()
    if not c or ":" in c.split()[0] or re.search(r"\b(GUI|open the|click|IDE|notebook)\b", c, re.I):
        return False
    if re.fullmatch(r"(R|python3?|julia|Rscript|R -e|python -c|jupyter)\s*", c):
        return False
    # Environment setup is not an example (hold-out 5, viva-cpm: init chose
    # `python -m venv .venv && source .venv/bin/activate`).
    if re.search(r"(^|&&|;)\s*(source|\.)\s+\S*activate\b|-m venv\b|\bconda (create|activate|env)\b|"
                 r"^\s*(pip|uv|poetry|conda|mamba|npm|cargo)\s+(install|sync|add|lock)\b|^\s*(cd|export|git clone)\s", c):
        return False
    try:
        shlex.split(c)
    except ValueError:
        return False          # unbalanced quote: a truncated README/CI line, not a command
    return True


def check_annotation(root: str | Path, ann: dict, examples: list[dict]) -> list[dict]:
    """Findings about the annotation's entry points, judged against the repo.

    Each finding is `{code, entry, detail, suggestion}`. Codes:
      not_a_command    -- `R`, `R -e`, `GUI: open …`
      file_missing     -- the script the command names is not in the repo
      placeholder_args -- `<SLUG>`, `[workflow id]`: cannot run as written
      needs_workdir    -- the script opens files relative to its own directory
      headline_missing -- the README's first example is not among the entries
      no_entry_points  -- the annotation declares none, but the repo has examples
      pinned_argument  -- a `<BLANK>` defaults to the record's own model file;
                          it belongs in the command, not among the inputs
    """
    root = Path(root)
    entries = [e.get("command") or "" for e in (ann.get("entry_points") or [])]
    findings: list[dict] = []
    if not entries and examples:
        findings.append({"code": "no_entry_points", "entry": None,
                         "detail": "annotation declares no entry points",
                         "suggestion": examples[0]["command"]})
    for e in ann.get("entry_points") or []:
        template = e.get("command_template") or e.get("command") or ""
        pinned = pinned_holes(e, ann.get("model_master"))
        if pinned:
            inlined = template
            for h, a in hole_args(template, e.get("arguments") or []):
                if h in pinned:
                    inlined = inlined.replace(f"<{h}>", shlex.quote(str(a["default"])), 1)
            findings.append({"code": "pinned_argument", "entry": template,
                             "detail": "argument " + ", ".join(f"<{h}>" for h in pinned)
                                       + " is the record's own model file, not an input",
                             "suggestion": inlined})
    for cmd in entries:
        if not is_command(cmd):
            findings.append({"code": "not_a_command", "entry": cmd, "detail": "not runnable as written",
                             "suggestion": next((e["command"] for e in examples if e["tier"] == "smoke"), None)})
            continue
        f = _file_token(cmd)
        if f and not (root / f).exists():
            near = [e["command"] for e in examples if e.get("file") and Path(e["file"]).name == Path(f).name]
            findings.append({"code": "file_missing", "entry": cmd, "detail": f"{f} does not exist in the repo",
                             "suggestion": near[0] if near else None})
            continue
        if has_placeholder(cmd):
            concrete = [e["command"] for e in examples
                        if e.get("file") == f and not e["placeholders"]]
            findings.append({"code": "placeholder_args", "entry": cmd,
                             "detail": "contains a placeholder argument",
                             "suggestion": concrete[0] if concrete else None})
        wd = derive_workdir(root, f)
        if wd:
            findings.append({"code": "needs_workdir", "entry": cmd,
                             "detail": f"{f} opens files relative to {wd}/",
                             "suggestion": f"workdir=/model/{wd}"})
    readme_first = next((e for e in examples if e["source"].lower().startswith("readme")), None)
    if readme_first and entries:
        norm = lambda s: re.sub(r"\s+", " ", s.strip())
        if not any(norm(readme_first["command"]) in norm(c) or (readme_first.get("file") and readme_first["file"] in c)
                   for c in entries):
            findings.append({"code": "headline_missing", "entry": None,
                             "detail": "the README's first example is not among the annotation's entry points",
                             "suggestion": readme_first["command"]})
    return findings


def annotated_run(template: str, command: str) -> bool:
    """`command` is the annotation's entry `template` run as written, with
    batch flags added or its `<BLANK>`s filled: same program, and every
    concrete template token present. `xppaut -silent x.ode` is the annotated
    `xppaut x.ode`; `cat x.ode` is not."""
    a, b = _toks(template), _toks(command)
    return bool(a and b) and a[0] == b[0] and all(t in b for t in a[1:] if not _HOLE.fullmatch(t))


def grounded(root: str | Path, command: str, examples: list[dict],
             code_path: str = "/model", annotated: list[str] = ()) -> str | None:
    """Why a SET_ENTRYPOINT argument is refused, or None when it is grounded:
    a discovered example, one of the approved annotation's own entry points
    (`annotated`, see `annotated_run`), or a command whose script exists in the
    repo with no placeholders. A script given as its in-container absolute path
    (`python /model/scripts/x.py`) is checked as `scripts/x.py` -- that is the
    natural way to write it once the code is mounted, and refusing it cost two
    jobs their budget in the first rev-4 pass. explore-sbml-1: a simulator run
    on a model file (`octave-cli x.m`, `xppaut -silent x.ode`) names no script,
    so before the annotation counted, its listed alternatives were refused."""
    root = Path(root)
    c = re.sub(r"\s+", " ", (command or "").strip())
    if not is_command(c):
        return "not a runnable command"
    if has_placeholder(c):
        return "contains a placeholder argument; pick concrete values the README uses"
    if any(re.sub(r"\s+", " ", e["command"]) == c for e in examples):
        return None
    if any(annotated_run(t, c) for t in annotated if t):
        return None
    f = _file_token(c)
    if f is None:
        # R packages are run through inline expressions, not scripts:
        # `Rscript -e 'testthat::test_local()'`, `Rscript -e 'devtools::check()'`.
        # Grounded when the repo IS an R package (DESCRIPTION at root).
        if re.match(r"Rscript -e ['\"]\S", c) and (root / "DESCRIPTION").exists():
            return None
        return ("names no script in the repo and is not a documented example; "
                "SET_ENTRYPOINT must be grounded in evidence.examples or an existing file")
    rel = f
    if f.startswith(code_path.rstrip("/") + "/"):
        rel = f[len(code_path.rstrip("/")) + 1:]
    elif f.startswith("/"):
        return f"{f} is an absolute path outside {code_path}; the model is mounted at {code_path}"
    if any(ch in rel for ch in "*?["):
        # A glob (`pytest test_*.py`, from CI) is grounded when it matches.
        if not any(root.glob(rel)):
            return f"{rel} matches no file in the repo"
        return None
    if not (root / rel).exists():
        return f"{rel} does not exist in the repo"
    return None
