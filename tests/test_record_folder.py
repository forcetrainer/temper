"""The record folder (records RC2.1): on Claude Code `temper-records/` in the git common
dir, on Codex `<root>/.temper/`; every command finds a run in either one.

Every test works in a throwaway git repo from tests/helpers.py.
"""

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(REPO, "scripts"))
sys.path.insert(0, HERE)

import temper_audit  # noqa: E402
import temper_brief  # noqa: E402
import temper_pr  # noqa: E402
import temper_record  # noqa: E402
import temper_run  # noqa: E402
import temper_setup  # noqa: E402
import temper_tamper  # noqa: E402
from helpers import temp_git_repo  # noqa: E402

RECORD = os.path.join(REPO, "scripts", "temper_record.py")
BRIEF = os.path.join(REPO, "scripts", "temper_brief.py")


def cli(cwd, *args, script=RECORD):
    return subprocess.run([sys.executable, script, *args], cwd=cwd, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, text=True)


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, text=True).stdout.strip()


def common_dir(cwd):
    return os.path.realpath(os.path.join(cwd, git(cwd, "rev-parse", "--git-common-dir")))


def new(cwd, harness, slug="x"):
    proc = cli(cwd, "new", slug, "--harness", harness)
    assert proc.returncode == 0, proc.stderr
    return proc.stdout.strip()


def where(cwd, run_id):
    proc = cli(cwd, "where", run_id)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


class ReadOnlyMainTemperTest(unittest.TestCase):
    """The bug (issue #33): a Claude Code run wrote its records under <root>/.temper/,
    which a sandboxed run checkout can't write."""

    def test_claude_code_run_writes_nothing_under_the_main_temper_folder(self):
        with temp_git_repo() as repo:
            os.makedirs(os.path.join(repo, "docs", "temper", "specs"))
            dot = os.path.join(repo, ".temper")
            os.makedirs(dot)
            os.chmod(dot, stat.S_IRUSR | stat.S_IXUSR)
            try:
                rid = new(repo, "claude-code")
                proc = cli(repo, "append", rid, '{"ev":"blocker","summary":"x"}')
                self.assertEqual(proc.returncode, 0, proc.stderr)
                proc = cli(repo, "append", rid, '{"ev":"run.end","outcome":"unfinished"}')
                self.assertEqual(proc.returncode, 0, proc.stderr)
                proc = cli(repo, "compact", rid)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                briefs = where(repo, rid)["briefs"]
                out = os.path.join(briefs, "task-1.md")
                proc = cli(repo, "adhoc", "--gear", "1", "--goal", "g", "--request", "r", "--repo", repo,
                           "--out", out, script=BRIEF)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertTrue(os.path.isfile(out))
                self.assertTrue(os.path.isfile(os.path.join(common_dir(repo), "temper-records", "runs", rid, "run.jsonl")))
                self.assertEqual(os.listdir(dot), [])
            finally:
                os.chmod(dot, stat.S_IRWXU)



def fill(path, events):
    with open(os.path.join(path, "live.jsonl"), "w", encoding="utf-8") as fh:
        fh.write("".join(json.dumps(dict(e, v=1, t=1.0)) + "\n" for e in events))


class NewTest(unittest.TestCase):
    def test_new_puts_the_run_in_the_harness_record_folder(self):
        with temp_git_repo() as repo:
            cc = new(repo, "claude-code", "a")
            self.assertTrue(os.path.isdir(os.path.join(common_dir(repo), "temper-records", "runs", cc)))
            cx = new(repo, "codex", "b")
            self.assertTrue(os.path.isdir(os.path.join(os.path.realpath(repo), ".temper", "runs", cx)))
            self.assertFalse(os.path.exists(os.path.join(repo, ".temper", "runs", cc)))
            self.assertFalse(os.path.exists(os.path.join(common_dir(repo), "temper-records", "runs", cx)))

    def test_claude_code_folder_is_temper_records_not_temper(self):
        with temp_git_repo() as repo:
            rid = new(repo, "claude-code")
            self.assertTrue(os.path.isdir(os.path.join(common_dir(repo), "temper-records", "runs", rid)))
            self.assertFalse(os.path.exists(os.path.join(common_dir(repo), "temper")))

    def test_new_without_a_harness_refuses_and_names_the_option(self):
        with temp_git_repo() as repo:
            proc = cli(repo, "new", "x")
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("--harness claude-code", proc.stderr)
            self.assertIn("--harness codex", proc.stderr)
            proc = cli(repo, "new", "x", "--harness", "claude")
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("--harness claude-code", proc.stderr)
            with self.assertRaises(temper_record.RecordError) as ctx:
                temper_record.new_run("x", cwd=repo)
            self.assertIn("--harness", str(ctx.exception))
            self.assertFalse(os.path.exists(os.path.join(repo, ".temper")))
            self.assertFalse(os.path.exists(os.path.join(common_dir(repo), "temper-records")))

    def test_new_never_reuses_an_id_from_the_other_folder(self):
        with temp_git_repo() as repo:
            now = 1700000000.0
            day = temper_record.time.strftime("%Y%m%d", temper_record.time.localtime(now))
            taken = "%s-x-aaaa" % day
            os.makedirs(os.path.join(repo, ".temper", "runs", taken))
            with mock.patch.object(temper_record.secrets, "token_hex", side_effect=["aaaa", "bbbb"]):
                rid = temper_record.new_run("x", cwd=repo, now=now, harness="claude-code")
            self.assertEqual(rid, "%s-x-bbbb" % day)
            self.assertFalse(os.path.exists(os.path.join(common_dir(repo), "temper-records", "runs", taken)))
            os.makedirs(os.path.join(common_dir(repo), "temper-records", "runs", "%s-x-cccc" % day))
            with mock.patch.object(temper_record.secrets, "token_hex", side_effect=["cccc", "dddd"]):
                rid = temper_record.new_run("x", cwd=repo, now=now, harness="codex")
            self.assertEqual(rid, "%s-x-dddd" % day)


