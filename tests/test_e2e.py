"""End-to-end run on a fixture repo (plan task 17; build BU3, BU5, BU6, BU8;
records RC5; flow FL13).

One gear 3 run, from the approval commit to the PR body, driven through the
scripts in the order and with the arguments the committed flow prompts
(src/skills/temper/SKILL.md and build.md) give the orchestrator, with the
script paths in place of the `{{..._cmd}}` placeholders. The agents are
stand-ins: a worker is a function that writes files into a lane, a reviewer
writes a verdict file.

Nothing here touches the network, the real repo or the user's config: the
fixture is a throwaway repo (tests/helpers.py) with a local bare repo as
`origin`, `gh` is a fake on PATH that logs its argv and returns canned
answers, and `git` is a wrapper on PATH that logs its argv, then runs the
real git. HOME points at an empty temp folder.

Scenario: setup (scaffold), spec written and linted, approval commit, run-start
(preflight against the local origin), plan, init; tasks run one at a time in the
run checkout, in plan order (1, 2, 3, 4); task 1 has a fix round; the session
crashes in task 3's worker, and `resume` recovers it; task 4's defect is still
open after the round cap (a blocker); a ruling; final review
(main and second-family reviewers, each disposed on its own); final tamper
scan; doc-sync; a staged deferral filed through gh; PR body rendered, pushed
and opened; render's `after` commands (none pending here); end, compact.
"""

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SCRIPTS = os.path.join(ROOT, "scripts")
FIXTURE = os.path.join(HERE, "fixtures", "e2e")
sys.path.insert(0, HERE)

from helpers import temp_git_repo  # noqa: E402

PY = sys.executable
RUN_CMD = [PY, os.path.join(SCRIPTS, "temper_run.py")]
RECORD_CMD = [PY, os.path.join(SCRIPTS, "temper_record.py")]
BRIEF_CMD = [PY, os.path.join(SCRIPTS, "temper_brief.py")]
PLAN_CMD = [PY, os.path.join(SCRIPTS, "temper_plan.py")]
LINT_CMD = [PY, os.path.join(SCRIPTS, "temper_lint.py")]
PR_CMD = [PY, os.path.join(SCRIPTS, "temper_pr.py")]
SETUP_CMD = [PY, os.path.join(SCRIPTS, "temper_setup.py")]

SLUG = "calc-helpers"
SPECS_DIR = "docs/temper/specs"
SPEC_FILES = ["arith.md", "report.md", "index.md"]
PLAN_REL = "docs/temper/plans/2026-12-10-calc-helpers.md"
CHANGED_SECTIONS = "arith#AR1,arith#AR2,arith#AR3,report#RP1"
GENERATED = os.path.join(ROOT, "dist", "claude-code", "skills", "temper")

_SAVED_ENV = {}


def setUpModule():
    # temp_git_repo() runs git in this process's environment: keep the user's config out of it.
    for k, v in (("GIT_CONFIG_GLOBAL", os.devnull), ("GIT_CONFIG_NOSYSTEM", "1")):
        _SAVED_ENV[k] = os.environ.get(k)
        os.environ[k] = v


def tearDownModule():
    for k, v in _SAVED_ENV.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)


def read(path):
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def finding(location, quote, summary, effect="behaviour", severity="medium", trigger="called as the spec says",
            matters="must-do", reason="the spec requires it"):
    return {"location": location, "evidence": {"quote": quote, "trigger": trigger}, "effect": effect,
            "severity": severity, "summary": summary, "matters": matters, "reason": reason, "security": False, "human_action": False,
            "breaks_relied_behaviour": False}


def prompt_shape(name, regex):
    """One command shape, read from the generated prompt (so the test and the prompt can't drift)."""
    text = read(os.path.join(GENERATED, name))
    m = re.search(regex, text)
    if not m:
        raise AssertionError("%s no longer has the command shape %r; update the test to the prompt" % (name, regex))
    return m.group(1)


def fill(template, **values):
    """Fill <placeholders> in a prompt's command shape; every placeholder must be known."""
    out = re.sub(r"<([a-z_ ]+)>", lambda m: values[m.group(1).replace(" ", "_")], template)
    assert "<" not in out, out
    return out


def git_subcommand(args):
    """The git subcommand and its arguments, past global options such as -C <dir>."""
    i = 0
    while i < len(args) and args[i][0].startswith("-"):
        i += 2 if args[i][0] in ("-C", "-c", "--git-dir", "--work-tree", "--namespace") else 1
    return (args[i][0], args[i + 1:]) if i < len(args) else (None, [])


def bulk_staging(sub, rest):
    """The arguments of a git add or commit that stage more than explicit file paths.

    `rest` holds (arg, is_directory) pairs, past the subcommand."""
    bad = []
    after_dashdash = False
    for arg, is_dir in rest:
        if arg == "--":
            after_dashdash = True
            continue
        short = re.fullmatch(r"-([a-zA-Z]+)", arg)
        if sub == "add":
            if not after_dashdash and (arg in ("-A", "--all", "-u", "--update", "--no-ignore-removal")
                                       or (short and set(short.group(1)) & set("Au"))):
                bad.append(arg)
            elif after_dashdash or not arg.startswith("-"):
                if is_dir or arg in (".", ":/") or arg.startswith(":") or re.search(r"[*?\[]", arg):
                    bad.append(arg)
        elif sub == "commit" and not after_dashdash:
            if arg in ("-a", "--all") or (short and "a" in short.group(1)):
                bad.append(arg)
    return bad


# --- what the stand-in workers write ----------------------------------------

ADD_V1 = "def add(a, b):\n    return a + b\n"
ADD_V2 = ("def add(a, b):\n"
          "    for x in (a, b):\n"
          "        if isinstance(x, bool) or not isinstance(x, (int, float)):\n"
          "            raise TypeError(\"add needs numbers, got %r\" % (x,))\n"
          "    return a + b\n")
TEST_ADD_V1 = ("import unittest\n\nfrom calc.add import add\n\n\n"
               "class AddTests(unittest.TestCase):\n"
               "    def test_sum(self):\n"
               "        self.assertEqual(add(2, 3), 5)\n")
TEST_ADD_V2 = TEST_ADD_V1 + ("\n    def test_rejects_strings(self):\n"
                             "        with self.assertRaises(TypeError):\n"
                             "            add(\"2\", 3)\n")
MUL = "def mul(a, b):\n    return a * b\n"
TEST_MUL = ("import unittest\n\nfrom calc.mul import mul\n\n\n"
            "class MulTests(unittest.TestCase):\n"
            "    def test_product(self):\n"
            "        self.assertEqual(mul(2, 3), 6)\n"
            "        self.assertEqual(mul(1.5, 2), 3.0)\n")
STATS_PARTIAL = "from calc.add import add\n\n\ndef mean(values):\n    # unfinished: the session died here\n"
STATS = ("from calc.add import add\n\n\n"
         "def mean(values):\n"
         "    if not values:\n"
         "        raise ValueError(\"mean needs at least one value\")\n"
         "    total = 0\n"
         "    for v in values:\n"
         "        total = add(total, v)\n"
         "    return total / len(values)\n")
