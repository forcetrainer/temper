import json
import os
import subprocess
import sys
import tempfile
import shutil
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import temper_preflight as pf  # noqa: E402
from helpers import temp_git_repo  # noqa: E402


def g(repo, *args):
    return subprocess.run(["git", *args], cwd=repo, check=True, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, universal_newlines=True).stdout


def gh_ok(repo, args, timeout=None):
    return 0, "", ""


def gh_bad(repo, args, timeout=None):
    return 1, "", "not logged in"


def refs(repo):
    return g(repo, "for-each-ref", "--format=%(refname) %(objectname)")


def probe(result, name):
    return next(p for p in result["probes"] if p["name"] == name)


class Env:
    """A repo with a temp bare remote, .temper/ ignored, clean tree."""

    def __enter__(self):
        self.cm = temp_git_repo()
        self.repo = self.cm.__enter__()
        self.bare = tempfile.mkdtemp(prefix="temper-bare-")
        subprocess.run(["git", "init", "-q", "--bare", self.bare], check=True)
        g(self.repo, "remote", "add", "origin", self.bare)
        with open(os.path.join(self.repo, ".gitignore"), "w") as fh:
            fh.write(".temper/\n")
        g(self.repo, "add", ".gitignore")
        g(self.repo, "commit", "-q", "-m", "ignore")
        return self

    def __exit__(self, *exc):
        shutil.rmtree(self.bare, ignore_errors=True)
        return self.cm.__exit__(*exc)


