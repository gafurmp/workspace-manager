# Git Manager

A local web app for finding Git repositories under multiple root folders and running common Git operations.

## Requirements

- Python 3.9+
- Git installed and available on `PATH`
- A modern browser

No Python packages or database are required. Root-folder settings are saved in this browser's local storage.

## Run

From this directory:

```sh
python3 server.py
```

Open [http://127.0.0.1:8765](http://127.0.0.1:8765). Add one or more root-folder paths and choose **Scan all**. The app searches each folder recursively for repositories.

The app binds only to localhost. Repository actions and terminal commands are executed on this machine, with the selected repository as the working directory. Terminal mode runs one shell command at a time; commands that require an interactive prompt or full-screen terminal are not supported.

**Destructive actions:** Discard changes deletes untracked files and resets tracked changes. Hard reset discards tracked working-tree and staged changes. Undo last commit uses a soft reset and keeps the commit's changes staged. Each action asks for confirmation where appropriate.