TEST_STATS = ("import unittest\n\nfrom calc.stats import mean\n\n\n"
              "class MeanTests(unittest.TestCase):\n"
              "    def test_mean(self):\n"
              "        self.assertEqual(mean([1, 2, 3]), 2)\n\n"
              "    def test_empty(self):\n"
              "        with self.assertRaises(ValueError):\n"
              "            mean([])\n")
REPORT_V1 = ("from calc.mul import mul\n\n\n"
             "def report(a, b):\n"
             "    return \"%s x %s = %s\" % (a, b, a * b)\n")
REPORT_V2 = ("from calc.mul import mul\n\n\n"
             "def report(a, b):\n"
             "    product = a * b\n"
             "    return \"%s x %s = %s\" % (a, b, product)\n")
TEST_REPORT = ("import unittest\n\nfrom calc.report import report\n\n\n"
               "class ReportTests(unittest.TestCase):\n"
               "    def test_line(self):\n"
               "        self.assertEqual(report(2, 3), \"2 x 3 = 6\")\n")

T1_FINDING = finding("calc/add.py:2", "return a + b", "add accepts strings; AR1 requires a TypeError",
                     trigger="add(\"2\", \"3\") returns \"23\"")
T4_SUMMARY = "report multiplies directly; RP1 requires mul"
RULING = {"ev": "ruling", "task": 3, "ruling": "mean([]) raises ValueError",
          "summary": "AR3 is silent on empty input; cost if wrong: a one-line change"}

GH_FAKE = '''#!%(py)s
import json, os, sys
argv = sys.argv[1:]
with open(os.environ["E2E_GH_LOG"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps(argv) + "\\n")
def has(*words):
    return argv[:len(words)] == list(words)
if has("api", "user"):
    print(json.dumps({"login": "e2e-user"}))
elif has("label", "list"):
    print("defect\\tSomething is broken\\t#d73a4a")
    print("agent\\tFiled by an agent\\t#ededed")
    print("agent-ready\\tAn agent can do it\\t#0e8a16")
elif has("issue", "create"):
    print("https://github.com/example/calc/issues/12")
elif has("pr", "create"):
    print("https://github.com/example/calc/pull/7")
elif has("pr", "view"):
    print(json.dumps({"number": 7, "url": "https://github.com/example/calc/pull/7"}))
else:
    sys.stderr.write("fake gh: unsupported command %%r\\n" %% (argv,))
    sys.exit(1)
'''

GIT_WRAPPER = '''#!/bin/sh
US=$(printf '\\037')
GS=$(printf '\\035')
line="IDX=${GIT_INDEX_FILE-}"
dir=$PWD
prev=
for a in "$@"; do
  if [ "$prev" = "-C" ]; then case "$a" in /*) dir=$a ;; *) dir=$dir/$a ;; esac; fi
  mark=
  case "$a" in /*) [ -d "$a" ] && mark=D ;; *) [ -n "$a" ] && [ -d "$dir/$a" ] && mark=D ;; esac
  line="$line$US$a$GS$mark"
  prev=$a
done
printf '%%s\\036\\n' "$line" >> "$E2E_GIT_LOG"
exec %(git)s "$@"
'''

SECOND_FAMILY = '''#!%(py)s
import json
print(json.dumps({"findings": []}))
'''


