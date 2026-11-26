import tempfile
import unittest
from pathlib import Path

import server


class GitManagerTests(unittest.TestCase):
    def test_discover_finds_repository_once_across_overlapping_roots(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            repo = root / "projects" / "sample"
            repo.mkdir(parents=True)
            self.run_git(repo, "init", "-q")

            result = server._discover([str(root), str(repo)])

            self.assertEqual([item["path"] for item in result["repositories"]], [str(repo.resolve())])

    def test_status_lists_changed_and_untracked_paths(self):
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary)
            self.run_git(repo, "init", "-q")
            self.run_git(repo, "config", "user.email", "test@example.com")
            self.run_git(repo, "config", "user.name", "Test User")
            (repo / "tracked.txt").write_text("before\n")
            self.run_git(repo, "add", "tracked.txt")
            self.run_git(repo, "commit", "-m", "initial")
            (repo / "tracked.txt").write_text("after\n")
            (repo / "new file.txt").write_text("new\n")

            status = server._status(repo)

            self.assertEqual(
                {item["path"] for item in status["files"]},
                {"tracked.txt", "new file.txt"},
            )

    def test_file_validation_rejects_parent_paths(self):
        with tempfile.TemporaryDirectory() as temporary:
            with self.assertRaises(server.RequestError):
                server._validate_file(Path(temporary), "../outside.txt")

    def test_compare_shows_worktree_and_untracked_diffs(self):
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary)
            self.run_git(repo, "init", "-q")
            self.run_git(repo, "config", "user.email", "test@example.com")
            self.run_git(repo, "config", "user.name", "Test User")
            (repo / "tracked.txt").write_text("before\n")
            self.run_git(repo, "add", "tracked.txt")
            self.run_git(repo, "commit", "-m", "initial")
            (repo / "tracked.txt").write_text("after\n")
            (repo / "new file.txt").write_text("new\n")

            tracked_diff = server._compare(repo, "tracked.txt")["diff"]
            untracked_diff = server._compare(repo, "new file.txt")["diff"]

            self.assertIn("+after", tracked_diff)
            self.assertIn("+new", untracked_diff)

    @staticmethod
    def run_git(repo, *args):
        import subprocess

        subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


if __name__ == "__main__":
    unittest.main()