class PreflightTests(unittest.TestCase):
    def test_all_probes_pass(self):
        with Env() as e:
            r = pf.run_preflight(e.repo, gh=gh_ok, reviewer_cmd="python3")
            self.assertEqual([p["status"] for p in r["probes"]], [pf.PASS] * 7, r["probes"])
            self.assertFalse(r["stop"])
            self.assertNotIn("serial", r)
            self.assertEqual(r["notes"], [])
            self.assertEqual(r["alerts"], [])
            self.assertTrue(r["reviewer_run"])

    def test_reviewer_unconfigured_is_skipped_not_pass(self):
        with Env() as e:
            r = pf.run_preflight(e.repo, gh=gh_ok)
            self.assertEqual(probe(r, "reviewer")["status"], pf.SKIPPED)
            self.assertFalse(r["reviewer_run"])
            self.assertFalse(r["stop"])
            r = pf.run_preflight(e.repo, gh=gh_ok, reviewer_cmd="no-such-reviewer-cmd")
            self.assertEqual(probe(r, "reviewer")["status"], pf.FAIL)
            self.assertFalse(r["stop"])

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root ignores permissions")
    def test_unwritable_git_stops_with_fix(self):
        with Env() as e:
            paths = [os.path.join(e.repo, ".git", d) for d in ("objects", "refs")]
            try:
                for p in paths:
                    os.chmod(p, 0o555)
                r = pf.run_preflight(e.repo, gh=gh_ok)
            finally:
                for p in paths:
                    os.chmod(p, 0o755)
            p = probe(r, "git_writable")
            self.assertEqual(p["status"], pf.FAIL)
            self.assertIn(".git", p["fix"])
            self.assertTrue(r["stop"])
            self.assertTrue(r["stop_fixes"])

    def test_missing_ignore_rule_stops(self):
        with temp_git_repo() as repo:
            r = pf.run_preflight(repo, gh=gh_ok)
            p = probe(r, "ignore_rule")
            self.assertEqual(p["status"], pf.FAIL)
            self.assertIn(".gitignore", p["fix"])
            self.assertTrue(r["stop"])

    def test_missing_ignore_rule_fix_says_to_commit_and_push_setup(self):
        with temp_git_repo() as repo:
            p = probe(pf.run_preflight(repo, gh=gh_ok), "ignore_rule")
            self.assertIn("committed and pushed to the default branch", p["fix"])
            self.assertIn("open a PR", p["fix"])

    def test_dirty_tree_stops(self):
        with Env() as e:
            with open(os.path.join(e.repo, "README.md"), "a") as fh:
                fh.write("change\n")
            r = pf.run_preflight(e.repo, gh=gh_ok)
            self.assertEqual(probe(r, "clean_tree")["status"], pf.FAIL)
            self.assertTrue(r["stop"])

    def test_untracked_file_is_dirty(self):
        with Env() as e:
            with open(os.path.join(e.repo, "new.txt"), "w") as fh:
                fh.write("x")
            r = pf.run_preflight(e.repo, gh=gh_ok)
            self.assertEqual(probe(r, "clean_tree")["status"], pf.FAIL)

    def test_stderr_warnings_do_not_make_tree_dirty(self):
        warning = "warning: could not open directory '.env.example': Operation not permitted\n"

        def fake_git(repo, args, timeout=None):
            if args[:2] == ["status", "--porcelain"]:
                return 0, "", warning
            return pf.run_git(repo, args, timeout or 30)

        with Env() as e:
            r = pf.run_preflight(e.repo, gh=gh_ok, git=fake_git)
            self.assertEqual(probe(r, "clean_tree")["status"], pf.PASS)
            self.assertFalse(r["stop"])

        def dirty_git(repo, args, timeout=None):
            if args[:2] == ["status", "--porcelain"]:
                return 0, " M a.py\n", warning
            return pf.run_git(repo, args, timeout or 30)

        with Env() as e:
            r = pf.run_preflight(e.repo, gh=gh_ok, git=dirty_git)
            self.assertEqual(probe(r, "clean_tree")["status"], pf.FAIL)

    def test_failing_status_stops_with_fix(self):
        def bad_git(repo, args, timeout=None):
            if args[:2] == ["status", "--porcelain"]:
                return 128, "", "fatal: broken"
            return pf.run_git(repo, args, timeout or 30)

        with Env() as e:
            r = pf.run_preflight(e.repo, gh=gh_ok, git=bad_git)
            self.assertEqual(probe(r, "clean_tree")["status"], pf.FAIL)
            self.assertTrue(r["stop"])

    def test_no_worktrees_probe(self):
        seen = []

        def spy(repo, args, timeout=None):
            seen.append(list(args))
            return pf.run_git(repo, args, timeout or 30)

        with Env() as e:
            for harness in (None, "codex", "claude-code"):
                r = pf.run_preflight(e.repo, gh=gh_ok, git=spy, harness=harness)
                self.assertNotIn("worktrees", [p["name"] for p in r["probes"]])
                self.assertNotIn("wt:", r["summary"])
                self.assertNotIn("serial", r)
        self.assertFalse([a for a in seen if a[0] == "worktree"])
        self.assertFalse(hasattr(pf, "probe_worktrees"))

    def test_claude_worktrees_ignore_missing_is_noted_not_a_stop(self):
        with Env() as e:
            r = pf.run_preflight(e.repo, gh=gh_ok, harness="claude-code")
            p = probe(r, "claude_ignore")
            self.assertEqual(p["status"], pf.FAIL)
            self.assertIn(".claude/worktrees/", p["detail"])
            self.assertIn("re-run setup", p["fix"])
            self.assertIn("add `.claude/worktrees/` to .gitignore", p["fix"])
            self.assertFalse(r["stop"])
            self.assertEqual(r["stop_fixes"], [])
            self.assertEqual(r["alerts"], [])
            self.assertEqual(r["notes"], [p["fix"]])
            self.assertIn("cignore:FAIL", r["summary"])

    def test_claude_worktrees_ignore_present_passes(self):
        with Env() as e:
            with open(os.path.join(e.repo, ".gitignore"), "a") as fh:
                fh.write(".claude/worktrees/\n")
            g(e.repo, "commit", "-q", "-am", "ignore worktrees")
            r = pf.run_preflight(e.repo, gh=gh_ok, harness="claude-code")
            self.assertEqual(probe(r, "claude_ignore")["status"], pf.PASS)
            self.assertEqual(r["notes"], [])
            self.assertFalse(r["stop"])

    def test_claude_worktrees_ignore_not_probed_on_codex(self):
        with Env() as e:
            for harness in ("codex", None):
                r = pf.run_preflight(e.repo, gh=gh_ok, harness=harness)
                self.assertNotIn("claude_ignore", [p["name"] for p in r["probes"]])
                self.assertEqual(r["notes"], [])

    def test_cli_notes_the_claude_worktrees_rule_and_exits_0(self):
        script = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                              "scripts", "temper_preflight.py")
        bindir = tempfile.mkdtemp(prefix="temper-bin-")
        self.addCleanup(shutil.rmtree, bindir, True)
        os.symlink(shutil.which("git"), os.path.join(bindir, "git"))
        with open(os.path.join(bindir, "gh"), "w") as fh:
            fh.write("#!/bin/sh\nexit 0\n")
        os.chmod(os.path.join(bindir, "gh"), 0o755)
        env = dict(os.environ, PATH=bindir)
        with Env() as e:
            proc = subprocess.run([sys.executable, script, "--repo", e.repo, "--harness", "claude-code"],
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True, env=env)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("note: re-run setup", proc.stdout)

    def test_gh_failure_alerts_and_continues(self):
        with Env() as e:
            r = pf.run_preflight(e.repo, gh=gh_bad)
            self.assertEqual(probe(r, "gh")["status"], pf.FAIL)
            self.assertIn("gh", r["alerts"])
            self.assertFalse(r["stop"])

    def test_push_dry_run_failure_alerts_and_continues(self):
        with Env() as e:
            shutil.rmtree(e.bare)
            r = pf.run_preflight(e.repo, gh=gh_ok)
            self.assertEqual(probe(r, "push")["status"], pf.FAIL)
            self.assertEqual(probe(r, "network")["status"], pf.FAIL)
            self.assertIn("push", r["alerts"])
            self.assertTrue(r["stale_base"])
            self.assertFalse(r["stop"])

    def test_gh_missing_is_failure_not_crash(self):
        with Env() as e:
            r = pf.run_preflight(e.repo, gh=lambda repo, a, timeout=None: (127, "", "gh not found"))
            self.assertIn("gh", r["alerts"])

    def test_summary_fits_run_start_field(self):
        with Env() as e:
            r = pf.run_preflight(e.repo, gh=gh_bad)
            self.assertLessEqual(len(r["summary"]), 100)
            self.assertNotIn("\n", r["summary"])
            self.assertIn("gh:FAIL", r["summary"])
            import temper_record
            ev = {"v": 1, "t": 0, "ev": "run.start", "gear": 3, "class": "feature",
                  "harness": "claude", "preflight": r["summary"]}
            try:
                temper_record.validate_event(ev)
            except temper_record.RecordError as exc:
                self.fail("summary rejected by run.start schema: %s" % exc)

    def test_no_probe_changes_branches_or_refs(self):
        with Env() as e:
            before = refs(e.repo)
            wt_before = g(e.repo, "worktree", "list")
            pf.run_preflight(e.repo, gh=gh_ok)
            self.assertEqual(refs(e.repo), before)
            self.assertEqual(g(e.repo, "worktree", "list"), wt_before)
            # the dry run pushed nothing
            self.assertEqual(g(e.bare, "for-each-ref").strip(), "")
            # no scratch worktree metadata or loose scratch objects left
            self.assertFalse(os.path.isdir(os.path.join(e.repo, ".git", "worktrees"))
                             and os.listdir(os.path.join(e.repo, ".git", "worktrees")))

    def test_cli_exit_codes(self):
        script = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                              "scripts", "temper_preflight.py")
        # a PATH holding only git, so the real gh and its config are never reached
        bindir = tempfile.mkdtemp(prefix="temper-bin-")
        self.addCleanup(shutil.rmtree, bindir, True)
        os.symlink(shutil.which("git"), os.path.join(bindir, "git"))
        env = dict(os.environ, PATH=bindir)
        with temp_git_repo() as repo:  # no ignore rule: stop
            proc = subprocess.run([sys.executable, script, "--repo", repo], stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, universal_newlines=True, env=env)
            self.assertEqual(proc.returncode, 1)
            self.assertIn(".gitignore", proc.stderr)


