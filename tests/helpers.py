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
