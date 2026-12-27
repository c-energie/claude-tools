#!/usr/bin/env python3
"""Set up a project workspace and the documents in it.

A project workspace is a folder listing its members in .claude/workspace.json. Each document
is a document repo (LaTeX) with, optionally, its analysis repo nested inside it:

    <workspace>/
    |-- .claude/workspace.json  schema 1: name, repo, and one `members` entry per repo
    |-- CLAUDE.md               generic rules, plus a managed table of the documents
    |-- thesis/                 a document repo (c-energie/writing-template, or Overleaf's sync repo)
    |   |-- layout.toml         present once it hosts its analysis repo
    |   `-- thesis-analysis/    the nested analysis repo, with its own .venv
    |-- paper/                  another document, writing only
    `-- validation/             a workspace analysis: a member in its own right, its own .venv,
                                feeding zero or more documents (#41)

There is no Python at the workspace root. How a document hosts its analysis is its own
layout.toml's to say (writing-template's setup-nested.sh writes it); workspace.json records
the analysis repo only as a member, `kind = "analysis"`, naming the document it feeds. A
workspace analysis is nested in no document: its member is all there is, `documents` the
dirs it feeds and `extras` its venv's.

Driven by the setup-project-workspace, add-document and add-analysis skills. Each step is
also runnable by hand, and each refuses rather than overwrites when its target exists:

    check         prerequisites, with the install command for anything missing
    init          write .claude/workspace.json and CLAUDE.md
    track         make the workspace a git repo (optional), and give it a GitHub remote
    add-document  create or adopt a document repo, and record it as a member
    add-analysis  nest an analysis repo in a document, through its setup-nested.sh; or,
                  with --workspace, make a workspace analysis (or restore a recorded one)
    attach-analysis / detach-analysis
                  add or remove a document in a workspace analysis's `documents`
    convert-analysis
                  make a nested analysis a workspace analysis where it stands: moved to the
                  top level, not re-cloned; a dry run until --apply
    document      which document a skill acts on, as JSON
    sync          uv sync every analysis venv, nested and workspace, with its recorded
                  extras; or one, named with --document or --analysis
    migrate       convert workspace.toml: schema 2 (several documents) or schema 1 (one
                  document, side-by-side repos) into .claude/workspace.json; or nest the
                  analysis repo of an adopted folder with schema 1's shape
    adopt         make a folder of clones with no manifest a workspace, a member per checkout
    add-member    clone a code repo and record it as a member
    restore       clone every member missing on disk, as on a fresh clone of the root

Run with uv so no system Python is needed:

    uv run --no-project --python 3.12 path/to/setup_workspace.py --root <workspace> check

The script ships in the project-workspace@c-energie plugin, nowhere near the workspace, so
it never looks for the workspace beside itself. Without --root, the root is the nearest
directory at or above the current one holding .claude/workspace.json (or, until it is
migrated, workspace.toml), else the current directory. The skills leave --root out (#88):
${CLAUDE_PROJECT_DIR} stays on the session's start folder after a /cd. Because the current
directory alone is a guess before any workspace exists, `init` and `adopt` refuse while that
guess differs from $CLAUDE_PROJECT_DIR, until --root names the folder.

Stdlib only.
"""
import argparse
import fnmatch
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import time
import tomllib
from pathlib import Path


# ---------------------------------------------------------------------------
# where the workspace is
# ---------------------------------------------------------------------------

# The marker and the config in one file (ADR 0002). Its top-level keys each have one writing
# owner: schema / name / repo / members are this script's, and nothing else here may write
# any other key -- connections is setup-connectors', each state.* block its plugin's.
WORKSPACE_FILE = Path(".claude") / "workspace.json"
# What workspace.json replaced. Only `migrate` reads it; every other step refuses while it is
# the only manifest, rather than dual-writing two files that would drift apart.
LEGACY_FILE = "workspace.toml"