class EitherFolderTest(unittest.TestCase):
    """A run made the old way, under <root>/.temper/runs/, is found by id everywhere."""

    def test_an_old_run_is_found_by_every_command(self):
        with temp_git_repo() as repo:
            old = temper_record.new_run("old", cwd=repo, harness="codex")
            cc = temper_record.new_run("cc", cwd=repo, harness="claude-code")
            for rid in (old, cc):
                proc = cli(repo, "append", rid, '{"ev":"run.start","gear":1,"class":"bug","harness":"claude"}')
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(cli(repo, "show", rid).returncode, 0)
                self.assertIsInstance(temper_pr.load_run(rid, repo)["events"], list)
                self.assertEqual(temper_tamper.load_amendments(rid, repo), [])
            self.assertEqual(where(repo, old)["record"], os.path.join(os.path.realpath(repo), ".temper", "runs", old))
            self.assertEqual(where(repo, cc)["record"], os.path.join(common_dir(repo), "temper-records", "runs", cc))
            listed = json.loads(cli(repo, "list").stdout)
            self.assertEqual(sorted(r["run"] for r in listed), sorted([old, cc]))
            self.assertTrue(all(r["stopped"] for r in listed))
            for rid in (old, cc):
                temper_record.append_event(rid, {"ev": "run.end", "outcome": "unfinished"}, cwd=repo)
                self.assertEqual(cli(repo, "compact", rid).returncode, 0)
            self.assertEqual(json.loads(cli(repo, "list", "--stopped").stdout), [])
            prepared = temper_record.export_prepare(cwd=repo, use_gh=False, out=os.path.join(repo, "b.jsonl"))
            self.assertIn("(2 runs", prepared["preview"])
            paths, _ = temper_audit.select_local(cwd=repo)
            self.assertEqual(len(paths), 2)
            paths, _ = temper_audit.select_local([old], cwd=repo)
            self.assertEqual(paths, [os.path.join(os.path.realpath(repo), ".temper", "runs", old, "run.jsonl")])

    def test_no_run_errors_name_both_folders(self):
        with temp_git_repo() as repo:
            rid = "20260101-gone-abcd"
            proc = cli(repo, "append", rid, '{"ev":"blocker","summary":"x"}')
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn(os.path.join(common_dir(repo), "temper-records", "runs"), proc.stderr)
            self.assertIn(os.path.join(os.path.realpath(repo), ".temper", "runs"), proc.stderr)
            self.assertIn("temper_record.py list", proc.stderr)
            with self.assertRaises(temper_pr.PRError) as ctx:
                temper_pr.load_run(rid, repo)
            self.assertIn(os.path.join(common_dir(repo), "temper-records", "runs"), str(ctx.exception))

    def test_list_by_branch_covers_both_folders(self):
        with temp_git_repo() as repo:
            a = temper_record.new_run("a", cwd=repo, harness="codex")
            b = temper_record.new_run("b", cwd=repo, harness="claude-code")
            c = temper_record.new_run("c", cwd=repo, harness="claude-code")
            for rid, branch in ((a, "temper/pr-x"), (b, "temper/pr-x"), (c, "other")):
                with open(os.path.join(temper_record.run_dir(rid, repo), "state.json"), "w") as fh:
                    json.dump({"branch": branch}, fh)
            listed = json.loads(cli(repo, "list", "--branch", "temper/pr-x").stdout)
            self.assertEqual(sorted(r["run"] for r in listed), sorted([a, b]))

    def test_pr_body_names_the_record_where_the_run_is(self):
        with temp_git_repo() as repo:
            cc = temper_record.new_run("cc", cwd=repo, harness="claude-code")
            old = temper_record.new_run("old", cwd=repo, harness="codex")
            for rid in (cc, old):
                temper_record.append_event(rid, {"ev": "run.start", "gear": 1, "class": "bug", "harness": "claude"},
                                           cwd=repo)
            line = [l for l in temper_pr._summary(temper_pr.load_run(cc, repo), cc) if "Run record" in l][0]
            self.assertIn("`%s/`" % os.path.join(".git", "temper-records", "runs", cc), line)
            line = [l for l in temper_pr._summary(temper_pr.load_run(old, repo), old) if "Run record" in l][0]
            self.assertIn("`%s/`" % os.path.join(".temper", "runs", old), line)

    def test_cleanup_looks_at_run_checkouts_with_a_record_in_either_folder(self):
        with temp_git_repo() as repo:
            root = os.path.realpath(repo)
            old = temper_record.new_run("old", cwd=repo, harness="codex")
            cc = temper_record.new_run("cc", cwd=repo, harness="claude-code")
            stray = "20260101-stray-abcd"
            for rid in (old, cc, stray):
                os.makedirs(os.path.join(root, ".claude", "worktrees", rid))
            found = dict(temper_run._cleanup_candidates(root))
            self.assertEqual(sorted(found), sorted([old, cc]))
            for rid, branch in ((old, "temper/pr-a"), (cc, "temper/pr-b")):
                with open(os.path.join(temper_record.run_dir(rid, repo), "state.json"), "w") as fh:
                    json.dump({"branch": branch}, fh)
                temper_record.append_event(rid, {"ev": "blocker", "summary": "x"}, cwd=repo)
            by_branch, _ = temper_run._live_runs_by_branch(root)
            self.assertEqual(by_branch, {"temper/pr-a": [old], "temper/pr-b": [cc]})


