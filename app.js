const ROOTS_KEY = "git-manager.roots";
const ACCESS_TOKEN_KEY = "git-manager.lan-access-key";
const CACHE_REFRESH_ACTIONS = new Set(["sync", "switch_branch", "checkout", "create_branch"]);
const state = {
  roots: loadRoots(),
  repositories: [],
  folderGroups: [],
  folderChildren: new Map(),
  folderContents: new Map(),
  expandedFolders: new Set(),
  expandedContents: new Set(),
  loadingFolders: new Set(),
  loadingContents: new Set(),
  collapsedRoots: new Set(),
  showHiddenFolders: false,
  selected: "",
  statuses: new Map(),
  mode: "output",
  busy: false,
  cloneRoot: "",
};
let appVersion = "";
let versionPollFailures = 0;
let accessTokenPrompt;
let resolveAccessTokenPrompt;

const $ = (selector) => document.querySelector(selector);
const repositoryList = $("#repository-list");

function loadRoots() {
  try {
    const stored = JSON.parse(localStorage.getItem(ROOTS_KEY) || "[]");
    return Array.isArray(stored) ? stored.filter((item) => typeof item === "string") : [];
  } catch {
    return [];
  }
}

function saveRoots() {
  localStorage.setItem(ROOTS_KEY, JSON.stringify(state.roots));
}

async function persistRoots() {
  try {
    await api("roots", { roots: state.roots });
    return true;
  } catch (error) {
    showToast(`Could not save root folders: ${error.message}`, true);
    return false;
  }
}

