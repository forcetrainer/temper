#!/usr/bin/env python3
"""temper setup: scaffold or adopt a repo, then probe the environment (harness HA4).

Usage:
  temper_setup.py plan  [--repo DIR] [--harness H] [--dist DIR] [--catalog F]
  temper_setup.py apply [--repo DIR] [--harness H] [--dist DIR] [--catalog F]
  temper_setup.py check [--repo DIR] [--harness H]

  plan    print exactly what `apply` will add; change nothing.
  apply   add it, then run `check`. Adoption commits, so apply refuses on the
          default branch: switch to a new branch first.
  check   run every probe (HA5) plus python3 and the test command; for each
          failure print the cause (sandbox, network or auth) and the narrowest
          fix for this harness and where it goes. Never applies a fix (X3).
          Exits 1 if any probe failed.

Modes (DM1, DM9):
  scaffold  no docs/forge/: create docs/temper/ (specs/index.md, GLOSSARY.md,
            plans/, constraints.md, security.md), temper.toml, and the
            `.temper/` ignore rule (on Claude Code also `.claude/worktrees/`,
            where run checkouts live, flow FL1.5). Nothing is committed.
  adopt     docs/forge/ exists: keep it as docs_root and add only: index,
            glossary, security file, temper.toml, the ignore rule, and an
            `**Owns:**` header plus `legacy: true` under each existing spec's
            title. Nothing is moved, rewritten or deleted. One commit. Refused
            while a forge run is in progress (.forge/runs/*/run.json whose
            status is not final) or while the working tree is not clean.
  Existing files are never overwritten.

On Claude Code, `check` (and `apply`) also print the run-checkout note (HA4.6):
the check itself runs only when a run starts, and needs no sandbox setting: run
records are kept in `temper-records/` in the git common dir, which a run checkout can
write (records RC2.1).

Config (`temper.toml`, repo root, committed): docs_root, test_command, ci.
Per-tier model overrides live there too ([models.<harness>.<tier>]).

Codex (HA1.4): agents and rules are not plugin components. For --harness codex,
`apply` installs dist/codex/agents/*.toml into <repo>/.codex/agents/ (filling
`model` and `model_reasoning_effort` from temper_models for the file's
`# temper-tier:` line) and dist/codex/rules/*.rules into <repo>/.codex/rules/.

Python 3 standard library only.
"""

import argparse
import glob
import json
import os
import re
import shutil
import subprocess
import sys

try:
    import tomllib
except ImportError:  # Python < 3.11 (X2: name the fix)
    sys.stderr.write("setup: this Python (%d.%d) has no tomllib; temper setup needs Python 3.11 or newer. "
                     "Install Python 3.11+ and re-run setup with it (for example `python3.11 %s ...`)\n"
                     % (sys.version_info[0], sys.version_info[1], os.path.basename(__file__)))
    sys.exit(2)

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import temper_memory  # noqa: E402
import temper_models  # noqa: E402
import temper_preflight  # noqa: E402
import temper_run  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HARNESSES = ("claude-code", "codex")
FORGE_FINAL = ("passed", "escalated", "escalated-final-review", "escalated-doc-sync",
               "contract-error")
TIER_RE = re.compile(r"^#\s*temper-tier:\s*(\S+)\s*$", re.M)
LEGACY_RE = re.compile(r"(?:^|[.;|]|\*\*)\s*(?:\*\*Legacy:\*\*|legacy:)\s*true\b", re.I | re.M)


class SetupError(Exception):
    pass