class MoveTest(unittest.TestCase):
    def old_run(self, repo):
        rid = temper_record.new_run("old", cwd=repo, harness="codex")
        path = temper_record.run_dir(rid, repo)
        fill(path, [{"ev": "blocker", "summary": "x"}])
        os.makedirs(os.path.join(path, "salvage"))
        with open(os.path.join(path, "salvage", "p.patch"), "w") as fh:
            fh.write("patch\n")
        return rid, path

    def test_move_takes_the_whole_folder_into_the_git_dir(self):
        with temp_git_repo() as repo:
            rid, src = self.old_run(repo)
            proc = cli(repo, "move", rid)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            dst = os.path.join(common_dir(repo), "temper-records", "runs", rid)
            self.assertEqual(json.loads(proc.stdout)["record"], dst)
            self.assertFalse(os.path.exists(src))
            for name in ("start", "live.jsonl", os.path.join("salvage", "p.patch")):
                self.assertTrue(os.path.isfile(os.path.join(dst, name)), name)
            self.assertEqual(os.listdir(os.path.dirname(dst)), [rid])  # no temporary copy left
            self.assertEqual(where(repo, rid)["harness"], "claude-code")
            # moved runs are written in their new place
            self.assertEqual(cli(repo, "append", rid, '{"ev":"blocker","summary":"y"}').returncode, 0)
            self.assertFalse(os.path.exists(src))
            # again: nothing to do
            self.assertFalse(json.loads(cli(repo, "move", rid).stdout)["moved"])

    def test_a_temporary_copy_is_never_a_run_and_is_redone(self):
        with temp_git_repo() as repo:
            rid, src = self.old_run(repo)
            base = os.path.join(common_dir(repo), "temper-records", "runs")
            tmp = os.path.join(base, "." + rid + temper_record.MOVING + "tmp")
            os.makedirs(tmp)  # an interrupted copy: half there
            with open(os.path.join(tmp, "start"), "w") as fh:
                fh.write("1\n")
            self.assertEqual(list(temper_record.list_runs(repo)), [rid])
            self.assertEqual(temper_record.find_run(rid, repo), os.path.join(os.path.realpath(repo), ".temper", "runs", rid))
            self.assertEqual(cli(repo, "move", rid).returncode, 0)
            self.assertEqual(os.listdir(base), [rid])
            self.assertTrue(os.path.isfile(os.path.join(base, rid, "live.jsonl")))

    def test_a_run_in_both_folders_is_the_git_dir_copy_and_resume_removes_the_leftover(self):
        with temp_git_repo() as repo:
            rid, src = self.old_run(repo)
            dst = os.path.join(common_dir(repo), "temper-records", "runs", rid)
            shutil.copytree(src, dst)  # the copy was complete; the delete never happened
            self.assertEqual(temper_record.find_run(rid, repo), dst)
            self.assertEqual(temper_record.list_runs(repo), {rid: dst})
            res = json.loads(cli(repo, "move", rid).stdout)
            self.assertTrue(res["removed_leftover"])
            self.assertFalse(os.path.exists(src))
            self.assertTrue(os.path.isdir(dst))

    def test_a_move_that_cannot_be_made_stops_with_the_fix(self):
        with temp_git_repo() as repo:
            rid, src = self.old_run(repo)
            os.chmod(src, stat.S_IRUSR | stat.S_IXUSR)  # can't delete what is in it: as from inside the checkout
            parent = os.path.dirname(src)
            os.chmod(parent, stat.S_IRUSR | stat.S_IXUSR)
            try:
                proc = cli(repo, "move", rid)
            finally:
                os.chmod(parent, stat.S_IRWXU)
                os.chmod(src, stat.S_IRWXU)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("ExitWorktree", proc.stderr)
            self.assertIn("main checkout", proc.stderr)
            self.assertIn("temper_record.py move %s" % rid, proc.stderr)
            # nothing lost: the git-dir copy is the run, and the next move removes the leftover
            dst = os.path.join(common_dir(repo), "temper-records", "runs", rid)
            self.assertEqual(temper_record.find_run(rid, repo), dst)
            self.assertTrue(os.path.isfile(os.path.join(dst, "live.jsonl")))
            self.assertEqual(cli(repo, "move", rid).returncode, 0)
            self.assertFalse(os.path.exists(src))

    def old_run_with_briefs(self, repo):
        rid, src = self.old_run(repo)
        old = os.path.join(os.path.realpath(repo), ".temper")
        os.makedirs(os.path.join(old, "briefs", rid))
        with open(os.path.join(old, "briefs", rid, "task-1.md"), "w") as fh:
            fh.write("brief\n")
        os.makedirs(os.path.join(old, "pr"))
        with open(os.path.join(old, "pr", rid + ".md"), "w") as fh:
            fh.write("body\n")
        return rid, src, old

    def test_move_takes_the_briefs_and_pr_body_too(self):
        with temp_git_repo() as repo:
            rid, src, old = self.old_run_with_briefs(repo)
            self.assertEqual(cli(repo, "move", rid).returncode, 0)
            w = where(repo, rid)
            self.assertTrue(os.path.isfile(os.path.join(w["briefs"], "task-1.md")))
            self.assertTrue(os.path.isfile(w["pr_body"]))
            self.assertFalse(os.path.exists(os.path.join(old, "briefs", rid)))
            self.assertFalse(os.path.exists(os.path.join(old, "pr", rid + ".md")))
            new = os.path.join(common_dir(repo), "temper-records")
            self.assertEqual(os.listdir(os.path.join(new, "briefs")), [rid])  # no temporary copy left
            self.assertEqual(os.listdir(os.path.join(new, "pr")), [rid + ".md"])

    def test_a_move_interrupted_before_the_briefs_moved_is_finished(self):
        with temp_git_repo() as repo:
            rid, src, old = self.old_run_with_briefs(repo)
            dst = os.path.join(common_dir(repo), "temper-records", "runs", rid)
            shutil.copytree(src, dst)  # the run folder moved; its briefs and PR body didn't
            res = json.loads(cli(repo, "move", rid).stdout)
            self.assertTrue(res["removed_leftover"])
            w = where(repo, rid)
            self.assertTrue(os.path.isfile(os.path.join(w["briefs"], "task-1.md")))
            self.assertTrue(os.path.isfile(w["pr_body"]))
            self.assertFalse(os.path.exists(os.path.join(old, "briefs", rid)))
            self.assertFalse(os.path.exists(os.path.join(old, "pr", rid + ".md")))
            self.assertFalse(os.path.exists(src))

    def test_a_different_run_with_the_same_id_is_never_deleted(self):
        with temp_git_repo() as repo:
            rid, src = self.old_run(repo)
            dst = os.path.join(common_dir(repo), "temper-records", "runs", rid)
            os.makedirs(dst)
            with open(os.path.join(dst, "start"), "w") as fh:
                fh.write("12.000\n")  # another run's start
            proc = cli(repo, "move", rid)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("start", proc.stderr)
            self.assertIn("temper_record.py move %s" % rid, proc.stderr)
            self.assertTrue(os.path.isfile(os.path.join(src, "live.jsonl")))
            self.assertTrue(os.path.isfile(os.path.join(dst, "start")))

    def test_a_symlink_at_the_destination_is_never_followed(self):
        with temp_git_repo() as repo:
            rid, src = self.old_run(repo)
            base = os.path.join(common_dir(repo), "temper-records", "runs")
            os.makedirs(base)
            elsewhere = tempfile.mkdtemp(prefix="temper-elsewhere-")
            self.addCleanup(shutil.rmtree, elsewhere, True)
            shutil.copytree(src, os.path.join(elsewhere, "copy"))  # same start: looks like the run
            os.symlink(os.path.join(elsewhere, "copy"), os.path.join(base, rid))
            proc = cli(repo, "move", rid)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("symlink", proc.stderr)
            self.assertTrue(os.path.isfile(os.path.join(src, "live.jsonl")))  # the run is not deleted
            self.assertTrue(os.path.isfile(os.path.join(elsewhere, "copy", "live.jsonl")))

    def test_a_symlink_at_the_temporary_name_is_never_followed(self):
        with temp_git_repo() as repo:
            rid, src = self.old_run(repo)
            base = os.path.join(common_dir(repo), "temper-records", "runs")
            os.makedirs(base)
            elsewhere = tempfile.mkdtemp(prefix="temper-elsewhere-")
            self.addCleanup(shutil.rmtree, elsewhere, True)
            with open(os.path.join(elsewhere, "keep"), "w") as fh:
                fh.write("keep\n")
            os.symlink(elsewhere, os.path.join(base, "." + rid + temper_record.MOVING + "tmp"))
            self.assertEqual(cli(repo, "move", rid).returncode, 0)
            self.assertTrue(os.path.isfile(os.path.join(elsewhere, "keep")))
            self.assertEqual(os.listdir(elsewhere), ["keep"])
            self.assertTrue(os.path.isfile(os.path.join(base, rid, "live.jsonl")))
            self.assertFalse(os.path.islink(os.path.join(base, rid)))

    def test_a_copy_that_fails_partway_leaves_no_run_in_the_git_dir(self):
        with temp_git_repo() as repo:
            rid, src = self.old_run(repo)
            base = os.path.join(common_dir(repo), "temper-records", "runs")
            real_copytree = shutil.copytree

            def half_copy(s, d, *a, **kw):
                os.makedirs(d)
                shutil.copy2(os.path.join(s, "start"), d)
                raise OSError(28, "No space left on device", d)
            with mock.patch.object(temper_record.shutil, "copytree", side_effect=half_copy):
                with self.assertRaises(temper_record.RecordError):
                    temper_record.move_run(rid, repo)
            self.assertNotIn(rid, os.listdir(base))  # the half copy is under a temporary name
            self.assertEqual(temper_record.find_run(rid, repo), src)
            self.assertEqual(list(temper_record.list_runs(repo)), [rid])
            self.assertIs(shutil.copytree, real_copytree)
            self.assertEqual(cli(repo, "move", rid).returncode, 0)  # the next move redoes it
            self.assertTrue(os.path.isfile(os.path.join(base, rid, "live.jsonl")))
            self.assertEqual(os.listdir(base), [rid])

    def test_a_delete_of_the_old_folder_interrupted_after_its_start_went_is_finished(self):
        with temp_git_repo() as repo:
            rid, src = self.old_run(repo)
            dst = os.path.join(common_dir(repo), "temper-records", "runs", rid)
            real_rmtree = shutil.rmtree

            def half_delete(path, *a, **kw):
                start = os.path.join(path, "start")
                if os.path.isfile(start):  # only the old run folder has one when it is deleted
                    os.unlink(start)
                    raise OSError(5, "Input/output error", path)
                return real_rmtree(path, *a, **kw)
            with mock.patch.object(temper_record.shutil, "rmtree", side_effect=half_delete):
                with self.assertRaises(temper_record.RecordError):
                    temper_record.move_run(rid, repo)
            self.assertTrue(os.path.isfile(os.path.join(dst, "start")))
            proc = cli(repo, "move", rid)  # the next resume finishes it
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertFalse(os.path.exists(src))
            self.assertEqual(os.listdir(os.path.dirname(src)), [])  # nothing half-deleted left
            for name in ("start", "live.jsonl", os.path.join("salvage", "p.patch")):
                self.assertTrue(os.path.isfile(os.path.join(dst, name)), name)
            self.assertEqual(temper_record.find_run(rid, repo), dst)

    def test_a_half_deleted_old_folder_under_its_hidden_name_is_removed_by_the_next_move(self):
        with temp_git_repo() as repo:
            rid, src, old = self.old_run_with_briefs(repo)
            dst = os.path.join(common_dir(repo), "temper-records", "runs", rid)
            self.assertEqual(cli(repo, "move", rid).returncode, 0)
            hidden = [os.path.join(old, "runs", "." + rid + temper_record.MOVING + "old"),
                      os.path.join(old, "briefs", "." + rid + temper_record.MOVING + "old")]
            for h in hidden:  # what an interrupted delete leaves: never a run
                os.makedirs(h)
                with open(os.path.join(h, "live.jsonl"), "w") as fh:
                    fh.write("{}\n")
            with open(os.path.join(old, "pr", "." + rid + ".md" + temper_record.MOVING + "old"), "w") as fh:
                fh.write("body\n")
            self.assertEqual(temper_record.list_runs(repo), {rid: dst})
            proc = cli(repo, "move", rid)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            for entry in ("runs", "briefs", "pr"):
                self.assertEqual(os.listdir(os.path.join(old, entry)), [], entry)
            self.assertTrue(os.path.isfile(os.path.join(dst, "live.jsonl")))

    def test_a_symlink_as_the_old_briefs_folder_is_never_followed(self):
        with temp_git_repo() as repo:
            rid, src = self.old_run(repo)
            old = os.path.join(os.path.realpath(repo), ".temper")
            elsewhere = tempfile.mkdtemp(prefix="temper-elsewhere-")
            self.addCleanup(shutil.rmtree, elsewhere, True)
            with open(os.path.join(elsewhere, "secret.txt"), "w") as fh:
                fh.write("outside-content-1f3a\n")
            os.makedirs(os.path.join(old, "briefs"))
            os.symlink(elsewhere, os.path.join(old, "briefs", rid))
            proc = cli(repo, "move", rid)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("symlink", proc.stderr)
            self.assertIn("temper_record.py move %s" % rid, proc.stderr)
            folder = os.path.join(common_dir(repo), "temper-records")
            for dp, dn, fns in os.walk(folder):
                for fn in fns:
                    with open(os.path.join(dp, fn), errors="replace") as fh:
                        self.assertNotIn("outside-content-1f3a", fh.read(), os.path.join(dp, fn))
            self.assertEqual(os.listdir(elsewhere), ["secret.txt"])
            self.assertTrue(os.path.islink(os.path.join(old, "briefs", rid)))
            self.assertTrue(os.path.isfile(os.path.join(src, "live.jsonl")))  # nothing moved or deleted
            self.assertEqual(temper_record.find_run(rid, repo), src)


