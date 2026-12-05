# Git Manager

A local web app for finding Git repositories under multiple root folders and running common Git operations.

## Requirements

- Python 3.9+
- Git installed and available on `PATH`
- A modern browser

No Python packages or database are required. Root-folder settings are saved in this browser's local storage and in `~/.git-manager/repositories.json`, so they can be restored on the next startup. Repository paths and branch names are atomically cached in the same file and loaded when the app starts. **Scan all** replaces the repository cache with the current discovery results; **Sync** refreshes it as well.

## Run

From this directory:

```sh
python3 server.py
```

Open [http://127.0.0.1:8765](http://127.0.0.1:8765). In **Folders**, add one or more root-folder paths, create subfolders with **New folder**, and browse folders one level at a time by double-clicking a folder or using its expand button. **View contents** lists immediate files and subfolders; each item can be opened in its default application, deleted with confirmation, or copied by path. Copy any root or listed folder path, open folders in VS Code, or delete them with confirmation; deleting a folder also deletes its contents. In **Repositories**, choose **Scan all** to search those same roots recursively for Git repositories.

Use **Clone here** next to any configured root to clone a repository into that folder. HTTPS, SSH, Git, file, and SCP-style URLs are supported; after a successful clone the repository list and cache refresh automatically.

After a repository status refresh, its current branch appears beside the repository name. **Open remote** opens the selected branch's configured remote (or `origin` if there is no branch-specific remote) when a web URL can be derived.

**Open in VS Code** launches the selected repository on the host machine. It uses the `code` command when available, with the macOS Visual Studio Code app as a fallback.

Repository actions also support switching branches, checking out branches/tags/commits, and creating a branch. Creating a branch switches to it and immediately pushes it to the current branch's remote (or `origin`).

The server watches its Python and frontend source files. When they change, it gracefully restarts the server; open app pages detect the update and reload automatically.

By default the app binds only to localhost. To enable access from trusted devices on the same private network, set `GIT_MANAGER_HOST` to this host's private IP address before starting it:

```sh
GIT_MANAGER_HOST=192.168.1.20 python3 server.py
```

LAN mode serves HTTPS only, binds to that specific private IP, and requires an access key for API requests from other devices. On first run it creates a self-signed certificate and a random access key under `~/.git-manager/`; the startup output lists the certificate path and SHA-256 fingerprint. Trust the certificate on each client device before connecting to `https://<host-private-ip>:8765`, then enter the key stored in `~/.git-manager/lan-access-token`. Keep the key private and do not forward the app's port outside your trusted network. OpenSSL is required to generate the certificate.

Repository actions and terminal commands are executed on this machine, with the selected repository as the working directory. Terminal mode runs one shell command at a time; commands that require an interactive prompt or full-screen terminal are not supported.

**Destructive actions:** Discard changes deletes untracked files and resets tracked changes. Hard reset discards tracked working-tree and staged changes. Undo last commit uses a soft reset and keeps the commit's changes staged. Each action asks for confirmation where appropriate.