SECURITY_SEED = """# Security

Read from the base branch, so a change cannot relax its own rules. Edit or accept this seed.

## Sensitive paths

A change touching these triggers the security pass and is flagged on the PR.

- `**/auth/**`, `**/session*/**`
- `**/api/**`, `**/routes/**`, `**/handlers/**`
- `**/templates/**`, `**/*.html`, `**/logging/**`
- `**/secrets/**`, `**/crypto/**`, `.env.example`
- `**/payments/**`, `**/billing/**`
- `.github/**`, `.gitlab-ci.yml`, `AGENTS.md`, `CLAUDE.md`, `.codex/**`
- `package.json`, `package-lock.json`, `pyproject.toml`, `requirements*.txt`, `Cargo.toml`, `go.mod`

## Approval classes

Kinds of change flagged at the PR. Never a stop.

- migrations
- CI files
- new dependencies
- permission or auth rules

## Precedents

Confirmed security fixes and "intended" notes for false alarms. Empty for now.
"""

INDEX_SCAFFOLD = """# specs: index

| Spec | Owns (rules) | Owns (paths) |
|---|---|---|

Terms: [GLOSSARY](GLOSSARY.md).
"""

GLOSSARY = "# Glossary\n\nDefine each project term here, once.\n"
# Exactly the format temper_memory reads: a title and no entries (add them with temper_memory.py add).
CONSTRAINTS = "# Constraints\n"


# ---------- detection ----------

def forge_in_progress(repo):
    """Names of .forge/runs/*/run.json files that show a run not yet final.
    An unreadable run.json counts as in progress (safe side)."""
    found = []
    for path in sorted(glob.glob(os.path.join(repo, ".forge", "runs", "*", "run.json"))):
        try:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
            status = data.get("status") if isinstance(data, dict) else None
        except (OSError, ValueError):
            status = None
        if status not in FORGE_FINAL:
            found.append(os.path.relpath(path, repo))
    return found


def detect_test_command(repo):
    def has(*p):
        return os.path.exists(os.path.join(repo, *p))
    pkg = os.path.join(repo, "package.json")
    if os.path.isfile(pkg):
        try:
            with open(pkg, encoding="utf-8") as fh:
                scripts = json.load(fh).get("scripts", {})
            if isinstance(scripts, dict) and scripts.get("test"):
                return "npm test"
        except (OSError, ValueError):
            pass
    if has("Makefile"):
        with open(os.path.join(repo, "Makefile"), encoding="utf-8", errors="replace") as fh:
            if re.search(r"^test\s*:", fh.read(), re.M):
                return "make test"
    if has("Cargo.toml"):
        return "cargo test"
    if has("go.mod"):
        return "go test ./..."
    if has("pytest.ini") or has("pyproject.toml") or has("setup.cfg") or has("tox.ini"):
        return "python3 -m pytest"
    if has("tests") and glob.glob(os.path.join(repo, "tests", "test_*.py")):
        return "python3 -m unittest discover -s tests"
    return ""


def detect_ci(repo):
    found = []
    found += sorted(os.path.relpath(p, repo) for p in
                    glob.glob(os.path.join(repo, ".github", "workflows", "*.y*ml")))
    for p in (".gitlab-ci.yml", ".circleci/config.yml", "azure-pipelines.yml", "Jenkinsfile"):
        if os.path.exists(os.path.join(repo, p)):
            found.append(p)
    return found


def _toml_str(s):
    return json.dumps(s)


def config_text(docs_root, test_command, ci):
    lines = ["# temper config (committed). Edit freely.",
             "docs_root = %s" % _toml_str(docs_root),
             "test_command = %s" % _toml_str(test_command),
             "ci = [%s]" % ", ".join(_toml_str(c) for c in ci), ""]
    return "\n".join(lines)


# ---------- planning ----------

def _git(repo, args):
    r = subprocess.run(["git", *args], cwd=repo, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                       universal_newlines=True)
    return r.returncode, r.stdout, r.stderr


