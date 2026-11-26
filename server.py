#!/usr/bin/env python3
"""Local web app for discovering and managing Git repositories."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit


APP_DIR = Path(__file__).resolve().parent
MAX_REQUEST_SIZE = 1_000_000
SKIP_DIRS = {".git", ".hg", ".svn"}


class RequestError(Exception):
    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


def _run_git(repo: Path, *args: str, timeout: int = 120) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env.update({"GIT_TERMINAL_PROMPT": "0", "GIT_PAGER": "cat", "PAGER": "cat"})
    return subprocess.run(
        ["git", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        env=env,
        check=False,
    )


def _repo_path(value: object) -> Path:
    if not isinstance(value, str) or not value.strip():
        raise RequestError("A repository path is required.")
    candidate = Path(value).expanduser().resolve()
    if not candidate.is_dir():
        raise RequestError(f"Repository folder does not exist: {candidate}")
    result = _run_git(candidate, "rev-parse", "--show-toplevel")
    if result.returncode:
        raise RequestError(f"Not a Git repository: {candidate}")
    return Path(result.stdout.strip()).resolve()


def _git_result(repo: Path, *args: str, timeout: int = 120) -> dict[str, object]:
    result = _run_git(repo, *args, timeout=timeout)
    return {
        "ok": result.returncode == 0,
        "command": "git " + " ".join(args),
        "output": (result.stdout + result.stderr).strip(),
        "returncode": result.returncode,
    }


def _validate_file(repo: Path, value: object) -> str:
    if not isinstance(value, str) or not value or "\x00" in value:
        raise RequestError("A valid relative file path is required.")
    repo = repo.resolve()
    relative = Path(value)
    if relative.is_absolute() or any(part == ".." for part in relative.parts):
        raise RequestError("File path must stay inside the repository.")
    resolved = (repo / relative).resolve()
    if not resolved.is_relative_to(repo):
        raise RequestError("File path must stay inside the repository.")
    return value


def _discover(roots: object) -> dict[str, object]:
    if not isinstance(roots, list):
        raise RequestError("Roots must be a list of folder paths.")
    repositories: dict[str, dict[str, str]] = {}
    checked_roots: list[str] = []
    errors: list[str] = []

    for raw_root in roots:
        if not isinstance(raw_root, str) or not raw_root.strip():
            continue
        root = Path(raw_root).expanduser().resolve()
        if not root.is_dir():
            errors.append(f"Folder not found: {root}")
            continue
        checked_roots.append(str(root))
        def scan_error(exc: OSError) -> None:
            errors.append(f"Could not scan {exc.filename}: {exc.strerror}")

        for current, dirs, _files in os.walk(root, followlinks=False, onerror=scan_error):
            dirs[:] = [name for name in dirs if name not in SKIP_DIRS]
            location = Path(current)
            if (location / ".git").exists():
                top = _run_git(location, "rev-parse", "--show-toplevel")
                if top.returncode == 0:
                    repo = Path(top.stdout.strip()).resolve()
                    repositories[str(repo)] = {
                        "path": str(repo),
                        "name": repo.name or str(repo),
                    }
                dirs[:] = []

    return {
        "roots": checked_roots,
        "repositories": sorted(repositories.values(), key=lambda item: item["path"].casefold()),
        "errors": errors,
    }


def _status(repo: Path) -> dict[str, object]:
    result = _run_git(repo, "status", "--porcelain=v1", "-z", "--branch")
    if result.returncode:
        raise RequestError(result.stderr.strip() or "Could not read repository status.", 500)

    records = result.stdout.split("\0")
    header = records.pop(0) if records else ""
    files: list[dict[str, str]] = []
    index = 0
    while index < len(records):
        record = records[index]
        index += 1
        if len(record) < 4:
            continue
        code = record[:2]
        path = record[3:]
        files.append(
            {
                "path": path,
                "index_status": code[0],
                "worktree_status": code[1],
                "status": code,
            }
        )
        if "R" in code or "C" in code:
            index += 1

    branch = header.removeprefix("## ").split("...", 1)[0].split(" [", 1)[0]
    return {
        "branch": branch or "HEAD detached",
        "summary": header.removeprefix("## "),
        "files": files,
        "clean": not files,
    }


def _compare(repo: Path, raw_path: object) -> dict[str, object]:
    path = _validate_file(repo, raw_path)
    status_result = _run_git(repo, "status", "--porcelain=v1", "-z")
    if status_result.returncode:
        raise RequestError(status_result.stderr.strip() or "Could not read repository status.", 500)
    matching = ""
    for record in status_result.stdout.split("\0"):
        if len(record) >= 4 and record[3:] == path:
            matching = record[:2]
            break
    if not matching:
        raise RequestError("That file has no current changes.")

    sections: list[str] = []
    if matching[0] in "MADRCU":
        staged = _run_git(repo, "diff", "--cached", "--", path)
        if staged.returncode:
            raise RequestError(staged.stderr.strip() or "Could not compare staged changes.", 500)
        if staged.stdout:
            sections.append("STAGED CHANGES\n" + staged.stdout)
    if matching[1] in "MADRCU":
        working = _run_git(repo, "diff", "--", path)
        if working.returncode:
            raise RequestError(working.stderr.strip() or "Could not compare working changes.", 500)
        if working.stdout:
            sections.append("UNSTAGED CHANGES\n" + working.stdout)
    if matching == "??":
        untracked = _run_git(repo, "diff", "--no-index", "--", "/dev/null", path)
        if untracked.returncode not in (0, 1):
            raise RequestError(untracked.stderr.strip() or "Could not compare the untracked file.", 500)
        sections.append("UNTRACKED FILE\n" + untracked.stdout)
    return {"path": path, "diff": "\n".join(sections) or "No text diff available (the file may be binary)."}


def _action(repo: Path, body: dict[str, object]) -> dict[str, object]:
    action = body.get("action")
    path_value = body.get("path")

    if action in ("stage_file", "unstage_file"):
        path = _validate_file(repo, path_value)
        args = ("add", "--", path) if action == "stage_file" else ("restore", "--staged", "--", path)
        result = _git_result(repo, *args)
    elif action == "stage_all":
        result = _git_result(repo, "add", "-A")
    elif action == "unstage_all":
        result = _git_result(repo, "reset", "--", ".")
    elif action == "sync":
        fetch = _git_result(repo, "fetch", "--prune")
        if not fetch["ok"]:
            return fetch
        pull = _git_result(repo, "pull", "--ff-only")
        pull["command"] = "git fetch --prune\n git pull --ff-only"
        pull["output"] = "\n".join(part for part in (str(fetch["output"]), str(pull["output"])) if part)
        return pull
    elif action == "push":
        result = _git_result(repo, "push")
    elif action == "stash":
        result = _git_result(repo, "stash", "push", "-u")
    elif action == "stash_apply":
        result = _git_result(repo, "stash", "apply")
    elif action == "stash_pop":
        result = _git_result(repo, "stash", "pop")
    elif action == "commit":
        message = body.get("message")
        if not isinstance(message, str) or not message.strip():
            raise RequestError("Enter a commit message.")
        result = _git_result(repo, "commit", "-m", message.strip())
    elif action == "undo_commit":
        if body.get("confirmed") is not True:
            raise RequestError("Confirm undoing the last commit before continuing.")
        parent = _run_git(repo, "rev-parse", "--verify", "HEAD~1")
        if parent.returncode:
            raise RequestError("There is no previous commit to undo.")
        result = _git_result(repo, "reset", "--soft", "HEAD~1")
    elif action == "hard_reset":
        if body.get("confirmed") is not True:
            raise RequestError("Confirm the hard reset before continuing.")
        result = _git_result(repo, "reset", "--hard", "HEAD")
    elif action == "discard":
        if body.get("confirmed") is not True:
            raise RequestError("Confirm discarding changes before continuing.")
        reset = _git_result(repo, "reset", "--hard", "HEAD")
        if not reset["ok"]:
            return reset
        clean = _git_result(repo, "clean", "-fd")
        clean["command"] = "git reset --hard HEAD\n git clean -fd"
        clean["output"] = "\n".join(part for part in (str(reset["output"]), str(clean["output"])) if part)
        return clean
    else:
        raise RequestError("Unknown Git action.")
    return result


class GitManagerHandler(SimpleHTTPRequestHandler):
    def __init__(self, *args: object, **kwargs: object) -> None:
        super().__init__(*args, directory=str(APP_DIR), **kwargs)

    def do_GET(self) -> None:
        path = urlsplit(self.path).path
        if path not in {"/", "/index.html", "/styles.css", "/app.js"}:
            self.send_error(404, "Not found")
            return
        self.path = path
        super().do_GET()

    def end_headers(self) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'self'; script-src 'self'; connect-src 'self'; base-uri 'none'; frame-ancestors 'none'")
        super().end_headers()

    def _json(self, data: object, status: int = 200) -> None:
        payload = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _check_local_request(self) -> None:
        host = urlsplit("//" + self.headers.get("Host", "")).hostname
        if host not in {"localhost", "127.0.0.1", "::1"}:
            raise RequestError("This app only accepts requests addressed to localhost.", 403)
        origin = self.headers.get("Origin")
        if origin:
            parsed = urlsplit(origin)
            origin_host = parsed.hostname
            host_header = self.headers.get("Host", "").lower()
            origin_authority = parsed.netloc.lower()
            if parsed.scheme != "http" or origin_host not in {"localhost", "127.0.0.1", "::1"}:
                raise RequestError("Cross-origin requests are not allowed.", 403)
            if origin_authority != host_header:
                raise RequestError("Cross-origin requests are not allowed.", 403)

    def do_POST(self) -> None:
        try:
            self._check_local_request()
            length = int(self.headers.get("Content-Length", "0"))
            if length < 0 or length > MAX_REQUEST_SIZE:
                raise RequestError("Request body is too large.", 413)
            raw = self.rfile.read(length)
            body = json.loads(raw.decode("utf-8"))
            if not isinstance(body, dict):
                raise RequestError("Expected a JSON object.")

            if self.path == "/api/scan":
                response = _discover(body.get("roots"))
            elif self.path == "/api/status":
                response = _status(_repo_path(body.get("repo")))
            elif self.path == "/api/action":
                response = _action(_repo_path(body.get("repo")), body)
            elif self.path == "/api/compare":
                repo = _repo_path(body.get("repo"))
                response = _compare(repo, body.get("path"))
            elif self.path == "/api/terminal":
                repo = _repo_path(body.get("repo"))
                command = body.get("command")
                if not isinstance(command, str) or not command.strip():
                    raise RequestError("Enter a terminal command.")
                try:
                    result = subprocess.run(
                        command,
                        cwd=repo,
                        shell=True,
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        timeout=120,
                        env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
                    )
                except subprocess.TimeoutExpired as exc:
                    parts = (exc.stdout or "", exc.stderr or "")
                    output = "".join(
                        part.decode("utf-8", errors="replace") if isinstance(part, bytes) else part
                        for part in parts
                    )
                    response = {"ok": False, "command": command, "output": output + "\nCommand timed out after 120 seconds.", "returncode": -1}
                else:
                    response = {
                        "ok": result.returncode == 0,
                        "command": command,
                        "output": (result.stdout + result.stderr).strip(),
                        "returncode": result.returncode,
                    }
            else:
                raise RequestError("Unknown API endpoint.", 404)
            self._json(response)
        except RequestError as exc:
            self._json({"error": str(exc)}, exc.status)
        except (json.JSONDecodeError, UnicodeDecodeError, ValueError) as exc:
            self._json({"error": f"Invalid request: {exc}"}, 400)
        except subprocess.TimeoutExpired:
            self._json({"error": "Git command timed out."}, 504)
        except OSError as exc:
            self._json({"error": f"Could not run command: {exc}"}, 500)

    def log_message(self, format: str, *args: object) -> None:
        sys.stderr.write("%s - %s\n" % (self.address_string(), format % args))


def main() -> None:
    server = ThreadingHTTPServer(("127.0.0.1", 8765), GitManagerHandler)
    print("Git Manager is running at http://127.0.0.1:8765")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping Git Manager.")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