def loose_count(repo):
    return g(repo, "count-objects", "-v").split("count:")[1].split()[0]


def fake_bin(name, body):
    d = tempfile.mkdtemp(prefix="temper-fakebin-")
    path = os.path.join(d, name)
    with open(path, "w") as fh:
        fh.write("#!/bin/sh\n" + body + "\n")
    os.chmod(path, 0o755)
    return d


class HardeningTests(unittest.TestCase):
    def test_no_scratch_objects_or_refs_after_success(self):
        with Env() as e:
            before, rb = loose_count(e.repo), refs(e.repo)
            pf.run_preflight(e.repo, gh=gh_ok)
            self.assertEqual(loose_count(e.repo), before)
            self.assertEqual(refs(e.repo), rb)

    def test_cleanup_after_exception_mid_probe(self):
        def boom(repo, args, timeout=None):
            rc = pf.run_git(repo, args, timeout or 30)
            if args[0] == "update-ref" and args[1] != "-d":
                raise KeyboardInterrupt()
            return rc

        with Env() as e:
            before, rb = loose_count(e.repo), refs(e.repo)
            with self.assertRaises(KeyboardInterrupt):
                pf.probe_git_writable(e.repo, boom)
            self.assertEqual(loose_count(e.repo), before)
            self.assertEqual(refs(e.repo), rb)

    def test_push_skips_hooks(self):
        seen = []

        def spy(repo, args, timeout=None):
            seen.append(list(args))
            return pf.run_git(repo, args, timeout or 30)

        with Env() as e:
            pf.run_preflight(e.repo, gh=gh_ok, git=spy)
        push = next(a for a in seen if a[0] == "push")
        self.assertIn("--no-verify", push)
        self.assertIn("--dry-run", push)

    def test_pre_push_hook_not_run(self):
        with Env() as e:
            hook = os.path.join(e.repo, ".git", "hooks", "pre-push")
            marker = os.path.join(e.repo, ".git", "hook-ran")
            with open(hook, "w") as fh:
                fh.write("#!/bin/sh\ntouch '%s'\nexit 1\n" % marker)
            os.chmod(hook, 0o755)
            r = pf.run_preflight(e.repo, gh=gh_ok)
            self.assertFalse(os.path.exists(marker))
            self.assertEqual(probe(r, "push")["status"], pf.PASS)

    def test_env_suppresses_prompts(self):
        env = pf._env({})
        self.assertEqual(env["GIT_TERMINAL_PROMPT"], "0")
        self.assertEqual(env["GH_PROMPT_DISABLED"], "1")
        self.assertTrue(env["GIT_ASKPASS"].endswith("false"))
        self.assertEqual(env["GIT_SSH_COMMAND"], "ssh -o BatchMode=yes")
        env = pf._env({"GIT_SSH_COMMAND": "ssh -i key"})
        self.assertEqual(env["GIT_SSH_COMMAND"], "ssh -i key")
        env = pf._env({"GIT_SSH": "/x/ssh"})
        self.assertNotIn("GIT_SSH_COMMAND", env)

    def test_core_ssh_command_left_alone(self):
        with Env() as e:
            self.assertEqual(pf._env({"PATH": os.environ["PATH"]}, repo=e.repo)["GIT_SSH_COMMAND"],
                             "ssh -o BatchMode=yes")
            g(e.repo, "config", "--local", "core.sshCommand", "ssh -i mine")
            self.assertNotIn("GIT_SSH_COMMAND", pf._env({"PATH": os.environ["PATH"]}, repo=e.repo))

    def test_user_stale_worktree_metadata_survives(self):
        with Env() as e:
            stale = tempfile.mkdtemp(prefix="temper-stale-")
            self.addCleanup(shutil.rmtree, stale, True)
            wt = os.path.join(stale, "w")
            g(e.repo, "worktree", "add", "--detach", wt, "HEAD")
            shutil.rmtree(wt)  # now stale (prunable)
            admin = os.path.join(e.repo, ".git", "worktrees")
            self.assertEqual(len(os.listdir(admin)), 1)
            kept = os.listdir(admin)
            pf.run_preflight(e.repo, gh=gh_ok)
            self.assertEqual(os.listdir(admin), kept)

    def test_subprocess_sees_env_and_closed_stdin(self):
        d = fake_bin("git", 'echo "$GIT_TERMINAL_PROMPT $GH_PROMPT_DISABLED"; /bin/cat; echo done')
        self.addCleanup(shutil.rmtree, d, True)
        with mock.patch.dict(os.environ, {"PATH": d}):
            rc, out, _ = pf.run_git(tempfile.gettempdir(), ["x"], 5)
        self.assertEqual((rc, out), (0, "0 1\ndone\n"))

    def test_timeout_and_missing_binary(self):
        d = fake_bin("git", "exec /bin/sleep 5")
        d2 = fake_bin("gh", "exec /bin/sleep 5")
        empty = tempfile.mkdtemp()
        for x in (d, d2, empty):
            self.addCleanup(shutil.rmtree, x, True)
        with mock.patch.dict(os.environ, {"PATH": d + os.pathsep + d2}):
            rc, _, err = pf.run_git(tempfile.gettempdir(), ["status"], 0.2)
            self.assertEqual(rc, 124)
            self.assertIn("timed out", err)
            rc, _, err = pf.run_gh(tempfile.gettempdir(), ["api", "user"], 0.2)
            self.assertEqual(rc, 124)
        with mock.patch.dict(os.environ, {"PATH": empty}):
            rc, _, err = pf.run_git(tempfile.gettempdir(), ["status"])
            self.assertEqual(rc, 127)
            self.assertIn("install git", err)
            rc, _, err = pf.run_gh(tempfile.gettempdir(), ["api", "user"])
            self.assertEqual(rc, 127)

    def test_network_probes_use_short_timeout(self):
        seen = {}

        def spy(repo, args, timeout=None):
            seen[args[0]] = timeout
            return pf.run_git(repo, args, timeout or 30)

        ghseen = []
        with Env() as e:
            pf.run_preflight(e.repo, git=spy, gh=lambda r, a, timeout=None: (ghseen.append((a, timeout)) or (0, "", "")))
        self.assertEqual(seen["ls-remote"], 20)
        self.assertEqual(seen["push"], 20)
        self.assertEqual(seen["status"], 30)
        self.assertEqual(ghseen, [(["api", "user"], 20)])

    def test_bad_repo_dir_names_path_and_fix(self):
        with self.assertRaises(pf.PreflightError) as cm:
            pf.run_preflight("/nonexistent/temper-x", gh=gh_ok)
        self.assertIn("/nonexistent/temper-x", str(cm.exception))
        self.assertIn("--repo", str(cm.exception))
        self.assertEqual(pf.main(["--repo", "/nonexistent/temper-x"]), 2)

    def test_jsonl_rule_alone_does_not_pass_ignore(self):
        with temp_git_repo() as repo:
            with open(os.path.join(repo, ".gitignore"), "w") as fh:
                fh.write("*.jsonl\n")
            r = pf.probe_ignore_rule(repo, pf.run_git)
            self.assertEqual(r["status"], pf.FAIL)

    def test_gh_uses_api_user_only(self):
        calls = []
        pf.probe_gh(".", lambda r, a, timeout=None: (calls.append(a) or (0, "", "")))
        self.assertEqual(calls, [["api", "user"]])

    def test_reviewer_not_responding(self):
        with Env() as e:
            d = fake_bin("revcmd", "echo broken >&2; exit 3")
            self.addCleanup(shutil.rmtree, d, True)
            with mock.patch.dict(os.environ, {"PATH": d + os.pathsep + os.environ["PATH"]}):
                r = pf.run_preflight(e.repo, gh=gh_ok, reviewer_cmd="revcmd", reviewer_health="revcmd --version")
            p = probe(r, "reviewer")
            self.assertEqual(p["status"], pf.FAIL)
            self.assertIn("not responding", p["detail"])
            self.assertIn("broken", p["detail"])
            self.assertFalse(r["reviewer_run"])
            self.assertFalse(r["stop"])

    def test_reviewer_without_health_is_available_and_never_called(self):
        with Env() as e:
            marker = os.path.join(e.repo, ".git", "called")
            d = fake_bin("revcmd", "touch '%s'" % marker)
            self.addCleanup(shutil.rmtree, d, True)
            with mock.patch.dict(os.environ, {"PATH": d + os.pathsep + os.environ["PATH"]}):
                r = pf.run_preflight(e.repo, gh=gh_ok, reviewer_cmd="revcmd")
            self.assertEqual(probe(r, "reviewer")["status"], pf.PASS)
            self.assertFalse(os.path.exists(marker))

    def test_git_missing_fix_says_install_git(self):
        r = pf.probe_git_writable(".", lambda repo, a, timeout=None: (127, "", "git not found: install git"))
        self.assertIn("install git", r["fix"])
        self.assertNotIn("git init", r["fix"])

    def test_cli_exit_zero_and_json(self):
        script = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                              "scripts", "temper_preflight.py")
        bindir = tempfile.mkdtemp(prefix="temper-bin-")
        self.addCleanup(shutil.rmtree, bindir, True)
        os.symlink(shutil.which("git"), os.path.join(bindir, "git"))
        env = dict(os.environ, PATH=bindir)
        with Env() as e:
            proc = subprocess.run([sys.executable, script, "--repo", e.repo, "--json"],
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  universal_newlines=True, env=env)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            data = json.loads(proc.stdout)
            self.assertFalse(data["stop"])
            self.assertIn("gh", data["alerts"])



class ReviewerUncheckedTest(unittest.TestCase):
    """Final review round 1: with no health command the reviewer is found, not checked."""

    def test_found_not_checked_without_health_command(self):
        with Env() as e:
            r = pf.run_preflight(e.repo, gh=gh_ok, reviewer_cmd="python3")
            p = probe(r, "reviewer")
            self.assertIn("found, not checked", p["detail"])
            self.assertNotIn("respond", p["detail"].split("(")[0])
            self.assertFalse(r["reviewer_checked"])
            r = pf.run_preflight(e.repo, gh=gh_ok, reviewer_cmd="python3", reviewer_health="python3 --version")
            self.assertIn("responds", probe(r, "reviewer")["detail"])
            self.assertTrue(r["reviewer_checked"])


if __name__ == "__main__":
    unittest.main()