def spec_header_edit(text, name):
    """Return the spec text with an Owns header and `legacy: true` added under
    the title, or None if it already has both. Only inserts lines."""
    lines = text.split("\n")
    # skip a YAML front matter block (forge's grammar allows only system/supersedes)
    i = 0
    if lines and lines[0].strip() == "---":
        try:
            i = next(k for k in range(1, len(lines)) if lines[k].strip() == "---") + 1
        except StopIteration:
            raise SetupError("%s: front matter is not closed; add a closing '---' line, "
                             "then re-run setup" % name)
    while i < len(lines) and not lines[i].startswith("# "):
        if lines[i].startswith("## "):
            break
        i += 1
    if i >= len(lines) or not lines[i].startswith("# "):
        raise SetupError("%s: no '# title' line; add one, then re-run setup" % name)
    head_end = next((k for k in range(i + 1, len(lines)) if lines[k].startswith("## ")), len(lines))
    header = "\n".join(lines[i + 1:head_end])
    add = []
    if "**Owns:**" not in header:
        add.append("**Owns:** legacy forge spec, adopted unchanged. **Paths:** none yet.")
    if not LEGACY_RE.search(header):
        add.append("legacy: true")
    if not add:
        return None
    return "\n".join(lines[:i + 1] + [""] + add + lines[i + 1:])


def codex_install_items(repo, dist, harness, catalog, config):
    """List of (relative dest, content) for the Codex agents and rules."""
    items, notes = [], []
    if harness != "codex":
        return items, notes
    if not os.path.isfile(os.path.join(dist, "plugin.json")):
        raise SetupError("%s is not a generated Codex plugin tree (no plugin.json); run "
                         "python3 build/generate.py, or pass --dist <the dist/codex folder or the "
                         "installed plugin folder>" % dist)
    agents = sorted(glob.glob(os.path.join(dist, "agents", "*.toml")))
    rules = sorted(glob.glob(os.path.join(dist, "rules", "*.rules")))
    if not agents and not rules:
        notes.append("%s has no agents or rules; nothing to install into .codex/" % dist)
    if agents:
        try:
            models = temper_models.resolve("codex", catalog=catalog, config=config)
        except temper_models.ModelError as exc:
            raise SetupError("cannot resolve Codex models: %s" % exc)
        for path in agents:
            with open(path, encoding="utf-8") as fh:
                text = fh.read()
            m = TIER_RE.search(text)
            if not m or m.group(1) not in models:
                raise SetupError("%s: no valid '# temper-tier: <trivial|standard|complex>' line; "
                                 "run python3 build/generate.py to regenerate it" % path)
            pick = models[m.group(1)]
            lines = text.split("\n")
            k = 0
            while k < len(lines) and (lines[k].startswith("#") or not lines[k].strip()):
                k += 1
            lines[k:k] = ['model = %s' % _toml_str(pick["model"]),
                          'model_reasoning_effort = %s' % _toml_str(pick["effort"])]
            out = "\n".join(lines)
            try:
                tomllib.loads(out)
            except tomllib.TOMLDecodeError as exc:
                raise SetupError("%s: not valid TOML after adding model settings (%s); "
                                 "generated agents must not set model themselves, so "
                                 "run python3 build/generate.py" % (path, exc))
            items.append((os.path.join(".codex", "agents", os.path.basename(path)), out))
    for path in rules:
        with open(path, encoding="utf-8") as fh:
            items.append((os.path.join(".codex", "rules", os.path.basename(path)), fh.read()))
    if rules:
        notes.append("Codex reads project rules only when the project is trusted; restart Codex after setup.")
    return items, notes


def default_dist():
    """The Codex plugin tree: dist/codex in this repo, or the plugin root when installed."""
    in_repo = os.path.join(ROOT, "dist", "codex")
    if os.path.isdir(in_repo):
        return in_repo
    return ROOT