function escapeHtml(value) {
  return String(value).replace(/[&<>"']/g, (char) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  })[char]);
}

function showToast(message, isError = false) {
  const toast = $("#toast");
  toast.textContent = message;
  toast.classList.toggle("error", isError);
  toast.classList.add("visible");
  clearTimeout(showToast.timeout);
  showToast.timeout = setTimeout(() => toast.classList.remove("visible"), 3200);
}

function requestAccessToken() {
  if (!accessTokenPrompt) {
    accessTokenPrompt = new Promise((resolve) => {
      resolveAccessTokenPrompt = resolve;
      $("#access-token").value = "";
      $("#access-dialog").showModal();
      $("#access-token").focus();
    }).finally(() => {
      accessTokenPrompt = null;
    });
  }
  return accessTokenPrompt;
}

function finishAccessTokenPrompt(token) {
  const resolve = resolveAccessTokenPrompt;
  resolveAccessTokenPrompt = null;
  if ($("#access-dialog").open) $("#access-dialog").close();
  if (resolve) resolve(token);
}

async function requestJson(url, options) {
  const send = (token) => fetch(url, {
    ...options,
    headers: {
      ...(options.headers || {}),
      ...(token ? { Authorization: `Bearer ${token}` } : {}),
    },
  });
  let token = localStorage.getItem(ACCESS_TOKEN_KEY) || "";
  let response = await send(token);
  if (response.status === 401) {
    localStorage.removeItem(ACCESS_TOKEN_KEY);
    token = await requestAccessToken();
    if (!token) throw new Error("LAN access key is required.");
    localStorage.setItem(ACCESS_TOKEN_KEY, token);
    response = await send(token);
    if (response.status === 401) {
      localStorage.removeItem(ACCESS_TOKEN_KEY);
      throw new Error("The LAN access key was not accepted.");
    }
  }
  const result = await response.json();
  if (!response.ok) throw new Error(result.error || `Request failed (${response.status})`);
  return result;
}

async function api(endpoint, data) {
  return requestJson(`/api/${endpoint}`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(data),
  });
}

async function apiGet(endpoint) {
  return requestJson(`/api/${endpoint}`, { cache: "no-store" });
}

function selectedRepository() {
  return state.repositories.find((repo) => repo.path === state.selected);
}

function applyRepositorySnapshot(repositories) {
  const previousSelection = state.selected;
  state.statuses = new Map();
  state.repositories = repositories.map((repo) => {
    const { status, ...entry } = repo;
    if (status) state.statuses.set(repo.path, status);
    return entry;
  });
  state.selected = state.repositories.some((repo) => repo.path === previousSelection)
    ? previousSelection
    : (state.repositories[0]?.path || "");
  renderRepositories();
}

function renderRoots() {
  $("#root-list").innerHTML = state.roots.map((root, index) => `
    <div class="root-chip">
      <span title="${escapeHtml(root)}">${escapeHtml(root)}</span>
      <button class="root-mkdir-button icon-button" type="button" aria-label="Create a subfolder in ${escapeHtml(root)}" title="Create subfolder" data-mkdir-root="${index}">＋</button>
      <button class="root-clone-button icon-button" type="button" aria-label="Clone repository into ${escapeHtml(root)}" title="Clone here" data-clone-root="${index}"><svg class="codicon-icon" aria-hidden="true"><use href="#repo-clone-icon"></use></svg></button>
      <button class="root-copy-button icon-button" type="button" aria-label="Copy path of ${escapeHtml(root)}" title="Copy path" data-copy-root="${index}"><svg class="action-icon" aria-hidden="true"><use href="#folder-copy-icon"></use></svg></button>
      <button class="root-remove-button icon-button" type="button" aria-label="Remove ${escapeHtml(root)} from root folders" title="Remove root" data-remove-root="${index}">×</button>
    </div>`).join("");
}

async function copyPath(path) {
  try {
    await navigator.clipboard.writeText(path);
    showToast("Folder path copied.");
  } catch (error) {
    showToast(`Could not copy folder path: ${error.message}`, true);
  }
}

function renderFolderGroups() {
  const container = $("#folder-groups");
  if (!state.roots.length) {
    container.innerHTML = '<div class="folder-empty">Add a root folder above to see its immediate subfolders.</div>';
    return;
  }
  if (!state.folderGroups.length) {
    container.innerHTML = '<div class="folder-empty">No subfolders found in the configured root folders.</div>';
    return;
  }
  function renderFolderContents(path, rootPath) {
    if (!state.expandedContents.has(path)) return "";
    const items = state.folderContents.get(path);
    const loading = state.loadingContents.has(path);
    const contents = loading
      ? '<div class="folder-empty">Loading contents…</div>'
      : items?.length
        ? `<div class="contents-list">${items.map((item) => `
          <div class="contents-item">
            <div class="contents-item-description">
              <span class="contents-kind">${escapeHtml(item.kind)}</span>
              <span class="contents-name" title="${escapeHtml(item.path)}">${escapeHtml(item.name)}</span>
              <div class="contents-item-actions">
                <button class="button button-secondary contents-open-button icon-button" type="button" aria-label="Open ${escapeHtml(item.name)} in its default application" title="Open in default application" data-open-item="${escapeHtml(item.name)}" data-folder="${escapeHtml(path)}" data-root="${escapeHtml(rootPath)}">↗</button>
                <button class="button button-secondary contents-copy-button icon-button" type="button" aria-label="Copy path of ${escapeHtml(item.name)}" title="Copy path" data-copy-item="${escapeHtml(item.path)}"><svg class="action-icon" aria-hidden="true"><use href="#folder-copy-icon"></use></svg></button>
                <button class="button button-danger contents-delete-button icon-button" type="button" aria-label="Delete ${escapeHtml(item.name)}" title="Delete item" data-delete-item="${escapeHtml(item.name)}" data-item-kind="${escapeHtml(item.kind)}" data-folder="${escapeHtml(path)}" data-root="${escapeHtml(rootPath)}"><svg class="action-icon" aria-hidden="true"><use href="#folder-delete-icon"></use></svg></button>
              </div>
            </div>
          </div>`).join("")}</div>`
        : '<div class="folder-empty">This folder is empty.</div>';
    return `<section class="folder-contents-panel">
      <div class="folder-contents-heading">
        <strong>Immediate contents</strong>
        <button class="folder-toggle-button icon-button" type="button" aria-expanded="true" aria-label="Hide contents of ${escapeHtml(path)}" title="Hide contents" data-toggle-contents="${escapeHtml(path)}" data-root="${escapeHtml(rootPath)}">⌃</button>
      </div>
      ${contents}
    </section>`;
  }
  function renderFolderItems(folders, rootPath) {
    const visibleFolders = folders.filter((folder) => state.showHiddenFolders || !folder.name.startsWith("."));
    if (!visibleFolders.length) {
      return `<div class="folder-empty">${folders.length ? "Only hidden folders are currently hidden." : "No subfolders found."}</div>`;
    }
    return `<div class="folder-list">${visibleFolders.map((folder) => {
      const expanded = state.expandedFolders.has(folder.path);
      const loading = state.loadingFolders.has(folder.path);
      const children = state.folderChildren.get(folder.path);
      const nested = expanded
        ? `<div class="folder-children" role="group">${loading
          ? '<div class="folder-empty">Loading folders…</div>'
          : children ? renderFolderItems(children, rootPath) : '<div class="folder-empty">No subfolders found.</div>'}</div>`
        : "";
      return `<div class="folder-entry">
        <div class="folder-row">
          <span class="folder-name" title="${escapeHtml(folder.path)}" data-folder-path="${escapeHtml(folder.path)}" data-root="${escapeHtml(rootPath)}">${escapeHtml(folder.name)}</span>
          <div class="folder-actions">
            <button class="folder-expand-button icon-button" type="button" aria-expanded="${expanded}" aria-label="${expanded ? "Collapse" : "Expand"} ${escapeHtml(folder.name)}" title="${expanded ? "Collapse" : "Expand"} folder" data-toggle-folder="${escapeHtml(folder.path)}" data-root="${escapeHtml(rootPath)}">${expanded ? "−" : "+"}</button>
            <button class="button button-secondary folder-open-button icon-button" type="button" aria-label="Open ${escapeHtml(folder.name)} in VS Code" title="Open in VS Code" data-open-folder="${escapeHtml(folder.path)}"><svg class="vscode-icon" viewBox="0 0 24 24" aria-hidden="true"><path d="M17.5 2.5 8.7 10.1 4.3 6.7 2 7.9v8.2l2.3 1.2 4.4-3.4 8.8 7.6 4.2-1.7V4.2zM17.4 6.7v10.6l-5.3-5.3zM4.6 10l2.2 2-2.2 2z"/></svg></button>
            <button class="button button-secondary folder-copy-button icon-button" type="button" aria-label="Copy path of ${escapeHtml(folder.name)}" title="Copy path" data-copy-folder="${escapeHtml(folder.path)}"><svg class="action-icon" aria-hidden="true"><use href="#folder-copy-icon"></use></svg></button>
            <button class="button button-secondary folder-contents-button icon-button" type="button" aria-expanded="${state.expandedContents.has(folder.path)}" aria-label="${state.expandedContents.has(folder.path) ? "Hide" : "View"} contents of ${escapeHtml(folder.name)}" title="${state.expandedContents.has(folder.path) ? "Hide" : "View"} contents" data-toggle-contents="${escapeHtml(folder.path)}" data-root="${escapeHtml(rootPath)}"><svg class="action-icon" aria-hidden="true"><use href="#eye-icon"></use></svg></button>
            <button class="button button-danger folder-delete-button icon-button" type="button" aria-label="Delete ${escapeHtml(folder.name)} and its contents" title="Delete folder" data-delete-folder="${escapeHtml(folder.path)}" data-root="${escapeHtml(rootPath)}"><svg class="action-icon" aria-hidden="true"><use href="#folder-delete-icon"></use></svg></button>
          </div>
        </div>${nested}${renderFolderContents(folder.path, rootPath)}
      </div>`;
    }).join("")}</div>`;
  }
  container.innerHTML = state.folderGroups.map((group, index) => {
    const collapsed = state.collapsedRoots.has(group.path);
    return `
      <section class="folder-group panel">
        <div class="folder-group-heading">
          <div class="folder-group-title">
            <h2>${escapeHtml(group.name)}</h2>
            <div class="folder-group-actions">
              <button class="folder-toggle-button icon-button" type="button" aria-expanded="${state.expandedContents.has(group.path)}" aria-label="${state.expandedContents.has(group.path) ? "Hide" : "View"} contents of ${escapeHtml(group.name)}" title="${state.expandedContents.has(group.path) ? "Hide" : "View"} contents" data-toggle-contents="${escapeHtml(group.path)}" data-root="${escapeHtml(group.path)}"><svg class="action-icon" aria-hidden="true"><use href="#eye-icon"></use></svg></button>
              <button class="folder-toggle-button icon-button" type="button" aria-expanded="${!collapsed}" aria-controls="folder-content-${index}" aria-label="${collapsed ? "Expand" : "Collapse"} ${escapeHtml(group.name)}" title="${collapsed ? "Expand" : "Collapse"} root" data-toggle-root="${escapeHtml(group.path)}">${collapsed ? "⌄" : "⌃"}</button>
            </div>
            <span class="folder-group-path" title="${escapeHtml(group.path)}">${escapeHtml(group.path)}</span>
          </div>
        </div>
        <div class="folder-content" id="folder-content-${index}" ${collapsed ? "hidden" : ""}>
          ${renderFolderContents(group.path, group.path)}
          ${renderFolderItems(group.folders, group.path)}
        </div>
      </section>`;
  }).join("");
}

async function toggleFolder(path) {
  if (state.expandedFolders.has(path)) {
    state.expandedFolders.delete(path);
    renderFolderGroups();
    return;
  }
  state.expandedFolders.add(path);
  if (state.folderChildren.has(path)) {
    renderFolderGroups();
    return;
  }
  state.loadingFolders.add(path);
  renderFolderGroups();
  try {
    const result = await api("folders", { roots: [path] });
    const group = result.roots[0];
    state.folderChildren.set(path, group?.folders || []);
    if (result.errors.length) showToast(result.errors.join(" "), true);
  } catch (error) {
    state.expandedFolders.delete(path);
    showToast(error.message, true);
  } finally {
    state.loadingFolders.delete(path);
    renderFolderGroups();
  }
}

async function loadFolderContents(path, root) {
  state.loadingContents.add(path);
  renderFolderGroups();
  try {
    const result = await api("folder-contents", { folder: path, root });
    state.folderContents.set(path, result.items);
    return true;
  } catch (error) {
    state.expandedContents.delete(path);
    showToast(error.message, true);
    return false;
  } finally {
    state.loadingContents.delete(path);
    renderFolderGroups();
  }
}

async function toggleFolderContents(path, root) {
  if (state.expandedContents.has(path)) {
    state.expandedContents.delete(path);
    renderFolderGroups();
    return;
  }
  state.expandedContents.add(path);
  if (state.folderContents.has(path)) {
    renderFolderGroups();
    return;
  }
  await loadFolderContents(path, root);
}

function removeListedFolder(path) {
  for (const group of state.folderGroups) {
    group.folders = group.folders.filter((folder) => folder.path !== path);
  }
  for (const [parent, folders] of state.folderChildren) {
    state.folderChildren.set(parent, folders.filter((folder) => folder.path !== path));
  }
  state.folderChildren.delete(path);
  state.expandedFolders.delete(path);
  state.folderContents.delete(path);
  state.expandedContents.delete(path);
}

function switchTab(tab) {
  const foldersActive = tab === "folders";
  $("#repositories-tab").setAttribute("aria-selected", String(!foldersActive));
  $("#folders-tab").setAttribute("aria-selected", String(foldersActive));
  $("#repositories-panel").hidden = foldersActive;
  $("#folders-panel").hidden = !foldersActive;
  $("#scan-button").hidden = foldersActive;
  $("#scan-folders").hidden = !foldersActive;
  if (foldersActive) scanFolders();
}

function renderRepositories() {
  $("#repo-count").textContent = String(state.repositories.length);
  if (!state.repositories.length) {
    repositoryList.innerHTML = '<div class="empty-side">No repositories found yet. Add a root folder and scan.</div>';
    $("#welcome").hidden = false;
    $("#repository-view").hidden = true;
    return;
  }
  repositoryList.innerHTML = state.repositories.map((repo) => {
    const status = state.statuses.get(repo.path);
    return `<button type="button" class="repo-nav ${repo.path === state.selected ? "selected" : ""}" data-repo="${escapeHtml(repo.path)}" title="${escapeHtml(repo.name)} — ${escapeHtml(repo.path)}">
      <span class="repo-nav-icon" aria-hidden="true">⑂</span>
      <span class="repo-nav-name">${escapeHtml(repo.name)}</span>
      ${status && !status.clean ? '<span class="repo-nav-dirty" title="Has changes"></span>' : ""}
    </button>`;
  }).join("");
  $("#welcome").hidden = true;
  $("#repository-view").hidden = false;
  renderSelectedRepository();
}

function renderSelectedRepository() {
  const repo = selectedRepository();
  if (!repo) return;
  $("#repo-name").textContent = repo.name;
  $("#repo-parent").textContent = "REPOSITORY";
  $("#repo-path").textContent = repo.path;
  const status = state.statuses.get(repo.path);
  const branch = $("#repo-branch");
  const branchName = status?.branch || repo.branch;
  branch.textContent = branchName ? `[${branchName}]` : "";
  branch.hidden = !branchName;
  const openRemote = $("#open-remote");
  const remoteUrl = status?.remote_url || repo.remote_url;
  openRemote.disabled = !remoteUrl;
  openRemote.title = remoteUrl ? "Open repository remote" : "No web-compatible remote is configured.";
  openRemote.setAttribute("aria-label", `Open remote for ${repo.name}`);
  $("#open-vscode").setAttribute("aria-label", `Open ${repo.name} in VS Code`);
  const label = $("#repo-status-label");
  if (!status) {
    label.textContent = repo.branch ? "Cached · refresh for status" : "Not refreshed";
    label.className = "status-label";
  } else {
    label.textContent = status.clean ? "Working tree clean" : `${status.files.length} changed file${status.files.length === 1 ? "" : "s"}`;
    label.className = `status-label ${status.clean ? "clean" : "dirty"}`;
  }
  renderChanges(status);
  repositoryList.querySelectorAll(".repo-nav").forEach((item) => {
    item.classList.toggle("selected", item.dataset.repo === state.selected);
  });
}

function renderChanges(status) {
  const files = status?.files || [];
  $("#change-count").textContent = String(files.length);
  if (!status) {
    $("#changes-list").innerHTML = '<div class="no-changes">Refresh this repository to see its changes.</div>';
    return;
  }
  if (!files.length) {
    $("#changes-list").innerHTML = '<div class="no-changes">Working tree clean. Nothing to stage.</div>';
    return;
  }
  $("#changes-list").innerHTML = files.map((file) => {
    const staged = file.index_status !== " " && file.index_status !== "?";
    const path = escapeHtml(file.path);
    const fileArg = escapeHtml(file.path);
    return `<div class="change-row">
      <span class="change-status ${staged ? "staged" : ""}" title="Index / working tree">${escapeHtml(file.status)}</span>
      <span class="change-path" title="${path}">${path}</span>
      <div class="change-actions">
        <button type="button" class="file-action icon-button" aria-label="${staged ? "Unstage" : "Stage"} ${escapeHtml(file.path)}" title="${staged ? "Unstage" : "Stage"}" data-file-action="${staged ? "unstage_file" : "stage_file"}" data-file="${fileArg}">${staged ? "−" : "＋"}</button>
        <button type="button" class="file-action icon-button" aria-label="Compare ${escapeHtml(file.path)}" title="Compare file" data-file-action="compare" data-file="${fileArg}">⇄</button>
      </div>
    </div>`;
  }).join("");
}

function appendConsole(command, output = "", failed = false) {
  const body = $("#console-body");
  const placeholder = body.querySelector(".console-placeholder");
  if (placeholder) placeholder.remove();
  const entry = document.createElement("div");
  entry.className = "console-entry";
  const commandLine = document.createElement("div");
  commandLine.className = "console-command";
  commandLine.textContent = command;
  const outputLine = document.createElement("div");
  outputLine.className = `console-output${failed ? " error" : ""}`;
  outputLine.textContent = output || (failed ? "Command failed without additional output." : "Completed successfully with no output.");
  entry.append(commandLine, outputLine);
  body.append(entry);
  body.scrollTop = body.scrollHeight;
}

function setBusy(isBusy) {
  state.busy = isBusy;
  document.querySelectorAll(".action-button, .file-action, #terminal-form button, #scan-button, #scan-folders, #welcome-scan, #changes-refresh, .root-mkdir-button, .root-clone-button, [data-remove-root], [data-open-folder], [data-toggle-folder], [data-delete-folder], [data-toggle-contents], [data-open-item], [data-delete-item], #clone-submit, #open-vscode").forEach((button) => {
    button.disabled = isBusy;
  });
}

async function refreshRepository(path = state.selected) {
  if (!path) return;
  const status = await api("status", { repo: path });
  state.statuses.set(path, status);
  renderRepositories();
  if (state.selected === path) renderSelectedRepository();
  return status;
}

async function loadCachedRepositories() {
  try {
    const cache = await apiGet("cache");
    if (!state.roots.length && cache.roots.length) {
      state.roots = cache.roots;
      saveRoots();
      renderRoots();
      scanFolders();
    }
    await persistRoots();
    applyRepositorySnapshot(cache.repositories);
    const results = await Promise.allSettled(
      state.repositories.map((repo) => refreshRepository(repo.path)),
    );
    const failed = results.filter((result) => result.status === "rejected").length;
    if (failed) showToast(`${failed} cached repository status check${failed === 1 ? "" : "s"} failed.`, true);
  } catch (error) {
    showToast(error.message, true);
  }
}

async function scanAll() {
  setBusy(true);
  try {
    const result = await api("scan", { roots: state.roots });
    applyRepositorySnapshot(result.repositories);
    if (result.errors.length) showToast(`${result.repositories.length} repositories found; ${result.errors.join(" ")}`, true);
    else showToast(`${result.repositories.length} repositories found.`);
    if (state.selected) appendConsole("Scan all root folders", `${result.repositories.length} repository${result.repositories.length === 1 ? "" : "ies"} found.`);
  } catch (error) {
    showToast(error.message, true);
  } finally {
    setBusy(false);
  }
}

async function scanFolders() {
  if (!state.roots.length) {
    state.folderGroups = [];
    state.folderChildren.clear();
    state.folderContents.clear();
    state.expandedFolders.clear();
    state.expandedContents.clear();
    renderFolderGroups();
    return;
  }
  setBusy(true);
  try {
    const result = await api("folders", { roots: state.roots });
    state.folderGroups = result.roots;
    state.folderChildren.clear();
    state.folderContents.clear();
    state.expandedFolders.clear();
    state.expandedContents.clear();
    renderFolderGroups();
    if (result.errors.length) showToast(result.errors.join(" "), true);
  } catch (error) {
    showToast(error.message, true);
  } finally {
    setBusy(false);
  }
}

async function runAction(action, extra = {}) {
  const repo = selectedRepository();
  if (!repo) return;
  let message = "";
  let confirmed = false;
  if (action === "switch_branch") {
    const branch = window.prompt("Branch to switch to:");
    if (branch === null) return;
    extra = { ...extra, branch };
  }
  if (action === "checkout") {
    const ref = window.prompt("Branch, tag, or commit to check out:");
    if (ref === null) return;
    extra = { ...extra, ref };
  }
  if (action === "create_branch") {
    const branch = window.prompt("Name for the new branch:");
    if (branch === null) return;
    extra = { ...extra, branch };
  }
  if (action === "commit") {
    message = window.prompt("Commit message:");
    if (message === null) return;
    if (!message.trim()) {
      showToast("Commit message cannot be empty.", true);
      return;
    }
  }
  if (action === "discard") {
    confirmed = window.confirm("Discard all tracked changes and permanently delete untracked files in this repository?");
    if (!confirmed) return;
  }
  if (action === "hard_reset") {
    confirmed = window.confirm("Hard reset this repository to the current commit? Tracked working-tree and staged changes will be lost.");
    if (!confirmed) return;
  }
  if (action === "undo_commit") {
    confirmed = window.confirm("Undo the last commit with a soft reset? The commit will be removed and its changes kept staged.");
    if (!confirmed) return;
  }
  const commandNames = {
    sync: "git fetch --prune && git pull --ff-only", stage_all: "git add -A",
    switch_branch: `git switch ${extra.branch}`, checkout: `git checkout ${extra.ref}`,
    create_branch: `git switch -c ${extra.branch} && git push --set-upstream <remote> ${extra.branch}`,
    unstage_all: "git reset -- .", commit: `git commit -m "${message}"`,
    refresh: "git status", stash: "git stash push -u", stash_apply: "git stash apply",
    stash_pop: "git stash pop", discard: "git reset --hard HEAD && git clean -fd",
    undo_commit: "git reset --soft HEAD~1", hard_reset: "git reset --hard HEAD",
    push: "git push", stage_file: `git add -- ${extra.path}`, unstage_file: `git restore --staged -- ${extra.path}`,
  };
  setBusy(true);
  try {
    if (action === "refresh") {
      const status = await refreshRepository(repo.path);
      const output = status.clean
        ? `${status.summary}\nWorking tree clean.`
        : `${status.summary}\n${status.files.map((file) => `${file.status} ${file.path}`).join("\n")}`;
      appendConsole(commandNames.refresh, output);
      return;
    }
    const result = await api("action", {
      repo: repo.path, action, message, confirmed, ...extra,
      ...(CACHE_REFRESH_ACTIONS.has(action) ? { roots: state.roots } : {}),
    });
    appendConsole(result.command || commandNames[action] || action, result.output, !result.ok);
    if (!result.ok) showToast(`Command failed (exit ${result.returncode}).`, true);
    if (CACHE_REFRESH_ACTIONS.has(action)) {
      if (result.cache_repositories) applyRepositorySnapshot(result.cache_repositories);
      if (result.cache_error) showToast(`Repository cache update failed: ${result.cache_error}`, true);
      else if (result.cache_errors?.length) showToast(result.cache_errors.join(" "), true);
      if (!result.cache_repositories) await refreshRepository(repo.path);
    } else {
      await refreshRepository(repo.path);
    }
  } catch (error) {
    appendConsole(commandNames[action] || action, error.message, true);
    showToast(error.message, true);
  } finally {
    setBusy(false);
  }
}

async function compareFile(path) {
  const repo = selectedRepository();
  if (!repo) return;
  setBusy(true);
  try {
    const result = await api("compare", { repo: repo.path, path });
    appendConsole(`git diff -- ${path}`, result.diff);
    setMode("output");
  } catch (error) {
    appendConsole(`Compare ${path}`, error.message, true);
    showToast(error.message, true);
  } finally {
    setBusy(false);
  }
}

function setMode(mode) {
  state.mode = mode;
  $("#output-mode").classList.toggle("active", mode === "output");
  $("#terminal-mode").classList.toggle("active", mode === "terminal");
  $("#terminal-form").hidden = mode !== "terminal";
  $("#terminal-note").hidden = mode !== "terminal";
  $("#console-context").textContent = mode === "terminal"
    ? `Shell commands run from ${selectedRepository()?.path || "the repository root"}.`
    : "Command output will appear here.";
  if (mode === "terminal") $("#terminal-command").focus();
}

$("#root-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const input = $("#root-input");
  const path = input.value.trim();
  if (!path) return;
  if (state.roots.includes(path)) {
    showToast("That root folder is already in the list.");
    return;
  }
  state.roots.push(path);
  saveRoots();
  const saved = await persistRoots();
  renderRoots();
  input.value = "";
  if (saved) showToast("Root folder added.");
  scanFolders();
});