class Orchestrator:
    """Drives the scripts the way the flow prompts tell the orchestrator to."""

    def __init__(self, tmp):
        self.tmp = tmp
        self.bin = os.path.join(tmp, "bin")
        os.makedirs(self.bin)
        home = os.path.join(tmp, "home")
        os.makedirs(home)
        self.git_log = os.path.join(tmp, "git.log")
        self.gh_log = os.path.join(tmp, "gh.log")
        real_git = shutil.which("git")
        if not real_git:
            raise unittest.SkipTest("git is not on PATH")
        # Exec the git binary itself, not a launcher shim (macOS /usr/bin/git runs xcrun on every call).
        exec_path = subprocess.run([real_git, "--exec-path"], stdout=subprocess.PIPE,
                                   universal_newlines=True).stdout.strip()
        if exec_path and os.access(os.path.join(exec_path, "git"), os.X_OK):
            real_git = os.path.join(exec_path, "git")
        for name, text in (("git", GIT_WRAPPER % {"git": shlex.quote(real_git)}),
                           ("gh", GH_FAKE % {"py": PY}),
                           ("second_family.py", SECOND_FAMILY % {"py": PY})):
            path = os.path.join(self.bin, name)
            write(path, text)
            os.chmod(path, 0o755)
        env = {k: v for k, v in os.environ.items()
               if k not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR")}
        env.update(PATH=self.bin + os.pathsep + os.environ.get("PATH", ""), HOME=home,
                   GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", PYTHONDONTWRITEBYTECODE="1",
                   GIT_TERMINAL_PROMPT="0", GH_PROMPT_DISABLED="1",
                   E2E_GIT_LOG=self.git_log, E2E_GH_LOG=self.gh_log)
        self.env = env
        self.root = self.checkout = self.run_id = None

    # -- processes --
    def sh(self, argv, cwd, ok=(0,)):
        proc = subprocess.run(argv, cwd=cwd, env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              stdin=subprocess.DEVNULL, universal_newlines=True, timeout=120)
        if proc.returncode not in ok:
            raise AssertionError("%s exited %d (wanted %s)\nstdout: %s\nstderr: %s"
                                 % (" ".join(argv), proc.returncode, ok, proc.stdout[-3000:], proc.stderr[-3000:]))
        return proc

    def docs_commit(self, prompt, what):
        """The prompt's `git -C <checkout> commit -m "docs: <what> for <slug>" --trailer ...`, filled in."""
        shape = prompt_shape(prompt, r'then `(git -C <checkout> commit -m "docs: %s for <slug>"[^`]*)`' % what)
        return [fill(a, checkout=self.checkout, slug=SLUG, run=self.run_id) for a in shlex.split(shape)[1:]]

    def git(self, *args, cwd=None):
        return self.sh(["git", *args], cwd or self.root).stdout.strip()

    def run(self, *args, ok=(0,)):
        """{{run_cmd}} --repo <checkout> ...: every call prints JSON."""
        return json.loads(self.sh(RUN_CMD + ["--repo", self.checkout, *args], self.root, ok).stdout)

    def record(self, *args):
        return self.sh(RECORD_CMD + list(args), self.root).stdout

    def append(self, event):
        self.record("append", self.run_id, json.dumps(event))

    def live_events(self):
        path = os.path.join(self.run_dir, "live.jsonl")
        with open(path, encoding="utf-8") as fh:
            return [json.loads(line) for line in fh if line.strip()]

    def where(self):
        """`{{record_cmd}} where <run>`: every path into the run's record folder comes from it."""
        return json.loads(self.record("where", self.run_id))

    @property
    def run_dir(self):
        return self.where()["record"]

    @property
    def input_dir(self):
        return os.path.join(self.checkout, ".temper", "input", self.run_id)

    # -- the task loop (build.md section 4) --
    def dispatch(self, task, role, attempt=1, resumed=False, duration=30):
        m = self.models["standard"]
        ev = {"ev": "dispatch", "role": role, "tier": "standard", "model": m["model"], "effort": m["effort"],
              "attempt": attempt, "resumed": resumed, "duration": duration, "outcome": "ok"}
        if task is not None:
            ev["task"] = task
        self.append(ev)

    def brief(self, n):
        out = os.path.join(self.where()["briefs"], "task-%d.md" % n)
        self.sh(BRIEF_CMD + ["task", self.plan, str(n), "--run", self.run_id, "--repo", self.checkout,
                             "--out", out], self.root)
        return out

    @staticmethod
    def worker(lane, files):
        for rel, text in files.items():
            write(os.path.join(lane, rel), text)

    def accept(self, n):
        res = self.run("accept", self.run_id, str(n), ok=(0, 1))
        if not res["ok"]:
            raise AssertionError("acceptance failed for task %d: %s\n%s" % (n, res["command"], res["output"]))
        return res

    def commit(self, n, kind, subject, paths, round_=None):
        args = ["commit", self.run_id, str(n), "--type", kind, "--subject", subject]
        for p in paths:
            args += ["--path", p]
        if round_:
            args += ["--round", str(round_)]
        return self.run(*args)

    def tamper(self, n, *extra):
        res = self.run("tamper", self.run_id, str(n), *extra, ok=(0, 1))
        if res["open"]:
            raise AssertionError("unexpected tamper flags on %s: %s" % (n, res["flags"]))
        return res

    def review(self, n, rnd, findings, resumed=False):
        """A task reviewer's verdict saved, dispositioned and marked reviewed (steps 9-11)."""
        path = os.path.join(self.input_dir, "verdict-%d-%d.json" % (n, rnd))
        write(path, json.dumps({"findings": findings}))
        self.dispatch(n, "reviewer", resumed=resumed)
        disp = self.run("dispose", self.run_id, str(n), "--verdict", path)
        rev = self.run("reviewed", self.run_id, str(n), "--round", str(rnd))
        return disp, rev

    def finish(self, n):
        return self.run("finish", self.run_id, str(n))


class EndToEndRun(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.mkdtemp(prefix="temper-e2e-")
        cls._repo_cm = temp_git_repo()
        repo = cls._repo_cm.__enter__()
        try:
            cls.o = Orchestrator(cls._tmp)
            cls.o.root = os.path.realpath(repo)
            cls.r = cls._drive(cls.o)
        except BaseException:
            cls._cleanup()
            raise

    @classmethod
    def tearDownClass(cls):
        cls._cleanup()

    @classmethod
    def _cleanup(cls):
        cls._repo_cm.__exit__(None, None, None)
        shutil.rmtree(cls._tmp, ignore_errors=True)

    @classmethod
    def _clamp_probe(cls, o):
        """The approval temper_run's final tamper scan actually uses, for approvals later than config_base.

        `tamper` does not print it, so the scan is called in process with the scanner replaced by one that
        records its `approval` and flags nothing (so nothing is recorded or changed for the run)."""
        sys.path.insert(0, SCRIPTS)
        import temper_run
        import temper_tamper
        seen = {}

        def scan(repo, base, head="HEAD", approval=None, **kw):
            seen.setdefault("approvals", []).append(approval)
            return {"flags": [], "spec_changes": []}
        head = o.git("-C", o.checkout, "rev-parse", "HEAD")
        old_env, old_scan = dict(os.environ), temper_tamper.scan
        os.environ.update(o.env)
        temper_tamper.scan = scan
        try:
            for approval in (head, o.git("-C", o.checkout, "rev-parse", "HEAD~1")):
                temper_run.tamper_check(o.checkout, o.run_id, "final", approval=approval)
        finally:
            temper_tamper.scan = old_scan
            os.environ.clear()
            os.environ.update(old_env)
        return seen["approvals"]

    # ------------------------------------------------------------------------
    @classmethod
    def _drive(cls, o):
        r = {}
        root = o.root
        o.git("branch", "-M", "main")

        # --- the user's project, set up with temper_setup.py (scaffold mode) ---
        shutil.copytree(os.path.join(FIXTURE, "project"), root, dirs_exist_ok=True)
        o.git("add", "--", ".gitignore", "calc/__init__.py", "calc/legacy.py", "tests/test_legacy.py")
        o.git("commit", "-q", "-m", "calc package")
        bare = os.path.join(o.tmp, "origin.git")
        o.git("init", "-q", "--bare", bare)
        o.git("remote", "add", "origin", bare)
        o.git("push", "-q", "-u", "origin", "main")
        # apply exits 1 here: scaffold mode commits nothing, so its clean-tree probe fails until the user commits.
        o.sh(SETUP_CMD + ["apply", "--repo", root, "--harness", "claude-code"], root, ok=(0, 1))
        added = ["temper.toml", ".gitignore", "docs/temper/security.md", "docs/temper/constraints.md",
                 "docs/temper/specs/index.md", "docs/temper/specs/GLOSSARY.md", "docs/temper/plans/.gitkeep"]
        for rel in added:
            assert os.path.exists(os.path.join(root, rel)), rel
        assert ".temper/" in read(os.path.join(root, ".gitignore"))
        r["toml"] = read(os.path.join(root, "temper.toml"))
        # The user names a second-family reviewer (RV10) in the committed config.
        with open(os.path.join(root, "temper.toml"), "a", encoding="utf-8") as fh:
            fh.write("\n[reviewer]\ncommand = %s\n"
                     % json.dumps("%s %s" % (shlex.quote(PY), shlex.quote(os.path.join(o.bin, "second_family.py")))))
        # The user commits and pushes the scaffold: the run's worktree comes from origin/main (SKILL.md 1.5),
        # so without this its checkout has no `.temper/` ignore rule and preflight stops. The setup skill
        # tells the user to commit and push setup's changes before the first run.
        o.git("add", "--", *added)
        o.git("commit", "-q", "-m", "chore: set up temper")
        o.git("push", "-q", "origin", "main")
        r["setup_check"] = o.sh(SETUP_CMD + ["check", "--repo", root, "--harness", "claude-code"], root).stdout

        # --- SKILL.md 1.6 (Claude Code): the run, its branch and worktree ---
        o.run_id = o.record("new", SLUG, "--harness", "claude-code").strip()
        o.git("fetch", "origin")
        # EnterWorktree (a harness tool) stands in as `git worktree add` at the path the prompt names,
        # on a branch of the tool's own; the prompt's rename and run-checkout check follow.
        where = prompt_shape("SKILL.md", r"It makes the run checkout at `([^`]+)`")
        o.checkout = fill(where, root=root, run_id=o.run_id)
        o.git("worktree", "add", "-b", "worktree-%s" % o.run_id, o.checkout, "origin/main")
        prompt_shape("SKILL.md", r"`(git -C <checkout> branch -m <run branch>)`")
        o.branch = fill(prompt_shape("SKILL.md", r"to the run branch `<run branch>`: `([^`]+)`"), run_id=o.run_id)
        o.git("-C", o.checkout, "branch", "-m", o.branch)
        check = prompt_shape("SKILL.md", r"Write `(\{\"ev\":\"ruling\"[^`]*)` to `<checkout>/\.temper/input/<run id>/")
        event_file = os.path.join(o.input_dir, "checkout.json")
        write(event_file, check)
        with open(event_file, "rb") as fh:
            subprocess.run(RECORD_CMD + ["append", o.run_id, "-"], cwd=o.checkout, stdin=fh, check=True,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=o.env)
        r["checkout_check"] = o.live_events()[0]
        # Owning specs for the files the request touches: none yet (a new area, so gear 3).
        r["owner_before"] = o.sh(LINT_CMD + ["owner", "calc/add.py", "--specs", os.path.join(root, SPECS_DIR)],
                                 root, ok=(1,)).stdout

        # --- SKILL.md 4.8: write the specs in the run checkout, lint, commit ---
        for name in SPEC_FILES:
            shutil.copy(os.path.join(FIXTURE, "specs", name), os.path.join(o.checkout, SPECS_DIR, name))
        o.sh(LINT_CMD + [os.path.join(o.checkout, SPECS_DIR), "--repo", o.checkout], o.checkout)
        r["owner"] = o.sh(LINT_CMD + ["owner", "calc/add.py", "--specs", os.path.join(o.checkout, SPECS_DIR)],
                          o.checkout).stdout
        # build.md section 2 (BU0): the test-harness question, before gate 1.
        r["test_harness"] = o.run("test-harness")
        spec_paths = ["%s/%s" % (SPECS_DIR, n) for n in SPEC_FILES]
        o.git("-C", o.checkout, "add", "--", *spec_paths)
        o.git(*o.docs_commit("SKILL.md", "spec"))
        # SKILL.md 6.3: gate 1 approved; the approval commit.
        r["approval"] = o.git("-C", o.checkout, "rev-parse", "HEAD")
        o.append({"ev": "gate", "which": "spec", "wait": 40, "outcome": "approved"})

        # --- build.md section 1: run start ---
        start = o.run("run-start", o.run_id, "--gear", "3", "--class", "feature", "--harness", "claude-code",
                      "--source", "add calc helpers", "--spec", "%s/arith.md" % SPECS_DIR,
                      "--spec", "%s/report.md" % SPECS_DIR)
        r["run_start"] = start
        o.models = start["models"]

        # --- build.md section 3: plan, lint, (plan review: no contradiction), commit, init ---
        o.plan = os.path.join(o.checkout, PLAN_REL)
        shutil.copy(os.path.join(FIXTURE, "plan.md"), o.plan)
        o.sh(PLAN_CMD + ["lint", o.plan, "--changed-sections", CHANGED_SECTIONS], o.checkout)
        o.git("-C", o.checkout, "add", "--", PLAN_REL)
        o.git(*o.docs_commit("build.md", "plan"))
        r["init"] = o.run("init", o.run_id, "--plan", o.plan, "--gear", "3")

        # --- build.md section 4: tasks run one at a time, in the run checkout ---
        r["next1"] = o.run("next", o.run_id)
        l1 = o.run("start", o.run_id, "1")
        r["start1"] = l1
        r["brief1"] = read(o.brief(1))
        o.worker(l1["path"], {"calc/add.py": ADD_V1, "tests/test_add.py": TEST_ADD_V1})
        o.dispatch(1, "builder")
        # The accept gate is on (init without --no-accept-gate): a commit before acceptance is refused.
        r["early_commit"] = o.sh(RUN_CMD + ["--repo", o.checkout, "commit", o.run_id, "1", "--type", "feat",
                                            "--subject", "add", "--path", "calc/add.py",
                                            "--path", "tests/test_add.py"], root, ok=(2,)).stderr
        o.accept(1)
        o.commit(1, "feat", "add two numbers", ["calc/add.py", "tests/test_add.py"])
        o.tamper(1)
        # Task 1's review finds a defect: a fix round.
        r["dispose1a"], r["reviewed1a"] = o.review(1, 1, [T1_FINDING])
        o.worker(l1["path"], {"calc/add.py": ADD_V2, "tests/test_add.py": TEST_ADD_V2})
        o.dispatch(1, "builder", resumed=True)
        o.accept(1)
        o.commit(1, "fix", "reject anything that is not a number", ["calc/add.py", "tests/test_add.py"], round_=2)
        o.tamper(1)
        r["dispose1b"], r["reviewed1b"] = o.review(1, 2, [], resumed=True)
        r["finish1"] = o.finish(1)

        # --- task 2 ---
        r["next2"] = o.run("next", o.run_id)
        l2 = o.run("start", o.run_id, "2")
        r["start2"] = l2
        o.brief(2)
        o.worker(l2["path"], {"calc/mul.py": MUL, "tests/test_mul.py": TEST_MUL})
        o.dispatch(2, "builder")
        o.accept(2)
        o.commit(2, "feat", "multiply two numbers", ["calc/mul.py", "tests/test_mul.py"])
        o.tamper(2)
        # Task 2's review: an advisory finding and one in older code outside the plan (a deferral).
        r["dispose2"], r["reviewed2"] = o.review(2, 1, [
            finding("calc/mul.py:1", "def mul(a, b):", "mul has no docstring", effect="style", severity="low",
                    matters="no", reason="the name says it"),
            finding("calc/legacy.py:4", "total = total + v", "old_total fails on None values")])
        r["finish2"] = o.finish(2)

        # --- task 3 ---
        r["next3a"] = o.run("next", o.run_id)
        l3 = o.run("start", o.run_id, "3")
        o.brief(3)
        # Task 3: the session dies while its worker is half-way through.
        o.worker(l3["path"], {"calc/stats.py": STATS_PARTIAL})
        r["lane3"] = l3

        # --- a new session: SKILL.md 1.0 (stopped runs first), then build.md section 10 ---
        assert os.path.exists(os.path.join(o.run_dir, "live.jsonl"))
        r["show_stopped"] = o.record("show", o.run_id)
        r["resume"] = o.run("resume", o.run_id)
        r["lane3_status_after_resume"] = o.git("-C", l3["path"], "status", "--porcelain")
        # build.md 10: continue the loop with `next`.
        r["next3"] = o.run("next", o.run_id)
        # No worker session survives: a fresh worker gets the brief and the record so far.
        o.worker(l3["path"], {"calc/stats.py": STATS, "tests/test_stats.py": TEST_STATS})
        o.dispatch(3, "builder", attempt=2)
        # The worker reports AR3 says nothing about an empty list: the orchestrator rules (FL8).
        o.append(RULING)
        o.accept(3)
        o.commit(3, "feat", "the mean of a list of numbers", ["calc/stats.py", "tests/test_stats.py"])
        o.tamper(3)
        r["dispose3"], r["reviewed3"] = o.review(3, 1, [])
        r["finish3"] = o.finish(3)

        # --- task 4 ---
        r["next4"] = o.run("next", o.run_id)
        l4 = o.run("start", o.run_id, "4")
        o.brief(4)
        # Task 4: the defect survives the fix round, so the task is an open blocker (BU4.1).
        o.worker(l4["path"], {"calc/report.py": REPORT_V1, "tests/test_report.py": TEST_REPORT})
        o.dispatch(4, "builder")
        o.accept(4)
        o.commit(4, "feat", "the one-line product report", ["calc/report.py", "tests/test_report.py"])
        o.tamper(4)
        r["dispose4a"], r["reviewed4a"] = o.review(4, 1, [
            finding("calc/report.py:4", "def report(a, b):\n    return \"%s x %s = %s\" % (a, b, a * b)", T4_SUMMARY)])
        o.worker(l4["path"], {"calc/report.py": REPORT_V2})
        o.dispatch(4, "builder", resumed=True)
        o.accept(4)
        o.commit(4, "fix", "compute the product once", ["calc/report.py"], round_=2)
        o.tamper(4)
        r["dispose4b"], r["reviewed4b"] = o.review(4, 2, [
            finding("calc/report.py:4", "def report(a, b):\n    product = a * b", T4_SUMMARY)], resumed=True)
        r["next_done"] = o.run("next", o.run_id)

        # --- build.md section 5: final review ---
        status = o.run("status", o.run_id)
        base = status["base"]
        r["security_file"] = o.git("-C", o.checkout, "show", "%s:docs/temper/security.md" % base)
        main_path = os.path.join(o.input_dir, "verdict-final-main-1.json")
        write(main_path, json.dumps({"findings": [
            finding("calc/stats.py:7", "total = 0", "mean could start from the first value",
                    effect="style", severity="low", matters="no", reason="same result either way")]}))
        o.dispatch(None, "reviewer")
        r["dispose_main"] = o.run("dispose", o.run_id, "final", "--reviewer", "main", "--verdict", main_path)
        r["second_family"] = sf = o.run("second-family", o.run_id)
        sf_path = os.path.join(o.input_dir, "verdict-final-second-family-1.json")
        if sf["status"] == "ran":
            write(sf_path, json.dumps(sf["verdict"]))
            r["dispose_sf"] = o.run("dispose", o.run_id, "final", "--reviewer", "second-family",
                                    "--verdict", sf_path)
        # build.md 5.5: pass the later of the approval commit and the run's base; the script clamps it
        # back to config_base.
        approval = r["approval"]
        later = base if subprocess.run(["git", "-C", o.checkout, "merge-base", "--is-ancestor", approval, base],
                                       env=o.env).returncode == 0 else approval
        r["approval_passed"], r["status_final"] = later, status
        r["tamper_final"] = o.tamper("final", "--approval", later)
        r["clamped"] = cls._clamp_probe(o)
        toml_cmd = re.search(r'^test_command = "(.*)"$', r["toml"], re.M).group(1)
        o.sh(shlex.split(toml_cmd), o.checkout)

        # --- build.md section 6: doc-sync ---
        gl = os.path.join(o.checkout, SPECS_DIR, "GLOSSARY.md")
        with open(gl, "a", encoding="utf-8") as fh:
            fh.write("\n- **Report line:** the one line of text `report(a, b)` returns.\n")
        o.append({"ev": "spec.change", "path": "%s/GLOSSARY.md" % SPECS_DIR, "summary": "glossary: report line"})
        o.sh(LINT_CMD + [os.path.join(o.checkout, SPECS_DIR), "--repo", o.checkout], o.checkout)
        o.run("commit", o.run_id, "docs", "--type", "docs", "--subject", "doc-sync",
              "--path", "%s/GLOSSARY.md" % SPECS_DIR)

        # --- build.md section 7: file the staged deferrals ---
        labels = [line.split("\t")[0] for line in
                  o.sh(["gh", "label", "list"], o.checkout).stdout.splitlines() if line.strip()]
        staged = [e for e in o.live_events() if e["ev"] == "defer" and e.get("kind") == "staged"]
        r["staged"] = staged
        for k, e in enumerate(staged, 1):
            body = os.path.join(o.input_dir, "issue-%d.md" % k)
            write(body, "Deferred by temper run %s: %s\n" % (o.run_id, e["summary"]))
            argv = ["gh", "issue", "create", "--title", e["summary"], "--body-file", body]
            for lab in ("defect", "agent", "agent-ready"):
                if lab in labels:
                    argv += ["--label", lab]
            url = o.sh(argv, o.checkout).stdout.strip()
            number = int(url.rstrip("/").rsplit("/", 1)[1])
            o.append({"ev": "defer", "kind": "issue", "issue": number, "summary": e["summary"]})

        # --- build.md section 8: PR ---
        pr_input = os.path.join(o.input_dir, "pr-input.json")
        write(pr_input, json.dumps({
            "what": "Adds add, mul and mean to the calc package. The report line is not done: see below.",
            "how_to_try": "python3 -c 'from calc.stats import mean; print(mean([1, 2, 3]))'"}))
        body_file = o.where()["pr_body"]
        rendered = json.loads(o.sh(PR_CMD + ["render", o.run_id, "--input", pr_input, "--out", body_file,
                                             "--repo", o.checkout, "--base", "main"], root).stdout)
        r["rendered"] = rendered
        r["body"] = read(body_file)
        out = [o.sh(shlex.split(c), o.checkout).stdout.strip() for c in rendered["commands"]]
        pr_number = int(out[-1].rstrip("/").rsplit("/", 1)[1])
        r["pr_number"] = pr_number
        # build.md 8.4: once the PR is opened, run each command render listed under `after`, once.
        r["after"] = []
        for c in rendered.get("after", []):
            sub = c.split()[-1] if c.startswith("temper_run.py ") else None
            assert sub, "unexpected after command %r" % c
            r["after"].append(o.run(sub))
        o.append({"ev": "gate", "which": "pr", "outcome": "opened"})
        r["end"] = o.run("end", o.run_id, "--outcome", "pr-open", "--pr", str(pr_number))
        r["live"] = o.live_events()
        r["compact_path"] = o.record("compact", o.run_id).strip()
        with open(r["compact_path"], encoding="utf-8") as fh:
            r["compact"] = [json.loads(line) for line in fh if line.strip()]
        r["live_left"] = os.path.exists(os.path.join(o.run_dir, "live.jsonl"))
        r["subjects"] = o.git("-C", o.checkout, "log", "--reverse", "--format=%s", "origin/main..HEAD").splitlines()
        r["merges"] = o.git("-C", o.checkout, "log", "--merges", "--format=%H", "origin/main..HEAD")
        r["head"] = o.git("-C", o.checkout, "rev-parse", "HEAD")
        r["pushed"] = o.git("--git-dir", bare, "rev-parse", "refs/heads/%s" % o.branch)
        # RC2.1: the record folder is temper-records/ in the git dir, not temper/, so it does not
        # share a name with the temper/... branch prefix and the short branch name still resolves.
        folder = os.path.join(root, ".git", "temper-records")
        r["record_folder_top"] = sorted((n, os.path.isdir(os.path.join(folder, n)) and
                                         not os.path.islink(os.path.join(folder, n))) for n in os.listdir(folder))
        short = o.sh(["git", "rev-parse", o.branch], root)
        r["short_branch"] = (short.stdout.strip(), short.stderr)
        with open(o.git_log, encoding="utf-8", errors="replace") as fh:
            r["git_calls"] = [(rec.split("\x1f")[0][4:],
                               [(f.split("\x1d")[0], f.split("\x1d")[1] == "D") for f in rec.split("\x1f")[1:]])
                              for rec in fh.read().split("\x1e\n") if rec]
        with open(o.gh_log, encoding="utf-8") as fh:
            r["gh_calls"] = [json.loads(line) for line in fh if line.strip()]
        return r

    # --- helpers ---------------------------------------------------------------
    def section(self, title):
        body = self.r["body"]
        m = re.search(r"^## \d+\. %s\n(.*?)(?=^## \d+\. |\Z)" % re.escape(title), body, re.M | re.S)
        self.assertIsNotNone(m, "no section %r in the PR body" % title)
        # Record text is escaped for markdown in the body (temper_pr clean()); compare it unescaped.
        return [re.sub(r"\\(.)", r"\1", line) for line in m.group(1).splitlines() if line.strip()]

    def compact(self, line_kind, **match):
        return [line for line in self.r["compact"]
                if line.get("k") == line_kind and all(line.get(k) == v for k, v in match.items())]

    # --- setup, run start, scheduling ---------------------------------------
    def test_setup_state_and_run_start(self):
        r = self.r
        self.assertIn('test_command = "python3 -m unittest discover -s tests"', r["toml"])
        self.assertNotIn(" fail ", r["setup_check"])
        self.assertIn("no spec owns", r["owner_before"])
        self.assertIn("arith", r["owner"])
        self.assertFalse(r["test_harness"].get("question"))
        start = r["run_start"]
        self.assertIsNone(start["stop"])
        self.assertNotIn("serial", start)  # no worktree probe (HA5)
        self.assertEqual(start["notes"], [])  # setup added the .claude/worktrees/ rule (HA4.1)
        self.assertNotIn("wt:", start["preflight"])
        self.assertIn("cignore:ok", start["preflight"])
        self.assertEqual(start["alerts"], [])
        self.assertTrue(start["reviewer_run"])
        self.assertEqual(r["checkout_check"]["ev"], "ruling")  # the run's first event, from the run checkout
        self.assertIn("/.claude/worktrees/", self.o.checkout)
        self.assertNotIn("lanes", r["init"])  # no lane fields: run-start alone says serial
        self.assertNotIn("serial", r["init"])
        self.assertIn("has no passing acceptance run", r["early_commit"])

    def test_a_claude_code_run_keeps_its_record_in_the_git_dir(self):
        # RC2.1: nothing of a Claude Code run goes under <root>/.temper/runs/ or briefs/
        for sub in ("runs", "briefs", "pr"):
            self.assertFalse(os.path.exists(os.path.join(self.o.root, ".temper", sub)), sub)
        folder = os.path.join(self.o.root, ".git", "temper-records")
        self.assertTrue(os.path.isfile(os.path.join(folder, "runs", self.o.run_id, "run.jsonl")))
        self.assertTrue(os.listdir(os.path.join(folder, "briefs", self.o.run_id)))

    def test_the_git_dir_record_folder_holds_only_its_directories_and_shadows_no_branch(self):
        # RC2.1: git checks $GIT_DIR/temper/<x> before refs/heads/temper/<x>, so the record folder's top
        # level holds only the directories runs, briefs and pr, and the run branch still resolves.
        top = self.r["record_folder_top"]
        self.assertTrue(set(n for n, _ in top) <= set(("runs", "briefs", "pr")), top)
        self.assertIn(("runs", True), top)
        self.assertTrue(all(is_dir for _, is_dir in top), top)
        self.assertTrue(self.o.branch.startswith("temper/"), self.o.branch)
        sha, err = self.r["short_branch"]
        self.assertEqual(sha, self.r["head"])
        self.assertNotIn("ambiguous", err)
        self.assertEqual(err.strip(), "")

    def test_tasks_run_one_at_a_time_in_the_run_checkout_and_finish_linearly(self):
        r = self.r
        self.assertEqual(r["next1"]["start"], [1])
        self.assertEqual(r["next2"]["start"], [2])
        self.assertEqual(r["next3a"]["start"], [3])
        self.assertEqual(r["next4"]["start"], [4])
        l1, l2 = r["start1"], r["start2"]
        self.assertEqual(l1["path"], l2["path"])  # the run checkout, never a lane worktree
        self.assertEqual(l1["path"], self.o.checkout)
        self.assertEqual(l1["branch"], self.o.branch)
        self.assertIn("AR1", r["brief1"])
        self.assertEqual([(x["task"], x["status"]) for x in (r["finish1"], r["finish2"], r["finish3"])],
                         [(1, "finished"), (2, "finished"), (3, "finished")])
        finishes = [e["task"] for e in r["live"] if e["ev"] == "finish"]
        self.assertEqual(finishes, [1, 2, 3])
        self.assertEqual(r["merges"], "")
        self.assertEqual(r["subjects"], [
            "docs: spec for %s" % SLUG,
            "docs: plan for %s" % SLUG,
            "feat: add two numbers (task 1)",
            "fix: reject anything that is not a number (task 1, round 2)",
            "feat: multiply two numbers (task 2)",
            "feat: the mean of a list of numbers (task 3)",
            "feat: the one-line product report (task 4)",
            "fix: compute the product once (task 4, round 2)",
            "docs: doc-sync",
        ])
        self.assertEqual(r["pushed"], r["head"])

    def test_fix_round_blocker_and_resume(self):
        r = self.r
        self.assertEqual(r["dispose1a"]["open"], 1)
        self.assertTrue(r["reviewed1a"]["fix_round"])
        self.assertEqual(r["dispose1b"]["open"], 0)
        self.assertFalse(r["reviewed1b"]["fix_round"])
        self.assertEqual(sorted(d["outcome"] for d in r["dispose2"]["dispositions"]), ["advisory", "defer"])
        self.assertEqual(r["dispose4b"]["open"], 1)
        self.assertIn("review cap", r["reviewed4b"]["blocker"])
        self.assertEqual(r["reviewed4b"]["status"], "blocked")
        res = r["resume"]
        self.assertEqual(res["mode"], "warm")
        self.assertEqual(res["finished"], [1, 2])
        self.assertEqual(res["resume"], [3])
        self.assertEqual(len(res["saved"]), 1)
        self.assertTrue(os.path.exists(os.path.join(self.o.root, res["saved"][0])))
        self.assertEqual(r["lane3_status_after_resume"], "")
        self.assertTrue(r["show_stopped"].strip())
        self.assertEqual(r["next3"]["running"], [3])
        self.assertEqual(r["next3"]["blocked"], [])  # task 4 has not started yet
        self.assertTrue(r["next_done"]["done"])
        self.assertEqual(r["next_done"]["blocked"], [4])

    def test_final_review_per_reviewer(self):
        r = self.r
        self.assertEqual(r["dispose_main"]["open"], 0)
        self.assertEqual([d["outcome"] for d in r["dispose_main"]["dispositions"]], ["advisory"])
        self.assertEqual(r["second_family"]["status"], "ran")
        self.assertEqual(r["dispose_sf"]["open"], 0)
        run_dir = self.o.run_dir
        self.assertTrue(os.path.exists(os.path.join(run_dir, "dispose-final-main.json")))
        self.assertTrue(os.path.exists(os.path.join(run_dir, "dispose-final-second-family.json")))
        self.assertFalse(r["tamper_final"]["open"])
        cfg = r["status_final"]["config_base"]
        self.assertTrue(cfg)
        self.assertEqual(r["approval_passed"], cfg)  # here the later of approval and base is config_base
        self.assertEqual(r["clamped"], [cfg, cfg])  # later commits are clamped back to it
        self.assertEqual(len(r["staged"]), 1)

    # --- the PR body (FL13) -------------------------------------------------
    def test_pr_body_sections_in_order(self):
        body = self.r["body"]
        titles = re.findall(r"^## (\d+)\. (.+)$", body, re.M)
        self.assertEqual(titles, [("1", "What changed, and how to try it"), ("2", "Needs your attention"),
                                  ("3", "Decisions"), ("4", "Spec changes"), ("5", "Advisory findings"),
                                  ("6", "Deferred work"), ("7", "Run summary")])
        attention = self.section("Needs your attention")
        self.assertTrue(attention[0].startswith("- **Blocker (task 4):** commits "), attention)
        self.assertIn("review cap", attention[0])
        self.assertNotIn("Nothing needs your attention.", attention)
        decisions = "\n".join(self.section("Decisions"))
        self.assertIn("Task 3: mean([]) raises ValueError — AR3 is silent on empty input", decisions)
        self.assertIn("uncommitted edits saved and cleared", decisions)
        self.assertIn("GLOSSARY.md", "\n".join(self.section("Spec changes")))
        advisory = "\n".join(self.section("Advisory findings"))
        self.assertIn("mul has no docstring", advisory)
        self.assertIn("mean could start from the first value", advisory)
        self.assertIn("#12 old_total fails on None values", "\n".join(self.section("Deferred work")))
        summary = "\n".join(self.section("Run summary"))
        self.assertIn("Gear 3 feature", summary)
        self.assertIn("Second-family reviewer: ran", summary)
        self.assertIn(".git/temper-records/runs/%s/" % self.o.run_id, summary)  # Claude Code: the git dir (RC2.1)
        self.assertEqual(self.r["pr_number"], 7)
        cmds = self.r["rendered"]["commands"]
        self.assertTrue(cmds[0].startswith("git push -u origin %s" % self.o.branch))
        self.assertIn("--base main", cmds[1])
        self.assertTrue(self.r["rendered"]["blocked"])  # task 4: the PR opens as a draft
        self.assertIn("gh pr create --draft", cmds[1])
        self.assertIn("--title '[Blocked] ", cmds[1])
        self.assertNotIn("after", self.r["rendered"])  # no lanes-off announcement pending in this run

    # --- the compact record (RC5) -------------------------------------------
    def test_compact_record_matches_what_happened(self):
        r = self.r
        self.assertFalse(r["live_left"])
        head = r["compact"][0]
        self.assertEqual((head["k"], head["run"]), ("run", self.o.run_id))
        self.assertEqual((head["gear"], head["cls"], head["harness"]), (3, "feature", "claude"))
        self.assertEqual((head["out"], head["pr"]), ("pr-open", 7))
        self.assertEqual(head["resumes_warm"], 1)
        self.assertEqual(head["plan_tasks"], 4)
        self.assertEqual(head["tasks"], 4)
        tasks = {line["task"]: line for line in self.compact("t") if line["task"]}
        self.assertEqual(sorted(tasks), [1, 2, 3, 4])
        roles = lambda n: [(a["r"], a.get("x", 0)) for a in tasks[n]["a"]]
        self.assertEqual(roles(1), [("builder", 0), ("reviewer", 0), ("builder", 1), ("reviewer", 1)])
        self.assertEqual(roles(4), [("builder", 0), ("reviewer", 0), ("builder", 1), ("reviewer", 1)])
        self.assertEqual(roles(3), [("builder", 0), ("reviewer", 0)])
        self.assertEqual(tasks[3]["a"][0]["n"], 2)  # the fresh worker after the crash
        for n in (1, 2, 3):
            self.assertTrue(tasks[n]["fin"], n)
        self.assertNotIn("fin", tasks[4])
        self.assertEqual(len(tasks[1]["commits"]), 2)  # the task commit and its fix round
        self.assertEqual(len(tasks[4]["commits"]), 2)
        self.assertEqual(len(tasks[3]["commits"]), 1)
        self.assertEqual([tm["kind"] for tm in tasks[1]["tamper"]], ["clean", "clean"])
        # findings: task 1 round 1 (fix), task 2 (advisory, defer), task 4 rounds 1 and 2, final (advisory)
        f = lambda n: [(x["round"], x["out"]) for x in self.compact("f", task=n)]
        self.assertEqual(f(1), [(1, "fix")])
        self.assertEqual(sorted(f(2)), [(1, "advisory"), (1, "defer")])
        self.assertEqual(f(4), [(1, "fix"), (2, "fix")])
        ids4 = {x["id"] for x in self.compact("f", task=4)}
        self.assertEqual(len(ids4), 1)  # the same defect, still open in round 2
        self.assertEqual(f(3), [])
        self.assertEqual(f(0), [(1, "advisory")])
        ev = lambda name, **kw: self.compact("e", ev=name, **kw)
        self.assertEqual(len(ev("ruling", ruling="mean([]) raises ValueError", task=3)), 1)
        self.assertEqual(len(ev("ruling", ruling="uncommitted edits saved and cleared")), 1)
        blockers = ev("blocker")
        self.assertEqual([(b["task"], "review cap" in b["sum"]) for b in blockers], [(4, True)])
        self.assertEqual([d.get("kind") for d in ev("defer")], ["staged", "issue"])
        self.assertEqual(ev("defer", kind="issue")[0]["issue"], 12)
        self.assertEqual([(g["which"], g["out"]) for g in ev("gate")], [("spec", "approved"), ("pr", "opened")])
        self.assertEqual(len(ev("spec.change")), 1)
        self.assertEqual(ev("stop"), [])

    # --- what was run ---------------------------------------------------------
    def test_no_bulk_staging_in_any_git_command(self):
        calls = self.r["git_calls"]
        self.assertGreater(len(calls), 50)
        explicit = commits = 0
        for idx, args in calls:
            sub, rest = git_subcommand(args)
            if sub not in ("add", "commit"):
                continue
            bulk = bulk_staging(sub, rest)
            if idx:
                # Only temper_run's tree hash (`_tree_hash`, for the accept gate) and salvage stage in bulk,
                # and only into a throwaway index file, never the repo's index.
                self.assertTrue(os.path.basename(idx).startswith("temper-index-"),
                                "git %s on an unexpected index %r: %r" % (sub, idx, args))
                continue
            self.assertEqual(bulk, [], "bulk staging on the real index: git %r" % ([a for a, _ in args],))
            if sub == "add":
                self.assertIn("--", [a for a, _ in rest], args)
                explicit += 1
            else:
                commits += 1
        self.assertGreater(explicit, 10)
        self.assertGreater(commits, 10)

    def test_bulk_staging_detector(self):
        flagged = lambda sub, *args: bulk_staging(sub, [(a, a.endswith("/")) for a in args])
        for args in (("-A",), ("--all",), ("-u",), ("--update",), ("-Au",), ("--", "."), ("--", "src/"),
                     ("--", "*.py"), ("--", ":/"), ("docs/",)):
            self.assertTrue(flagged("add", *args), args)
        for args in (("-a", "-m", "x"), ("--all",), ("-am", "x")):
            self.assertTrue(flagged("commit", *args), args)
        self.assertEqual(flagged("add", "--", "calc/add.py", "tests/test_add.py"), [])
        self.assertEqual(flagged("commit", "-q", "-F", "-", "--", "calc/add.py"), [])
        self.assertEqual(flagged("commit", "-q", "-m", "docs: plan", "--trailer", "Temper-Task: docs"), [])

    def test_gh_never_merges(self):
        calls = self.r["gh_calls"]
        self.assertFalse([c for c in calls if c[:2] == ["pr", "merge"]], calls)
        self.assertIn(["api", "user"], calls)
        self.assertTrue([c for c in calls if c[:2] == ["issue", "create"]])
        self.assertEqual(len([c for c in calls if c[:2] == ["pr", "create"]]), 1)


PLAN_ONE = """# Plan: %(title)s

## Task 1: %(title)s

- **Goal:** %(title)s
- **Spec:** %(spec)s
- **Files:** `calc/half.py`
- **Tests:** half(4) is 2
- **Acceptance:**
  ```
  %(py)s -c "from calc.half import half; assert half(4) == 2"
  ```
- **Tier:** standard (small)
- **Depends:** none

## Decisions made while planning

- none
"""


class FinalRoundLimit(unittest.TestCase):
    """RV7, replaying PR #17: the PR's final review rounds are counted over its runs, and after
    round 2 temper stops and asks while something that matters is open."""

    def start_run(self, o, slug, klass):
        o.run_id = o.record("new", slug, "--harness", "claude-code").strip()
        if o.checkout is None:
            o.checkout = os.path.join(o.root, ".claude", "worktrees", o.run_id)
            o.git("worktree", "add", "-b", "temper/pr-%s" % o.run_id, o.checkout, "origin/main")
        o.models = o.run("run-start", o.run_id, "--gear", "2", "--class", klass, "--harness", "claude-code",
                         "--source", "halve numbers")["models"]
        o.plan = os.path.join(o.checkout, ".temper", "plan-%s.md" % o.run_id)
        write(o.plan, PLAN_ONE % {"title": slug, "spec": "[arith#AR1]", "py": shlex.quote(PY)})
        o.run("init", o.run_id, "--plan", o.plan, "--gear", "2")

    def build(self, o, text):
        o.run("start", o.run_id, "1")
        write(os.path.join(o.checkout, "calc/half.py"), text)
        o.dispatch(1, "builder")
        o.accept(1)
        o.commit(1, "feat", "halve", ["calc/half.py"])
        o.tamper(1)
        o.review(1, 1, [])
        o.finish(1)

    def final_review(self, o, *findings):
        o.tamper("final")
        path = os.path.join(o.run_dir, "verdict-final.json")
        write(path, json.dumps({"findings": list(findings)}))
        o.run("dispose", o.run_id, "final", "--reviewer", "main", "--verdict", path)
        return o.run("final-round", o.run_id, ok=(0, 1))

    def fix(self, o, text, ok=0):
        write(os.path.join(o.checkout, "calc/half.py"), text)
        o.accept("final")  # no test_command here: the task's acceptance commands
        return o.sh(RUN_CMD + ["--repo", o.checkout, "commit", o.run_id, "final", "--type", "fix", "--subject",
                               "fix half", "--path", "calc/half.py"], o.root, ok=(ok,))

    def render(self, o, *extra, ok=0):
        return o.sh(PR_CMD + ["render", o.run_id, "--repo", o.checkout, *extra], o.root, ok=(ok,))

    def test_two_rounds_then_the_user_decides_and_a_follow_up_does_not_reset_the_count(self):
        tmp = tempfile.mkdtemp(prefix="temper-e2e-")
        self.addCleanup(shutil.rmtree, tmp, True)
        with temp_git_repo() as repo:
            o = Orchestrator(tmp)
            o.root = os.path.realpath(repo)
            o.git("branch", "-M", "main")
            write(os.path.join(o.root, ".gitignore"), ".temper/\n.claude/worktrees/\n__pycache__/\n")
            write(os.path.join(o.root, "calc/__init__.py"), "")
            o.git("add", "--", ".gitignore", "calc/__init__.py")
            o.git("commit", "-q", "-m", "project")
            bare = os.path.join(tmp, "origin.git")
            o.git("init", "-q", "--bare", bare)
            o.git("remote", "add", "origin", bare)
            o.git("push", "-q", "-u", "origin", "main")
            bug = finding("calc/half.py:2", "return x // 2", "half drops the remainder")
            nit = finding("calc/half.py:1", "def half(x):", "x is a short name", effect="style", matters="no",
                          reason="clear in a one-line function")

            # run 1: round 1 finds something that matters, and it is fixed without asking
            self.start_run(o, "halve", "feature")
            first = o.run_id
            self.build(o, "def half(x):\n    return x // 2\n")
            res = self.final_review(o, bug, nit)
            self.assertEqual((res["rounds"], len(res["open"]), res["stop"]), (1, 1, None))
            self.assertIn("still has 1 finding(s) to fix", self.render(o, ok=2).stderr)
            self.fix(o, "def half(x):\n    return x // 2\n\n\n# halves x\n")
            # round 2: still open, so temper stops and holds the next fix and the PR body
            res = self.final_review(o, bug, nit)
            self.assertEqual(res["rounds"], 2)
            self.assertEqual(res["stop"]["options"], ["ship", "cut", "rethink"])
            self.assertEqual(res["growth"], {"first_review": {"added": 2, "removed": 0},
                                             "now": {"added": 5, "removed": 0}})
            self.assertIn("needs the user's yes", self.fix(o, "def half(x):\n    return x / 2\n", ok=2).stderr)
            o.git("-C", o.checkout, "checkout", "-q", "--", "calc/half.py")
            self.assertIn("final-round", self.render(o, ok=2).stderr)
            # the user ships: what is open leads the PR
            o.run("final-round", o.run_id, "--answer", "ship", "--recommended", "cut", "--wait", "60")
            body = self.render(o).stdout
            self.assertIn("**Blocker:** half drops the remainder", body)
            self.assertIn("x is a short name (clear in a one-line function)", body)
            o.run("end", o.run_id, "--outcome", "pr-open", "--pr", "7")
            o.record("compact", o.run_id)

            # a follow-up on the same branch: its first final review runs unasked, then it stops at once
            self.start_run(o, "halve-again", "follow-up")
            self.build(o, "def half(x):\n    # exact\n    return x // 2\n")
            res = self.final_review(o, dict(bug, location="calc/half.py:3"))
            self.assertEqual((res["rounds"], res["uncounted"], res["waiting"]), (3, [], []))
            self.assertEqual(res["growth"]["first_review"], {"added": 2, "removed": 0})
            self.assertTrue(res["stop"])
            fixed = "def half(x):\n    return x / 2\n"
            self.fix(o, fixed, ok=2)
            o.git("-C", o.checkout, "checkout", "-q", "--", "calc/half.py")
            self.assertEqual(o.run("final-round", o.run_id, "--answer", "cut", "--recommended", "cut")["answer"], "cut")
            self.fix(o, fixed)
            res = self.final_review(o)
            self.assertEqual((res["rounds"], res["open"], res["stop"]), (4, [], None))
            body = self.render(o, "--run", first).stdout
            self.assertIn("x is a short name (clear in a one-line function)", body)


if __name__ == "__main__":
    unittest.main()