def make_plan(repo, harness, dist=None, catalog=None):
    """Return a plan dict: mode, adds (rel -> text), edits (rel -> new text), append_ignore,
    keeps (existing files not touched), test_command, ci, notes. Changes nothing."""
    if harness not in HARNESSES:
        raise SetupError("unknown harness %r; pass --harness claude-code or --harness codex" % harness)
    if not os.path.isdir(os.path.join(repo, ".git")) and _git(repo, ["rev-parse", "--git-dir"])[0] != 0:
        raise SetupError("%s is not a git repository; run `git init` there (or pass --repo)" % repo)
    dist = dist or default_dist()
    forge = os.path.isdir(os.path.join(repo, "docs", "forge"))
    mode = "adopt" if forge else "scaffold"
    docs_root = "docs/forge" if forge else "docs/temper"
    test_command, ci = detect_test_command(repo), detect_ci(repo)
    adds, edits, keeps, notes = {}, {}, [], []
    constraints = None

    specs_dir = os.path.join(repo, docs_root, "specs")

    def want(rel, text):
        if os.path.exists(os.path.join(repo, rel)):
            keeps.append(rel)
        else:
            adds[rel] = text

    if mode == "scaffold":
        want(docs_root + "/specs/index.md", INDEX_SCAFFOLD)
        want(docs_root + "/specs/GLOSSARY.md", GLOSSARY)
        want(docs_root + "/plans/.gitkeep", "")
        want(docs_root + "/constraints.md", CONSTRAINTS)
    else:
        names = []
        for dp, dn, fns in os.walk(specs_dir):
            dn.sort()
            for fn in fns:
                rel_name = os.path.relpath(os.path.join(dp, fn), specs_dir).replace(os.sep, "/")
                if fn.endswith(".md") and rel_name not in ("index.md", "GLOSSARY.md"):
                    names.append(rel_name)
        names.sort()
        for f in names:
            with open(os.path.join(specs_dir, f), encoding="utf-8") as fh:
                new = spec_header_edit(fh.read(), "%s/specs/%s" % (docs_root, f))
            if new is not None:
                edits["%s/specs/%s" % (docs_root, f)] = new
        rows = "".join("| [%s](%s) | legacy forge spec | |\n" % (f[:-3], f) for f in names)
        # forge's own lint needs `system:` front matter equal to the file stem on every
        # top-level specs/*.md, so the temper index and glossary carry it.
        want(docs_root + "/specs/index.md",
             "---\nsystem: index\n---\n\n# specs: index\n\n| Spec | Owns (rules) | Owns (paths) |\n|---|---|---|\n%s\n"
             "Terms: [GLOSSARY](GLOSSARY.md).\n" % rows)
        want(docs_root + "/specs/GLOSSARY.md", "---\nsystem: GLOSSARY\n---\n\n" + GLOSSARY)
        constraints = constraints_report(repo, docs_root)
        if constraints["marker"]:
            name, text = constraints["marker"]
            adds["%s/%s/%s" % (docs_root, temper_memory.MARKER_DIR_NAME, name)] = text
    want(docs_root + "/security.md", SECURITY_SEED)
    want("temper.toml", config_text(docs_root, test_command, ci))

    gi = os.path.join(repo, ".gitignore")
    gi_lines = []
    if os.path.exists(gi):
        with open(gi, encoding="utf-8") as fh:
            gi_lines = [l.strip() for l in fh.read().splitlines()]
    ignore = not any(l in (".temper", ".temper/") for l in gi_lines)
    # Claude Code makes run checkouts with EnterWorktree under .claude/worktrees/ (FL1.5, HA4.1)
    claude_ignore = harness == "claude-code" and not _claude_worktrees_ignored(repo, gi_lines)
    codex, cnotes = codex_install_items(repo, dist, harness, catalog,
                                        os.path.join(repo, "temper.toml")
                                        if os.path.exists(os.path.join(repo, "temper.toml")) else None)
    for rel, text in codex:
        if os.path.exists(os.path.join(repo, rel)):
            with open(os.path.join(repo, rel), encoding="utf-8") as fh:
                have = fh.read()
            if have != text:
                notes.append(_differs_note(rel, have, text))
            keeps.append(rel)
        else:
            adds[rel] = text
    notes += cnotes
    gi_change = ignore or claude_ignore
    _check_all_dests(repo, set(adds) | set(edits) | ({".gitignore"} if gi_change else set()))
    if mode == "adopt" and (adds or edits or gi_change):
        running = forge_in_progress(repo)
        if running:
            raise SetupError(
                "a forge run is in progress (%s). Forge plans in flight finish under forge first: "
                "wait for it to finish (or, if it is dead, set its run.json status to a final value "
                "with forge), then re-run setup." % ", ".join(running))
        rc, out, _ = _git(repo, ["status", "--porcelain"])
        if out.strip():
            raise SetupError("the working tree has uncommitted changes; adoption is one commit of "
                             "its own, so commit or stash them first, then re-run setup")
        targets = sorted(set(adds) | set(edits) | ({".gitignore"} if gi_change else set()))
        probe = [t for t in targets if t != ".gitignore"]
        out = _git(repo, ["check-ignore", "--no-index", "--"] + probe)[1] if probe else ""
        if out.strip():
            raise SetupError("these files setup must commit are ignored by .gitignore: %s. Remove "
                             "or narrow the matching .gitignore rule (for example `!%s`), then re-run "
                             "setup" % (", ".join(out.split()), out.split()[0]))
    if not test_command:
        notes.append("no test command detected; set test_command in temper.toml")
    return {"mode": mode, "docs_root": docs_root, "adds": adds, "edits": edits,
            "append_ignore": ignore, "append_claude_ignore": claude_ignore, "keeps": keeps, "test_command": test_command,
            "ci": ci, "notes": notes, "constraints": constraints}


