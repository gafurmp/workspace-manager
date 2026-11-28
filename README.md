# Git Manager

A local web app for finding Git repositories under multiple root folders and running common Git operations.

## Requirements

- Python 3.9+
- Git installed and available on `PATH`
- A modern browser

No Python packages or database are required. Root-folder settings are saved in this browser's local storage.
Repository paths and branch names are atomically cached in `~/.git-manager/repositories.json` and loaded when the app starts. **Scan all** replaces the cache with the current discovery results; **Sync** refreshes it as well.

## Run

From this directory:

```sh
python3 server.py
```

Open [http://127.0.0.1:8765](http://127.0.0.1:8765). Add one or more root-folder paths and choose **Scan all**. The app searches each folder recursively for repositories.

Use **Clone here** next to any configured root to clone a repository into that folder. HTTPS, SSH, Git, file, and SCP-style URLs are supported; after a successful clone the repository list and cache refresh automatically.

After a repository status refresh, its current branch appears beside the repository name. **Open remote** opens the selected branch's configured remote (or `origin` if there is no branch-specific remote) when a web URL can be derived.

Repository actions also support switching branches, checking out branches/tags/commits, and creating a branch. Creating a branch switches to it and immediately pushes it to the current branch's remote (or `origin`).

The server watches its Python and frontend source files. When they change, it gracefully restarts the server; open app pages detect the update and reload automatically.

The app binds only to localhost. Repository actions and terminal commands are executed on this machine, with the selected repository as the working directory. Terminal mode runs one shell command at a time; commands that require an interactive prompt or full-screen terminal are not supported.

**Destructive actions:** Discard changes deletes untracked files and resets tracked changes. Hard reset discards tracked working-tree and staged changes. Undo last commit uses a soft reset and keeps the commit's changes staged. Each action asks for confirmation where appropriate.