$("#root-list").addEventListener("click", async (event) => {
  const copyButton = event.target.closest("[data-copy-root]");
  if (copyButton) {
    const root = state.roots[Number(copyButton.dataset.copyRoot)];
    if (root) await copyPath(root);
    return;
  }
  const mkdirButton = event.target.closest("[data-mkdir-root]");
  if (mkdirButton) {
    const root = state.roots[Number(mkdirButton.dataset.mkdirRoot)];
    if (!root || mkdirButton.disabled) return;
    const name = window.prompt(`New folder name inside ${root}:`);
    if (name === null) return;
    createSubfolder(root, name);
    return;
  }
  const cloneButton = event.target.closest("[data-clone-root]");
  if (cloneButton) {
    const root = state.roots[Number(cloneButton.dataset.cloneRoot)];
    if (!root) return;
    state.cloneRoot = root;
    $("#clone-destination").textContent = `The repository will be cloned into ${root}`;
    $("#clone-url").value = "";
    $("#clone-dialog").showModal();
    $("#clone-url").focus();
    return;
  }
  const button = event.target.closest("[data-remove-root]");
  if (!button) return;
  state.roots.splice(Number(button.dataset.removeRoot), 1);
  saveRoots();
  const saved = await persistRoots();
  renderRoots();
  if (saved) showToast("Root folder removed.");
  scanFolders();
});