def constraints_report(repo, docs_root):
    """What adoption does with the constraints file (docs-model DM7.3): the
    rules recorded as approved by one adoption marker, and every problem the
    check would still report. One function for the preview and the apply step."""
    path = os.path.join(repo, docs_root, "constraints.md")
    try:
        report = temper_memory.adoption_report(path)
    except OSError as exc:
        raise SetupError("cannot read %s/constraints.md (%s); fix its permissions, then re-run setup"
                         % (docs_root, exc))
    report["rel"] = "%s/constraints.md" % docs_root
    return report


def _strip_tag(message):
    """'[word-budget] text' -> 'text'"""
    return re.sub(r"^\[[a-z-]+\] ", "", message)


def format_constraints(report):
    """The lines the preview (and apply) show about the constraints file."""
    if report is None or report["reason"] == "no-rules":
        return []
    rel = report["rel"]
    out = []
    if report["marker"]:
        out.append("constraints: %s holds %d rule(s); setup adopts them as approved by adding one "
                   "adoption marker (%s/%s). Show these rules to the user:"
                   % (rel, len(report["records"]), temper_memory.MARKER_DIR_NAME, report["marker"][0]))
        out += ["  - %s: %s" % (r.id, r.rule) for r in report["records"]]
    elif report["reason"] == "has-markers":
        out.append("constraints: %s already has approval markers; setup writes no adoption marker "
                   "(it never approves a hand edit)." % rel)
    elif report["reason"] == "unparseable":
        out.append("constraints: %s can't be parsed, so setup writes no adoption marker." % rel)
    for w in report["warnings"]:
        out.append("  warning (does not block a run): %s" % _strip_tag(w))
    for p in report["problems"]:
        out.append("  fix before the first run: %s" % _strip_tag(p))
    return out


CLAUDE_WORKTREES_RULES = (".claude/worktrees/", ".claude/worktrees", "/.claude/worktrees/", "/.claude/worktrees")


def _claude_worktrees_ignored(repo, gi_lines):
    """Is a run checkout under .claude/worktrees/ already ignored? Asked of git, as
    preflight's probe does, so a broader rule (`.claude/`, `**/worktrees/`) counts.
    The user's personal excludes file is left out: the rule must hold in every
    clone. Outside a git repository, an exact rule line decides."""
    rc, _, _ = _git(repo, ["-c", "core.excludesFile=" + os.devnull, "check-ignore", "-q",
                           ".claude/worktrees/run/README.md"])
    if rc in (0, 1):
        return rc == 0
    return any(l in CLAUDE_WORKTREES_RULES for l in gi_lines)


def _ignore_change(plan):
    return bool(plan["append_ignore"] or plan.get("append_claude_ignore"))