def parse_workspace(file):
    """A workspace.json as (config, None), or (None, why it is malformed). A directory of
    that name is malformed too, not absent: skipping it would load an outer workspace."""
    try:
        config = json.loads(Path(file).read_text(encoding="utf-8").removeprefix("\ufeff"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        return None, str(exc).splitlines()[0]
    # An array or a bare string parses, but has no keys for any owner to write to.
    if not isinstance(config, dict):
        return None, "top level is not a JSON object"
    return config, None


def find_workspace(start):
    """The nearest .claude/workspace.json at or above `start`. A Python PORT of
    findWorkspace() in context-kit-core's scripts/workspace.mjs, not a copy (a skill may only
    call scripts inside its own plugin, and the drift rule cannot compare Python with Node),
    held to the same rules and tested against the same cases:

      - nearest wins, and levels never merge;
      - the walk does not stop at a .git: members are nested clones, so a session inside one
        is inside a .git that is not the workspace;
      - a malformed nearest file stops the walk and is reported, never skipped past: a typo in
        this workspace must not silently load an outer one.

    -> None, or {"root", "file", "config"}, or {"root": None, "file", "error"}."""
    here = Path(start).resolve()
    for d in (here, *here.parents):
        file = d / WORKSPACE_FILE
        if file.exists():
            config, error = parse_workspace(file)
            if error:
                return {"root": None, "file": file, "error": error}
            return {"root": d, "file": file, "config": config}
    return None


def default_root():
    """The nearest directory at or above the current one holding .claude/workspace.json --
    malformed or not: read_state() reports it there -- or an unmigrated workspace.toml, so
    that `migrate` and the steps refusing until it has run find it. Before `init`, the
    current directory. Never exits: this runs at import."""
    here = Path.cwd().resolve()
    found = find_workspace(here)
    candidates = [d for d in (
        found and Path(found["file"]).parent.parent,
        next((d for d in (here, *here.parents) if (d / LEGACY_FILE).is_file()), None)) if d]
    # Both are ancestors of `here`, so the one with more parts is the nearer.
    return max(candidates, key=lambda d: len(d.parts)) if candidates else here


# The steps that make a folder a workspace: they write .claude/workspace.json where none is.
# `migrate` is not one -- it needs a workspace.toml, which default_root() found by walking up.
CREATING_STEPS = ("init", "adopt")


def same_folder(a, b):
    """Whether two paths name one folder. normcase, because on Windows CLAUDE_PROJECT_DIR and
    the current directory can differ in case only, and that is not a different folder."""
    return os.path.normcase(str(Path(a).resolve())) == os.path.normcase(str(Path(b).resolve()))


def creation_guard(step):
    """Why `step` must not run on the root default_root() guessed, or None (#88).

    The skills stopped passing --root "${CLAUDE_PROJECT_DIR}": that variable keeps the folder
    the session started in after a /cd, so every step ran one level too high. The walk up from
    the current directory follows /cd, and once a workspace exists it is the right answer from
    anywhere inside it. Before one exists, though, the current directory is the only signal and
    can be wrong (the agent cd'd into a member, or the user /cd'd into a parent), so a step
    that would create the workspace where nothing marks it refuses while that guess and
    CLAUDE_PROJECT_DIR disagree, naming both. main() calls it for CREATING_STEPS and only
    without --root; copy_analysis.py for its steps, which write .setup/ under the root."""
    if STATE_FILE.exists() or LEGACY_STATE_FILE.is_file():
        return None
    project = os.environ.get("CLAUDE_PROJECT_DIR")
    if not project or same_folder(project, ROOT):
        return None
    return (f"Not sure which folder is the workspace, so nothing was written:\n"
            f"  current directory:  {ROOT}\n"
            f"  session started in: {Path(project).resolve()}  (CLAUDE_PROJECT_DIR)\n"
            f"Ask which one is the workspace, then re-run `{step}` with --root [that folder].")


def set_root(root):
    global ROOT, STATE_FILE, LEGACY_STATE_FILE, SETUP_DIR
    ROOT = Path(root).resolve()
    STATE_FILE = ROOT / WORKSPACE_FILE
    LEGACY_STATE_FILE = ROOT / LEGACY_FILE
    SETUP_DIR = ROOT / ".setup"


set_root(default_root())

ORG = "c-energie"
WRITING_TEMPLATE = f"{ORG}/writing-template"
ANALYSIS_TEMPLATE = f"{ORG}/analysis-template"

# workspace.json's schema, and the keys of it this script writes -- the only ones. Every
# other key, top level or inside a member entry, is carried through every write untouched.
SCHEMA = 1
OWNED_KEYS = ("schema", "name", "repo", "members")
MEMBER_KINDS = ("code", "document", "analysis")
# The last workspace.toml schema, the one with [[document]] tables. `migrate` converts it.
TOML_SCHEMA = 2
# A JSON value rendered on one line when it fits in this many columns, else one entry per
# line: json-block.mjs's rule, so a file both write to reads as if one hand formatted it.
JSON_WIDTH = 110
# The workspace's CLAUDE.md. `init` writes it filled in; the documents table between the
# markers is rewritten whenever a document is added, and nothing outside them ever is.
WORKSPACE_CLAUDE_MD = Path(__file__).resolve().parent / "CLAUDE.workspace.md"
DOCS_START = "<!-- documents (managed by /project-workspace:add-document) -->"
DOCS_END = "<!-- /documents -->"

# The .gitignore lines naming the documents live between these markers, so a re-run (or a
# renamed document) replaces the block instead of appending a second one. Schema-1
# workspaces carry the old start marker; `migrate` swaps it.
BLOCK_START = "# >>> documents (managed by /project-workspace) >>>"
LEGACY_BLOCK_START = "# >>> members (managed by setup-doc-workspace) >>>"
BLOCK_END = "# <<< documents <<<"
LEGACY_BLOCK_END = "# <<< members <<<"
# The block is an allowlist: every top-level directory is ignored but these, the workspace's
# own (ADR 0002's layout: the manifest, docs/threads, meetings and adr, the Notion queue, /teach).
# A denylist naming members ignored only the members recorded so far, so a repo cloned in by
# hand, before `add-member`, showed up as an untracked directory one `git add -A` away from
# nesting its history in this one. Root files are never ignored: they are what the root tracks.
ROOT_OWN_DIRS = (".claude", "docs", ".context", "teaching")
# The rest of a tracked workspace's .gitignore, written once by `track`.
GITIGNORE_REST = """\
# Setup scaffolding: import sources, executed notebooks, observer logs. Never commit it.
/.setup/

# Editors / OS
.idea/
.vscode/
.DS_Store
Thumbs.db
*.stackdump
"""

# Files carried from writing-template into an adopted Overleaf repo. Only the agent-facing
# ones and the nested-layout script: the layout of an existing document is adapted by hand,
# never overwritten (see the adapt-existing-document skill). AGENTS.md's "Agent skills"
# section points into docs/agents/, so those files travel with it or the pointers dangle.
# .gitattributes keeps setup-nested.sh LF, without which sh fails on its first line.
OVERLAY_FILES = ("AGENTS.md", "CLAUDE.md", "setup-nested.sh", ".gitattributes",
                 "docs/agents/issue-tracker.md", "docs/agents/triage-labels.md",
                 "docs/agents/domain.md")

# Converts an import source that is a single document file (Word, ODT, Markdown, ...) to
# LaTeX. Run through `uv run --with`, never installed globally or into a venv.
# 1.17 bundles pandoc 3.9.
PANDOC_PIN = "pypandoc_binary==1.17"
# What the first run pulls into uv's cache; said before converting.
PANDOC_DOWNLOAD = "about 230 MB"
# The wheel puts no `pandoc` on PATH, so the bundled binary is run through pypandoc.
RUN_PANDOC = ("import subprocess, sys, pypandoc; "
              "sys.exit(subprocess.call([pypandoc.get_pandoc_path(), *sys.argv[1:]]))")
# Extension -> pandoc reader, for the formats pandoc reads. Only .docx is tested.
PANDOC_READERS = {
    ".docx": "docx", ".odt": "odt", ".rtf": "rtf", ".epub": "epub",
    ".md": "markdown", ".markdown": "markdown", ".rst": "rst", ".org": "org",
    ".html": "html", ".htm": "html", ".ipynb": "ipynb", ".typ": "typst",
}

# `\caption{` or `\caption[short]{`, then "Figure 3:", "Fig. 12.", "Table 1 -" and the like.
# pandoc writes an en or em dash as -- or ---, so those count as separators too. A "." is
# one only when no digit follows, so "Figure 3.5 m wide" is left alone.
CAPTION_PREFIX = re.compile(
    r"(\\caption(?:\[[^\]]*\])?\{\s*)(?:fig(?:ure)?\.?|table)\s*\d+(?:\.\d+)*\s*(?::|-{1,3}|\.(?!\d)|–|—)\s*",
    re.IGNORECASE)
# What `gh repo clone` takes as OWNER/NAME.
REPO_NAME = re.compile(r"[\w.-]+/[\w.-]+")
# A document's name and directory: one path segment, as a repo name allows.
DOC_NAME = re.compile(r"[A-Za-z0-9][\w.-]*")

MIN_PYTHON = (3, 11, 4)
# What the add-analysis skill offers for an analysis venv's interpreter. Unpinned, `uv sync`
# takes the newest interpreter allowed, and scientific stacks often have no wheels for it
# yet (#9). Not a default of the step: an adopted analysis repo may pin its own.
ANALYSIS_PYTHON = "3.12"
# A --python value: a minor (`3.12`) or a patch release (`3.12.4`), as `uv python pin` takes.
PYTHON_PIN = re.compile(r"\d+\.\d+(?:\.\d+)?")

NESTED_LAYOUT = "writing-hosts-analysis"
# A line only a setup-nested.sh that can record a checkout already in place carries
# (writing-template#13, which also brought --python). A document repo's copy without it
# predates both flags: add-analysis and migrate replace it before relying on them.
NESTED_SCRIPT_MARKER = "MODE=in-place"
BACKENDS = ("plotly", "matplotlib")

DRY_RUN = False

# Child processes are read and fed as UTF-8, never the locale code page. Left to the
# default, Windows decodes with cp1252: the overlay AGENTS.md came out with every em dash
# as mojibake, and init.py's console output was garbled, with no error either time (#2).
UTF8 = {"encoding": "utf-8", "errors": "replace"}


# ---------------------------------------------------------------------------
# install commands, per platform
# ---------------------------------------------------------------------------

def _os():
    return {"win32": "windows", "darwin": "macos"}.get(sys.platform, "linux")


INSTALL = {
    "git": {
        "windows": "winget install --id Git.Git -e",
        "macos": "xcode-select --install   (or: brew install git)",
        "linux": "sudo apt install git   (or your distro's package manager)",
    },
    "gh": {
        "windows": "winget install --id GitHub.cli -e",
        "macos": "brew install gh",
        "linux": "sudo apt install gh   (see https://github.com/cli/cli/blob/trunk/docs/install_linux.md)",
    },
    "uv": {
        "windows": 'powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"'
                   "   (or: winget install --id astral-sh.uv -e, or: pip install uv)",
        "macos": "curl -LsSf https://astral.sh/uv/install.sh | sh   (or: brew install uv, or: pip install uv)",
        "linux": "curl -LsSf https://astral.sh/uv/install.sh | sh   (or: pip install uv)",
    },
    "latexmk": {
        "windows": "winget install --id MiKTeX.MiKTeX -e   (optional: Overleaf compiles without it)",
        "macos": "brew install --cask mactex-no-gui   (optional: Overleaf compiles without it)",
        "linux": "sudo apt install texlive-full latexmk   (optional: Overleaf compiles without it)",
    },
    "make": {
        "windows": "winget install --id ezwinports.make -e   (optional: only for local LaTeX builds)",
        "macos": "xcode-select --install   (optional: only for local LaTeX builds)",
        "linux": "sudo apt install make   (optional: only for local LaTeX builds)",
    },
    # Not checked on its own: shown when latexmk is on PATH but does not run. latexmk is a
    # Perl script; MiKTeX ships none, and Git's perl.exe is on PATH only inside Git Bash (#4).
    "perl": {
        "windows": "winget install --id StrawberryPerl.StrawberryPerl -e",
        "macos": "brew install perl",
        "linux": "sudo apt install perl",
    },
}


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def say(msg=""):
    print(msg, flush=True)


def run(cmd, cwd=None, check=True, capture=False, env=None):
    where = f"  (in {Path(cwd).relative_to(ROOT) if cwd and Path(cwd).is_relative_to(ROOT) else cwd or '.'})"
    say(f"$ {' '.join(str(c) for c in cmd)}{where}")
    if DRY_RUN:
        return subprocess.CompletedProcess(cmd, 0, "", "")
    result = subprocess.run([str(c) for c in cmd], cwd=cwd, **UTF8,
                            capture_output=capture, env=env)
    if check and result.returncode != 0:
        if capture:
            say(result.stdout)
            say(result.stderr)
        sys.exit(f"\nFAILED ({result.returncode}): {' '.join(str(c) for c in cmd)}")
    return result


def quiet(cmd, cwd=None, raw=False, timeout=None):
    """Run for the answer, not the side effect. Never honours DRY_RUN: reads only.
    `raw` returns stdout and stderr as bytes, undecoded and with line endings intact.
    A missing command or a `timeout` comes back as a non-zero exit, not an exception."""
    try:
        return subprocess.run(cmd, cwd=cwd, capture_output=True, timeout=timeout,
                              **({} if raw else UTF8))
    except FileNotFoundError:
        return subprocess.CompletedProcess(cmd, 127, b"" if raw else "",
                                           b"not found" if raw else "not found")
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(cmd, 124, b"" if raw else "",
                                           b"timed out" if raw else "timed out")


def write(path, text):
    say(f"  write {path.relative_to(ROOT)}")
    if not DRY_RUN:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")


def repo_exists(repo):
    return quiet(["gh", "repo", "view", repo, "--json", "name"]).returncode == 0


def wait_for_content(repo, timeout=90):
    """A repo generated from a template is filled asynchronously; cloning too early
    yields an empty checkout with no error."""
    if DRY_RUN:
        return
    deadline = time.time() + timeout
    while time.time() < deadline:
        if quiet(["gh", "api", f"repos/{repo}/commits?per_page=1"]).returncode == 0:
            return
        time.sleep(3)
    sys.exit(f"{repo} still has no commits after {timeout}s. Check it on GitHub, then re-run.")


# Files at writing-template's root that an unrelated repo is unlikely to have both of: the
# fallback when GitHub does not report the repo's template (one made by pushing a clone of
# the template rather than "Use this template" has none).
TEMPLATE_MARKERS = {WRITING_TEMPLATE: ("main.tex", "document_settings.sty")}


def template_of(repo):
    """`OWNER/NAME` of the template `repo` was generated from, or None. gh has reported
    `templateRepository` both with `nameWithOwner` and as `name` plus `owner.login`, so
    either is read; a failed lookup is None, and the marker files then decide."""
    result = quiet(["gh", "repo", "view", repo, "--json", "templateRepository"])
    if result.returncode != 0:
        return None
    try:
        source = json.loads(result.stdout or "{}").get("templateRepository")
    except (json.JSONDecodeError, AttributeError):
        return None
    if not isinstance(source, dict):
        return None
    if source.get("nameWithOwner"):
        return source["nameWithOwner"]
    owner = (source.get("owner") or {}).get("login")
    return f"{owner}/{source['name']}" if owner and source.get("name") else None


def made_from_template(repo, template):
    """Whether an existing `repo` is a copy of `template`. Reads only, so a dry run asks
    GitHub the same question a real run does and stops at the same place."""
    origin = template_of(repo)
    if origin:
        return origin.lower() == template.lower()
    markers = TEMPLATE_MARKERS.get(template, ())
    return bool(markers) and all(
        quiet(["gh", "api", f"repos/{repo}/contents/{name}", "--silent"]).returncode == 0
        for name in markers)


def create_from_template(template, repo, visibility,
                         otherwise="or use --mode adapt if it is a writing-template / Overleaf repo"):
    """`otherwise` ends the refusal: what to do instead, which depends on what is made."""
    if repo_exists(repo):
        # Only a repo this template made is taken as-is: that is the re-run of an
        # interrupted fresh run. Anything else was adopted silently — an unrelated Python
        # package with the chosen name was cloned, called "already initialised" for lacking
        # an init.py, and recorded as a document, exit 0 (#40). Stopping here comes before
        # the clone and before any workspace file is written.
        if not made_from_template(repo, template):
            sys.exit(f"{repo} already exists and was not made from {template}; pick another "
                     f"name, {otherwise}.")
        say(f"{repo} already exists and was made from {template}; using it as-is.")
    else:
        run(["gh", "repo", "create", repo, "--template", template, f"--{visibility}"])
    wait_for_content(repo)


def clone(repo, directory):
    target = ROOT / directory
    if target.exists() and any(target.iterdir()):
        if (target / ".git").exists():
            say(f"{directory}/ is already a checkout; leaving it alone.")
            return target
        sys.exit(f"{directory}/ exists and is not empty. Move it aside, then re-run.")
    # A member recorded from a non-GitHub origin keeps its URL verbatim (github_repo), and
    # `gh repo clone` reads anything with a slash in it as OWNER/NAME: git clones those.
    if REPO_NAME.fullmatch(repo):
        run(["gh", "repo", "clone", repo, directory], cwd=ROOT)
    else:
        run(["git", "clone", repo, directory], cwd=ROOT)
    return target


def run_init(checkout, **answers):
    """Templates ship a self-deleting init.py. Give it the answers the skill already
    collected as flags (`doc_repo=` becomes `--doc-repo`), so it asks nothing. Piping
    them to stdin instead echoed every prompt, run together on one line, and tied setup
    to the order init.py asks in (#8). PYTHONIOENCODING makes the child print UTF-8, so
    init.py's em dashes reach the console intact (#2)."""
    init = checkout / "init.py"
    # A dry run only prints the clone, so a missing checkout says nothing about init.py:
    # testing for it there reported "already initialised" for a repo not yet created, and
    # the plan shown for confirmation left the init step out (#12). An existing checkout
    # is checked as usual, since there the answer on disk is the real one.
    pending_clone = DRY_RUN and not checkout.exists()
    if not init.exists() and not pending_clone:
        say(f"No init.py in {checkout.name}/ (already initialised); skipping.")
        return
    # --flag=value, never two words: a value starting with a dash ("-30% Emissions")
    # would otherwise be read by init.py's argparse as a flag of its own.
    flags = [f"--{name.replace('_', '-')}={value}" for name, value in answers.items()]
    run([sys.executable, "init.py", *flags], cwd=checkout,
        env=os.environ | {"PYTHONIOENCODING": "utf-8"})


def gh_raw(repo, path):
    """A template file's exact content. Decoded here, strictly, rather than by text mode:
    write() then reproduces it byte for byte (text mode would also fold CRLF), and a file
    that is not UTF-8 stops the step instead of being written out with U+FFFD in it."""
    result = quiet(["gh", "api", f"repos/{repo}/contents/{path}",
                    "-H", "Accept: application/vnd.github.raw"], raw=True)
    if result.returncode != 0:
        sys.exit(f"Could not read {path} from {repo}: "
                 f"{result.stderr.decode('utf-8', 'replace').strip()}")
    try:
        return result.stdout.decode("utf-8")
    except UnicodeDecodeError as exc:
        sys.exit(f"{path} from {repo} is not UTF-8 ({exc}); not copying it.")


def origin_url(path):
    result = quiet(["git", "remote", "get-url", "origin"], cwd=path)
    return result.stdout.strip() if result.returncode == 0 else ""


def github_repo(url):
    """OWNER/NAME from a GitHub remote URL (https or ssh); any other remote, verbatim --
    `gh repo clone` and `git clone` both take it, so a member stays restorable."""
    match = re.search(r"github\.com[:/]+([\w.-]+/[\w.-]+?)(?:\.git)?/?$", url or "")
    return match.group(1) if match else (url or "")


# ---------------------------------------------------------------------------
# .claude/workspace.json -- the one place that reads or writes it
# ---------------------------------------------------------------------------

def load_state():
    """workspace.json exactly as parsed -- every key, including the ones this script does not
    own -- or {} when there is none. A malformed one stops with its path and the parse error:
    "fixing" it would mean rewriting keys other plugins own."""
    if not STATE_FILE.exists():
        return {}
    config, error = parse_workspace(STATE_FILE)
    if error:
        sys.exit(f"{STATE_FILE}: malformed ({error}). Fix it by hand; nothing was changed.")
    return config


def load_legacy():
    """workspace.toml, or {} when there is none. Read by `migrate` and by nothing else."""
    if not LEGACY_STATE_FILE.is_file():
        return {}
    try:
        return tomllib.loads(LEGACY_STATE_FILE.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        sys.exit(f"{LEGACY_STATE_FILE}: not valid TOML ({exc}). Fix it, then run `migrate`.")


def needs_migrate(state):
    """Whether workspace.toml still holds the members: it is there, and workspace.json is
    absent or lists none (setup-connectors may have made one first, for `connections` alone)."""
    return LEGACY_STATE_FILE.is_file() and "members" not in state


MIGRATE_FIRST = (f"{LEGACY_FILE} is this workspace's manifest still: run "
                 "`migrate` first (/project-workspace:setup-project-workspace).")


def read_state(required=True):
    """workspace.json at the current schema, `members` always present; or {} when there is
    none and it is not `required`. Stops while workspace.toml is still the manifest: no step
    writes both, and one written to while the other is read is how they would drift."""
    state = load_state()
    if needs_migrate(state):
        sys.exit(MIGRATE_FIRST)
    if not state:
        if required:
            sys.exit(f"{WORKSPACE_FILE.as_posix()} missing: this is not a project workspace "
                     "yet. Run /project-workspace:setup-project-workspace first.")
        return {}
    if state.get("schema") != SCHEMA:
        sys.exit(f"{STATE_FILE} has schema {state.get('schema')!r}; this plugin writes "
                 f"{SCHEMA}. Update the plugin, or fix the file by hand.")
    members = state.setdefault("members", [])
    if not isinstance(members, list) or not all(isinstance(m, dict) for m in members):
        sys.exit(f"{STATE_FILE}: `members` is not a list of objects. Fix it by hand.")
    return state


def documents(state):
    """The document members, in file order. The dicts themselves, not copies: a step that
    records extras on one is editing the member that write_state() then writes."""
    return [m for m in state["members"] if m.get("kind") == "document"]


def doc_name(doc):
    """A document's name: its own `name`, else its directory."""
    return doc.get("name") or doc["dir"]


def host_document(state, directory):
    """The document member whose repo `directory` sits inside, or None. A nested analysis
    has one; a workspace analysis, by definition, has none."""
    directory = directory.strip("/")
    return next((d for d in documents(state)
                 if directory.startswith(d["dir"].strip("/") + "/")), None)


def workspace_analyses(state):
    """The workspace analyses: `analysis` members inside no document repo (#41). The dicts
    themselves, as documents() returns them, so attach/detach edit what write_state writes.
    A nested analysis is a member too, but layout.toml, not this list, is where it lives."""
    return [m for m in state["members"] if m.get("kind") == "analysis" and m.get("dir")
            and not host_document(state, m["dir"])]


def find_workspace_analysis(state, directory):
    """The workspace analysis member at `directory`. Stops, listing them, when there is
    none -- and says so plainly when the dir is a nested analysis, whose documents are not
    this list's to change: it feeds the document holding it, and only that one."""
    directory = directory.strip("/")
    for member in workspace_analyses(state):
        if member["dir"].strip("/") == directory:
            return member
    host = host_document(state, directory)
    if host and any(m.get("dir", "").strip("/") == directory for m in state["members"]):
        sys.exit(f"{directory}/ is an analysis nested in {host['dir']}/: it feeds that document "
                 "only. A workspace analysis is one inside no document repo.")
    sys.exit(f"No workspace analysis {directory!r} in {WORKSPACE_FILE.as_posix()}. Workspace "
             "analyses: " + (", ".join(m["dir"] for m in workspace_analyses(state))
                             or "none yet (add-analysis --workspace makes one)"))


def is_legacy(state):
    """A schema-1 workspace.toml: one document, [workspace] table, no schema key."""
    return "schema" not in state and "workspace" in state


def state_text(state):
    """(current text, new text) of workspace.json with this script's keys of `state` in it,
    and nothing else changed: each owned key whose value changed has only its value span
    replaced (or is appended), so every byte of every other block -- its formatting, its key
    order, a `_comment_` above it -- survives, as json-block.mjs guarantees for the Node
    writers. The current text is None when there is no file yet."""
    if STATE_FILE.exists():
        # Untranslated: read_text() would fold CRLF to LF, and the rewrite would then change
        # every line of a file committed from a Windows checkout.
        with open(STATE_FILE, encoding="utf-8", newline="") as handle:
            raw = handle.read()
        before = load_state()
    else:
        raw, before = None, {}
    text = raw or "{}\n"
    try:
        for key in OWNED_KEYS:
            if key in state and (key not in before or before[key] != state[key]):
                text = upsert_json_key(text, key, state[key])
    except ValueError as exc:
        sys.exit(f"{STATE_FILE}: cannot edit it safely ({exc}); nothing written.")
    # Never hand back a file that says something other than what was asked: a rendering bug
    # becomes a refusal, not a workspace.json with another plugin's block damaged.
    expected = {**before, **{k: state[k] for k in OWNED_KEYS if k in state}}
    if json.loads(text.removeprefix("\ufeff")) != expected:
        sys.exit(f"Writing {STATE_FILE} did not round-trip; nothing written. This is a bug.")
    return raw, text


def write_state(state):
    """Write this script's keys of `state` into workspace.json and nothing else (see
    state_text). An unchanged state writes nothing, so a re-run leaves no diff."""
    raw, text = state_text(state)
    if text != raw:
        write(STATE_FILE, text)


def render_json(value, indent, unit):
    """json-block.mjs's renderValue: inline when it fits in JSON_WIDTH, else one entry per
    line, recursively, so a long `members` is one member to a line."""
    one = inline_json(value)
    # A long string has no expanded form: wrapping it would change its value.
    if len(indent) + len(one) <= JSON_WIDTH or not value or not isinstance(value, (dict, list)):
        return one
    pad = indent + unit
    if isinstance(value, list):
        return "[\n" + ",\n".join(pad + render_json(v, pad, unit) for v in value) + f"\n{indent}]"
    return ("{\n" + ",\n".join(f"{pad}{json.dumps(k, ensure_ascii=False)}: {render_json(v, pad, unit)}"
                               for k, v in value.items()) + f"\n{indent}}}")


def inline_json(value):
    """One line, with json-block.mjs's spacing (`{ "a": 1 }`, `[1, 2]`), not json.dumps's."""
    if isinstance(value, list):
        return "[" + ", ".join(inline_json(v) for v in value) + "]" if value else "[]"
    if isinstance(value, dict):
        return ("{ " + ", ".join(f"{json.dumps(k, ensure_ascii=False)}: {inline_json(v)}"
                                 for k, v in value.items()) + " }") if value else "{}"
    return json.dumps(value, ensure_ascii=False)


def scan_top_level(raw):
    """The top-level object's span and each entry's (key, key_start, value_start, value_end),
    in file order. Values are delimited by the JSON decoder itself, so a brace inside a string
    can never be mistaken for structure."""
    decoder = json.JSONDecoder()
    ws = re.compile(r"[ \t\r\n]*")
    i = ws.match(raw, 1 if raw.startswith("\ufeff") else 0).end()
    if raw[i:i + 1] != "{":
        raise ValueError("top level is not an object")
    start, i, entries = i, i + 1, []
    while True:
        i = ws.match(raw, i).end()
        if raw[i:i + 1] == ",":
            i = ws.match(raw, i + 1).end()
        if raw[i:i + 1] == "}":
            return start, i, entries
        key_start = i
        key, i = decoder.raw_decode(raw, i)
        i = ws.match(raw, i).end()
        if raw[i:i + 1] != ":":
            raise ValueError(f"no ':' after top-level key {key!r}")
        value_start = ws.match(raw, i + 1).end()
        _, i = decoder.raw_decode(raw, value_start)
        entries.append((key, key_start, value_start, i))


def upsert_json_key(raw, key, value):
    """json-block.mjs's upsertBlock, for one key: replace its value span, or append it as the
    last top-level entry, in the file's own indent and line endings (they are committed from
    Windows checkouts as CRLF; splicing in bare LFs would leave the file mixed)."""
    start, end, entries = scan_top_level(raw)
    eol = "\r\n" if "\r\n" in raw else "\n"

    def line_indent(at):
        line = raw[raw.rfind("\n", 0, at) + 1:at]
        return re.match(r"[ \t]*", line).group(0)
    unit = next((line_indent(k) for _, k, _, _ in entries if line_indent(k)), "  ")
    found = next((e for e in entries if e[0] == key), None)
    if found:
        _, key_start, value_start, value_end = found
        rendered = render_json(value, line_indent(key_start), unit).replace("\n", eol)
        return raw[:value_start] + rendered + raw[value_end:]
    if not entries:
        rendered = render_json(value, unit, unit)
        inner = f"\n{unit}{json.dumps(key)}: {rendered}\n".replace("\n", eol)
        return raw[:start + 1] + inner + raw[end:]
    _, last_key, _, last_end = entries[-1]
    indent = line_indent(last_key)
    entry = f",\n{indent}{json.dumps(key)}: {render_json(value, indent, unit)}".replace("\n", eol)
    return raw[:last_end] + entry + raw[last_end:]


def tracked():
    """Whether the workspace is a git repo of its own. Nothing records it but `.git`."""
    return (ROOT / ".git").exists()


def read_layout(document_dir):
    """A document repo's layout.toml, or {}. Read only: setup-nested.sh owns it."""
    layout = document_dir / "layout.toml"
    if not layout.is_file():
        return {}
    try:
        return tomllib.loads(layout.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        sys.exit(f"{layout} is not valid TOML ({exc}). Fix it before going on.")


def analysis_dir_of(document_dir):
    """The nested analysis repo's directory, relative to the document repo, or None."""
    layout = read_layout(document_dir)
    if layout.get("layout") == NESTED_LAYOUT and layout.get("nested_dir"):
        return str(layout["nested_dir"]).rstrip("/")
    return None


def recorded_nested_analysis(state, doc):
    """The nested analysis directory workspace.json records for a document -- the last
    segment of an `analysis` member's dir directly under the document's -- or None. Only a
    stand-in for layout.toml, which says where the analysis lives, when that is not on disk
    to ask: a worktree of the workspace or a fresh clone before `restore` (#93)."""
    prefix = doc["dir"].strip("/") + "/"
    for member in state["members"]:
        directory = str(member.get("dir", "")).strip("/")
        rest = directory[len(prefix):] if directory.startswith(prefix) else ""
        # Directly under the document only: a deeper dir is not what setup-nested.sh makes,
        # and taking its last segment would name a directory that does not exist.
        if member.get("kind") == "analysis" and rest and "/" not in rest:
            return rest
    return None


def describe(doc, state=None):
    """What a skill needs to know about one document, every path absolute.

    The analysis comes from the document's layout.toml. With `state`, a document whose
    layout.toml is not on disk (not checked out, #93) falls back to the nested analysis
    member workspace.json records, so the CLAUDE.md table reads the same with and without
    member checkouts instead of blanking the cell. Callers that go on to act on the analysis
    (`document`, `sync`, copy_analysis.py) pass no state: for them a set analysis_dir means
    the document repo is there to restore it through."""
    path = ROOT / doc["dir"]
    analysis = analysis_dir_of(path) if path.is_dir() else None
    if analysis is None and state is not None and not (path / "layout.toml").is_file():
        analysis = recorded_nested_analysis(state, doc)
    return {"name": doc_name(doc), "dir": doc["dir"], "repo": doc.get("repo", ""),
            "path": path.as_posix(), "exists": path.is_dir(),
            "analysis_dir": analysis,
            "analysis_path": (path / analysis).as_posix() if analysis else None,
            "extras": doc.get("extras", [])}


def find_document(state, wanted=None, cwd=None):
    """The document a skill acts on: the one named (by name or directory); else the one
    the current directory is inside; else the only one. Stops, listing them, otherwise."""
    docs = documents(state)
    if wanted:
        for doc in docs:
            if wanted in (doc_name(doc), doc["dir"]):
                return doc
        sys.exit(f"No document {wanted!r} in {WORKSPACE_FILE.as_posix()}. Documents: "
                 + (", ".join(doc_name(d) for d in docs) or "none yet"))
    here = Path(cwd or Path.cwd()).resolve()
    for doc in docs:
        if here == ROOT / doc["dir"] or (ROOT / doc["dir"]) in here.parents:
            return doc
    if len(docs) == 1:
        return docs[0]
    if not docs:
        sys.exit(f"{WORKSPACE_FILE.as_posix()} lists no documents yet: run "
                 "/project-workspace:add-document.")
    sys.exit("More than one document; name one with --document. Documents: "
             + ", ".join(doc_name(d) for d in docs))


def render_documents_table(state):
    rows = ["| Document | Directory | Repo | Analysis repo |", "|---|---|---|---|"]
    for doc in documents(state):
        info = describe(doc, state)
        analysis = f"`{doc['dir']}/{info['analysis_dir']}/`" if info["analysis_dir"] else "—"
        rows.append(f"| {info['name']} | `{doc['dir']}/` | `{info['repo']}` | {analysis} |")
    if not documents(state):
        rows.append("| _none yet: /project-workspace:add-document_ | | | |")
    # Inside the same markers, so a workspace whose CLAUDE.md predates #41 gains it without
    # a second managed block; and only when there is one, so such a workspace's text does
    # not change until it has a workspace analysis to list.
    analyses = workspace_analyses(state)
    if analyses:
        rows += ["", "Analyses (workspace analyses: each a member in its own right, feeding "
                 "the documents listed):", "",
                 "| Analysis | Repo | Documents fed |", "|---|---|---|"]
        for member in analyses:
            fed = ", ".join(f"`{d}/`" for d in member.get("documents") or []) or "none yet"
            rows.append(f"| `{member['dir']}/` | `{member.get('repo', '')}` | {fed} |")
    return "\n".join([DOCS_START, *rows, DOCS_END])


def refresh_claude_md(state):
    """Write CLAUDE.md from the plugin's text if it is missing; otherwise rewrite only the
    documents table between its markers. A CLAUDE.md with no markers is the user's own and
    is left alone."""
    claude_md = ROOT / "CLAUDE.md"
    table = render_documents_table(state)
    if not claude_md.exists():
        text = WORKSPACE_CLAUDE_MD.read_text(encoding="utf-8").replace("<<WORKSPACE>>", state["name"])
        write(claude_md, replace_between(text, DOCS_START, DOCS_END, table))
        return
    text = claude_md.read_text(encoding="utf-8")
    if DOCS_START not in text or DOCS_END not in text:
        say("  kept  CLAUDE.md  (it has no documents table; not the plugin's text)")
        return
    new = replace_between(text, DOCS_START, DOCS_END, table)
    if new != text:
        write(claude_md, new)


def replace_between(text, start, end, block):
    head, _, rest = text.partition(start)
    _, _, tail = rest.partition(end)
    return head + block + tail


def top_level_member_dirs(state):
    """Every member's dir that is not inside another member's: a nested analysis is
    already ignored with the document repo holding it."""
    dirs = [m["dir"].strip("/") for m in state["members"] if m.get("dir")]
    return list(dict.fromkeys(d for d in dirs
                              if not any(d.startswith(other + "/") for other in dirs)))


def ignore_line_variants(directory):
    """The spellings of a line ignoring `directory` at the root, as people write them."""
    return {f"/{directory}/", f"{directory}/", f"/{directory}", directory}


def root_tracked_dirs():
    """Top-level directories the root repo already tracks files in. Kept un-ignored by the
    allowlist: a user's own folder committed before the allowlist existed would otherwise
    silently stop picking up new files, since git ignores them without a word."""
    # Only the root's own repo: with a `.git` git cannot read, it walks up and would list an
    # enclosing repo's files instead.
    top = quiet(["git", "rev-parse", "--show-toplevel"], cwd=ROOT)
    if top.returncode != 0 or Path(top.stdout.strip()).resolve() != ROOT:
        return []
    result = quiet(["git", "ls-files", "-z"], cwd=ROOT)
    if result.returncode != 0:
        return []
    return sorted({path.split("/")[0] for path in result.stdout.split("\0") if "/" in path})


def write_document_block(state):
    """The managed .gitignore block, replaced in place if already there: an allowlist that
    ignores every top-level directory but the workspace's own (ROOT_OWN_DIRS, and any the
    root already tracks files in), then names every top-level member as well, last, so a
    member that shares a name with one of those is still ignored. Only in a tracked
    workspace -- `init`, `adopt`, `track`, `add-document`, `add-member` and `migrate` all
    call it, which their SKILL.md sections say -- and everything outside the markers is the
    user's and is kept. A line the user already has outside the block is left out of it,
    with a warning, rather than written a second time (#37)."""
    if not tracked():
        return
    gitignore = ROOT / ".gitignore"
    text = gitignore.read_text(encoding="utf-8") if gitignore.exists() else ""
    outside = text
    for start, end in ((BLOCK_START, BLOCK_END), (LEGACY_BLOCK_START, LEGACY_BLOCK_END)):
        if start in outside and end in outside:
            outside = replace_between(outside, start, end, "")
    own = {line.strip() for line in outside.splitlines()}
    members = top_level_member_dirs(state)
    kept = [d for d in dict.fromkeys([*ROOT_OWN_DIRS, *root_tracked_dirs()]) if d not in members]
    lines = []
    for line in ["/*/", *(f"!/{d}/" for d in kept)]:
        if line in own:
            say(f"  note  .gitignore already has `{line}` outside the managed block; "
                "not adding a second one")
        else:
            lines.append(line)
    for directory in members:
        already = sorted(ignore_line_variants(directory) & own)
        if already:
            say(f"  note  .gitignore already ignores {directory}/ outside the managed block "
                f"(`{already[0]}`); not adding a second line for it")
        else:
            lines.append(f"/{directory}/")
    block = "\n".join([BLOCK_START,
                       "# Every top-level directory is ignored but the workspace's own: root files",
                       "# only. Each member is its own repo with its own remote, and tracking one",
                       "# here would nest one history inside another; members are named too.",
                       *lines, BLOCK_END])
    for start, end in ((BLOCK_START, BLOCK_END), (LEGACY_BLOCK_START, LEGACY_BLOCK_END)):
        if start in text and end in text:
            new = replace_between(text, start, end, block)
            break
    else:
        new = block + "\n\n" + (text or GITIGNORE_REST)
    if new != text:
        # Said in words, not only as a `write` line: it is the user's file too (#37).
        say("  .gitignore: rewriting the managed block (every top-level directory ignored but "
            + ", ".join(f"{d}/" for d in kept) + "; members named); lines outside it are kept")
        write(gitignore, new)


def checked_python(value):
    """A --python value, or a parser error naming what is wrong with it."""
    if not PYTHON_PIN.fullmatch(value):
        raise argparse.ArgumentTypeError(f"{value!r}: give a version such as 3.12 or 3.12.4")
    # A minor pin is held to the minimum's minor: uv then picks a 3.11.x that fits.
    pin = tuple(int(n) for n in value.split("."))
    if pin < MIN_PYTHON[:len(pin)]:
        raise argparse.ArgumentTypeError(
            f"{value} is below the minimum, {'.'.join(map(str, MIN_PYTHON))}")
    return value


def checked_name(value):
    if not DOC_NAME.fullmatch(value):
        raise argparse.ArgumentTypeError(
            f"{value!r}: one path segment of letters, digits, '.', '_' and '-'")
    return value


def overlay(checkout):
    """Bring the template's agent instructions and ignore rules into an adopted repo,
    without touching any of the document."""
    for name in OVERLAY_FILES:
        target = checkout / name
        if target.exists():
            say(f"  kept  {checkout.name}/{name}  (exists)")
            continue
        write(target, gh_raw(WRITING_TEMPLATE, name))

    template_lines = gh_raw(WRITING_TEMPLATE, ".gitignore").splitlines()
    gitignore = checkout / ".gitignore"
    existing = gitignore.read_text(encoding="utf-8").splitlines() if gitignore.exists() else []
    have = {line.strip() for line in existing}
    new = [line for line in template_lines
           if line.strip() and not line.startswith("#") and line.strip() not in have]
    if new:
        text = "\n".join(existing + ["", "# ---- from c-energie/writing-template ----"] + new) + "\n"
        write(gitignore, text.lstrip("\n"))
    else:
        say(f"  kept  {checkout.name}/.gitignore  (already covers the template's rules)")


def stage_import_source(source, import_dir):
    """Put the existing document somewhere the adapt-existing-document skill can read it
    from: `.setup/[document dir]/import-source/` at the workspace root. Never inside a
    document repo: it is scaffolding, deleted once the import is done."""
    shown = import_dir.relative_to(ROOT).as_posix() + "/"
    if not source:
        say(f"No --source given; copy the existing document into {shown} by hand.")
        return
    if import_dir.exists():
        say(f"{shown} already exists; leaving it alone.")
        return
    kind, where = classify_source(source)
    if kind == "document-file":
        convert_document(where, import_dir)
    elif kind in ("directory", "tex-file"):
        say(f"  copy  {where} -> {shown}")
        if not DRY_RUN:
            shutil.copytree(where, import_dir, ignore=shutil.ignore_patterns(".git"))
    else:
        if not DRY_RUN:
            import_dir.parent.mkdir(parents=True, exist_ok=True)
        run(["gh", "repo", "clone", where, str(import_dir)], cwd=ROOT)


def classify_source(source):
    """What an import `--source` names, as (kind, where):

        ("directory", path)       copied as it is
        ("tex-file", parent)      a .tex file stands for its directory, so what it \\inputs comes too
        ("document-file", path)   converted to LaTeX by pandoc
        ("repo", source)          anything else: handed to `gh repo clone`

    Stops on a file pandoc cannot read, and on a missing path that names a document,
    which would otherwise reach `gh repo clone` and fail there with a confusing error."""
    path = Path(source).expanduser()
    suffix = path.suffix.lower()
    if path.is_dir():
        return "directory", path
    if path.is_file():
        if suffix == ".tex":
            return "tex-file", path.parent
        if suffix in PANDOC_READERS:
            return "document-file", path
        sys.exit(f"{path} is not a format the import can read. Export it to .docx (or "
                 f"another of: {', '.join(PANDOC_READERS)}), or give the folder or "
                 f"OWNER/NAME repo that holds the LaTeX source.")
    # A repo can be named like a file (someone/example.org): only a bare OWNER/NAME is one.
    if (suffix == ".tex" or suffix in PANDOC_READERS) and not REPO_NAME.fullmatch(source):
        sys.exit(f"{path} does not exist. Download the document to this machine first: "
                 f"a SharePoint or OneDrive link will not work.")
    return "repo", source


def convert_document(path, import_dir):
    """Convert a single document file into [import_dir]/<stem>.tex, its images in
    media/ beside it. pandoc runs in that directory so the image paths it writes are
    relative. The only fix applied afterwards is stripping caption number prefixes: the
    rest is a checklist in adapt-existing-document, because it needs judgement."""
    tex = import_dir / f"{path.stem}.tex"
    say(f"  convert  {path.name} -> {tex.relative_to(ROOT).as_posix()}  "
        f"(pandoc via {PANDOC_PIN}; the first run downloads {PANDOC_DOWNLOAD})")
    if not DRY_RUN:
        import_dir.mkdir(parents=True)
    try:
        result = run(["uv", "run", "--no-project", "--with", PANDOC_PIN, "python", "-c", RUN_PANDOC,
                      "--from", PANDOC_READERS[path.suffix.lower()], "--to", "latex", "--standalone",
                      "--extract-media=media", "--output", tex.name, path.resolve()],
                     cwd=import_dir, check=False)
    except OSError as exc:      # uv itself missing
        result = subprocess.CompletedProcess([], 127, "", str(exc))
    if result.returncode != 0:
        # Removed, or a re-run would find it and leave the half-made import alone.
        shutil.rmtree(import_dir, ignore_errors=True)
        sys.exit(f"\nFAILED ({result.returncode}): pandoc could not convert {path.name}.")
    if DRY_RUN:
        say("  then strip Figure/Table number prefixes from its captions")
        return
    text, count = strip_caption_prefixes(tex.read_text(encoding="utf-8"))
    if count:
        write(tex, text)
    say(f"  stripped a Figure/Table number prefix from {count} caption(s)")


def strip_caption_prefixes(tex):
    """Strip a leading figure/table number from every caption: LaTeX numbers them itself,
    so a converted "Figure 3: Demand" would print as "Figure 3: Figure 3: Demand".
    Returns the new text and how many captions changed."""
    return CAPTION_PREFIX.subn(r"\1", tex)


def graphicspath_entries(writing):
    """Every directory listed by a \\graphicspath in the writing repo's root-level .sty and
    .tex files, as written there. Only those: doc-publish reads no others."""
    entries = []
    for path in sorted([*writing.glob("*.sty"), *writing.glob("*.tex")]):
        text = re.sub(r"(?<!\\)%.*", "", path.read_text(encoding="utf-8", errors="replace"))
        for match in re.finditer(r"\\graphicspath\s*\{", text):
            depth, i = 1, match.end()
            while depth and i < len(text):
                depth += {"{": 1, "}": -1}.get(text[i], 0)
                i += 1
            entries += [e.strip() for e in re.findall(r"\{([^{}]*)\}", text[match.end():i - 1])]
    return entries


def document_problems(writing):
    """What stops a generated figure landing in, or showing up in, the document. A
    writing-only document may never have needed Sections/<Name>/Figures/ (#3)."""
    sections = writing / "Sections"
    if not sections.is_dir():
        return ["no Sections/ yet: document_repo() raises until /project-workspace:adapt-existing-document "
                "moves the first section in (#3). The add-analysis proof waits for that."]
    entries = {e.removeprefix("./").rstrip("/") + "/" for e in graphicspath_entries(writing)}
    if not entries:
        return ["no \\graphicspath in a root-level .sty or .tex: generated figures will not "
                "resolve. See /project-workspace:adapt-existing-document, step 3."]
    missing = [s.name for s in sorted(sections.iterdir())
               if s.is_dir() and f"Sections/{s.name}/Figures/" not in entries]
    problems = [f"Sections/{name}/Figures/ is not in \\graphicspath: a figure saved for "
                f"{name} will not resolve. Add it (/project-workspace:adapt-existing-document, step 3)."
                for name in missing if (sections / name / "Figures").is_dir()]
    unstarted = [name for name in missing if not (sections / name / "Figures").is_dir()]
    if unstarted:
        problems.append(f"no Figures/ yet in {', '.join(unstarted)}: add its \\graphicspath "
                        f"entry before a section's first generated figure.")
    return problems


# ---------------------------------------------------------------------------
# steps
# ---------------------------------------------------------------------------

def cmd_check(args):
    os_name = _os()
    missing_required = False
    say(f"platform: {platform.system()} ({os_name})")

    py = sys.version_info[:3]
    ok = py >= MIN_PYTHON
    say(f"[{'ok' if ok else 'FAIL'}] python {'.'.join(map(str, py))} (need >= 3.11.4)")
    if not ok:
        missing_required = True
        say("       uv python install 3.12   then re-run this script with `uv run --python 3.12`")

    for tool, required in (("git", True), ("gh", True), ("uv", True),
                           ("latexmk", False), ("make", False)):
        found = shutil.which(tool)
        # Found is not enough for latexmk: MiKTeX's is a Perl script that, with no Perl on
        # PATH, prints "did not succeed" and exits non-zero, yet `which` finds it (#4). Run
        # it. A hung or failed latexmk is still optional, so this never touches the exit code.
        if found and tool == "latexmk" and quiet([found, "-v"], timeout=20).returncode != 0:
            say(f"[--] latexmk  (found but does not run; it needs Perl)  ->  {INSTALL['perl'][os_name]}")
            continue
        tag = "ok" if found else ("FAIL" if required else "--")
        say(f"[{tag}] {tool}{'' if found else '  ->  ' + INSTALL[tool][os_name]}")
        missing_required |= required and not found

    if args.analysis:
        # setup-nested.sh is POSIX sh: Git Bash's on Windows, which need not be on PATH.
        sh = find_sh()
        say(f"[{'ok' if sh else 'FAIL'}] sh{'' if sh else '  ->  ' + INSTALL['git'][os_name] + '   (Git for Windows ships it)'}")
        missing_required |= not sh

    if shutil.which("gh"):
        auth = quiet(["gh", "auth", "status"])
        if auth.returncode == 0:
            login = quiet(["gh", "api", "user", "--jq", ".login"]).stdout.strip()
            say(f"[ok] gh authenticated as {login}")
        else:
            missing_required = True
            say("[FAIL] gh not authenticated  ->  gh auth login   (choose HTTPS, and let it configure git)")

    templates = [WRITING_TEMPLATE] + ([ANALYSIS_TEMPLATE] if args.analysis else [])
    for repo in templates:
        if shutil.which("gh") and not repo_exists(repo):
            missing_required = True
            say(f"[FAIL] cannot see template {repo} with your gh login")

    say("\nAll required prerequisites present." if not missing_required
        else "\nInstall the FAIL items above, open a NEW terminal so PATH updates, then re-run.")
    return 1 if missing_required else 0


def find_sh():
    """A POSIX sh: on PATH, else the one beside Git for Windows' git.exe (Git/bin/sh.exe),
    which a PowerShell or cmd session does not have on PATH."""
    found = shutil.which("sh")
    if found:
        return found
    git = shutil.which("git")
    if not git:
        return None
    for parent in Path(git).resolve().parents:
        for candidate in (parent / "bin" / "sh.exe", parent / "usr" / "bin" / "sh.exe"):
            if candidate.is_file():
                return str(candidate)
    return None


def cmd_init(args):
    """Make this folder a project workspace: .claude/workspace.json and CLAUDE.md. Safe to
    re-run. In a tracked workspace it also writes the .gitignore members block."""
    state = load_state()
    if needs_migrate(state):
        sys.exit(MIGRATE_FIRST)
    if "members" in state:
        state = read_state()
        say(f"{WORKSPACE_FILE.as_posix()} exists (name = {state.get('name')!r}, "
            f"{len(state['members'])} member(s)); keeping it.")
    else:
        # A workspace.json another owner made first (setup-connectors, for `connections`)
        # gains this script's keys; whatever else it holds is kept as it is.
        state = {**state, "schema": state.get("schema", SCHEMA),
                 "name": state.get("name") or args.name or ROOT.name, "members": []}
        if state["schema"] != SCHEMA:
            sys.exit(f"{STATE_FILE} has schema {state['schema']!r}; this plugin writes "
                     f"{SCHEMA}. Update the plugin, or fix the file by hand.")
        write_state(state)
    refresh_claude_md(state)
    write_document_block(state)
    say(f"\nProject workspace ready at {ROOT}. "
        + ("It is a git repo." if tracked() else "It is not a git repo (`track` makes it one)."))
    return 0


def cmd_track(args):
    """Optional: make the workspace a git repo, ignoring every member, and give it a
    GitHub remote if --repo is given. It never commits. The GitHub repo, once there is one,
    is recorded as workspace.json's `repo`."""
    state = read_state()
    if not tracked():
        run(["git", "init"], cwd=ROOT)
    write_document_block(state)
    origin = origin_url(ROOT)
    if origin or not args.repo:
        if origin:
            say(f"origin is {'already ' if args.repo else ''}{origin}; leaving it.")
            record_repo(state, github_repo(origin))
        else:
            org = org_workspace_repo(state)
            say("No origin. Re-run with --repo OWNER/NAME to create one on GitHub"
                + (f"; this is an org root, so the name to offer is {org}." if org else "."))
        return 0
    if repo_exists(args.repo):
        sys.exit(f"{args.repo} already exists. Point origin at it by hand: "
                 f"git remote add origin https://github.com/{args.repo}.git")
    has_commits = quiet(["git", "rev-parse", "HEAD"], cwd=ROOT).returncode == 0
    cmd = ["gh", "repo", "create", args.repo, f"--{args.visibility}",
           "--source", ".", "--remote", "origin"]
    run(cmd + (["--push"] if has_commits else []), cwd=ROOT)
    record_repo(state, args.repo)
    return 0


def org_workspace_repo(state):
    """`[org]/workspace` when this root is an org's clone root -- a folder named for the
    GitHub owner of one of its members, as ~/c-energie is -- else None. ADR 0002 names an
    org workspace that way; the plain default, the folder's own name, would give
    c-energie/c-energie, a repo nobody would look for the org's context in."""
    owners = {m["repo"].split("/")[0] for m in state.get("members", [])
              if REPO_NAME.fullmatch(m.get("repo") or "")}
    match = next((o for o in sorted(owners) if o.lower() == ROOT.name.lower()), None)
    return f"{match}/workspace" if match else None


def record_repo(state, repo):
    """The workspace's own repo, as `repo`: GitHub's OWNER/NAME only, since it is what a
    session with no shell reaches the workspace through (ADR 0002). One recorded by hand is
    never overwritten."""
    if REPO_NAME.fullmatch(repo or "") and not state.get("repo"):
        state["repo"] = repo
        write_state(state)


def cmd_add_document(args):
    """Create or adopt one document repo inside the workspace, and record it as a member."""
    state = read_state()
    name = args.name or args.dir
    for member in state["members"]:
        if member.get("dir") == args.dir and member.get("kind") != "document":
            sys.exit(f"{WORKSPACE_FILE.as_posix()} already has a {member.get('kind')} member "
                     f"in {args.dir}/; refusing to replace it.")
    for doc in documents(state):
        if doc_name(doc) == name or doc["dir"] == args.dir:
            if (doc_name(doc), doc["dir"], doc.get("repo")) != (name, args.dir, args.repo):
                sys.exit(f"{WORKSPACE_FILE.as_posix()} already lists document "
                         f"{doc_name(doc)!r} in {doc['dir']}/ from {doc.get('repo')}; "
                         "refusing to replace it.")
    checkout = ROOT / args.dir
    if checkout.exists() and any(checkout.iterdir()) and not (checkout / ".git").exists():
        sys.exit(f"{args.dir}/ exists and is not empty. Move it aside, then re-run.")

    if args.mode == "adapt":
        # The Overleaf project's own GitHub-sync repo (or a repo already made from
        # writing-template) becomes the document repo, history intact. Nothing here creates it.
        if not repo_exists(args.repo):
            sys.exit(f"{args.repo} does not exist yet. In Overleaf: Menu -> GitHub -> "
                     f"create a repository named {args.repo.split('/')[-1]}, then re-run.")
        wait_for_content(args.repo)
        checkout = clone(args.repo, args.dir)
        overlay(checkout)
    else:
        create_from_template(WRITING_TEMPLATE, args.repo, args.visibility)
        checkout = clone(args.repo, args.dir)
        run_init(checkout, title=args.title, author=args.author)
        if args.mode == "import":
            stage_import_source(args.source, SETUP_DIR / args.dir / "import-source")

    if not any(doc["dir"] == args.dir for doc in documents(state)):
        state["members"].append({"dir": args.dir, "repo": args.repo, "kind": "document",
                                 "name": name})
        write_state(state)
    refresh_claude_md(state)
    write_document_block(state)
    say(f"\nDocument {name!r} ready at {args.dir}/. Nothing has been committed in it.")
    return 0


def cmd_add_analysis(args):
    """Nest an analysis repo in one document, through that document's own setup-nested.sh:
    create it from analysis-template, adopt one with --from, or restore it from layout.toml.
    The document repo carries the script (writing-template ships it; `add-document --mode
    adapt` copies it in), so one implementation serves this skill and a lone checkout.
    With --workspace, a workspace analysis instead: see add_workspace_analysis."""
    state = read_state()
    if getattr(args, "workspace", False):
        return add_workspace_analysis(state, args)
    # No parser default, so workspace mode can tell a --backend given on a restore from none.
    args.backend = args.backend or "plotly"
    doc = find_document(state, args.document)
    document = ROOT / doc["dir"]
    if not document.is_dir():
        sys.exit(f"{doc['dir']}/ does not exist. Clone it back first: "
                 f"gh repo clone {doc.get('repo')} {doc['dir']}")
    install_setup_nested(document, fetch_setup_nested(document))
    sh = find_sh()
    if not sh:
        sys.exit("No POSIX sh found. On Windows it comes with Git for Windows: "
                 + INSTALL["git"]["windows"])

    flags = ["--backend", args.backend]
    for flag, value in (("--from", args.source), ("--dir", args.dir), ("--owner", args.owner),
                        ("--name", args.repo_name), ("--python", args.python)):
        if value:
            flags += [flag, value]
    if args.public:
        flags.append("--public")
    init_flags = [f"--{k}={v}" for k, v in (("distribution", args.distribution),
                                            ("author", args.author)) if v]
    run([sh, "setup-nested.sh", *flags, *(["--", *init_flags] if init_flags else [])],
        cwd=document, env=os.environ | {"PYTHONIOENCODING": "utf-8"})

    extras = list(dict.fromkeys(["dev", "notebooks", args.backend, *doc.get("extras", [])]))
    changed = doc.get("extras") != extras
    doc["extras"] = extras
    changed |= record_nested_analysis(state, doc)
    if changed:
        write_state(state)
    refresh_claude_md(state)
    analysis = analysis_dir_of(document)
    if DRY_RUN and not analysis:
        analysis = args.dir or "ANALYSIS_DIR"
    if analysis:
        ensure_doc_repo_env(document, analysis)
    say("\nDocument checks:")
    for problem in document_problems(document) or ["ok: every Sections/<Name>/Figures/ "
                                                   "is in \\graphicspath"]:
        say(f"  {problem}")
    say(f"\nAnalysis repo ready at {doc['dir']}/{analysis}/, with its own venv. "
        "Next: the plotly check and the proof (add-analysis, §4).")
    return 0


# ---------------------------------------------------------------------------
# workspace analyses (#41): an analysis repo that is a member in its own right
# ---------------------------------------------------------------------------

# The add-analysis flags that shape a repo being created. On a restore the repo exists, its
# pin committed and its init.py long since run, and its extras are the member's: a flag
# given then would be silently ignored, so it is refused, as setup-nested.sh refuses its
# create flags on a restore.
CREATE_ONLY = (("--owner", "owner"), ("--public", "public"), ("--backend", "backend"),
               ("--python", "python"), ("--distribution", "distribution"), ("--author", "author"))


def checked_member_dir(value):
    """A workspace analysis's --dir, normalised: relative to the root and inside it, each
    segment a name (so no `.`, `..` or `.git`). More than one segment is allowed -- `--dir
    analyses/x` is how a grouping dir is had, the default being the top level."""
    parts = value.replace("\\", "/").strip("/").split("/")
    if value.startswith(("/", "\\")) or ":" in value or not all(DOC_NAME.fullmatch(p) for p in parts):
        sys.exit(f"--dir {value!r}: a relative path inside the workspace, each part letters, "
                 "digits, '.', '_' and '-', not starting with '.'")
    return "/".join(parts)


def default_owner(state):
    """Whose account a new workspace analysis goes on: the workspace repo's owner, so the two
    sit side by side on GitHub, else the gh login's. Reads only, so a dry run asks the same."""
    repo = state.get("repo") or ""
    if REPO_NAME.fullmatch(repo):
        return repo.split("/")[0]
    login = quiet(["gh", "api", "user", "--jq", ".login"])
    if login.returncode == 0 and login.stdout.strip():
        return login.stdout.strip()
    sys.exit("Could not work out a GitHub owner: the workspace records no repo, and gh gave "
             "no login. Pass --owner.")


def clone_member(repo, directory):
    """clone(), but an existing checkout is taken only if it is `repo`: clone() alone leaves
    any checkout in place, and the member would then name one repo while the folder held
    another (add-member's check, for the same reason)."""
    target = ROOT / directory
    if (target / ".git").exists():
        have = github_repo(origin_url(target))
        if have.lower() != github_repo(repo).lower():
            sys.exit(f"{directory}/ is already a checkout of {have or '(no origin)'}, not "
                     f"{repo}. Move it aside, or pick another --dir.")
    return clone(repo, directory)


def uv_sync(checkout, extras):
    """`uv sync` with every extra: a bare one uninstalls the extras it is not given."""
    cmd = ["uv", "sync"]
    for extra in extras:
        cmd += ["--extra", extra]
    run(cmd, cwd=checkout)


def add_workspace_analysis(state, args):
    """A workspace analysis (#41): a repo from analysis-template at the workspace top level
    (or --dir), with its own .venv and .python-version, recorded as an `analysis` member
    feeding no document yet (`documents: []`) and carrying its venv's `extras`. With the
    member already recorded, a restore instead (restore_workspace_analysis)."""
    if args.document or args.source:
        sys.exit("--document and --from nest an analysis in a document; a workspace analysis "
                 "is in none. Drop --workspace to nest one, or those flags to make one.")
    if not (args.dir or args.repo_name):
        sys.exit("add-analysis --workspace needs --repo-name: a workspace analysis has no "
                 "document to take a default name from. (To restore a recorded one, its "
                 "--dir alone is enough.)")
    directory = checked_member_dir(args.dir or args.repo_name)
    recorded = next((m for m in workspace_analyses(state)
                     if m["dir"].strip("/") == directory), None)
    if recorded:
        return restore_workspace_analysis(recorded, args)
    if not args.repo_name:
        sys.exit(f"No workspace analysis is recorded in {directory}/, so this makes one, and "
                 "that needs --repo-name: there is no default name.")

    host = host_document(state, directory)
    if host:
        sys.exit(f"{directory}/ is inside the document {host['dir']}/: that is a nested "
                 f"analysis. Use add-analysis --document {doc_name(host)}, or a --dir outside "
                 "every document.")
    for member in state["members"]:
        held = member.get("dir", "").strip("/")
        if held and (held == directory or directory.startswith(held + "/")):
            sys.exit(f"{directory}/ is {'' if held == directory else 'inside '}the "
                     f"{member.get('kind')} member {held}/; refusing to put a workspace "
                     "analysis there. Pick another --dir.")
    repo = f"{args.owner or default_owner(state)}/{args.repo_name}"
    if not REPO_NAME.fullmatch(repo):
        sys.exit(f"{repo!r} is not OWNER/NAME; check --owner and --repo-name.")
    for member in state["members"]:
        if member.get("repo") and github_repo(member["repo"]).lower() == repo.lower():
            sys.exit(f"{repo} is already a member, in {member.get('dir')}/; refusing to add it "
                     "twice. A document it should feed is added with attach-analysis.")

    backend = args.backend or "plotly"
    extras = ["dev", "notebooks", backend]
    visibility = "public" if args.public else "private"
    say(f"Workspace analysis {repo} ({visibility}) at {directory}/, feeding no document yet:")
    create_from_template(ANALYSIS_TEMPLATE, repo, visibility, otherwise="or record an existing "
                         "analysis repo by cloning it into the workspace and running `adopt`")
    checkout = clone_member(repo, directory)
    # Its own pin, always: unpinned, `uv sync` takes the newest interpreter allowed, which
    # scientific stacks often have no wheels for yet (#9). One already there -- a re-run, or
    # a template that ships one -- is kept unless --python says otherwise.
    pin = checkout / ".python-version"
    python = args.python or (None if pin.is_file() else ANALYSIS_PYTHON)
    if python:
        write(pin, f"{python}\n")
    # `--doc-repo=` empty: init.py then neither asks for a document path nor offers to nest
    # one. There is no document to give it; analysis-template#20 is the no-document mode.
    run_init(checkout, backend=backend, doc_repo="",
             **{k: v for k, v in (("distribution", args.distribution), ("author", args.author)) if v})
    uv_sync(checkout, extras)

    # Last, once the venv is built: a run stopped before here is finished by re-running the
    # same command (an existing repo this template made, and an existing checkout of it, are
    # both taken as they are), where a member recorded first would turn it into a restore.
    state["members"].append({"dir": directory, "repo": repo, "kind": "analysis",
                             "documents": [], "extras": extras})
    write_state(state)
    refresh_claude_md(state)
    write_document_block(state)
    say(f"\nWorkspace analysis ready at {directory}/, with its own venv; it feeds no document "
        f"yet. Feed one with `attach-analysis --analysis {directory} --document [dir]`. Until "
        "doc_analysis has a no-document mode (c-energie/analysis-template#20), its "
        "document_repo() raises, so save_fig has nowhere to write a figure into: ignore "
        "init.py's note about DOC_REPO. Nothing has been committed in it.")
    return 0


def restore_workspace_analysis(member, args):
    """Workspace mode for a recorded member: clone it back if its dir is missing (a fresh
    clone of the root), and sync its venv with its recorded extras; a checkout already there
    is left alone. Only identifying flags apply (see CREATE_ONLY)."""
    directory = member["dir"].strip("/")
    given = [flag for flag, attr in CREATE_ONLY if getattr(args, attr, None)]
    if given:
        sys.exit(f"{directory}/ is a recorded workspace analysis, so {', '.join(given)} do not "
                 f"apply: they shape a repo being created. Run with only --repo-name or --dir "
                 f"to restore it; `sync --analysis {directory} --extra [x]` adds an extra.")
    recorded = github_repo(member.get("repo") or "")
    if args.repo_name and recorded.split("/")[-1].lower() != args.repo_name.lower():
        sys.exit(f"{directory}/ is recorded from {recorded or '(no repo)'}, not "
                 f"{args.repo_name}. Pick another --dir to make a new one.")
    if (ROOT / directory / ".git").exists():
        say(f"{directory}/ is already a checkout; nothing to restore. `sync --analysis "
            f"{directory}` re-syncs its venv.")
        return 0
    if not recorded:
        sys.exit(f"{directory}/ records no repo, so it cannot be cloned back: clone it by "
                 "hand, then record its repo in workspace.json.")
    restore_workspace_checkout(member)
    say(f"\nWorkspace analysis restored at {directory}/ from {recorded}.")
    return 0


def restore_workspace_checkout(member):
    """Clone a workspace analysis back and build its venv with its recorded extras -- the
    part `restore` and add-analysis's restore share. With none recorded (one `adopt` found,
    say) the venv is left unbuilt rather than guessed at: a wrong guess uninstalls."""
    directory = member["dir"].strip("/")
    checkout = clone_member(member["repo"], directory)
    extras = member.get("extras") or []
    if extras:
        uv_sync(checkout, extras)
    else:
        say(f"  {directory}/ records no extras, so its venv is not built: `sync --analysis "
            f"{directory} --extra dev --extra notebooks --extra plotly` builds and records them.")


def cmd_attach_analysis(args):
    """Add (attach-analysis) or remove (detach-analysis) a document in a workspace
    analysis's `documents`. No files move: `documents` is read by doc_analysis
    (c-energie/analysis-template#20), and this records it. Both are no-ops when there is
    nothing to change, so a re-run leaves no diff."""
    attach = args.step == "attach-analysis"
    state = read_state()
    member = find_workspace_analysis(state, args.analysis)
    directory = member["dir"].strip("/")
    fed = member.setdefault("documents", [])
    if not isinstance(fed, list):
        sys.exit(f"{directory}/'s `documents` in {WORKSPACE_FILE.as_posix()} is not a list; "
                 "fix it by hand. Nothing was changed.")
    wanted = args.document.strip("/")
    docs = documents(state)
    # A dir, as recorded; a document's name is taken too, and recorded as its dir.
    doc = (next((d for d in docs if d["dir"].strip("/") == wanted), None)
           or next((d for d in docs if doc_name(d) == wanted), None))
    if attach and doc is None:
        other = next((m for m in state["members"] if m.get("dir", "").strip("/") == wanted), None)
        what = (f"is the {other.get('kind')} member {wanted}/, not a document" if other
                else "names no member")
        sys.exit(f"--document {wanted!r} {what}: a workspace analysis feeds documents only. "
                 "Documents: " + (", ".join(d["dir"] for d in docs) or "none yet"))
    # Detach takes the dir as written too, so an entry for a document since removed from the
    # workspace can still be taken out.
    target = doc["dir"].strip("/") if doc else wanted
    if attach == (target in fed):
        say(f"{directory}/ {'already feeds' if attach else 'does not feed'} {target}/; "
            "nothing changed.")
        return 0
    if attach:
        fed.append(target)
    else:
        fed.remove(target)
    write_state(state)
    refresh_claude_md(state)
    say(f"\n{directory}/ now feeds " + (", ".join(f"{d}/" for d in fed) or "no document")
        + ". No files moved.")
    return 0


# ---------------------------------------------------------------------------
# convert-analysis (#92): a nested analysis becomes a workspace analysis, where it stands
# ---------------------------------------------------------------------------

# What doc_analysis writes at a document's root (analysis-template ADR-0003): its paths are
# relative to the file, so an `interactive` HTML in a nested analysis is `<analysis>/...`.
FIGURES_MANIFEST = "figures_manifest.json"
# The comment setup-nested.sh writes above its .gitignore line. Taken out with the line, so
# the document repo is left as if it had never nested anything; any other comment is kept.
NESTED_IGNORE_COMMENT = "# The nested analysis repo (layout.toml)."
# A `path = "..."` (or '...') in a TOML file: the key, then the literal exactly as written.
TOML_PATH = re.compile(r"""(\bpath\s*=\s*)("(?:[^"\\\n]|\\.)*"|'[^'\n]*')""")
# An `"interactive": "..."` in a figures manifest, the string exactly as written.
JSON_INTERACTIVE = re.compile(r'("interactive"\s*:\s*)("(?:[^"\\]|\\.)*")')


def repointed(value, old_base, new_base, old_dir, new_dir):
    """`value`, a path written relative to `old_base` (or absolute), as it must read once
    `old_dir` has moved to `new_dir` and the file holding it from `old_base` to `new_base`;
    None when it reads the same. A relative path stays relative and comes out with `/`, as
    uv and doc_analysis both write them; an absolute one stays absolute."""
    raw = value.replace("\\", "/")
    absolute = Path(raw).is_absolute() or bool(re.match(r"[A-Za-z]:/", raw))
    target = Path(os.path.normpath(raw if absolute else Path(old_base) / raw))
    moved = target == old_dir or old_dir in target.parents
    if moved:
        target = new_dir / target.relative_to(old_dir)
    if absolute:
        return target.as_posix() if moved else None
    new = Path(os.path.relpath(target, new_base)).as_posix()
    return None if os.path.normpath(new) == os.path.normpath(raw) else new


def raw_text(path):
    """A file's text with its line endings untranslated: every edit below is a splice into
    it, so a file committed from a Windows checkout keeps its CRLF on every other line."""
    with open(path, encoding="utf-8", newline="") as handle:
        return handle.read()


def pyproject_edit(source, target):
    """The analysis repo's pyproject.toml with every `[tool.uv.sources]` path re-pointed
    for the move: (new text or None, plan lines, stops). `path = "../../sibling"` was
    written from inside the document repo; one level up it no longer resolves, and `uv
    sync` fails on it (#92, step 2). Only the literals change; the result is parsed back
    and must equal the old file with those paths replaced, or it is a stop -- a source
    written some way this cannot splice is edited by hand, never guessed at."""
    path = source / "pyproject.toml"
    shown = f"{target.relative_to(ROOT).as_posix()}/pyproject.toml"
    if not path.is_file():
        return None, [f"{shown}: none, so no uv sources to re-point"], []
    raw = raw_text(path)
    try:
        data = tomllib.loads(raw)
    except tomllib.TOMLDecodeError as exc:
        return None, [], [f"{shown} is not valid TOML ({exc}), so its sources cannot be re-pointed"]
    sources = data.get("tool", {}).get("uv", {}).get("sources", {})
    mapping, plan = {}, []
    for name, spec in sources.items() if isinstance(sources, dict) else ():
        for entry in spec if isinstance(spec, list) else [spec]:
            old = entry.get("path") if isinstance(entry, dict) else None
            new = repointed(old, source, target, source, target) if isinstance(old, str) else None
            if new is None:
                continue
            mapping[old] = new
            # Checked where it resolves now: the move keeps it there, and `target` is not
            # on disk until the move.
            where = Path(os.path.normpath(source / old.replace("\\", "/")))
            plan.append(f"{shown}: [tool.uv.sources] {name} path {old!r} -> {new!r}"
                        + ("" if where.exists() else f"  (note: {new} does not exist on disk)"))
    if not mapping:
        return None, [f"{shown}: no relative uv source leaves the repo; unchanged"], []

    def splice(match):
        try:
            value = tomllib.loads(f"v = {match.group(2)}")["v"]
        except tomllib.TOMLDecodeError:     # a `path =` in a comment, say: not a source
            return match.group(0)
        return match.group(1) + json.dumps(mapping[value]) if value in mapping else match.group(0)
    text = TOML_PATH.sub(splice, raw)
    expected = json.loads(json.dumps(data))
    for spec in expected.get("tool", {}).get("uv", {}).get("sources", {}).values():
        for entry in spec if isinstance(spec, list) else [spec]:
            if isinstance(entry, dict) and entry.get("path") in mapping:
                entry["path"] = mapping[entry["path"]]
    try:
        same = tomllib.loads(text) == expected
    except tomllib.TOMLDecodeError:
        same = False
    if not same:
        return None, plan, [f"{shown}: its [tool.uv.sources] paths could not be re-pointed "
                            "safely; edit them by hand (" + ", ".join(
                                f"{o!r} -> {n!r}" for o, n in mapping.items()) + "), then re-run"]
    return text, plan, []


def gitignore_edit(document, inner):
    """The document repo's .gitignore without its line for the nested analysis -- and
    setup-nested.sh's comment above it, and the blank line before that -- as (new text or
    None, plan lines). Every other line keeps its bytes."""
    path = document / ".gitignore"
    shown = f"{document.relative_to(ROOT).as_posix()}/.gitignore"
    if not path.is_file():
        return None, [f"{shown}: none, so no line to remove"]
    variants = ignore_line_variants(inner)
    kept, removed = [], []
    for line in raw_text(path).splitlines(keepends=True):
        if line.strip() not in variants:
            kept.append(line)
            continue
        removed.append(line.strip())
        if kept and kept[-1].startswith(NESTED_IGNORE_COMMENT):
            kept.pop()
            if kept and not kept[-1].strip():
                kept.pop()
    if not removed:
        return None, [f"{shown}: no line ignores {inner}/; unchanged"]
    return "".join(kept), [f"{shown}: remove `{'`, `'.join(removed)}`"]


def manifest_edit(document, source, target):
    """The document's figures_manifest.json with every `interactive` path into the analysis
    repo re-pointed at its new place: (new text or None, plan lines, stops). Spliced, not
    re-dumped, so a manifest's formatting is doc_analysis's still, and checked by parsing
    back like pyproject_edit. `static` paths name PNGs inside the document, which stays."""
    path = document / FIGURES_MANIFEST
    shown = f"{document.relative_to(ROOT).as_posix()}/{FIGURES_MANIFEST}"
    if not path.is_file():
        return None, [f"{shown}: none, so no figure paths to re-point"], []
    raw = raw_text(path)
    try:
        data = json.loads(raw.removeprefix("\ufeff"))
    except ValueError as exc:
        return None, [], [f"{shown} is not valid JSON ({str(exc).splitlines()[0]})"]
    if not isinstance(data, dict):
        return None, [], [f"{shown}: the top level is not a JSON object"]
    mapping = {}
    for entry in data.values():
        old = entry.get("interactive") if isinstance(entry, dict) else None
        new = repointed(old, document, document, source, target) if isinstance(old, str) else None
        if new is not None:
            mapping[old] = new
    if not mapping:
        return None, [f"{shown}: no interactive path into the analysis repo; unchanged"], []

    def splice(match):
        value = json.loads(match.group(2))
        return match.group(1) + json.dumps(mapping[value]) if value in mapping else match.group(0)
    text = JSON_INTERACTIVE.sub(splice, raw)
    expected = {k: ({**v, "interactive": mapping[v["interactive"]]}
                    if isinstance(v, dict) and v.get("interactive") in mapping else v)
                for k, v in data.items()}
    if json.loads(text.removeprefix("\ufeff")) != expected:
        return None, [], [f"{shown}: its interactive paths could not be re-pointed safely; "
                          "nothing was changed"]
    sample = next(iter(mapping.items()))
    return text, [f"{shown}: re-point {len(mapping)} interactive path(s), e.g. "
                  f"{sample[0]!r} -> {sample[1]!r}"], []


def uncommitted(checkout):
    """Why `checkout` is not clean enough to convert, or None. Tracked changes only:
    untracked files are carried by the move untouched (a first figures_manifest.json is
    untracked, #91), while an edit already pending would be mixed into the conversion's own
    diff, which the user is to review and commit on its own."""
    result = quiet(["git", "status", "--porcelain", "--untracked-files=no"], cwd=checkout)
    if result.returncode != 0:
        return f"`git status` failed in it ({(result.stderr or '').strip()})"
    changed = result.stdout.splitlines()
    if changed:
        return (f"it has uncommitted changes ({', '.join(line[3:] for line in changed[:3])}"
                + (", ..." if len(changed) > 3 else "") + "); commit or stash them first")
    return None


def convert_member(state, directory, name):
    """Turn the nested analysis member at `directory` into a workspace analysis at `name`,
    in place in `state`: its dir, the document it was nested in among its `documents`, and
    the document's `extras` moved onto it -- a workspace analysis carries its venv's own,
    and the document no longer hosts a venv to hold them for. Both dicts are edited, never
    rebuilt, so every other key on them survives. -> the extras now on the member."""
    member = next(m for m in state["members"] if str(m.get("dir", "")).strip("/") == directory)
    doc = host_document(state, directory)
    member["dir"] = name
    fed = member.get("documents") if isinstance(member.get("documents"), list) else []
    member["documents"] = list(dict.fromkeys([*fed, doc["dir"]]))
    moved = doc.pop("extras", None) or []
    extras = list(dict.fromkeys([*(member.get("extras") or []), *moved]))
    if extras:
        member["extras"] = extras
    return extras


def cmd_convert_analysis(args):
    """Make the nested analysis `--analysis <doc>/<analysis>` a workspace analysis at
    `<analysis>/`, without re-cloning it (#92). `add-analysis --workspace` clones, which
    loses what the repo gitignores -- Results/, Logs/, outputs/, .env, the research itself
    -- so the directory is renamed instead: one rename, never a copy and a delete, so no
    output is ever rewritten or half-moved.

    A dry run unless --apply: the plan, every file edit and the new workspace.json are
    printed and nothing is touched. Everything that can stop it stops before the first
    change. Un-nesting is the one place this script edits what setup-nested.sh wrote
    (layout.toml, its .gitignore line): setup-nested.sh has no way back, and both are
    removed whole, not reinterpreted."""
    global DRY_RUN
    state = read_state()
    DRY_RUN = DRY_RUN or not args.apply
    directory = args.analysis.replace("\\", "/").strip("/")
    member = next((m for m in state["members"] if m.get("kind") == "analysis"
                   and str(m.get("dir", "")).strip("/") == directory), None)
    host = host_document(state, directory)
    if member is not None and host is None:
        sys.exit(f"{directory}/ is a workspace analysis already. Feed another document with "
                 f"`attach-analysis --analysis {directory} --document [dir]`.")
    if member is None or host is None:
        nested = [m["dir"] for m in state["members"] if m.get("kind") == "analysis"
                  and m.get("dir") and host_document(state, m["dir"])]
        sys.exit(f"No nested analysis {directory!r} in {WORKSPACE_FILE.as_posix()}. Nested "
                 "analyses: " + (", ".join(nested) or "none") + ". Give its dir as recorded, "
                 "[document dir]/[analysis dir].")

    document = ROOT / host["dir"]
    source = ROOT / directory
    inner = directory[len(host["dir"].strip("/")) + 1:]
    # Its last segment, at the top level, and no --dir to choose another: doc_analysis names
    # a nested analysis by its directory's name and a workspace analysis by its member dir
    # (analysis-template ADR-0003), and that name is the owner recorded on every manifest
    # entry it wrote. Kept equal, its saves are not refused as another analysis's afterwards.
    name = inner.split("/")[-1]
    target = ROOT / name

    stops = []
    if not (document / ".git").exists():
        stops.append(f"the document repo {host['dir']}/ is not a checkout here")
    if not (source / ".git").exists():
        stops.append(f"{directory}/ is not a checkout here; nothing to move (a fresh clone "
                     "restores it first: /project-workspace:add-analysis)")
    nested_dir = analysis_dir_of(document) if document.is_dir() else None
    if nested_dir and nested_dir.strip("/") != inner:
        stops.append(f"{host['dir']}/layout.toml nests {nested_dir}/, not {inner}/")
    if target.exists() or target.is_symlink():
        stops.append(f"{name}/ already exists at the workspace root; move it aside first")
    taken = next((m for m in state["members"] if str(m.get("dir", "")).strip("/") == name), None)
    if taken:
        stops.append(f"{name}/ is already the {taken.get('kind')} member's dir")
    for label, checkout in ((f"the document repo {host['dir']}/", document),
                            (f"the analysis repo {directory}/", source)):
        why = uncommitted(checkout) if (checkout / ".git").exists() else None
        if why:
            stops.append(f"{label}: {why}")
    if stops:
        sys.exit("\nCannot convert:\n" + "\n".join(f"  - {s}" for s in stops))

    pyproject, py_plan, py_stops = pyproject_edit(source, target)
    gitignore, ignore_plan = gitignore_edit(document, inner)
    manifest, manifest_plan, manifest_stops = manifest_edit(document, source, target)
    preview = json.loads(json.dumps(state))
    extras = convert_member(preview, directory, name)
    linked = linked_worktrees(source)

    say(f"Converting the nested analysis {directory}/ into the workspace analysis {name}/, "
        f"feeding {host['dir']}/:")
    plan = []
    if (source / ".venv").exists():
        plan.append(f"delete {directory}/.venv: its scripts and editable install name the old "
                    "path, so it is rebuilt, not moved")
    plan.append(f"move {directory}/ -> {name}/  (one rename: gitignored Results/, Logs/, "
                "outputs/ and .env go with it, untouched; close Jupyter, IDEs and terminals "
                "inside it first: Windows will not move an open directory)")
    if linked:
        plan.append(f"then repair its {len(linked)} linked git worktree(s) with `git worktree "
                    "repair`: the move leaves them pointing at the old path")
    plan += py_plan
    plan.append(f"{host['dir']}/layout.toml: remove (else its setup-nested.sh re-clones the "
                f"analysis into {directory}/)" if (document / "layout.toml").is_file()
                else f"{host['dir']}/layout.toml: none; nothing to remove")
    plan += ignore_plan + manifest_plan
    plan.append(f"{WORKSPACE_FILE.as_posix()}: the member's dir {directory} -> {name}, feeding "
                f"{', '.join(preview_member(preview, name)['documents'])}"
                + (f"; {host['dir']}'s extras {extras} move onto it" if extras else ""))
    plan.append("refresh CLAUDE.md's documents table" + (" and the root .gitignore block"
                                                          if tracked() else ""))
    plan.append(f"uv sync in {name}/ with the extras {extras}" if extras else
                f"no extras recorded for {host['dir']}/, so the venv is left unbuilt: `sync "
                f"--analysis {name} --extra dev --extra notebooks --extra plotly` builds it")
    for line in plan:
        say(f"  - {line}")
    stops = py_stops + manifest_stops
    if stops:
        sys.exit("\nCannot convert:\n" + "\n".join(f"  - {s}" for s in stops))
    show_state_text(preview)
    if DRY_RUN:
        say("\nDry run: nothing was changed. Re-run with --apply to convert.")
        return 0

    # The venv first: it is what a kernel or IDE most often holds open, and it is rebuilt.
    had_venv = (source / ".venv").exists()
    remove_tree(source / ".venv")
    say(f"  move  {directory}/ -> {name}/")
    try:
        # A rename, never shutil.move: across filesystems that copies and then deletes, and
        # a failure half-way would leave research outputs split between two places.
        source.rename(target)
    except OSError as exc:
        sys.exit(f"Could not move {directory}/ ({exc}). Close whatever has it open, then "
                 "re-run with --apply: nothing else has changed"
                 + (" but its .venv, deleted to be rebuilt." if had_venv else "."))
    repair_worktrees(linked, source, target)
    # At once: a member still naming the old dir would have `restore` clone a second copy
    # there, and a re-run nothing to recognise.
    convert_member(state, directory, name)
    write_state(state)
    if pyproject is not None:
        write(target / "pyproject.toml", pyproject)
    remove_file(document / "layout.toml")
    if gitignore is not None:
        write(document / ".gitignore", gitignore)
    if manifest is not None:
        write(document / FIGURES_MANIFEST, manifest)
    refresh_claude_md(state)
    write_document_block(state)
    synced = True
    if extras:
        cmd = ["uv", "sync", *(a for e in extras for a in ("--extra", e))]
        synced = run(cmd, cwd=target, check=False).returncode == 0
        if not synced:
            say(f"  uv sync failed; everything else is done. Re-run it with `sync --analysis {name}`.")

    say(f"\n{name}/ is a workspace analysis now, feeding {host['dir']}/. Nothing has been "
        "committed. Still to do:\n"
        f"  - from {name}/: `uv run check-figure-parity --snapshot`. The baseline recorded one "
        "document's figures, and is refused once the analysis feeds a second; re-take it.\n"
        f"  - feed a second document: `attach-analysis --analysis {name} --document [dir]`. "
        "Before that, name the document in every existing notebook -- "
        f"`notebook_savers(..., documents=[\"{host['dir']}\"])` (c-energie/analysis-template#36; "
        "a doc_analysis older than that takes documents= on each save call) -- or each save "
        "needs its section in both documents and fails.\n"
        f"  - commit in {host['dir']}/: the removal of layout.toml, .gitignore and "
        f"{FIGURES_MANIFEST}; in {name}/: pyproject.toml and uv.lock"
        + (f"; at the root: {WORKSPACE_FILE.as_posix()}, CLAUDE.md and .gitignore." if tracked()
           else "."))
    return 0 if synced else 1


def preview_member(state, name):
    return next(m for m in state["members"] if m.get("dir") == name)


# The module analysis-template #12 (0cab518, "Nested layouts", 2026-10-11) added: with it,
# doc_analysis finds its document from the host's layout.toml (find_host_layout).
LAYOUT_LOOKUP = "layout.py"
ENV_KEY = re.compile(r"^\s*(?:export\s+)?DOC_REPO\s*=")


def has_layout_lookup(checkout):
    """Whether an analysis checkout's doc_analysis can find its document from layout.toml.
    An adopted or restored repo carries the doc_analysis it was made with, not the current
    template's (#38), so this is read from the checkout, never assumed."""
    return any((checkout / p / LAYOUT_LOOKUP).is_file() for p in ANALYSIS_PACKAGES)


def ensure_doc_repo_env(document, analysis):
    """Give a nested analysis repo that predates analysis-template #12 a DOC_REPO in its
    .env. Without one, its document_repo() raises `DOC_REPO is not set` from the analysis
    repo and the document root alike, after a step that reported success (#38). A current
    repo needs nothing, so it gets no .env. Every other line of an existing .env keeps its
    bytes, and a DOC_REPO already there is the user's: it is never overwritten. The file is
    gitignored by the template and never named in anything to commit."""
    checkout = document / analysis
    env = checkout / ".env"
    shown = checkout.relative_to(ROOT).as_posix()
    if not (checkout / ".git").exists():
        # Only under --dry-run: setup-nested.sh has not cloned it, so there is nothing to read.
        say(f"  (would write DOC_REPO={document.as_posix()} to {shown}/.env if the repo "
            f"predates analysis-template #12, i.e. has no doc_analysis/{LAYOUT_LOOKUP})")
        return
    if has_layout_lookup(checkout):
        return
    why = (f"{shown}/ predates analysis-template #12 (no doc_analysis/{LAYOUT_LOOKUP}), so it "
           "cannot find its document from layout.toml and needs DOC_REPO in its .env "
           "(gitignored: never commit it). A template sync -- porting the current template's "
           "doc_analysis -- removes the need.")
    # Bytes, not read_text: that would turn CRLF into LF across the user's other lines.
    text = env.read_bytes().decode("utf-8") if env.is_file() else ""
    if any(ENV_KEY.match(line) for line in text.splitlines()):
        say(f"  {why}\n  {shown}/.env already sets DOC_REPO: left as it is.")
        return
    eol = "\r\n" if "\r\n" in text else "\n"
    if text and not text.endswith(("\n", "\r")):
        text += eol
    write(env, f"{text}DOC_REPO={document.as_posix()}{eol}")
    say(f"  {why}")


def nested_analysis_member(doc):
    """The `analysis` member a document's nested analysis repo is recorded as, from its
    layout.toml and checkout; None when it hosts none. The repo is the checkout's origin,
    else layout.toml's nested_remote (a fresh clone has no checkout yet), as OWNER/NAME."""
    document = ROOT / doc["dir"]
    analysis = analysis_dir_of(document) if document.is_dir() else None
    if not analysis:
        return None
    # Only a checkout of its own: in a bare directory, git would walk up and answer with the
    # document repo's origin, recording the document as its own analysis repo.
    checkout = document / analysis
    remote = ((origin_url(checkout) if (checkout / ".git").exists() else "")
              or str(read_layout(document).get("nested_remote", "")))
    return {"dir": f"{doc['dir']}/{analysis}", "repo": github_repo(remote), "kind": "analysis",
            "documents": [doc["dir"]]}


def record_nested_analysis(state, doc):
    """Record a document's nested analysis repo as an `analysis` member, or bring an existing
    entry for it up to date -- its repo, the document in its `documents` -- keeping every
    other field of it. True when the state changed. layout.toml stays what says where the
    analysis lives; the member is what makes the workspace restorable from members alone."""
    wanted = nested_analysis_member(doc)
    if wanted is None:
        if DRY_RUN:
            say(f"  (would record the nested analysis repo as a member of {doc['dir']}/ "
                f"in {WORKSPACE_FILE.as_posix()})")
        return False
    member = next((m for m in state["members"] if m.get("dir") == wanted["dir"]), None)
    if member is None:
        state["members"].append(wanted)
        return True
    before = json.dumps(member, sort_keys=True)
    member["kind"] = "analysis"
    if wanted["repo"]:
        member["repo"] = wanted["repo"]
    documents_fed = member.get("documents")
    if not isinstance(documents_fed, list):
        member["documents"] = documents_fed = []
    if doc["dir"] not in documents_fed:
        documents_fed.append(doc["dir"])
    return json.dumps(member, sort_keys=True) != before


def setup_nested_state(document):
    """'current', 'missing' or 'outdated': the document repo's copy of setup-nested.sh."""
    script = document / "setup-nested.sh"
    if not script.is_file():
        return "missing"
    text = script.read_text(encoding="utf-8", errors="replace")
    return "current" if NESTED_SCRIPT_MARKER in text else "outdated"


def fetch_setup_nested(document):
    """writing-template's setup-nested.sh when the document's copy is missing or outdated,
    else None. Fetched before anything changes, so a gh failure stops a step cleanly."""
    if setup_nested_state(document) == "current":
        return None
    return gh_raw(WRITING_TEMPLATE, "setup-nested.sh")


def install_setup_nested(document, text):
    """Write a fetched setup-nested.sh into the document repo, plus the .gitattributes that
    keeps it LF if there is none. Both are the document repo's files, to commit there."""
    if text is None:
        return
    state = setup_nested_state(document)
    write(document / "setup-nested.sh", text)
    if not (document / ".gitattributes").exists():
        write(document / ".gitattributes", gh_raw(WRITING_TEMPLATE, ".gitattributes"))
    say(f"  ({'updated an outdated' if state == 'outdated' else 'added'} setup-nested.sh in "
        f"{document.name}/: commit it there; it restores the analysis repo on a fresh clone)")


def feeding_analyses(state, doc):
    """The workspace analyses whose `documents` name `doc`, each with how many documents
    it feeds. setup-doc-publish needs that count (#64): run from a workspace analysis
    feeding one document, doc-publish finds it from workspace.json alone, while one feeding
    several needs `--document` on every command. Reported here so no skill reads
    workspace.json's members itself."""
    mine = doc["dir"].strip("/")
    fed = []
    for member in workspace_analyses(state):
        feeds = [d.strip("/") for d in member.get("documents") or []]
        if mine in feeds:
            fed.append({"dir": member["dir"], "path": (ROOT / member["dir"]).as_posix(),
                        "documents": feeds, "extras": member.get("extras", [])})
    return fed


def cmd_document(args):
    """Print the document a skill should act on, or every document with --all, as JSON.
    Here rather than in describe(): only this step's readers need the workspace analyses,
    and describe() is per document. describe() is called without the state on purpose: its
    state is only the documents table's workspace.json fallback (#93), and this step's
    readers act on the analysis, so they need it on disk."""
    state = read_state()

    def shown(doc):
        return {**describe(doc), "workspace_analyses": feeding_analyses(state, doc)}

    if args.all:
        print(json.dumps([shown(doc) for doc in documents(state)], indent=2))
    else:
        print(json.dumps(shown(find_document(state, args.document)), indent=2))
    return 0


def cmd_sync(args):
    """uv sync analysis venvs, each passing every extra workspace.json records for it: a
    bare `uv sync` removes the extras it is not given. --document syncs that document's
    nested analysis and --analysis one workspace analysis; --extra adds one to it and
    records it (alone, it picks the document as `document` does). With none of the three,
    every analysis venv in the workspace, nested and workspace alike, each with its own
    extras (#41)."""
    state = read_state()
    if args.document and args.analysis:
        sys.exit("Name one: --document (a nested analysis) or --analysis (a workspace analysis).")
    if args.analysis:
        member = find_workspace_analysis(state, args.analysis)
        return sync_one(state, member, f"{member['dir']}/", ROOT / member["dir"],
                        args.extra, f"--analysis {member['dir']}")
    # --extra alone names its document as before #41 -- the one the session is inside, else
    # the only one -- since an extra is recorded on one analysis, never on all of them.
    if args.document or args.extra:
        doc = find_document(state, args.document)
        info = describe(doc)
        if not info["analysis_path"]:
            sys.exit(f"{doc_name(doc)} has no analysis repo, so no venv: nothing to sync. "
                     "(doc-publish for it runs through uvx; see /project-workspace:setup-doc-publish.)")
        return sync_one(state, doc, doc_name(doc), Path(info["analysis_path"]), args.extra,
                        f"--document {doc_name(doc)}")
    # (record holding the extras, label, venv's repo, the flag naming it)
    targets = [(doc, doc_name(doc), Path(info["analysis_path"]), f"--document {doc_name(doc)}")
               for doc, info in ((d, describe(d)) for d in documents(state))
               if info["analysis_path"]]
    targets += [(m, f"{m['dir']}/", ROOT / m["dir"], f"--analysis {m['dir']}")
                for m in workspace_analyses(state)]
    if not targets:
        sys.exit("No analysis repo in this workspace, so no venv: nothing to sync. "
                 "(/project-workspace:add-analysis makes one.)")
    problems = []
    for owner, label, path, flag in targets:
        if not path.is_dir():
            problems.append(f"{label}: {path.relative_to(ROOT).as_posix()}/ is not on disk; "
                            "restore it first")
        elif not owner.get("extras"):
            problems.append(f"{label}: no extras recorded; `sync {flag} --extra dev --extra "
                            "notebooks --extra plotly` builds and records them")
        else:
            uv_sync(path, owner["extras"])
    if problems:
        say("Not synced:\n" + "\n".join(f"  - {p}" for p in problems))
        return 1
    return 0


def sync_one(state, owner, label, path, extra, flag):
    """Sync one analysis venv; `owner` is the member holding its extras -- the document,
    for a nested analysis (as add-analysis records them), the member itself for a
    workspace analysis."""
    extras = list(dict.fromkeys([*(owner.get("extras") or []), *(extra or [])]))
    if not extras:
        sys.exit(f"{WORKSPACE_FILE.as_posix()} records no extras for {label}. Pass them: "
                 f"sync {flag} --extra dev --extra notebooks --extra plotly")
    if not path.is_dir():
        sys.exit(f"{path.relative_to(ROOT).as_posix()}/ is not on disk: restore it first "
                 "(/project-workspace:add-analysis).")
    if extras != owner.get("extras"):
        owner["extras"] = extras
        write_state(state)
    uv_sync(path, extras)
    return 0


# ---------------------------------------------------------------------------
# adopt, add-member, restore: members that are not made by add-document / add-analysis
# ---------------------------------------------------------------------------

# analysis-template's figure/table package, in either layout it has shipped with. Its
# presence beside a pyproject.toml is what makes a checkout an analysis repo.
ANALYSIS_PACKAGES = ("src/doc_analysis", "doc_analysis")


def checkouts(directory):
    """The immediate subdirectories of `directory` that are git checkouts -- a `.git` folder,
    or the `.git` file of a linked worktree -- in name order. Hidden ones are skipped:
    .claude, .setup, .venv and the like belong to the workspace or a tool, never a member."""
    if not directory.is_dir():
        return []
    return sorted(d for d in directory.iterdir()
                  if d.is_dir() and not d.name.startswith(".") and (d / ".git").exists())


def infer_kind(checkout):
    """`document`, `analysis` or `code`, from what the checkout holds -- never its name: a
    folder called `<doc>-analysis` may hold anything (ADR 0002: content decides). A
    layout.toml, a Sections/ folder or a root-level .tex file is a document repo
    (writing-template's shape, or an Overleaf project's); analysis-template's doc_analysis
    package beside a pyproject.toml is an analysis repo; anything else is code."""
    if ((checkout / "layout.toml").is_file() or (checkout / "Sections").is_dir()
            or any(p.is_file() for p in checkout.glob("*.tex"))):
        return "document"
    if (checkout / "pyproject.toml").is_file() and any(
            (checkout / p).is_dir() for p in ANALYSIS_PACKAGES):
        return "analysis"
    return "code"


def adopted_members(kinds):
    """The members a folder of clones implies, and notes on what they leave out. Each
    top-level checkout is a member, its `repo` from its origin; a document's nested analysis
    repo follows it when its layout.toml names one, exactly as `migrate` records it. A
    root-level analysis repo feeds no document (`documents: []`, no-document mode, #41)."""
    members, notes = [], []
    for checkout in checkouts(ROOT):
        remote = origin_url(checkout)
        member = {"dir": checkout.name, "repo": github_repo(remote),
                  "kind": kinds.get(checkout.name) or infer_kind(checkout)}
        if not remote:
            notes.append(f"{checkout.name}/ has no origin: recorded with an empty repo, so "
                         "`restore` cannot bring it back on another machine")
        if member["kind"] == "document":
            member["name"] = checkout.name
        elif member["kind"] == "analysis":
            member["documents"] = []
        members.append(member)
        if member["kind"] != "document":
            continue
        nested = nested_analysis_member(member)
        if nested:
            members.append(nested)
        for inner in checkouts(checkout):
            if not nested or inner != ROOT / nested["dir"]:
                notes.append(f"{checkout.name}/{inner.name}/ is a checkout its layout.toml does "
                             "not name: not recorded. If it is the document's analysis repo, "
                             f"nest it in place with `add-analysis --document {checkout.name} "
                             f"--dir {inner.name}`")
    return members, notes


def side_by_side(state):
    """(document member, analysis member) when the workspace has the schema-1 shape without
    its workspace.toml (#33): one top-level document, and a top-level analysis repo beside it
    that a root pyproject.toml makes a uv workspace member. Else None. Only then is the
    analysis repo offered the nesting migration: a root-level analysis repo with no root
    pyproject naming it is no-document mode, and moving it would be wrong."""
    path = ROOT / "pyproject.toml"
    if not path.is_file():
        return None
    try:
        root = tomllib.loads(path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError:
        return None
    patterns = [str(m).removeprefix("./").strip("/") for m in
                root.get("tool", {}).get("uv", {}).get("workspace", {}).get("members", [])]
    docs = [m for m in documents(state) if "/" not in m["dir"]]
    analyses = [m for m in state["members"] if m.get("kind") == "analysis"
                and any(fnmatch.fnmatchcase(m.get("dir", ""), p) for p in patterns)]
    return (docs[0], analyses[0]) if len(docs) == 1 and len(analyses) == 1 else None


def parse_kinds(values):
    """--kind DIR=KIND overrides, as a dict. An unknown kind stops the step rather than
    writing a member with a kind no reader understands."""
    kinds = {}
    for value in values or []:
        directory, _, kind = value.partition("=")
        if kind not in MEMBER_KINDS or not directory:
            sys.exit(f"--kind {value!r}: give DIR=KIND, KIND one of {', '.join(MEMBER_KINDS)}")
        kinds[directory.strip("/")] = kind
    return kinds


def cmd_adopt(args):
    """Make a folder of clones with no manifest a workspace: one member per checkout found,
    printed for review, and written only with --yes. It is `init` plus inferred members, so
    a re-run on an adopted root refuses rather than re-inferring over what the user fixed."""
    state = load_state()
    if needs_migrate(state):
        sys.exit(MIGRATE_FIRST)
    if "members" in state:
        sys.exit(f"{WORKSPACE_FILE.as_posix()} already lists {len(state['members'])} member(s): "
                 "`adopt` is for a folder with no manifest. Add to it with `add-member`, "
                 "`add-document` or `add-analysis`.")
    if state and state.get("schema", SCHEMA) != SCHEMA:
        sys.exit(f"{STATE_FILE} has schema {state.get('schema')!r}; this plugin writes "
                 f"{SCHEMA}. Update the plugin, or fix the file by hand.")
    kinds = parse_kinds(args.kind)
    found = {c.name for c in checkouts(ROOT)}
    unknown = sorted(set(kinds) - found)
    if unknown:
        sys.exit(f"--kind names {', '.join(unknown)}, which is not a checkout here. "
                 f"Checkouts: {', '.join(sorted(found)) or 'none'}")
    members, notes = adopted_members(kinds)
    if not members:
        sys.exit(f"No git checkouts in {ROOT}: nothing to adopt. A new workspace starts with "
                 "`init`.")
    # A setup-connectors workspace.json is merged into, as `init` does.
    state = {**state, "schema": state.get("schema", SCHEMA),
             "name": state.get("name") or args.name or ROOT.name, "members": members}
    # Only the root's own origin: untracked, git would answer for an enclosing repo.
    origin = github_repo(origin_url(ROOT)) if tracked() else ""
    if REPO_NAME.fullmatch(origin) and not state.get("repo"):
        state["repo"] = origin

    say(f"Adopting {ROOT} ({len(found)} checkout(s)):")
    for m in members:
        feeds = ""
        if m["kind"] == "analysis":
            feeds = (f"  feeds {', '.join(d + '/' for d in m['documents'])}" if m["documents"]
                     else "  feeds no document")
        say(f"  - {m['dir']}/  {m['kind']}  {m['repo'] or '(no origin)'}{feeds}")
    for note in notes:
        say(f"  note  {note}")
    show_state_text(state)
    pair = side_by_side(state)
    org = None if state.get("repo") else org_workspace_repo(state)
    if not args.yes:
        say("\nNothing written. Check every member above -- a wrong kind is corrected with "
            "--kind DIR=KIND -- then re-run with --yes.")
    else:
        write_state(state)
        refresh_claude_md(state)
        write_document_block(state)
        say(f"\nAdopted: {len(members)} member(s) in {WORKSPACE_FILE.as_posix()}. "
            "Nothing was cloned, moved or committed.")
    if pair:
        doc, analysis = pair
        say(f"\n{analysis['dir']}/ sits beside {doc['dir']}/ and the root pyproject.toml makes "
            "it a uv member: the side-by-side shape of a workspace from before 2026-10-12. "
            f"The nesting migration moves it inside {doc['dir']}/ with its own venv -- see the "
            "plan with `--dry-run migrate`. Nothing at the root has been touched.")
    if org:
        say(f"\nAn org root: offer {org} as its GitHub repo (`track --repo {org}`).")
    return 0


def cmd_add_member(args):
    """Clone a code repo into the workspace and record it as a `code` member. Documents and
    analysis repos have their own steps, which do more than clone (add-document,
    add-analysis); this one only clones."""
    state = read_state()
    repo = github_repo(args.repo)
    directory = args.dir
    for member in state["members"]:
        if member.get("repo") and github_repo(member["repo"]).lower() == repo.lower():
            sys.exit(f"{repo} is already a member, in {member.get('dir')}/; refusing to add it "
                     "twice.")
        if member.get("dir") == directory:
            sys.exit(f"{directory}/ is already the {member.get('kind')} member "
                     f"{member.get('repo')}; refusing to replace it. Pick another --dir.")
    target = ROOT / directory
    # An existing checkout is recorded as it is -- but only if it is the repo asked for, or
    # the member would name one repo and the folder hold another.
    if (target / ".git").exists():
        have = github_repo(origin_url(target))
        if have.lower() != repo.lower():
            sys.exit(f"{directory}/ is already a checkout of {have or '(no origin)'}, not "
                     f"{repo}. Move it aside, or pick another --dir.")
    clone(repo, directory)
    state["members"].append({"dir": directory, "repo": repo, "kind": "code"})
    write_state(state)
    write_document_block(state)
    say(f"\nCode repo {repo} ready at {directory}/. Nothing has been committed.")
    return 0


def cmd_restore(args):
    """Clone every member missing on disk, as on a fresh clone of the workspace root; a
    member already there is left untouched. Parents first, so a document is there before
    the analysis repo nested in it, which goes through that document's own setup-nested.sh
    (add-analysis's restore): nesting is never reimplemented here."""
    state = read_state()
    members = sorted(state["members"], key=lambda m: m.get("dir", "").count("/"))
    problems, restored, nested = [], 0, []
    for member in members:
        directory = member.get("dir", "").strip("/")
        if not directory:
            problems.append(f"a member has no dir: {member!r}")
            continue
        target = ROOT / directory
        if (target / ".git").exists():
            say(f"  present  {directory}/")
            continue
        if target.exists() and any(target.iterdir()):
            problems.append(f"{directory}/ exists and is not a checkout; move it aside")
            continue
        host = host_document(state, directory)
        if member.get("kind") == "analysis" and host:
            nested.append((member, host))
            continue
        if not member.get("repo"):
            problems.append(f"{directory}/ records no repo: clone it by hand")
            continue
        if member.get("kind") == "analysis":
            # A workspace analysis has no setup-nested.sh to build its venv: cloned and
            # synced here, with its recorded extras, as add-analysis --workspace restores it.
            restore_workspace_checkout(member)
        else:
            clone(member["repo"], directory)
        restored += 1
    for member, host in nested:
        # After the clones above: layout.toml, which says where the analysis lives and
        # where from, arrives with the document repo.
        if DRY_RUN and not (ROOT / host["dir"]).is_dir():
            say(f"  then restore {member['dir']}/ through {host['dir']}/setup-nested.sh "
                f"(add-analysis --document {doc_name(host)})")
            restored += 1
            continue
        analysis = analysis_dir_of(ROOT / host["dir"]) if (ROOT / host["dir"]).is_dir() else None
        if f"{host['dir'].strip('/')}/{analysis}" != member["dir"].strip("/"):
            problems.append(f"{member['dir']}/: {host['dir']}/layout.toml does not name it, so "
                            "setup-nested.sh cannot restore it; nest it with add-analysis")
            continue
        backend = "matplotlib" if "matplotlib" in host.get("extras", []) else "plotly"
        cmd_add_analysis(argparse.Namespace(
            document=doc_name(host), source=None, dir=None, owner=None, repo_name=None,
            public=False, backend=backend, python=None, distribution=None, author=None))
        restored += 1
    say(f"\n{'Would restore' if DRY_RUN else 'Restored'} {restored} member(s)." if restored
        else "\nNothing was missing.")
    if problems:
        say("Not restored:\n" + "\n".join(f"  - {p}" for p in problems))
        return 1
    return 0


# ---------------------------------------------------------------------------
# migrate: workspace.toml -> .claude/workspace.json
#
#   schema 2  several documents, each hosting its analysis   converted; nothing on disk moves
#   schema 1  one document, side-by-side repos, a root venv  nested first, then converted
# ---------------------------------------------------------------------------

# What schema 1 kept at the root and schema 2 does not. Backed up to .setup/migrate-backup/
# before deletion, never just deleted: either may hold the user's own edits.
LEGACY_ROOT_FILES = ("pyproject.toml", "uv.lock", ".python-version")
# workspace.toml's top-level keys that become workspace.json's. Any other is reported as not
# carried over -- it is in the backup -- since no other key of workspace.json is ours to write.
TOML_KEYS = ("schema", "name", "document")


def convert_state(toml_documents, name, existing):
    """workspace.json's state for documents as workspace.toml lists them: each a `document`
    member keeping every key it had (extras, and any this plugin never wrote), followed by
    an `analysis` member for the analysis repo it hosts, if layout.toml says it hosts one.
    `existing` is a workspace.json made before the conversion; its other keys are kept."""
    members = []
    for doc in toml_documents:
        member = {"dir": doc["dir"], "repo": doc.get("repo", ""), "kind": "document",
                  "name": doc.get("name") or doc["dir"]}
        member.update({k: v for k, v in doc.items() if k not in member})
        members.append(member)
        analysis = nested_analysis_member(member)
        if analysis:
            members.append(analysis)
    return {**existing, "schema": existing.get("schema", SCHEMA),
            "name": existing.get("name") or name, "members": members}


def show_state_text(state):
    """The workspace.json `migrate` will write, in full, for the dry run to be reviewed."""
    raw, text = state_text(state)
    say(f"\n{WORKSPACE_FILE.as_posix()} will read"
        + (" (only schema, name and members change):" if raw else ":"))
    for line in text.rstrip("\n").splitlines():
        say(f"    {line}")


def cmd_migrate(args):
    legacy = load_legacy()
    existing = load_state()
    if not legacy:
        if not existing:
            sys.exit(f"No {LEGACY_FILE}: nothing to migrate. Use `init`, or `adopt` for a "
                     "folder of clones.")
        if "members" in existing:
            pair = side_by_side(read_state())
            if pair:
                return migrate_adopted(read_state(), *pair)
        say(f"{WORKSPACE_FILE.as_posix()} is the manifest already; nothing to migrate.")
        leftovers = [n for n in (*LEGACY_ROOT_FILES, ".venv") if (ROOT / n).exists()]
        if leftovers:
            say(f"Left at the root: {', '.join(leftovers)}. A schema-1 migrate that stopped "
                "part-way leaves these; once `add-analysis` and `sync` have run for the "
                "document, and nothing else uses them, back them up and delete them.")
        return 0
    if existing.get("members"):
        sys.exit(f"Both {LEGACY_FILE} and {WORKSPACE_FILE.as_posix()} list members; refusing "
                 f"to merge them. Compare the two, then delete {LEGACY_FILE} by hand.")
    if existing and existing.get("schema", SCHEMA) != SCHEMA:
        sys.exit(f"{STATE_FILE} has schema {existing.get('schema')!r}; this plugin writes "
                 f"{SCHEMA}. Update the plugin, or fix the file by hand.")
    if is_legacy(legacy):
        return migrate_schema_1(legacy["workspace"], existing)
    if legacy.get("schema") != TOML_SCHEMA:
        sys.exit(f"{LEGACY_FILE} has schema = {legacy.get('schema')!r}; `migrate` converts "
                 f"schema 1 and {TOML_SCHEMA}. Fix the file by hand.")
    return migrate_schema_2(legacy, existing)


def migrate_schema_2(legacy, existing):
    """Convert a schema-2 workspace.toml into workspace.json, and remove it. Nothing on
    disk moves and nothing at the root but the two manifests is touched: schema 2 has no
    Python at the root, so a pyproject.toml there is something else's (#34)."""
    docs = legacy.get("document", [])
    stops = [f"a [[document]] has no dir: {doc!r}" for doc in docs if not doc.get("dir")]
    say(f"Converting {LEGACY_FILE} (schema {TOML_SCHEMA}, {len(docs)} document(s)) into "
        f"{WORKSPACE_FILE.as_posix()}:")
    if stops:
        sys.exit("\nCannot migrate:\n" + "\n".join(f"  - {s}" for s in stops))
    state = convert_state(docs, legacy.get("name") or ROOT.name, existing)
    analyses = [m for m in state["members"] if m["kind"] == "analysis"]
    plan = [f"write {WORKSPACE_FILE.as_posix()}: {len(docs)} document member(s), "
            f"{len(analyses)} analysis member(s)"
            + (f", keeping its {', '.join(k for k in existing if k not in OWNED_KEYS)}"
               if any(k not in OWNED_KEYS for k in existing) else "")]
    plan += [f"record {m['dir']}/ as an analysis member feeding {m['documents'][0]}/ "
             f"(from its layout.toml)" for m in analyses]
    plan += [f"{doc['dir']}/ is not on disk: an analysis repo nested in it is not recorded "
             "until `add-analysis` restores it" for doc in docs if not (ROOT / doc["dir"]).is_dir()]
    plan += [f"not carried over: {LEGACY_FILE}'s `{key}` (it stays in the backup)"
             for key in legacy if key not in TOML_KEYS]
    plan.append(f"back up {LEGACY_FILE} (-> .setup/migrate-backup/), then remove it")
    plan.append("refresh CLAUDE.md's documents table")
    claude_md = ROOT / "CLAUDE.md"
    if claude_md.is_file() and LEGACY_FILE in claude_md.read_text(encoding="utf-8"):
        plan.append(f"CLAUDE.md still names {LEGACY_FILE} outside that table: the text is "
                    "yours, so it is left; update it by hand")
    if tracked():
        plan.append("refresh the .gitignore members block")
    for line in plan:
        say(f"  - {line}")
    show_state_text(state)
    if DRY_RUN:
        return 0

    # workspace.json first: a failure before the removal leaves the TOML, and a re-run.
    backup_file(LEGACY_STATE_FILE, SETUP_DIR / "migrate-backup")
    write_state(state)
    remove_file(LEGACY_STATE_FILE)
    refresh_claude_md(state)
    write_document_block(state)
    say(f"\nMigrated. {LEGACY_FILE} is backed up in .setup/migrate-backup/; delete it once "
        "you have checked the members above."
        + (f"\nCommit at the root: {WORKSPACE_FILE.as_posix()}, the removal of {LEGACY_FILE}, "
           "CLAUDE.md and .gitignore." if tracked() else ""))
    return 0


def root_python_dependents(writing, analysis):
    """Why the root pyproject.toml is load-bearing beyond the analysis repo, if it is: other
    uv workspace members, sources from outside, or extras the analysis repo does not declare.
    Deleting such a root broke a workspace whose other members lived in a sibling checkout,
    with root-only extras and git sources kept there to lock offline (#34)."""
    path = ROOT / "pyproject.toml"
    if not path.is_file():
        return []
    try:
        root = tomllib.loads(path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        return [f"it is not valid TOML ({exc}), so what depends on it cannot be checked"]
    uv = root.get("tool", {}).get("uv", {})
    own = {analysis.strip("/")} if analysis else set()
    norm = lambda m: str(m).removeprefix("./").strip("/")
    reasons = []
    others = [m for m in uv.get("workspace", {}).get("members", []) if norm(m) not in own]
    if others:
        reasons.append(f"its [tool.uv.workspace] members include {', '.join(others)}")
    outside = [n for n, src in uv.get("sources", {}).items()
               if not (isinstance(src, dict) and src.get("workspace"))]
    if outside:
        reasons.append(f"its [tool.uv.sources] take {', '.join(outside)} from outside the workspace")
    declared = set()
    # Beside the document repo, or inside it already when a stopped migrate is re-run.
    for where in ([ROOT / analysis, ROOT / (writing or "") / analysis] if analysis else []):
        if (where / "pyproject.toml").is_file():
            declared = set(tomllib.loads((where / "pyproject.toml").read_text(encoding="utf-8"))
                           .get("project", {}).get("optional-dependencies", {}))
            break
    root_only = sorted(set(root.get("project", {}).get("optional-dependencies", {})) - declared)
    if root_only:
        reasons.append(f"it declares extras the analysis repo does not: {', '.join(root_only)}")
    return reasons


def linked_worktrees(repo):
    """The linked worktrees of the checkout at `repo`, as absolute paths; the first entry of
    `git worktree list` is the main worktree itself. Read before a move: afterwards the
    links are what is broken."""
    result = quiet(["git", "worktree", "list", "--porcelain"], cwd=repo)
    if result.returncode != 0:
        return []
    paths = [Path(line.removeprefix("worktree ")) for line in result.stdout.splitlines()
             if line.startswith("worktree ")]
    return paths[1:]


def repair_worktrees(linked, old, new):
    """`git worktree repair` from the moved checkout, for every linked worktree it had: each
    one's .git file, and the checkout's record of it, still name the old absolute path, so
    every one of them is broken until repaired (#35). One inside the moved tree is repaired
    at its new path; one outside it did not move, and is repaired where it is."""
    if not linked:
        return
    paths = [new / p.relative_to(old) if p == old or old in p.parents else p for p in linked]
    result = run(["git", "worktree", "repair", *paths], cwd=new, check=False)
    if result.returncode != 0:
        say(f"  git worktree repair failed ({result.returncode}). Run it by hand in "
            f"{new.relative_to(ROOT).as_posix()}/: git worktree repair "
            + " ".join(p.as_posix() for p in paths))


def migrate_adopted(state, doc, analysis):
    """The schema-1 nesting migration for an adopted folder with that shape but no
    workspace.toml (#33): the same steps, from the members `adopt` wrote instead of a
    [workspace] table. Its stops are the same too -- a load-bearing root pyproject.toml
    stops it, untouched (#34)."""
    extras = doc.get("extras", [])
    legacy = {"name": state.get("name"), "layout": "full", "writing_dir": doc["dir"],
              "writing_repo": doc.get("repo", ""), "analysis_dir": analysis["dir"],
              "extras": extras,
              "backend": "matplotlib" if "matplotlib" in extras else "plotly"}
    return migrate_schema_1(legacy, state, adopted=True)


def repoint_analysis(analysis, writing):
    """An adopted analysis member, once moved: its dir is now inside the document, and it
    feeds that document. Edited in place, so any other key on it survives."""
    state = read_state()
    member = next((m for m in state["members"] if m.get("dir") == analysis), None)
    if member is None:
        return
    member["dir"] = f"{writing}/{analysis}"
    fed = member.get("documents") if isinstance(member.get("documents"), list) else []
    member["documents"] = list(dict.fromkeys([*fed, writing]))
    write_state(state)


def migrate_plan(legacy, adopted=False):
    """Everything a schema-1 `migrate` will do, as a list of lines, and the stops that
    prevent it. `adopted`: the shape without a workspace.toml, its members already in
    workspace.json."""
    layout = legacy.get("layout") or ("full" if "analysis_dir" in legacy else "writing-only")
    writing = legacy.get("writing_dir")
    stops, plan = [], []
    if not writing or not (ROOT / writing / ".git").exists():
        stops.append(f"the document repo {writing or '(writing_dir unset)'}/ is not a checkout here")
    analysis = legacy.get("analysis_dir") if layout == "full" else None
    if analysis:
        source = ROOT / analysis
        target = ROOT / writing / analysis
        if not (source / ".git").exists():
            if (target / ".git").exists():
                plan.append(f"{analysis}/ is already inside {writing}/; not moved again")
            else:
                stops.append(f"the analysis repo {analysis}/ is not a checkout here")
        else:
            if target.exists():
                stops.append(f"{writing}/{analysis} already exists; cannot move {analysis}/ there")
            if not origin_url(source):
                stops.append(f"{analysis}/ has no origin remote; nested_remote needs one")
            plan.append(f"move {analysis}/ -> {writing}/{analysis}/  (close Jupyter, IDEs and "
                        "terminals inside it first: Windows will not move an open directory)")
            linked = linked_worktrees(source)
            if linked:
                plan.append(f"then repair its {len(linked)} linked git worktree(s) with "
                            "`git worktree repair`: the move leaves them pointing at the old path")
        nested = setup_nested_state(ROOT / writing) if writing else "current"
        if nested != "current":
            plan.append(f"{'update the outdated' if nested == 'outdated' else 'add'} "
                        f"{writing}/setup-nested.sh from {WRITING_TEMPLATE} first (commit it "
                        "there): only a current one can record a checkout in place")
        plan.append(f"run {writing}/setup-nested.sh --dir {analysis}: gitignore it, write "
                    f"layout.toml, build its own .venv")
        if adopted:
            backend = legacy.get("backend", "plotly")
            plan.append(f"uv sync there with the extras {['dev', 'notebooks', backend]} "
                        "(nothing records which the root venv had: add any other with "
                        "`sync --extra`)")
        else:
            plan.append(f"uv sync there with the extras {legacy.get('extras', [])}")
    dependents = root_python_dependents(writing, analysis)
    if dependents:
        stops.append("the root pyproject.toml is load-bearing beyond the analysis repo -- "
                     + "; ".join(dependents) + " -- and migrate would delete it. Nest the "
                     "analysis repo by hand instead: move it, run the document repo's "
                     f"setup-nested.sh --dir {analysis or '[dir]'}, and repoint the root's "
                     "member path")
    for name in LEGACY_ROOT_FILES:
        if (ROOT / name).exists():
            plan.append(f"back up and remove {name}  (-> .setup/migrate-backup/)")
    if (ROOT / ".venv").exists():
        plan.append("delete the root .venv")
    if (ROOT / ".env").exists():
        plan.append("keep the root .env; doc-publish settings in it move per document "
                    "(/project-workspace:setup-doc-publish)")
    if adopted:
        plan.append(f"re-point the analysis member in {WORKSPACE_FILE.as_posix()} to "
                    f"{writing}/{analysis}/, feeding {writing}/")
    else:
        plan.append(f"write {WORKSPACE_FILE.as_posix()} listing the document"
                    + (" and its analysis repo" if analysis else "")
                    + f"; back up and remove {LEGACY_FILE}")
    plan.append("back up CLAUDE.md and write the plugin's workspace text in its place")
    if tracked():
        plan.append("rewrite the .gitignore member block as a documents block")
    return layout, plan, stops


def migrate_schema_1(legacy, existing, adopted=False):
    layout, plan, stops = migrate_plan(legacy, adopted)
    say(f"Migrating the {layout} workspace {legacy.get('name')!r}:")
    for line in plan:
        say(f"  - {line}")
    if stops:
        sys.exit("\nCannot migrate:\n" + "\n".join(f"  - {s}" for s in stops))
    if DRY_RUN:
        return 0

    writing = legacy["writing_dir"]
    document = ROOT / writing
    backup = SETUP_DIR / "migrate-backup"
    # The root pin becomes the analysis repo's. A re-run after a stop finds it backed up.
    python = None
    for pin in (ROOT / ".python-version", backup / ".python-version"):
        if pin.exists():
            python = pin.read_text(encoding="utf-8").strip() or None
            break

    # A document repo's setup-nested.sh from before in-place --dir would refuse the moved
    # checkout after everything below had changed: fetched now, while a failure costs nothing,
    # and installed before the move.
    if layout == "full" and legacy.get("analysis_dir"):
        install_setup_nested(document, fetch_setup_nested(document))

    # Replaced, not merged: the old text describes the side-by-side layout. Out of the way
    # first, so every step below that refreshes CLAUDE.md writes the new one.
    claude_md = ROOT / "CLAUDE.md"
    if claude_md.exists():
        backup_file(claude_md, backup)
        claude_md.unlink()

    doc = {"name": legacy.get("name") or writing, "dir": writing,
           "repo": legacy.get("writing_repo", "")}
    analysis = legacy.get("analysis_dir") if layout == "full" else None
    if analysis:
        doc["extras"] = legacy.get("extras", [])
        # The root venv goes first: it is what an IDE or kernel most often holds open.
        remove_tree(ROOT / ".venv")
        source = ROOT / analysis
        if (source / ".git").exists():
            linked = linked_worktrees(source)
            say(f"  move  {analysis}/ -> {writing}/{analysis}/")
            try:
                shutil.move(str(source), str(document / analysis))
            except OSError as exc:
                sys.exit(f"Could not move {analysis}/ ({exc}). Close whatever has it open, "
                         "then re-run `migrate`: nothing else has changed yet.")
            repair_worktrees(linked, source, document / analysis)
        if adopted:
            # At once: a member naming a directory that has just moved would leave a re-run
            # nothing to recognise the shape by, and `restore` cloning a second copy.
            repoint_analysis(analysis, writing)
        # Before any uv runs in the analysis repo: uv looks upward for a workspace root, and
        # would find the old one here and sync into it.
        remove_legacy_root(backup)
        # add-analysis reads workspace.json, so it is written -- and workspace.toml retired --
        # first; add-analysis then records the analysis member itself.
        if not adopted:
            convert_legacy_manifest(doc, legacy, existing, backup)
        cmd_add_analysis(argparse.Namespace(
            document=None, source=None, dir=analysis, owner=None, repo_name=None, public=False,
            backend=legacy.get("backend", "plotly"), python=python, distribution=None,
            author=None))
        cmd_sync(argparse.Namespace(document=writing, analysis=None, extra=None))
    else:
        convert_legacy_manifest(doc, legacy, existing, backup)

    state = read_state()
    remove_legacy_root(backup)
    refresh_claude_md(state)
    write_document_block(state)
    say(f"\nMigrated. Backups are in .setup/migrate-backup/: merge anything of yours from the "
        f"old CLAUDE.md into the new one, then delete them."
        + (f"\nCommit at the root: {WORKSPACE_FILE.as_posix()}, CLAUDE.md, .gitignore, and the "
           f"removals{'' if adopted else f' ({LEGACY_FILE} among them)'}." if tracked() else ""))
    return 0


def convert_legacy_manifest(doc, legacy, existing, backup):
    """Schema 1's one document into workspace.json; workspace.toml backed up, then removed."""
    backup_file(LEGACY_STATE_FILE, backup)
    write_state(convert_state([doc], legacy.get("name") or ROOT.name, existing))
    remove_file(LEGACY_STATE_FILE)


def remove_file(path):
    if path.exists():
        say(f"  remove {path.relative_to(ROOT).as_posix()}")
        if not DRY_RUN:
            path.unlink()


def remove_legacy_root(backup):
    """Back up and remove the root pyproject.toml, uv.lock and .python-version, and delete
    the root .venv: schema 2 has no Python at the root."""
    for name in LEGACY_ROOT_FILES:
        if (ROOT / name).exists():
            backup_file(ROOT / name, backup)
            say(f"  remove {name}")
            (ROOT / name).unlink()
    remove_tree(ROOT / ".venv")


def backup_file(path, backup):
    say(f"  back up {path.relative_to(ROOT)} -> {backup.relative_to(ROOT)}/")
    if not DRY_RUN:
        backup.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, backup / path.name)


def remove_tree(path):
    if path.exists():
        say(f"  delete {path.relative_to(ROOT)}/")
        if not DRY_RUN:
            shutil.rmtree(path)


# ---------------------------------------------------------------------------

def main(argv=None):
    global DRY_RUN
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dry-run", action="store_true", help="print what would run; change nothing")
    ap.add_argument("--root", help="the workspace root (default: the nearest directory holding "
                    ".claude/workspace.json or an unmigrated workspace.toml, else the current "
                    "one; init and adopt refuse that last guess if it is not $CLAUDE_PROJECT_DIR)")
    sub = ap.add_subparsers(dest="step", required=True)

    p = sub.add_parser("check")
    p.add_argument("--analysis", action="store_true",
                   help="also what add-analysis needs: sh, and the analysis template")

    p = sub.add_parser("init")
    p.add_argument("--name", help="the workspace's name (default: this folder's)")

    p = sub.add_parser("track")
    p.add_argument("--repo", help="OWNER/NAME to create on GitHub as this workspace's origin")
    p.add_argument("--visibility", choices=("private", "public"), default="private")

    p = sub.add_parser("add-document")
    p.add_argument("--mode", choices=("adapt", "import", "fresh"), required=True)
    p.add_argument("--repo", required=True)
    p.add_argument("--dir", type=checked_name, help="default: the repo's name")
    p.add_argument("--name", type=checked_name, help="default: the directory's name")
    p.add_argument("--title")
    p.add_argument("--author")
    p.add_argument("--source", help="import mode: OWNER/NAME, a local folder or .tex file, or a "
                        "document file (.docx, .odt, .md, ...) to convert with pandoc")
    p.add_argument("--visibility", choices=("private", "public"), default="private")

    p = sub.add_parser("add-analysis")
    p.add_argument("--workspace", action="store_true",
                   help="a workspace analysis: a member in its own right, nested in no document")
    p.add_argument("--document", help="name or directory (default: see `document`)")
    p.add_argument("--from", dest="source", help="adopt this repo (anything git clone takes)")
    p.add_argument("--dir", help="inside the document repo (default: [document repo]-analysis); "
                        "with --workspace, relative to the root (default: the repo name)")
    p.add_argument("--owner", help="default: the document repo's owner; with --workspace, "
                        "the workspace repo's")
    p.add_argument("--repo-name", help="the new repo's name (default: [document repo]-analysis; "
                        "with --workspace, required)")
    p.add_argument("--public", action="store_true")
    p.add_argument("--backend", choices=BACKENDS, help="default: plotly")
    p.add_argument("--python", type=checked_python,
                   help=f"written to the analysis repo's .python-version (offer {ANALYSIS_PYTHON}; "
                        "left out, an existing pin is kept)")
    p.add_argument("--distribution", help="the analysis repo's distribution name")
    p.add_argument("--author")

    p = sub.add_parser("document")
    p.add_argument("--document", help="name or directory")
    p.add_argument("--all", action="store_true", help="every document")

    p = sub.add_parser("sync")
    p.add_argument("--document", help="name or directory: its nested analysis only")
    p.add_argument("--analysis", help="a workspace analysis's directory: it only")
    p.add_argument("--extra", action="append", help="an extra to add, and record "
                   "(alone: for the document `document` picks)")

    for step, verb in (("attach-analysis", "add"), ("detach-analysis", "remove")):
        p = sub.add_parser(step)
        p.add_argument("--analysis", required=True, help="the workspace analysis's directory")
        p.add_argument("--document", required=True,
                       help=f"the document directory to {verb} in its `documents`")

    p = sub.add_parser("convert-analysis")
    p.add_argument("--analysis", required=True,
                   help="the nested analysis's dir as recorded, [document dir]/[analysis dir]")
    p.add_argument("--apply", action="store_true",
                   help="convert; without it, only print what would change")

    sub.add_parser("migrate")

    p = sub.add_parser("adopt")
    p.add_argument("--name", help="the workspace's name (default: this folder's)")
    p.add_argument("--kind", action="append", metavar="DIR=KIND",
                   help=f"correct an inferred kind ({', '.join(MEMBER_KINDS)}); repeatable")
    p.add_argument("--yes", action="store_true",
                   help="write the members shown; without it, adopt only proposes them")

    p = sub.add_parser("add-member")
    p.add_argument("--repo", required=True, help="OWNER/NAME, or any URL or path git clone takes")
    p.add_argument("--dir", type=checked_name, help="default: the repo's name")

    sub.add_parser("restore")

    args = ap.parse_args(argv)
    DRY_RUN = args.dry_run
    if args.root:
        set_root(args.root)
    elif args.step in CREATING_STEPS:
        refused = creation_guard(args.step)
        if refused:
            sys.exit(refused)
    if args.step == "add-member" and not args.dir:
        try:
            args.dir = checked_name(args.repo.rstrip("/").split("/")[-1].removesuffix(".git"))
        except argparse.ArgumentTypeError as exc:
            ap.error(f"--dir: {exc}")
    if args.step == "add-document":
        if args.mode != "adapt" and not (args.title and args.author):
            ap.error("--title and --author are required unless --mode adapt")
        if not REPO_NAME.fullmatch(args.repo):
            ap.error(f"--repo {args.repo!r}: give OWNER/NAME")
        if not args.dir:
            try:
                args.dir = checked_name(args.repo.split("/")[-1])
            except argparse.ArgumentTypeError as exc:
                ap.error(f"--dir: {exc}")

    return {"check": cmd_check, "init": cmd_init, "track": cmd_track,
            "add-document": cmd_add_document, "add-analysis": cmd_add_analysis,
            "attach-analysis": cmd_attach_analysis, "detach-analysis": cmd_attach_analysis,
            "convert-analysis": cmd_convert_analysis,
            "document": cmd_document, "sync": cmd_sync, "migrate": cmd_migrate,
            "adopt": cmd_adopt, "add-member": cmd_add_member,
            "restore": cmd_restore}[args.step](args)


if __name__ == "__main__":
    sys.exit(main())
