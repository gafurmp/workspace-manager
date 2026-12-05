#!/usr/bin/env python3
"""Local web app for discovering and managing Git repositories."""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import signal
import shutil
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Optional
from urllib.parse import unquote, urlsplit, urlunsplit


APP_DIR = Path(__file__).resolve().parent
CACHE_FILE = Path.home() / ".git-manager" / "repositories.json"
ACCESS_TOKEN = ""
MAX_REQUEST_SIZE = 1_000_000
PORT = 8765
SKIP_DIRS = {".git", ".hg", ".svn"}
WATCHED_FILES = ("server.py", "index.html", "styles.css", "app.js")
RESTART_POLL_SECONDS = 0.5
CACHE_LOCK = threading.RLock()
CACHE_REFRESH_ACTIONS = {"sync", "switch_branch", "checkout", "create_branch"}


class RequestError(Exception):
    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


def _configured_bind_host() -> str:
    host = os.environ.get("GIT_MANAGER_HOST", "127.0.0.1").strip()
    try:
        address = ipaddress.ip_address(host)
    except ValueError as exc:
        raise RuntimeError("GIT_MANAGER_HOST must be an IP address.") from exc
    if not address.is_loopback and (
        not address.is_private or address.is_link_local or address.is_multicast or address.is_unspecified
    ):
        raise RuntimeError("LAN binding is limited to private, non-link-local IP addresses.")
    return str(address)