def _differs_note(rel, have, want):
    mm = re.compile(r'^model\s*=\s*"([^"]*)"', re.M)
    old, new = mm.search(have), mm.search(want)
    if old and new and old.group(1) != new.group(1):
        why = "it keeps its old model %s (now resolves to %s)" % (old.group(1), new.group(1))
    else:
        why = "it differs from the generated version"
    return ("%s exists and was left alone: %s. To refresh it, delete the file and re-run setup." % (rel, why))


def format_plan(plan):
    out = ["setup mode: %s (docs root: %s/)" % (plan["mode"], plan["docs_root"])]
    if plan["adds"]:
        out.append("will add:")
        out += ["  + %s" % p for p in sorted(plan["adds"])]
    if plan["edits"]:
        out.append("will insert two header lines (an Owns header and `legacy: true`) under the title of:")
        out += ["  ~ %s" % p for p in sorted(plan["edits"])]
    if plan["append_ignore"]:
        out.append("will append `.temper/` to .gitignore")
    if plan.get("append_claude_ignore"):
        out.append("will append `.claude/worktrees/` to .gitignore (where run checkouts live)")
    if plan["keeps"]:
        out.append("already present, left alone:")
        out += ["  = %s" % p for p in sorted(plan["keeps"])]
    if not (plan["adds"] or plan["edits"] or _ignore_change(plan)):
        out.append("nothing to add")
    out.append("test command: %s" % (plan["test_command"] or "(none detected)"))
    out.append("CI config: %s" % (", ".join(plan["ci"]) or "(none detected)"))
    out += format_constraints(plan.get("constraints"))
    if plan["mode"] == "adopt":
        out.append("adoption lands as one commit that only adds; nothing in %s/ is moved or removed." % plan["docs_root"])
    out += ["note: " + n for n in plan["notes"]]
    return "\n".join(out)



# ---------- safe destinations ----------

def _check_dest(repo, rel, existing_ok=False):
    """Refuse a destination that is, or sits under, a symlink leaving the repo.
    A symlink at the destination itself is always refused (a dangling one counts)."""
    real_repo = os.path.realpath(repo)
    path = os.path.join(repo, rel)
    if os.path.islink(path):
        raise SetupError("%s is a symbolic link; setup will not write through it. Replace it with a "
                         "regular file (or remove it), then re-run setup" % rel)
    anc = os.path.dirname(path)
    while anc and not os.path.lexists(anc):
        anc = os.path.dirname(anc)
    real = os.path.realpath(anc) if anc else ""
    if real != real_repo and not real.startswith(real_repo + os.sep):
        raise SetupError("%s would be written outside the repo (a parent folder is a symbolic link to "
                         "%s). Replace that link with a real folder inside the repo, then re-run setup"
                         % (rel, real))


def _check_all_dests(repo, plan_paths):
    for rel in sorted(plan_paths):
        _check_dest(repo, rel)


def _write_new(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o644)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)


def _write_existing(path, text, append=False):
    flags = os.O_WRONLY | os.O_NOFOLLOW if hasattr(os, "O_NOFOLLOW") else os.O_WRONLY
    flags |= os.O_APPEND if append else os.O_TRUNC
    if append:
        flags |= os.O_CREAT
    fd = os.open(path, flags, 0o644)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)

# ---------- apply ----------

def check_commit_branch(repo, plan):
    """`apply` never commits on the default branch: adoption is a commit, so it
    must land on a branch of its own and reach the default branch through a PR.
    Same default-branch detection as temper_run (origin's HEAD, else main and
    master; init.defaultBranch; the tracked remote's HEAD)."""
    if plan["mode"] != "adopt" or not (plan["adds"] or plan["edits"] or _ignore_change(plan)):
        return
    branch = temper_run._current_branch(repo)
    if not branch:
        raise SetupError("HEAD is detached in %s; adoption commits, so switch to a new branch first "
                         "(`git switch -c temper/setup`), then re-run apply" % repo)
    if branch in temper_run._default_branches(repo, branch):
        raise SetupError("%s is on the default branch %r and adoption commits; setup never commits to the "
                         "default branch. Switch to a new branch first (`git switch -c temper/setup`, or "
                         "`git switch -c temper/setup-<YYYYMMDD>` if temper/setup already exists), then re-run "
                         "apply and open a PR for it" % (repo, branch))