async function createSubfolder(root, name) {
  if (!name.trim()) {
    showToast("Enter a folder name.", true);
    return;
  }
  setBusy(true);
  try {
    const result = await api("mkdir", { root, name });
    showToast(`Created folder ${result.name}.`);
    await scanFolders();
  } catch (error) {
    showToast(error.message, true);
  } finally {
    setBusy(false);
  }
}

$("#clone-cancel").addEventListener("click", () => $("#clone-dialog").close());
$("#clone-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const url = $("#clone-url").value.trim();
  if (!state.cloneRoot || !url) {
    showToast("Choose a root folder and enter a Git URL.", true);
    return;
  }
  setBusy(true);
  try {
    const result = await api("clone", { root: state.cloneRoot, url, roots: state.roots });
    appendConsole(result.command || "git clone", result.output, !result.ok);
    if (result.cache_repositories) applyRepositorySnapshot(result.cache_repositories);
    if (result.cache_error) showToast(`Repository cloned, but cache update failed: ${result.cache_error}`, true);
    else if (result.cache_errors?.length) showToast(result.cache_errors.join(" "), true);
    else if (result.ok) showToast("Repository cloned.");
    if (!result.ok) showToast(`Clone failed (exit ${result.returncode}).`, true);
    if (result.ok) $("#clone-dialog").close();
  } catch (error) {
    appendConsole("git clone", error.message, true);
    showToast(error.message, true);
  } finally {
    setBusy(false);
  }
});