def _load_or_create_access_token(token_path: Path) -> str:
    try:
        token = token_path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        token = secrets.token_urlsafe(32)
        try:
            descriptor = os.open(token_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            token = token_path.read_text(encoding="utf-8").strip()
        else:
            with os.fdopen(descriptor, "w", encoding="utf-8") as token_file:
                token_file.write(token + "\n")
                token_file.flush()
                os.fsync(token_file.fileno())
    if not token:
        raise RuntimeError(f"LAN access key file is empty: {token_path}")
    os.chmod(token_path, 0o600)
    return token


def _prepare_lan_access(host: str, config_dir: Optional[Path] = None) -> tuple[str, ssl.SSLContext, Path, Path, str]:
    directory = (config_dir or (Path.home() / ".git-manager")).expanduser().resolve()
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(directory, 0o700)
    token_path = directory / "lan-access-token"
    token = _load_or_create_access_token(token_path)
    host_tag = hashlib.sha256(host.encode("ascii")).hexdigest()[:12]
    certificate_path = directory / f"lan-certificate-{host_tag}.pem"
    key_path = directory / f"lan-private-key-{host_tag}.pem"

    certificate_valid = certificate_path.is_file() and key_path.is_file()
    if certificate_valid:
        verification = subprocess.run(
            ["openssl", "verify", "-CAfile", str(certificate_path), str(certificate_path)],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        certificate_valid = verification.returncode == 0

    if not certificate_valid:
        with tempfile.TemporaryDirectory(prefix=".lan-tls-", dir=directory) as temporary:
            temporary_path = Path(temporary)
            temporary_certificate = temporary_path / "certificate.pem"
            temporary_key = temporary_path / "private-key.pem"
            subject_alt_names = f"IP:{host},IP:127.0.0.1,DNS:localhost"
            command = [
                "openssl", "req", "-x509", "-newkey", "rsa:3072", "-nodes", "-sha256",
                "-days", "365", "-subj", "/CN=Git Manager LAN",
                "-addext", f"subjectAltName={subject_alt_names}",
                "-keyout", str(temporary_key), "-out", str(temporary_certificate),
            ]
            try:
                result = subprocess.run(command, capture_output=True, text=True, timeout=30, check=False)
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise RuntimeError(f"Could not generate the LAN TLS certificate: {exc}") from exc
            if result.returncode:
                raise RuntimeError(result.stderr.strip() or "Could not generate the LAN TLS certificate.")
            verification = subprocess.run(
                ["openssl", "verify", "-CAfile", str(temporary_certificate), str(temporary_certificate)],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            if verification.returncode:
                raise RuntimeError(f"Generated LAN TLS certificate failed verification: {verification.stderr.strip()}")
            os.chmod(temporary_key, 0o600)
            os.replace(temporary_certificate, certificate_path)
            os.replace(temporary_key, key_path)

    os.chmod(key_path, 0o600)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(str(certificate_path), str(key_path))
    fingerprint_result = subprocess.run(
        ["openssl", "x509", "-in", str(certificate_path), "-noout", "-fingerprint", "-sha256"],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    if fingerprint_result.returncode:
        raise RuntimeError(f"Could not read the LAN certificate fingerprint: {fingerprint_result.stderr.strip()}")
    fingerprint = fingerprint_result.stdout.strip().split("=", 1)[-1].replace(":", "").lower()
    return token, context, certificate_path, token_path, fingerprint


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


def _folder_path(value: object) -> Path:
    if not isinstance(value, str) or not value.strip():
        raise RequestError("A folder path is required.")
    folder = Path(value).expanduser().resolve()
    if not folder.is_dir():
        raise RequestError(f"Folder does not exist: {folder}")
    return folder


def _folder_within_root(folder_value: object, root_value: object) -> tuple[Path, Path]:
    folder = _folder_path(folder_value)
    root = _folder_path(root_value)
    if folder != root and not folder.is_relative_to(root):
        raise RequestError("Folder must be inside the selected root.")
    return folder, root


def _folder_item_path(folder_value: object, root_value: object, name_value: object) -> tuple[Path, Path]:
    folder, _root = _folder_within_root(folder_value, root_value)
    if (
        not isinstance(name_value, str)
        or not name_value
        or name_value in {".", ".."}
        or "/" in name_value
        or "\\" in name_value
        or any(ord(character) < 32 or ord(character) == 127 for character in name_value)
    ):
        raise RequestError("Choose a valid item inside the folder.")
    item = folder / name_value
    if not item.exists() and not item.is_symlink():
        raise RequestError(f"Folder item does not exist: {item}")
    return folder, item


def _list_folder_contents(folder_value: object, root_value: object) -> dict[str, object]:
    folder, _root = _folder_within_root(folder_value, root_value)
    try:
        entries = sorted(folder.iterdir(), key=lambda item: item.name.casefold())
    except OSError as exc:
        raise RequestError(f"Could not list folder contents for {folder}: {exc}", 500) from exc
    items = []
    for item in entries:
        kind = "link" if item.is_symlink() else "folder" if item.is_dir() else "file" if item.is_file() else "other"
        items.append({"name": item.name, "path": str(item), "kind": kind})
    return {"folder": str(folder), "items": items}


def _create_subfolder(root_value: object, name_value: object) -> dict[str, str]:
    root = _folder_path(root_value)
    if not isinstance(name_value, str) or not name_value.strip():
        raise RequestError("A folder name is required.")
    name = name_value.strip()
    if (
        name in {".", ".."}
        or "/" in name
        or "\\" in name
        or any(ord(character) < 32 or ord(character) == 127 for character in name)
    ):
        raise RequestError("Folder name must be a single valid folder name.")
    destination = root / name
    try:
        destination.mkdir()
    except FileExistsError as exc:
        raise RequestError(f"A file or folder named '{name}' already exists in {root}.") from exc
    return {"path": str(destination.resolve()), "name": name}


def _delete_folder(folder_value: object, root_value: object) -> dict[str, str]:
    if not isinstance(folder_value, str) or not folder_value.strip():
        raise RequestError("A folder path is required.")
    root = _folder_path(root_value)
    folder = Path(os.path.abspath(os.path.expanduser(folder_value)))
    try:
        resolved = folder.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise RequestError(f"Folder does not exist: {folder}") from exc
    if not resolved.is_dir():
        raise RequestError(f"Not a folder: {folder}")
    if resolved == root or not resolved.is_relative_to(root):
        raise RequestError("Only subfolders of a configured root can be deleted.")
    try:
        if folder.is_symlink():
            folder.unlink()
        else:
            shutil.rmtree(folder)
    except OSError as exc:
        raise RequestError(f"Could not delete folder {folder}: {exc}", 500) from exc
    return {"path": str(folder)}


def _delete_folder_item(folder_value: object, root_value: object, name_value: object) -> dict[str, str]:
    _folder, item = _folder_item_path(folder_value, root_value, name_value)
    try:
        if item.is_symlink():
            item.unlink()
        elif item.is_dir():
            shutil.rmtree(item)
        else:
            item.unlink()
    except OSError as exc:
        raise RequestError(f"Could not delete item {item}: {exc}", 500) from exc
    return {"path": str(item)}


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


def _scan_subfolders(roots: object) -> dict[str, object]:
    if not isinstance(roots, list):
        raise RequestError("Roots must be a list of folder paths.")
    folder_groups: list[dict[str, object]] = []
    errors: list[str] = []
    seen_roots: set[str] = set()

    for raw_root in roots:
        if not isinstance(raw_root, str) or not raw_root.strip():
            continue
        root = Path(raw_root).expanduser().resolve()
        root_path = str(root)
        if root_path in seen_roots:
            continue
        seen_roots.add(root_path)
        if not root.is_dir():
            errors.append(f"Folder not found: {root}")
            continue
        try:
            subfolders = sorted(
                (child for child in root.iterdir() if child.is_dir()),
                key=lambda child: child.name.casefold(),
            )
        except OSError as exc:
            errors.append(f"Could not scan {root}: {exc}")
            continue
        folder_groups.append({
            "path": root_path,
            "name": root.name or root_path,
            "folders": [{"path": str(child), "name": child.name} for child in subfolders],
        })

    return {"roots": folder_groups, "errors": errors}


def _clone_repository(root_value: object, url_value: object) -> dict[str, object]:
    if not isinstance(root_value, str) or not root_value.strip():
        raise RequestError("Choose a root folder for the cloned repository.")
    root = Path(root_value).expanduser().resolve()
    if not root.is_dir():
        raise RequestError(f"Clone destination root does not exist: {root}")
    if not isinstance(url_value, str) or not url_value.strip():
        raise RequestError("Enter a Git repository URL.")

    url = url_value.strip()
    if len(url) > 4096 or url.startswith("-") or any(character.isspace() or ord(character) < 32 for character in url):
        raise RequestError("Enter a valid Git repository URL without whitespace.")
    try:
        parsed = urlsplit(url)
        if parsed.scheme in {"http", "https", "ssh", "git"}:
            if not parsed.hostname or not parsed.path.strip("/"):
                raise RequestError("The Git URL must include a repository path.")
            parsed.port
            repository_path = parsed.path
        elif parsed.scheme == "file":
            repository_path = parsed.path
        elif not parsed.scheme:
            scp_url = re.fullmatch(r"(?:[^@/:]+@)?([^/:]+):(.+)", url)
            if not scp_url:
                raise RequestError("Use an HTTPS, SSH, Git, file, or SCP-style Git URL.")
            repository_path = scp_url.group(2)
        else:
            raise RequestError("Use an HTTPS, SSH, Git, file, or SCP-style Git URL.")
    except ValueError as exc:
        raise RequestError("Enter a valid Git repository URL.") from exc

    repository_name = unquote(repository_path.rstrip("/").rsplit("/", 1)[-1])
    if repository_name.endswith(".git"):
        repository_name = repository_name[:-4]
    if (
        not repository_name
        or repository_name in {".", ".."}
        or "/" in repository_name
        or "\\" in repository_name
        or any(ord(character) < 32 for character in repository_name)
    ):
        raise RequestError("Could not determine a safe clone folder name from that URL.")
    destination = (root / repository_name).resolve()
    if destination.parent != root:
        raise RequestError("Clone destination must stay inside the selected root folder.")

    result = _run_git(root, "clone", "--", url, str(destination), timeout=300)
    output = (result.stdout + result.stderr).strip().replace(url, "<repository URL>")
    return {
        "ok": result.returncode == 0,
        "command": f"git clone <repository URL> {destination}",
        "output": output,
        "returncode": result.returncode,
    }


def _open_in_vscode(repo: Path) -> dict[str, object]:
    code = shutil.which("code")
    if code:
        command = [code, "--reuse-window", str(repo)]
        display_command = f"code --reuse-window {repo}"
    elif sys.platform == "darwin" and shutil.which("open"):
        command = [shutil.which("open") or "open", "-a", "Visual Studio Code", str(repo)]
        display_command = f"open -a 'Visual Studio Code' {repo}"
    else:
        return {
            "ok": False,
            "command": "code",
            "output": "Could not find the VS Code command-line launcher. Install it or add `code` to PATH.",
            "returncode": 127,
        }

    try:
        result = subprocess.run(
            command,
            cwd=repo,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        parts = (exc.stdout or "", exc.stderr or "")
        output = "".join(part.decode("utf-8", errors="replace") if isinstance(part, bytes) else part for part in parts)
        return {
            "ok": False,
            "command": display_command,
            "output": output or "VS Code launch command timed out after 30 seconds.",
            "returncode": -1,
        }
    except OSError as exc:
        return {"ok": False, "command": display_command, "output": str(exc), "returncode": -1}
    return {
        "ok": result.returncode == 0,
        "command": display_command,
        "output": (result.stdout + result.stderr).strip() or ("VS Code launch requested." if result.returncode == 0 else ""),
        "returncode": result.returncode,
    }


def _open_in_default_app(path: Path) -> dict[str, object]:
    if os.name == "nt":
        try:
            os.startfile(str(path))
        except OSError as exc:
            return {"ok": False, "command": "open", "output": str(exc), "returncode": 1}
        return {"ok": True, "command": "open", "output": "Application launch requested.", "returncode": 0}

    opener_name = "open" if sys.platform == "darwin" else "xdg-open"
    opener = shutil.which(opener_name)
    if not opener:
        return {
            "ok": False,
            "command": opener_name,
            "output": f"Could not find {opener_name} on PATH.",
            "returncode": 127,
        }
    try:
        subprocess.Popen(
            [opener, str(path)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError as exc:
        return {"ok": False, "command": f"{opener_name} {path}", "output": str(exc), "returncode": 1}
    return {
        "ok": True,
        "command": f"{opener_name} {path}",
        "output": "Application launch requested.",
        "returncode": 0,
    }


def _web_repository_url(remote: str) -> Optional[str]:
    remote = remote.strip()
    try:
        parsed = urlsplit(remote)
    except ValueError:
        return None
    if parsed.scheme in {"http", "https", "ssh", "git+ssh"}:
        try:
            hostname = parsed.hostname
            port = parsed.port
        except ValueError:
            return None
        if not hostname:
            return None
        netloc = hostname
        if ":" in hostname and not hostname.startswith("["):
            netloc = f"[{hostname}]"
        if parsed.scheme in {"http", "https"} and port is not None:
            netloc = f"{netloc}:{port}"
        scheme = parsed.scheme if parsed.scheme in {"http", "https"} else "https"
        path = parsed.path
    elif not parsed.scheme:
        match = re.fullmatch(r"(?:[^@/:]+@)?([^/:]+):(.+)", remote)
        if not match:
            return None
        scheme = "https"
        netloc, path = match.groups()
    else:
        return None

    path = path.rstrip("/")
    if path.endswith(".git"):
        path = path[:-4]
    return urlunsplit((scheme, netloc, path, "", ""))


def _remote_names(repo: Path) -> list[str]:
    result = _run_git(repo, "remote")
    return result.stdout.splitlines() if result.returncode == 0 else []


def _preferred_remote(repo: Path) -> Optional[str]:
    head = _run_git(repo, "symbolic-ref", "--quiet", "--short", "HEAD")
    branch_remote = ""
    if head.returncode == 0:
        configured_remote = _run_git(repo, "config", "--get", f"branch.{head.stdout.strip()}.remote")
        if configured_remote.returncode == 0:
            branch_remote = configured_remote.stdout.strip()
    remote_names = _remote_names(repo)
    if branch_remote in remote_names:
        return branch_remote
    if "origin" in remote_names:
        return "origin"
    return remote_names[0] if remote_names else None


def _remote_web_url(repo: Path) -> Optional[str]:
    remote_names = _remote_names(repo)
    preferred_remote = _preferred_remote(repo)
    candidates = [preferred_remote, *remote_names]
    for remote_name in dict.fromkeys(name for name in candidates if name):
        remote = _run_git(repo, "remote", "get-url", remote_name)
        if remote.returncode == 0:
            web_url = _web_repository_url(remote.stdout)
            if web_url:
                return web_url
    return None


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

    current_branch = _run_git(repo, "branch", "--show-current")
    branch = current_branch.stdout.strip() if current_branch.returncode == 0 else ""
    if not branch:
        branch = header.removeprefix("## ").split("...", 1)[0].split(" [", 1)[0]
        if branch.startswith("No commits yet on "):
            branch = branch.removeprefix("No commits yet on ")
        elif branch == "HEAD (no branch)":
            branch = "HEAD detached"
    return {
        "branch": branch or "HEAD detached",
        "summary": header.removeprefix("## "),
        "remote_url": _remote_web_url(repo),
        "files": files,
        "clean": not files,
    }


def _load_cache() -> dict[str, object]:
    try:
        contents = CACHE_FILE.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {"roots": [], "repositories": []}
    except (OSError, UnicodeDecodeError) as exc:
        raise RequestError(f"Could not read repository cache: {exc}", 500) from exc

    try:
        cache = json.loads(contents)
    except json.JSONDecodeError as exc:
        raise RequestError(f"Repository cache is invalid JSON: {exc}", 500) from exc
    if not isinstance(cache, dict) or cache.get("version") != 1:
        raise RequestError("Repository cache has an unsupported format.", 500)

    roots = cache.get("roots")
    repositories = cache.get("repositories")
    if not isinstance(roots, list) or not all(isinstance(root, str) for root in roots):
        raise RequestError("Repository cache has invalid root folders.", 500)
    if not isinstance(repositories, list):
        raise RequestError("Repository cache has an invalid repository list.", 500)

    normalized: list[dict[str, object]] = []
    for item in repositories:
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("path"), str)
            or not isinstance(item.get("name"), str)
            or not isinstance(item.get("branch"), str)
        ):
            raise RequestError("Repository cache contains an invalid entry.", 500)
        remote_url = item.get("remote_url")
        normalized.append(
            {
                "path": item["path"],
                "name": item["name"],
                "branch": item["branch"],
                "remote_url": _web_repository_url(remote_url) if isinstance(remote_url, str) else None,
            }
        )
    return {"roots": roots, "repositories": normalized}


def _save_cache(roots: list[str], repositories: list[dict[str, object]]) -> None:
    payload = {
        "version": 1,
        "roots": roots,
        "repositories": [
            {
                "path": item["path"],
                "name": item["name"],
                "branch": item.get("branch", ""),
                "remote_url": item.get("remote_url"),
            }
            for item in repositories
        ],
    }
    CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
    temporary_path: Optional[Path] = None
    try:
        with CACHE_LOCK:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=CACHE_FILE.parent,
                prefix=".repositories-",
                suffix=".tmp",
                delete=False,
            ) as cache_file:
                temporary_path = Path(cache_file.name)
                json.dump(payload, cache_file, indent=2)
                cache_file.write("\n")
                cache_file.flush()
                os.fsync(cache_file.fileno())
            os.replace(temporary_path, CACHE_FILE)
    finally:
        if temporary_path is not None and temporary_path.exists():
            temporary_path.unlink()


def _persist_roots(value: object) -> dict[str, list[str]]:
    if not isinstance(value, list) or not all(
        isinstance(root, str) and root.strip() for root in value
    ):
        raise RequestError("Root folders must be a list of non-empty paths.")
    roots = list(dict.fromkeys(root.strip() for root in value))
    with CACHE_LOCK:
        cache = _load_cache()
        _save_cache(roots, cache["repositories"])
    return {"roots": roots}


def _sync_cache(roots: object) -> dict[str, object]:
    if roots is None:
        roots = _load_cache()["roots"]
    scan = _discover(roots)
    repositories: list[dict[str, object]] = []
    errors = list(scan["errors"])
    for discovered in scan["repositories"]:
        entry: dict[str, object] = {
            "path": discovered["path"],
            "name": discovered["name"],
            "branch": "",
            "remote_url": None,
        }
        try:
            status = _status(Path(discovered["path"]))
        except RequestError as exc:
            errors.append(f"{discovered['path']}: {exc}")
            entry["status_error"] = str(exc)
        else:
            entry["branch"] = status["branch"]
            entry["remote_url"] = status["remote_url"]
            entry["status"] = status
        repositories.append(entry)

    _save_cache(scan["roots"], repositories)
    return {"roots": scan["roots"], "repositories": repositories, "errors": errors}


def _code_version() -> str:
    digest = hashlib.sha256()
    for name in WATCHED_FILES:
        digest.update(name.encode("utf-8"))
        digest.update((APP_DIR / name).read_bytes())
    return digest.hexdigest()


APP_VERSION = _code_version()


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


def _validate_branch_name(repo: Path, value: object) -> str:
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        raise RequestError("Enter a branch name.")
    branch = value.strip()
    if branch.startswith("-") or branch.startswith("@{"):
        raise RequestError("That branch name is not valid.")
    result = _run_git(repo, "check-ref-format", "--branch", branch)
    if result.returncode:
        raise RequestError(f"Invalid branch name: {branch}")
    return branch


def _validate_checkout_ref(repo: Path, value: object) -> str:
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        raise RequestError("Enter a branch, tag, or commit to check out.")
    reference = value.strip()
    if reference.startswith("-") or any(character.isspace() for character in reference):
        raise RequestError("That checkout reference is not valid.")
    result = _run_git(repo, "rev-parse", "--verify", "--quiet", f"{reference}^{{commit}}")
    if result.returncode:
        raise RequestError(f"Branch, tag, or commit not found: {reference}")
    return reference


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
    elif action == "switch_branch":
        branch = _validate_branch_name(repo, body.get("branch"))
        result = _git_result(repo, "switch", branch)
    elif action == "checkout":
        reference = _validate_checkout_ref(repo, body.get("ref"))
        result = _git_result(repo, "checkout", reference)
    elif action == "create_branch":
        branch = _validate_branch_name(repo, body.get("branch"))
        remote = _preferred_remote(repo)
        if not remote:
            raise RequestError("Configure a Git remote before creating and pushing a branch.")
        switched = _git_result(repo, "switch", "-c", branch)
        if not switched["ok"]:
            return switched
        pushed = _git_result(repo, "push", "--set-upstream", remote, branch)
        pushed["command"] = f"git switch -c {branch}\ngit push --set-upstream {remote} {branch}"
        pushed["output"] = "\n".join(
            part for part in (str(switched["output"]), str(pushed["output"])) if part
        )
        return pushed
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
        if path in {"/api/cache", "/api/version"}:
            try:
                self._check_local_request()
                self._check_api_access()
                if path == "/api/cache":
                    self._json(_load_cache())
                else:
                    self._json({"version": APP_VERSION})
            except RequestError as exc:
                self._json({"error": str(exc)}, exc.status)
            except OSError as exc:
                self._json({"error": f"Could not read application state: {exc}"}, 500)
            return
        if path not in {"/", "/index.html", "/styles.css", "/app.js"}:
            self.send_error(404, "Not found")
            return
        try:
            self._check_local_request()
        except RequestError as exc:
            self.send_error(exc.status, str(exc))
            return
        self.path = path
        super().do_GET()

    def end_headers(self) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")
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
        host_header = self.headers.get("Host", "")
        try:
            host_parts = urlsplit("//" + host_header)
            host = host_parts.hostname
            port = host_parts.port
        except ValueError as exc:
            raise RequestError("Invalid host header.", 403) from exc
        bind_host = _configured_bind_host()
        allowed_hosts = {"localhost", "127.0.0.1", "::1", bind_host}
        if host not in allowed_hosts or port != PORT:
            raise RequestError("This app only accepts requests addressed to its configured IP.", 403)
        origin = self.headers.get("Origin")
        if origin:
            try:
                parsed = urlsplit(origin)
            except ValueError as exc:
                raise RequestError("Invalid origin header.", 403) from exc
            origin_host = parsed.hostname
            origin_authority = parsed.netloc.lower()
            expected_scheme = "http" if ipaddress.ip_address(bind_host).is_loopback else "https"
            if parsed.scheme != expected_scheme or origin_host not in allowed_hosts:
                raise RequestError("Cross-origin requests are not allowed.", 403)
            if origin_authority != host_header.lower():
                raise RequestError("Cross-origin requests are not allowed.", 403)

    def _check_api_access(self) -> None:
        try:
            client_address = ipaddress.ip_address(self.client_address[0])
        except ValueError as exc:
            raise RequestError("Could not verify the client address.", 403) from exc
        if client_address.is_loopback:
            return
        authorization = self.headers.get("Authorization", "")
        if not ACCESS_TOKEN or not hmac.compare_digest(authorization, f"Bearer {ACCESS_TOKEN}"):
            raise RequestError("A valid LAN access key is required.", 401)

    def do_POST(self) -> None:
        try:
            self._check_local_request()
            self._check_api_access()
            length = int(self.headers.get("Content-Length", "0"))
            if length < 0 or length > MAX_REQUEST_SIZE:
                raise RequestError("Request body is too large.", 413)
            raw = self.rfile.read(length)
            body = json.loads(raw.decode("utf-8"))
            if not isinstance(body, dict):
                raise RequestError("Expected a JSON object.")

            if self.path == "/api/scan":
                response = _sync_cache(body.get("roots"))
            elif self.path == "/api/roots":
                response = _persist_roots(body.get("roots"))
            elif self.path == "/api/folders":
                response = _scan_subfolders(body.get("roots"))
            elif self.path == "/api/folder-contents":
                response = _list_folder_contents(body.get("folder"), body.get("root"))
            elif self.path == "/api/open-item":
                _folder, item = _folder_item_path(body.get("folder"), body.get("root"), body.get("name"))
                response = _open_in_default_app(item)
            elif self.path == "/api/delete-item":
                response = _delete_folder_item(body.get("folder"), body.get("root"), body.get("name"))
            elif self.path == "/api/open-folder":
                response = _open_in_vscode(_folder_path(body.get("folder")))
            elif self.path == "/api/delete-folder":
                response = _delete_folder(body.get("folder"), body.get("root"))
            elif self.path == "/api/mkdir":
                response = _create_subfolder(body.get("root"), body.get("name"))
            elif self.path == "/api/clone":
                response = _clone_repository(body.get("root"), body.get("url"))
                if response["ok"]:
                    try:
                        cache = _sync_cache(body.get("roots"))
                    except (RequestError, OSError) as exc:
                        response["cache_error"] = str(exc)
                    else:
                        response["cache_repositories"] = cache["repositories"]
                        response["cache_errors"] = cache["errors"]
            elif self.path == "/api/status":
                response = _status(_repo_path(body.get("repo")))
            elif self.path == "/api/open-vscode":
                response = _open_in_vscode(_repo_path(body.get("repo")))
            elif self.path == "/api/action":
                repo = _repo_path(body.get("repo"))
                action = body.get("action")
                if action in CACHE_REFRESH_ACTIONS:
                    try:
                        response = _action(repo, body)
                    except subprocess.TimeoutExpired:
                        response = {
                            "ok": False,
                            "command": f"git {action}",
                            "output": "Git operation timed out; refresh repository status to check for partial changes.",
                            "returncode": -1,
                        }
                    try:
                        cache = _sync_cache(body.get("roots"))
                    except (RequestError, OSError) as exc:
                        response["cache_error"] = str(exc)
                    else:
                        response["cache_repositories"] = cache["repositories"]
                        response["cache_errors"] = cache["errors"]
                else:
                    response = _action(repo, body)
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


def _serve() -> None:
    global ACCESS_TOKEN
    bind_host = _configured_bind_host()
    address = ipaddress.ip_address(bind_host)
    tls_context = None
    if not address.is_loopback:
        ACCESS_TOKEN, tls_context, certificate_path, token_path, fingerprint = _prepare_lan_access(bind_host)
    server = ThreadingHTTPServer((bind_host, PORT), GitManagerHandler)
    if tls_context:
        server.socket = tls_context.wrap_socket(server.socket, server_side=True)
    server.daemon_threads = False
    server.block_on_close = True
    signal.signal(
        signal.SIGTERM,
        lambda _signum, _frame: threading.Thread(target=server.shutdown, daemon=True).start(),
    )
    if tls_context:
        print(f"Git Manager is running at https://{bind_host}:{PORT}")
        print(f"Access key file: {token_path}")
        print(f"Trust this certificate on client devices: {certificate_path}")
        print(f"Certificate SHA-256 fingerprint: {fingerprint}")
    else:
        print(f"Git Manager is running at http://{bind_host}:{PORT}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping Git Manager.")
    finally:
        server.server_close()


def _stop_worker(worker: subprocess.Popen[bytes]) -> None:
    if worker.poll() is not None:
        return
    worker.terminate()
    try:
        worker.wait(timeout=125)
    except subprocess.TimeoutExpired:
        worker.kill()
        worker.wait()


def _preflight_update(script: str) -> Optional[str]:
    try:
        result = subprocess.run(
            [sys.executable, script, "--check"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return str(exc)
    if result.returncode:
        return result.stderr.strip() or f"preflight exited with code {result.returncode}"
    return None


def _supervise() -> None:
    script = str(Path(__file__).resolve())
    stop_requested = threading.Event()
    signal.signal(signal.SIGTERM, lambda _signum, _frame: stop_requested.set())
    print("Watching application files for safe automatic updates.", flush=True)
    while True:
        if stop_requested.is_set():
            return
        version = _code_version()
        worker = subprocess.Popen([sys.executable, script, "--serve"])
        try:
            while worker.poll() is None:
                if stop_requested.is_set():
                    _stop_worker(worker)
                    return
                time.sleep(RESTART_POLL_SECONDS)
                observed = _code_version()
                if observed == version:
                    continue
                time.sleep(RESTART_POLL_SECONDS)
                if _code_version() != observed:
                    version = _code_version()
                    continue
                if stop_requested.is_set():
                    _stop_worker(worker)
                    return
                preflight_error = _preflight_update(script)
                if preflight_error:
                    print(f"Update preflight failed; keeping the current app running: {preflight_error}", flush=True)
                    version = observed
                    continue
                print("Application files changed; restarting safely.", flush=True)
                _stop_worker(worker)
                os.execv(sys.executable, [sys.executable, script])

            if _code_version() != version:
                os.execv(sys.executable, [sys.executable, script])
            if worker.returncode == 0:
                return
            print(f"Application server exited with code {worker.returncode}; restarting.", flush=True)
            time.sleep(1)
        except KeyboardInterrupt:
            _stop_worker(worker)
            print("\nStopping Git Manager supervisor.")
            return


def main() -> None:
    if len(sys.argv) > 1 and sys.argv[1] == "--serve":
        _serve()
    elif len(sys.argv) > 1 and sys.argv[1] == "--check":
        return
    else:
        _supervise()


if __name__ == "__main__":
    main()