def apply_plan(repo, plan):
    written = []
    if not (plan["adds"] or plan["edits"] or _ignore_change(plan)):
        return written
    _check_all_dests(repo, set(plan["adds"]) | set(plan["edits"]) |
                     ({".gitignore"} if _ignore_change(plan) else set()))
    for rel, text in plan["adds"].items():
        _write_new(os.path.join(repo, rel), text)
        written.append(rel)
    for rel, text in plan["edits"].items():
        _write_existing(os.path.join(repo, rel), text)
        written.append(rel)
    if _ignore_change(plan):
        gi = os.path.join(repo, ".gitignore")
        existing = ""
        if os.path.exists(gi):
            with open(gi, encoding="utf-8") as fh:
                existing = fh.read()
        text = ""
        if plan["append_ignore"]:
            text += "# temper run records (local only)\n.temper/\n"
        if plan.get("append_claude_ignore"):
            text += "# temper run checkouts on Claude Code (EnterWorktree)\n.claude/worktrees/\n"
        _write_existing(gi, ("" if not existing or existing.endswith("\n") else "\n") + text, append=True)
        written.append(".gitignore")
    if plan["mode"] == "adopt":
        paths = sorted(set(written))
        for args in (["add", "--", *paths],
                     ["commit", "-q", "-m", "docs: adopt temper (adds only; specs marked legacy)",
                      "--", *paths]):
            rc, so, err = _git(repo, args)
            if rc != 0:
                raise SetupError("git %s failed (exit %d). stdout: %s | stderr: %s. Fix the cause "
                                 "(identity, hooks, permissions) and run `git status`; the added "
                                 "files are in the working tree."
                                 % (args[0], rc, so.strip() or "(empty)", err.strip() or "(empty)"))
    return written


# ---------- probes and fixes ----------

CAUSE = {"git_writable": "sandbox", "network": "network",
         "push": "network", "gh": "auth", "ignore_rule": "setup", "claude_ignore": "setup", "clean_tree": "repo",
         "reviewer": "config", "python3": "environment", "test_command": "environment"}


def narrow_fix(name, harness, probe_fix):
    """Cause-specific narrowest fix for the harness and where it goes (never applied)."""
    if name == "git_writable":
        if harness == "claude-code":
            return ("approve the one blocked git command when Claude Code asks; or add this repo's "
                    "path to sandbox.filesystem.allowWrite in .claude/settings.local.json. %s" % probe_fix)
        return ("approve the one blocked git command when Codex asks; or start Codex with "
                "`--sandbox workspace-write` for this repo. %s" % probe_fix)
    if name in ("network", "push"):
        if harness == "claude-code":
            return ("add only the remote's host (for example github.com) to "
                    "sandbox.network.allowedDomains in .claude/settings.local.json, or approve the "
                    "one command when asked. %s" % probe_fix)
        return ("allow network for the one command when Codex asks, or enable network access for "
                "the workspace-write sandbox in your Codex config.toml. %s" % probe_fix)
    if name == "gh":
        return "run `gh auth login` in a normal terminal, then re-run setup. %s" % probe_fix
    return probe_fix