$("#access-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const token = $("#access-token").value.trim();
  if (!token) return;
  finishAccessTokenPrompt(token);
});
$("#access-cancel").addEventListener("click", () => finishAccessTokenPrompt(""));
$("#access-dialog").addEventListener("cancel", (event) => {
  event.preventDefault();
  finishAccessTokenPrompt("");
});

$("#scan-button").addEventListener("click", scanAll);
$("#scan-folders").addEventListener("click", scanFolders);
$("#welcome-scan").addEventListener("click", scanAll);
$("#show-hidden-folders").addEventListener("change", (event) => {
  state.showHiddenFolders = event.target.checked;
  renderFolderGroups();
});
document.querySelector(".tabs").addEventListener("click", (event) => {
  const button = event.target.closest("[data-tab]");
  if (button) switchTab(button.dataset.tab);
});
$("#folder-groups").addEventListener("click", async (event) => {
  const toggleButton = event.target.closest("[data-toggle-root]");
  if (toggleButton) {
    const root = toggleButton.dataset.toggleRoot;
    if (state.collapsedRoots.has(root)) state.collapsedRoots.delete(root);
    else state.collapsedRoots.add(root);
    renderFolderGroups();
    return;
  }
  const contentsToggle = event.target.closest("[data-toggle-contents]");
  if (contentsToggle && !contentsToggle.disabled) {
    const path = contentsToggle.dataset.toggleContents;
    state.collapsedRoots.delete(path);
    await toggleFolderContents(path, contentsToggle.dataset.root);
    return;
  }
  const folderToggle = event.target.closest("[data-toggle-folder]");
  if (folderToggle && !folderToggle.disabled) {
    await toggleFolder(folderToggle.dataset.toggleFolder);
    return;
  }
  const copyButton = event.target.closest("[data-copy-folder]");
  if (copyButton) {
    await copyPath(copyButton.dataset.copyFolder);
    return;
  }
  const contentsCopyButton = event.target.closest("[data-copy-item]");
  if (contentsCopyButton) {
    await copyPath(contentsCopyButton.dataset.copyItem);
    return;
  }
  const openItemButton = event.target.closest("[data-open-item]");
  if (openItemButton && !openItemButton.disabled) {
    setBusy(true);
    try {
      const result = await api("open-item", {
        folder: openItemButton.dataset.folder,
        root: openItemButton.dataset.root,
        name: openItemButton.dataset.openItem,
      });
      if (result.ok) showToast("Opening item in its default application.");
      else showToast(`Could not open item: ${result.output}`, true);
    } catch (error) {
      showToast(error.message, true);
    } finally {
      setBusy(false);
    }
    return;
  }
  const deleteItemButton = event.target.closest("[data-delete-item]");
  if (deleteItemButton && !deleteItemButton.disabled) {
    const name = deleteItemButton.dataset.deleteItem;
    const kind = deleteItemButton.dataset.itemKind;
    const folder = deleteItemButton.dataset.folder;
    const root = deleteItemButton.dataset.root;
    const description = kind === "folder"
      ? `folder "${name}" and everything inside it`
      : `item "${name}"`;
    if (!window.confirm(`Permanently delete ${description}? This cannot be undone.`)) return;
    setBusy(true);
    try {
      const result = await api("delete-item", { folder, root, name });
      removeListedFolder(result.path);
      state.folderContents.delete(folder);
      renderFolderGroups();
      const contentsLoaded = await loadFolderContents(folder, root);
      try {
        const scan = await api("scan", { roots: state.roots });
        applyRepositorySnapshot(scan.repositories);
        if (scan.errors.length) {
          showToast(`Item deleted; repository scan reported errors: ${scan.errors.join(" ")}`, true);
        } else if (contentsLoaded) {
          showToast(`Deleted ${name}.`);
        }
      } catch (error) {
        showToast(`Item deleted, but repository cache refresh failed: ${error.message}`, true);
      }
    } catch (error) {
      showToast(error.message, true);
    } finally {
      setBusy(false);
    }
    return;
  }
  const deleteButton = event.target.closest("[data-delete-folder]");
  if (deleteButton && !deleteButton.disabled) {
    const folder = deleteButton.dataset.deleteFolder;
    if (!window.confirm(`Permanently delete "${folder}" and everything inside it? This cannot be undone.`)) return;
    setBusy(true);
    try {
      await api("delete-folder", { folder, root: deleteButton.dataset.root });
      state.folderChildren.clear();
      state.expandedFolders.clear();
      await scanFolders();
      try {
        const result = await api("scan", { roots: state.roots });
        applyRepositorySnapshot(result.repositories);
        if (result.errors.length) {
          showToast(`Folder deleted; repository scan reported errors: ${result.errors.join(" ")}`, true);
        } else {
          showToast(`Deleted folder ${folder}.`);
        }
      } catch (error) {
        showToast(`Folder deleted, but repository cache refresh failed: ${error.message}`, true);
      }
    } catch (error) {
      showToast(error.message, true);
    } finally {
      setBusy(false);
    }
    return;
  }
  const button = event.target.closest("[data-open-folder]");
  if (!button || button.disabled) return;
  setBusy(true);
  try {
    const result = await api("open-folder", { folder: button.dataset.openFolder });
    if (result.ok) showToast("Opening folder in VS Code on this host.");
    else showToast(`Could not open VS Code (exit ${result.returncode}).`, true);
  } catch (error) {
    showToast(error.message, true);
  } finally {
    setBusy(false);
  }
});
$("#folder-groups").addEventListener("dblclick", async (event) => {
  const folderName = event.target.closest("[data-folder-path]");
  if (folderName) await toggleFolder(folderName.dataset.folderPath);
});
repositoryList.addEventListener("click", async (event) => {
  const button = event.target.closest("[data-repo]");
  if (!button) return;
  state.selected = button.dataset.repo;
  renderRepositories();
  try {
    await refreshRepository(state.selected);
  } catch (error) {
    appendConsole("git status", error.message, true);
    showToast(error.message, true);
  }
});

