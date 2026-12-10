import os
import subprocess
import unittest

from tests.helpers import temp_git_repo


class TempGitRepoTest(unittest.TestCase):
    def test_creates_repo_with_exactly_one_commit(self):
        with temp_git_repo() as repo:
            self.assertTrue(os.path.isdir(os.path.join(repo, ".git")))
            count = subprocess.run(
                ["git", "rev-list", "--count", "HEAD"],
                cwd=repo,
                check=True,
                stdout=subprocess.PIPE,
                text=True,
            ).stdout.strip()
            self.assertEqual(count, "1")

    def test_sets_identity_locally(self):
        with temp_git_repo() as repo:
            name = subprocess.run(
                ["git", "config", "--local", "user.name"],
                cwd=repo,
                check=True,
                stdout=subprocess.PIPE,
                text=True,
            ).stdout.strip()
            self.assertEqual(name, "Temper Test")

    def test_removes_repo_afterwards(self):
        with temp_git_repo() as repo:
            self.assertTrue(os.path.isdir(repo))
        self.assertFalse(os.path.exists(repo))

    def test_removes_repo_when_body_raises(self):
        captured = {}
        with self.assertRaises(RuntimeError):
            with temp_git_repo() as repo:
                captured["path"] = repo
                raise RuntimeError("boom")
        self.assertFalse(os.path.exists(captured["path"]))


if __name__ == "__main__":
    unittest.main()