def run_checks(repo, harness, test_command=None, git=temper_preflight.run_git,
               gh=temper_preflight.run_gh, which=shutil.which, cmd=temper_preflight.run_cmd):
    """Run every preflight probe through temper_preflight plus python3 and the test command.
    Returns {"probes": [{name, status, detail, fix, cause}], "failed": bool, "notes": [str]};
    on Claude Code the notes carry the run-checkout note (HA4.6)."""
    result = temper_preflight.run_preflight(repo, git=git, gh=gh, which=which, cmd=cmd, harness=harness)
    probes = [dict(p) for p in result["probes"]]
    probes.append(_which_probe("python3", which("python3"), "install Python 3 and put it on PATH"))
    if test_command is None:
        cfg = os.path.join(repo, "temper.toml")
        test_command = ""
        if os.path.exists(cfg):
            try:
                with open(cfg, "rb") as fh:
                    test_command = tomllib.load(fh).get("test_command", "")
            except (OSError, tomllib.TOMLDecodeError) as exc:
                raise SetupError("%s: cannot read (%s); fix the file or delete it and re-run setup" % (cfg, exc))
    if test_command:
        first = test_command.split()[0]
        probes.append(_which_probe("test_command", which(first),
                                   "install `%s` (the test command `%s` needs it) or fix test_command in temper.toml"
                                   % (first, test_command)))
    else:
        probes.append({"name": "test_command", "status": "skipped", "detail": "no test command set",
                       "fix": "set test_command in temper.toml"})
    for p in probes:
        p["cause"] = CAUSE.get(p["name"], "other")
        if p["status"] == "fail":
            p["fix"] = narrow_fix(p["name"], harness, p["fix"])
    notes = [run_checkout_note(repo)] if harness == "claude-code" else []
    return {"probes": probes, "failed": any(p["status"] == "fail" for p in probes), "notes": notes}


def run_checkout_note(repo):
    """HA4.6: what the run-checkout check (flow FL1.5) needs; it runs only when a run starts."""
    try:
        folder = temper_run.temper_record.record_folder("claude-code", repo)
    except temper_run.temper_record.RecordError:
        folder = os.path.join(repo, ".git", temper_run.temper_record.GIT_DIR_RECORD_FOLDER)
    return ("the run-checkout check runs only when a run starts (temper enters the run checkout with "
            "EnterWorktree and writes its first record from there). It needs no sandbox setting: run records "
            "are kept in %s, in the git folder a run checkout already writes to." % folder)


def _which_probe(name, found, fix):
    if found:
        return {"name": name, "status": "pass", "detail": found, "fix": ""}
    return {"name": name, "status": "fail", "detail": "not found on PATH", "fix": fix}


def format_checks(res):
    out = []
    for p in res["probes"]:
        out.append("%-13s %-8s %s" % (p["name"], p["status"], p["detail"]))
        if p["status"] == "fail":
            out.append("              cause: %s" % p["cause"])
            out.append("              fix: %s" % p["fix"])
    out += ["note: " + n for n in res.get("notes", [])]
    if res["failed"]:
        out.append("Nothing was changed for you. Apply the fixes above, then re-run setup to confirm.")
    return "\n".join(out)


# ---------- cli ----------

def main(argv=None):
    ap = argparse.ArgumentParser(description="temper setup (HA4)")
    ap.add_argument("command", choices=("plan", "apply", "check"))
    ap.add_argument("--repo", default=".")
    ap.add_argument("--harness", required=True, choices=HARNESSES)
    ap.add_argument("--dist", help="Codex plugin tree (default: dist/codex in this repo, else the plugin root)")
    ap.add_argument("--catalog", help="Codex model catalog (default ~/.codex/models_cache.json)")
    args = ap.parse_args(argv)
    repo = os.path.abspath(args.repo)
    try:
        if args.command in ("plan", "apply"):
            plan = make_plan(repo, args.harness, args.dist, args.catalog)
            print(format_plan(plan))
            if args.command == "plan":
                print("\nNothing changed. Show this to the user; apply only after they agree.")
                return 0
            check_commit_branch(repo, plan)
            apply_plan(repo, plan)
            print("\napplied.")
        res = run_checks(repo, args.harness)
    except (SetupError, temper_preflight.PreflightError) as exc:
        sys.stderr.write("setup: %s\n" % exc)
        return 2
    print(format_checks(res))
    return 1 if res["failed"] else 0


if __name__ == "__main__":
    sys.exit(main())
