"""Shared test helpers.

Tests must never read the real Codex catalog or user config, and must never
touch the developer's global git config. Helpers here create throwaway
directories and configure them locally only.
"""

import contextlib
import os
import shutil
import subprocess
import tempfile


def _use_direct_git():
    """Put git's own binary first on PATH for the tests and the scripts they start.

    On macOS, /usr/bin/git is a shim that looks up the developer tools on every
    call, which nearly doubles the cost of each of the suite's many thousands
    of git calls. The same git, called directly, skips that. Elsewhere this
    changes nothing.
    """
    try:
        exec_path = subprocess.run(["git", "--exec-path"], stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, text=True).stdout.strip()
    except OSError:
        return
    found = shutil.which("git")
    direct = os.path.join(exec_path, "git")
    if exec_path and found and os.path.isfile(direct) and \
            os.path.realpath(found) != os.path.realpath(direct):
        os.environ["PATH"] = exec_path + os.pathsep + os.environ.get("PATH", "")


_use_direct_git()


def _git(repo, *args):
    subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )


@contextlib.contextmanager
def temp_git_repo():
    """Yield the path of a throwaway git repo with exactly one commit.

    The repo's identity and signing settings are written to its local config
    only. The directory is removed on exit, even if the body raised.
    """
    path = tempfile.mkdtemp(prefix="temper-test-")
    try:
        _git(path, "init", "-q")
        _git(path, "config", "--local", "user.name", "Temper Test")
        _git(path, "config", "--local", "user.email", "temper-test@example.invalid")
        _git(path, "config", "--local", "commit.gpgsign", "false")
        with open(os.path.join(path, "README.md"), "w", encoding="utf-8") as fh:
            fh.write("# throwaway\n")
        _git(path, "add", "README.md")
        _git(path, "commit", "-q", "-m", "initial commit")
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)
