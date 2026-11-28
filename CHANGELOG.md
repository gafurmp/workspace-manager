# Changelog

## 2026-11-28

- Add a **Clone here** action beside each configured root. It accepts a Git URL, clones into the selected root, displays command output, and refreshes the repository cache.
- Add an **Open in VS Code** button for opening the selected repository on the host.
- Add optional HTTPS LAN access bound to a private host IP, protected by a generated access key and TLS certificate.
- Add branch switching, checkout of a branch/tag/commit, and branch creation that switches to the new branch and pushes it to the configured remote.
- Show the current branch and provide a button to open the current branch's remote in a browser.
- Persist discovered repositories and branch metadata in an atomically written cache; refresh the cache during scans and syncs.
- Restart the app safely after source updates and reload open app pages after restart.

## 2026-11-26 — `f8278d1` Initial commit

- Create a local web app for managing Git repositories discovered under multiple root folders.
- Add common Git actions, per-file stage/unstage/compare controls, a command output console, and a repository-root terminal mode.
- Keep the implementation dependency-free with a Python standard-library server and HTML, CSS, and JavaScript frontend.