class UnnamedRunsTest(unittest.TestCase):
    def test_an_earlier_run_on_the_branch_is_found_in_either_folder(self):
        with temp_git_repo() as repo:
            old = temper_record.new_run("old", cwd=repo, harness="codex")
            cc = temper_record.new_run("cc", cwd=repo, harness="claude-code")
            now = temper_record.new_run("now", cwd=repo, harness="claude-code")
            other = temper_record.new_run("other", cwd=repo, harness="codex")
            for rid, branch in ((old, "temper/pr-x"), (cc, "temper/pr-x"), (now, "temper/pr-x"), (other, "o")):
                with open(os.path.join(temper_record.run_dir(rid, repo), "state.json"), "w") as fh:
                    json.dump({"branch": branch}, fh)
            run = {"root": os.path.realpath(repo), "dir": temper_record.run_dir(now, repo),
                   "state": {"run": now, "branch": "temper/pr-x"}}
            with mock.patch.object(temper_run, "pr_runs", return_value=[now]), \
                    mock.patch.object(temper_run, "_merge_base", return_value="abc"):
                self.assertEqual(sorted(temper_pr._unnamed_runs(run, [])), sorted([old, cc]))
                self.assertEqual(temper_pr._unnamed_runs(run, [cc]), [old])


class GitLayoutTest(unittest.TestCase):
    def test_linked_worktree_uses_the_common_dir(self):
        with temp_git_repo() as repo:
            wt = os.path.join(tempfile.mkdtemp(prefix="temper-wt-"), "co")
            self.addCleanup(shutil.rmtree, os.path.dirname(wt), True)
            git(repo, "worktree", "add", "-q", "-b", "co", wt)
            rid = new(wt, "claude-code")
            self.assertTrue(os.path.isdir(os.path.join(common_dir(repo), "temper-records", "runs", rid)))
            self.assertFalse(os.path.exists(os.path.join(wt, ".temper")))
            self.assertEqual(where(wt, rid), where(repo, rid))
            old = new(wt, "codex")
            self.assertTrue(os.path.isdir(os.path.join(repo, ".temper", "runs", old)))

    def test_separate_git_dir_uses_the_real_folder(self):
        d = tempfile.mkdtemp(prefix="temper-sep-")
        self.addCleanup(shutil.rmtree, d, True)
        work, gd = os.path.join(d, "work"), os.path.join(d, "elsewhere.git")
        os.makedirs(work)
        subprocess.run(["git", "init", "-q", "--separate-git-dir", gd, work], check=True,
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        rid = new(work, "claude-code")
        real = os.path.join(os.path.realpath(gd), "temper-records")
        self.assertTrue(os.path.isdir(os.path.join(real, "runs", rid)))
        self.assertEqual(where(work, rid)["folder"], real)
        # Text others read never holds the absolute path; the terminal fix gives the real folder.
        self.assertEqual(temper_record.show_path(where(work, rid)["record"], work),
                         os.path.join("<git dir>", "temper-records", "runs", rid))
        self.assertIn(real, temper_record.write_fix(os.path.join(real, "runs", rid), work))
        temper_record.append_event(rid, {"ev": "run.start", "gear": 1, "class": "bug", "harness": "claude"},
                                   cwd=work)
        line = [l for l in temper_pr._summary(temper_pr.load_run(rid, work), rid) if "Run record" in l][0]
        self.assertIn("`%s/`" % os.path.join("<git dir>", "temper-records", "runs", rid), line)
        self.assertNotIn(d, line)
        self.assertNotIn(os.path.realpath(d), line)

    def test_submodule_uses_its_own_git_dir(self):
        with temp_git_repo() as sub, temp_git_repo() as top:
            subprocess.run(["git", "-c", "protocol.file.allow=always", "submodule", "add", "-q", sub, "mod"],
                           cwd=top, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            mod = os.path.join(top, "mod")
            rid = new(mod, "claude-code")
            real = os.path.join(os.path.realpath(top), ".git", "modules", "mod", "temper-records")
            self.assertEqual(where(mod, rid)["folder"], real)
            self.assertTrue(os.path.isdir(os.path.join(real, "runs", rid)))
            self.assertFalse(os.path.exists(os.path.join(mod, ".git", "temper-records")))
            shown = temper_record.show_path(where(mod, rid)["record"], mod)
            self.assertEqual(shown, os.path.join("<git dir>", "temper-records", "runs", rid))

    def test_a_salvage_summary_in_a_separate_git_dir_holds_no_absolute_path(self):
        d = tempfile.mkdtemp(prefix="temper-sep-")
        self.addCleanup(shutil.rmtree, d, True)
        work, gd = os.path.join(d, "work"), os.path.join(d, "elsewhere.git")
        os.makedirs(work)
        subprocess.run(["git", "init", "-q", "--separate-git-dir", gd, work], check=True,
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        with open(os.path.join(work, "a.txt"), "w") as fh:
            fh.write("a\n")
        git(work, "add", "a.txt")
        git(work, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "a")
        rid = new(work, "claude-code")
        with open(os.path.join(work, "a.txt"), "w") as fh:
            fh.write("b\n")
        st = {"root": os.path.realpath(work), "run": rid, "checkout": work}
        with mock.patch.object(temper_run, "_ev") as ev:
            saved = temper_run._salvage(st, work, "checkout", 1.0)
        self.assertTrue(os.path.isfile(saved))  # the terminal gets the real file
        summary = ev.call_args[0][1]["summary"]
        self.assertIn(os.path.join("<git dir>", "temper-records", "runs", rid, "salvage"), summary)
        self.assertNotIn(d, summary)
        self.assertNotIn(os.path.realpath(d), summary)


class RefusedWriteTest(unittest.TestCase):
    def test_a_refused_write_in_the_git_dir_folder_names_it_and_both_fixes(self):
        with temp_git_repo() as repo:
            rid = new(repo, "claude-code")
            path = os.path.join(common_dir(repo), "temper-records", "runs", rid)
            os.chmod(path, stat.S_IRUSR | stat.S_IXUSR)
            try:
                proc = cli(repo, "append", rid, '{"ev":"blocker","summary":"x"}')
            finally:
                os.chmod(path, stat.S_IRWXU)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn(os.path.join(common_dir(repo), "temper-records"), proc.stderr)
            self.assertIn("sandbox.filesystem.allowWrite", proc.stderr)
            self.assertIn("resume the run in Claude Code", proc.stderr)

    def test_a_refused_write_in_the_root_folder_names_it_and_both_fixes(self):
        with temp_git_repo() as repo:
            rid = new(repo, "codex")
            path = os.path.join(repo, ".temper", "runs", rid)
            os.chmod(path, stat.S_IRUSR | stat.S_IXUSR)
            try:
                proc = cli(repo, "append", rid, '{"ev":"blocker","summary":"x"}')
            finally:
                os.chmod(path, stat.S_IRWXU)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn(os.path.join(os.path.realpath(repo), ".temper"), proc.stderr)
            self.assertIn("workspace", proc.stderr)
            self.assertIn("main checkout", proc.stderr)
            self.assertIn("ExitWorktree", proc.stderr)

    def test_a_refused_new_and_brief_write_name_the_folder(self):
        with temp_git_repo() as repo:
            gd = common_dir(repo)
            os.chmod(gd, stat.S_IRUSR | stat.S_IXUSR)
            try:
                proc = cli(repo, "new", "x", "--harness", "claude-code")
            finally:
                os.chmod(gd, stat.S_IRWXU)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("sandbox.filesystem.allowWrite", proc.stderr)
            rid = new(repo, "claude-code")
            briefs = where(repo, rid)["briefs"]
            os.makedirs(briefs)
            os.chmod(briefs, stat.S_IRUSR | stat.S_IXUSR)
            try:
                with self.assertRaises(temper_brief.BriefError) as ctx:
                    temper_brief.write_brief(os.path.join(briefs, "task-1.md"), "x", repo)
            finally:
                os.chmod(briefs, stat.S_IRWXU)
            self.assertIn("sandbox.filesystem.allowWrite", str(ctx.exception))


SRC = os.path.join(REPO, "src")
FORBIDDEN = (".temper/runs", ".temper/briefs", ".temper/pr", ".git/temper")


def read(*parts):
    with open(os.path.join(*parts), encoding="utf-8") as fh:
        return fh.read()


class TextTest(unittest.TestCase):
    def test_no_skill_agent_or_guide_text_spells_a_record_path(self):
        roots = [os.path.join(SRC, "skills"), os.path.join(SRC, "agents"), os.path.join(REPO, "docs", "guide"),
                 os.path.join(REPO, "dist")]
        seen = 0
        for top in roots:
            for d, _, files in os.walk(top):
                for f in files:
                    if not f.endswith((".md", ".toml")):
                        continue
                    text = read(d, f)
                    seen += 1
                    for bad in FORBIDDEN:
                        with self.subTest(file=os.path.join(d, f), path=bad):
                            self.assertNotIn(bad, text)
        self.assertGreater(seen, 10)

    def test_skill_takes_record_paths_from_scripts(self):
        skill = read(SRC, "skills", "temper", "SKILL.md")
        build = read(SRC, "skills", "temper", "build.md")
        self.assertIn("{{record_cmd}} new <slug> --harness {{harness}}", skill)
        self.assertIn("{{record_cmd}} where <run>", skill)
        self.assertIn("{{record_cmd}} list --stopped", skill)
        self.assertIn("{{record_cmd}} list --branch <branch>", skill)
        self.assertIn("--out <briefs>/task-<n>.md", build)
        self.assertIn("--out <briefs>/final-<round>.md", build)
        self.assertIn("--out <pr body>", build)
        self.assertIn("<findings>", build)
        self.assertIn("{{record_cmd}} where <run>", build)

    def test_failed_start_names_the_record_folder_the_script_reports(self):
        skill = read(SRC, "skills", "temper", "SKILL.md")
        failed = skill[skill.index("**Failed start.**"):]
        failed = failed[:failed.index("\n")]
        self.assertIn("the record folder the script's error names", failed)
        self.assertNotIn("main checkout root `<root>` missing", failed)

    def test_resume_moves_an_old_record_first_from_the_main_checkout(self):
        skill = read(SRC, "skills", "temper", "SKILL.md")
        resume = skill[skill.index("**Resume:**"):skill.index("**Abandon:**")]
        move, enter = resume.index("{{record_cmd}} move <run>"), resume.index("`EnterWorktree` and `path` `<checkout>`")
        self.assertLess(move, enter)
        self.assertIn("from the main checkout", resume)
        self.assertIn("`/cd <root>`", resume)

    def test_warm_resume_moves_an_old_record_first_from_the_main_checkout(self):
        build = read(SRC, "skills", "temper", "build.md")
        resume = build[build.index("## 10. Warm resume"):]
        nxt = resume.find("\n## ")
        resume = resume if nxt < 0 else resume[:nxt]  # to the next section, or the end
        move, enter = resume.index("{{record_cmd}} move <run>"), resume.index("`EnterWorktree` and `path`")
        self.assertLess(move, enter)
        self.assertIn("from the main checkout", resume[:move])

    def test_setup_needs_no_sandbox_setting(self):
        with temp_git_repo() as repo:
            note = temper_setup.run_checkout_note(repo)
        self.assertIn("only when a run starts", note)
        self.assertIn("no sandbox setting", note)
        self.assertNotIn("allowWrite", note)
        self.assertNotIn("write roots", read(SRC, "skills", "setup", "SKILL.md"))

    def test_guide_says_where_records_are_on_each_harness(self):
        flow = read(REPO, "docs", "guide", "flow.md")
        quick = read(REPO, "docs", "guide", "quick-start.md")
        self.assertIn("**Where run records are.**", flow)
        section = flow[flow.index("**Where run records are.**"):]
        self.assertIn("**On Claude Code,**", section)
        self.assertIn("**On Codex,**", section)
        for text in (flow, quick):
            self.assertNotIn("allowWrite", text)


if __name__ == "__main__":
    unittest.main()
