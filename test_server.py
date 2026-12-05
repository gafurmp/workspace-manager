import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import server


class GitManagerTests(unittest.TestCase):
    def test_lan_bind_address_must_be_private(self):
        with patch.dict(os.environ, {"GIT_MANAGER_HOST": "192.168.2.139"}):
            self.assertEqual(server._configured_bind_host(), "192.168.2.139")
        with patch.dict(os.environ, {"GIT_MANAGER_HOST": "8.8.8.8"}):
            with self.assertRaises(RuntimeError):
                server._configured_bind_host()

    def test_open_vscode_uses_the_cli_for_the_selected_repository(self):
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary).resolve()
            fake_result = server.subprocess.CompletedProcess([], 0, "", "")
            with patch.object(server.shutil, "which", return_value="/usr/local/bin/code"), patch.object(
                server.subprocess, "run", return_value=fake_result
            ) as run:
                result = server._open_in_vscode(repo)

            self.assertTrue(result["ok"])
            self.assertEqual(result["command"], f"code --reuse-window {repo}")
            self.assertEqual(result["output"], "VS Code launch requested.")
            run.assert_called_once_with(
                ["/usr/local/bin/code", "--reuse-window", str(repo)],
                cwd=repo,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
                check=False,
            )

    def test_discover_finds_repository_once_across_overlapping_roots(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            repo = root / "projects" / "sample"
            repo.mkdir(parents=True)
            self.run_git(repo, "init", "-q")

            result = server._discover([str(root), str(repo)])

            self.assertEqual([item["path"] for item in result["repositories"]], [str(repo.resolve())])

    def test_scan_subfolders_only_returns_immediate_directories(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            first_level = root / "project"
            hidden_folder = root / ".settings"
            nested = first_level / "nested"
            nested.mkdir(parents=True)
            hidden_folder.mkdir()
            (root / "notes.txt").write_text("not a folder")

            result = server._scan_subfolders([str(root), str(root)])

            self.assertEqual(
                result["roots"],
                [{
                    "path": str(root.resolve()),
                    "name": root.name,
                    "folders": [
                        {"path": str(hidden_folder.resolve()), "name": ".settings"},
                        {"path": str(first_level.resolve()), "name": "project"},
                    ],
                }],
            )
            self.assertEqual(result["errors"], [])

            nested_result = server._scan_subfolders([str(first_level)])
            self.assertEqual(
                nested_result["roots"][0]["folders"],
                [{"path": str(nested.resolve()), "name": "nested"}],
            )

    def test_list_folder_contents_returns_only_immediate_files_and_folders(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            nested = root / "folder" / "nested"
            nested.mkdir(parents=True)
            (root / "notes.txt").write_text("content")
            (nested / "deep.txt").write_text("content")

            result = server._list_folder_contents(str(root), str(root))

            self.assertEqual(
                result["items"],
                [
                    {"name": "folder", "path": str(root / "folder"), "kind": "folder"},
                    {"name": "notes.txt", "path": str(root / "notes.txt"), "kind": "file"},
                ],
            )
            with self.assertRaises(server.RequestError):
                server._list_folder_contents(str(root.parent), str(root))

    def test_folder_path_requires_an_existing_directory(self):
        with tempfile.TemporaryDirectory() as temporary:
            file_path = Path(temporary) / "file.txt"
            file_path.write_text("content")

            with self.assertRaises(server.RequestError):
                server._folder_path(str(file_path))
            with self.assertRaises(server.RequestError):
                server._folder_path(str(Path(temporary) / "missing"))

    def test_create_subfolder_makes_a_direct_child_and_rejects_unsafe_names(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()

            result = server._create_subfolder(str(root), "new project")

            self.assertEqual(result, {"path": str(root / "new project"), "name": "new project"})
            self.assertTrue((root / "new project").is_dir())
            with self.assertRaises(server.RequestError):
                server._create_subfolder(str(root), "new project")
            with self.assertRaises(server.RequestError):
                server._create_subfolder(str(root), "../outside")
            self.assertFalse((root.parent / "outside").exists())

    def test_delete_folder_removes_folder_contents_but_not_siblings(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            folder = root / "projects" / "sample"
            sibling = root / "projects" / "keep"
            (folder / "nested").mkdir(parents=True)
            sibling.mkdir()
            (folder / "nested" / "file.txt").write_text("content")

            result = server._delete_folder(str(folder), str(root))

            self.assertEqual(result["path"], str(folder))
            self.assertFalse(folder.exists())
            self.assertTrue(sibling.is_dir())

    def test_delete_folder_rejects_root_and_outside_paths(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "root"
            outside = Path(temporary) / "outside"
            root.mkdir()
            outside.mkdir()

            with self.assertRaises(server.RequestError):
                server._delete_folder(str(root), str(root))
            with self.assertRaises(server.RequestError):
                server._delete_folder(str(outside), str(root))

            self.assertTrue(root.is_dir())
            self.assertTrue(outside.is_dir())

    def test_delete_folder_unlinks_symlink_without_deleting_target(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "root"
            target = Path(temporary) / "target"
            root.mkdir()
            target.mkdir()
            link = root / "linked-folder"
            link.symlink_to(target, target_is_directory=True)

            with self.assertRaises(server.RequestError):
                server._delete_folder(str(link), str(root))

            self.assertTrue(link.is_symlink())
            self.assertTrue(target.is_dir())

    def test_delete_folder_item_removes_files_and_folder_contents(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            folder = root / "project"
            (folder / "nested").mkdir(parents=True)
            (folder / "file.txt").write_text("content")
            (folder / "nested" / "deep.txt").write_text("content")

            deleted_file = server._delete_folder_item(str(folder), str(root), "file.txt")
            deleted_folder = server._delete_folder_item(str(folder), str(root), "nested")

            self.assertEqual(deleted_file["path"], str(folder / "file.txt"))
            self.assertEqual(deleted_folder["path"], str(folder / "nested"))
            self.assertFalse((folder / "file.txt").exists())
            self.assertFalse((folder / "nested").exists())
            with self.assertRaises(server.RequestError):
                server._delete_folder_item(str(folder), str(root), "../outside")

    def test_open_in_default_app_uses_the_host_opener(self):
        with tempfile.TemporaryDirectory() as temporary:
            item = Path(temporary) / "notes.txt"
            item.write_text("content")
            with patch.object(server.shutil, "which", return_value="/usr/bin/open"), patch.object(
                server.subprocess, "Popen"
            ) as popen:
                result = server._open_in_default_app(item)

            self.assertTrue(result["ok"])
            self.assertEqual(result["output"], "Application launch requested.")
            popen.assert_called_once_with(
                ["/usr/bin/open", str(item)],
                stdin=server.subprocess.DEVNULL,
                stdout=server.subprocess.DEVNULL,
                stderr=server.subprocess.DEVNULL,
                start_new_session=True,
            )

    def test_clone_repository_clones_into_selected_root(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            remote = root / "sample.git"
            work = root / "work"
            clone_root = root / "projects"
            work.mkdir()
            clone_root.mkdir()
            self.run_git(root, "init", "--bare", "-q", str(remote))
            self.run_git(work, "init", "-q", "-b", "main")
            self.run_git(work, "config", "user.email", "test@example.com")
            self.run_git(work, "config", "user.name", "Test User")
            (work / "file.txt").write_text("content\n")
            self.run_git(work, "add", "file.txt")
            self.run_git(work, "commit", "-m", "initial")
            self.run_git(work, "remote", "add", "origin", str(remote))
            self.run_git(work, "push", "--set-upstream", "origin", "main")

            result = server._clone_repository(str(clone_root), remote.as_uri())

            self.assertTrue(result["ok"], result["output"])
            self.assertTrue((clone_root / "sample" / ".git").exists())
            self.assertEqual(
                self.run_git(clone_root / "sample", "branch", "--show-current").stdout.decode().strip(),
                "main",
            )
            self.assertNotIn(remote.as_uri(), result["command"])

    def test_clone_repository_rejects_unsafe_urls(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()

            with self.assertRaises(server.RequestError):
                server._clone_repository(str(root), "https://github.com/owner/%2e%2e")
            with self.assertRaises(server.RequestError):
                server._clone_repository(str(root), "--upload-pack=command")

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

    def test_status_returns_browser_url_for_remote_without_credentials(self):
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary).resolve()
            self.run_git(repo, "init", "-q")
            self.run_git(
                repo,
                "remote",
                "add",
                "origin",
                "https://user:secret@github.com/example/project.git",
            )

            status = server._status(repo)

            self.assertEqual(status["remote_url"], "https://github.com/example/project")

    def test_ssh_remote_converts_to_web_url_without_ssh_port(self):
        self.assertEqual(
            server._web_repository_url("ssh://git@github.com:2222/example/project.git"),
            "https://github.com/example/project",
        )

    def test_status_prefers_current_branch_remote(self):
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary).resolve()
            self.run_git(repo, "init", "-q")
            self.run_git(repo, "config", "user.email", "test@example.com")
            self.run_git(repo, "config", "user.name", "Test User")
            (repo / "file.txt").write_text("content\n")
            self.run_git(repo, "add", "file.txt")
            self.run_git(repo, "commit", "-m", "initial")
            self.run_git(repo, "remote", "add", "origin", "https://github.com/example/origin.git")
            self.run_git(repo, "remote", "add", "upstream", "git@github.com:example/upstream.git")
            branch = self.run_git(repo, "branch", "--show-current").stdout.decode().strip()
            self.run_git(repo, "config", f"branch.{branch}.remote", "upstream")

            status = server._status(repo)

            self.assertEqual(status["remote_url"], "https://github.com/example/upstream")

    def test_unborn_repository_reports_its_branch_name(self):
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary).resolve()
            self.run_git(repo, "init", "-q")
            branch = self.run_git(repo, "branch", "--show-current").stdout.decode().strip()

            self.assertEqual(server._status(repo)["branch"], branch)

    def test_scan_replaces_cache_and_persists_new_repository_branch(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "projects"
            repo = root / "sample"
            repo.mkdir(parents=True)
            self.run_git(repo, "init", "-q")
            self.run_git(repo, "config", "user.email", "test@example.com")
            self.run_git(repo, "config", "user.name", "Test User")
            (repo / "file.txt").write_text("content\n")
            self.run_git(repo, "add", "file.txt")
            self.run_git(repo, "commit", "-m", "initial")
            cache_path = Path(temporary) / "cache" / "repositories.json"

            with patch.object(server, "CACHE_FILE", cache_path):
                server._save_cache(
                    [str(root)],
                    [{"path": str(root / "removed"), "name": "removed", "branch": "old"}],
                )
                result = server._sync_cache([str(root)])
                cached = server._load_cache()

            self.assertEqual([item["path"] for item in cached["repositories"]], [str(repo.resolve())])
            self.assertEqual(cached["repositories"][0]["branch"], result["repositories"][0]["status"]["branch"])
            self.assertEqual(cached["repositories"][0]["name"], "sample")
            self.assertEqual(list(cache_path.parent.iterdir()), [cache_path])

    def test_persist_roots_preserves_cached_repositories(self):
        with tempfile.TemporaryDirectory() as temporary:
            cache_path = Path(temporary) / "cache" / "repositories.json"
            repositories = [{
                "path": "/projects/sample",
                "name": "sample",
                "branch": "main",
                "remote_url": None,
            }]

            with patch.object(server, "CACHE_FILE", cache_path):
                server._save_cache(["/old-root"], repositories)
                result = server._persist_roots(["/new-root", "/new-root"])
                cached = server._load_cache()

            self.assertEqual(result, {"roots": ["/new-root"]})
            self.assertEqual(cached["roots"], ["/new-root"])
            self.assertEqual(cached["repositories"], repositories)

    def test_persist_roots_rejects_invalid_values(self):
        with self.assertRaises(server.RequestError):
            server._persist_roots(["/valid", " "])

    def test_application_version_changes_when_watched_source_changes(self):
        with tempfile.TemporaryDirectory() as temporary:
            app_dir = Path(temporary)
            source = app_dir / "app.js"
            source.write_text("first version")

            with patch.object(server, "APP_DIR", app_dir), patch.object(server, "WATCHED_FILES", ("app.js",)):
                first_version = server._code_version()
                source.write_text("updated version")
                second_version = server._code_version()

            self.assertNotEqual(first_version, second_version)

    def test_update_preflight_rejects_invalid_python(self):
        with tempfile.TemporaryDirectory() as temporary:
            script = Path(temporary) / "server.py"
            script.write_text("def invalid(:\n")

            error = server._preflight_update(str(script))

            self.assertIn("SyntaxError", error)

    def test_branch_switch_and_checkout_update_current_branch(self):
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary).resolve()
            self.run_git(repo, "init", "-q", "-b", "main")
            self.run_git(repo, "config", "user.email", "test@example.com")
            self.run_git(repo, "config", "user.name", "Test User")
            (repo / "file.txt").write_text("content\n")
            self.run_git(repo, "add", "file.txt")
            self.run_git(repo, "commit", "-m", "initial")
            self.run_git(repo, "branch", "feature")

            switched = server._action(repo, {"action": "switch_branch", "branch": "feature"})
            self.assertTrue(switched["ok"])
            self.assertEqual(server._status(repo)["branch"], "feature")

            checked_out = server._action(repo, {"action": "checkout", "ref": "main"})
            self.assertTrue(checked_out["ok"])
            self.assertEqual(server._status(repo)["branch"], "main")

    def test_branch_actions_reject_invalid_names_and_unknown_refs(self):
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary).resolve()
            self.run_git(repo, "init", "-q", "-b", "main")
            self.run_git(repo, "config", "user.email", "test@example.com")
            self.run_git(repo, "config", "user.name", "Test User")
            (repo / "file.txt").write_text("content\n")
            self.run_git(repo, "add", "file.txt")
            self.run_git(repo, "commit", "-m", "initial")

            with self.assertRaises(server.RequestError):
                server._action(repo, {"action": "switch_branch", "branch": "bad..name"})
            with self.assertRaises(server.RequestError):
                server._action(repo, {"action": "checkout", "ref": "missing-ref"})

            self.assertEqual(server._status(repo)["branch"], "main")

    def test_new_branch_is_created_switched_to_and_pushed(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            repo = root / "repo"
            remote = root / "remote.git"
            repo.mkdir()
            self.run_git(root, "init", "--bare", "-q", str(remote))
            self.run_git(repo, "init", "-q", "-b", "main")
            self.run_git(repo, "config", "user.email", "test@example.com")
            self.run_git(repo, "config", "user.name", "Test User")
            (repo / "file.txt").write_text("content\n")
            self.run_git(repo, "add", "file.txt")
            self.run_git(repo, "commit", "-m", "initial")
            self.run_git(repo, "remote", "add", "origin", str(remote))
            self.run_git(repo, "push", "--set-upstream", "origin", "main")

            result = server._action(repo, {"action": "create_branch", "branch": "feature/new"})

            self.assertTrue(result["ok"], result["output"])
            self.assertEqual(server._status(repo)["branch"], "feature/new")
            self.assertEqual(
                self.run_git(repo, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}")
                .stdout.decode()
                .strip(),
                "origin/feature/new",
            )
            self.run_git(root, "--git-dir", str(remote), "show-ref", "--verify", "refs/heads/feature/new")

    def test_create_branch_requires_a_remote_before_switching(self):
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary).resolve()
            self.run_git(repo, "init", "-q", "-b", "main")
            self.run_git(repo, "config", "user.email", "test@example.com")
            self.run_git(repo, "config", "user.name", "Test User")
            (repo / "file.txt").write_text("content\n")
            self.run_git(repo, "add", "file.txt")
            self.run_git(repo, "commit", "-m", "initial")

            with self.assertRaises(server.RequestError):
                server._action(repo, {"action": "create_branch", "branch": "feature"})

            self.assertEqual(server._status(repo)["branch"], "main")

    @staticmethod
    def run_git(repo, *args):
        import subprocess

        return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


if __name__ == "__main__":
    unittest.main()