document.querySelector(".action-grid").addEventListener("click", (event) => {
  const button = event.target.closest("[data-action]");
  if (button && !button.disabled) runAction(button.dataset.action);
});
$("#changes-refresh").addEventListener("click", () => runAction("refresh"));
$("#open-remote").addEventListener("click", () => {
  const remoteUrl = state.statuses.get(state.selected)?.remote_url || selectedRepository()?.remote_url;
  if (remoteUrl) window.open(remoteUrl, "_blank", "noopener,noreferrer");
});
$("#open-vscode").addEventListener("click", async () => {
  const repo = selectedRepository();
  if (!repo) return;
  setBusy(true);
  try {
    const result = await api("open-vscode", { repo: repo.path });
    appendConsole(result.command, result.output, !result.ok);
    if (result.ok) showToast("Opening repository in VS Code on this host.");
    else showToast(`Could not open VS Code (exit ${result.returncode}).`, true);
  } catch (error) {
    appendConsole("Open in VS Code", error.message, true);
    showToast(error.message, true);
  } finally {
    setBusy(false);
  }
});
$("#changes-list").addEventListener("click", (event) => {
  const button = event.target.closest("[data-file-action]");
  if (!button || button.disabled) return;
  if (button.dataset.fileAction === "compare") compareFile(button.dataset.file);
  else runAction(button.dataset.fileAction, { path: button.dataset.file });
});
$("#output-mode").addEventListener("click", () => setMode("output"));
$("#terminal-mode").addEventListener("click", () => setMode("terminal"));
$("#clear-console").addEventListener("click", () => {
  $("#console-body").innerHTML = '<div class="console-placeholder">Console cleared.</div>';
});
$("#terminal-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const input = $("#terminal-command");
  const command = input.value.trim();
  const repo = selectedRepository();
  if (!repo || !command) return;
  input.value = "";
  setBusy(true);
  try {
    const result = await api("terminal", { repo: repo.path, command });
    appendConsole(result.command, result.output, !result.ok);
    if (!result.ok) showToast(`Command failed (exit ${result.returncode}).`, true);
    await refreshRepository(repo.path);
  } catch (error) {
    appendConsole(command, error.message, true);
    showToast(error.message, true);
  } finally {
    setBusy(false);
    input.focus();
  }
});

renderRoots();
renderFolderGroups();
renderRepositories();
if (state.roots.length) scanFolders();
loadCachedRepositories();

async function checkApplicationVersion() {
  try {
    const result = await apiGet("version");
    if (typeof result.version !== "string") throw new Error("Invalid application version response.");
    versionPollFailures = 0;
    if (!appVersion) {
      appVersion = result.version;
      return;
    }
    if (result.version !== appVersion) {
      showToast("Application updated. Reloading…");
      window.location.reload();
    }
  } catch (error) {
    versionPollFailures += 1;
    if (versionPollFailures === 1) showToast(`Reconnecting to Git Manager: ${error.message}`, true);
  }
}

checkApplicationVersion();
setInterval(checkApplicationVersion, 2500);
