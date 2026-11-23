import {formatOf, mountPreview, preparePreview} from "./file-preview.mjs";
import {createNextcloudSource, nextcloudErrors} from "./nextcloud-source.mjs";
import {createFilesystemSource, filesystemErrors} from "./filesystem-source.mjs";

const bytes = new Intl.NumberFormat("de-DE", {maximumFractionDigits: 1});
const labels = {take: "Übernehmen", skip: "Überspringen", later: "Später"};
const sourceErrors = {
  unavailable: "Diese Quelle ist nicht verfügbar.",
  incomplete: "Der Katalog dieser Quelle ist unvollständig.",
  access_denied: "Auf diese Quelle kann nicht zugegriffen werden."
};
const previewErrors = {...nextcloudErrors, ...filesystemErrors};
const saveErrors = {
  ...previewErrors,
  import_conflict: "Die Sichtung wurde zwischenzeitlich geändert. Lade die Quelle neu.",
  import_request_too_large: "Diese Auswahl ist zu groß. Wähle weniger Dateien.",
  import_take_unavailable: "Mindestens eine Datei kann nicht übernommen werden.",
  invalid_request: "Die Metadaten oder der Zielpfad wurden abgelehnt. Prüfe die Auswahl."
};
const invalidatingNextcloudErrors = new Set([
  "import_conflict", "import_nextcloud_access_denied", "import_nextcloud_incomplete",
  "import_nextcloud_unavailable", "import_nextcloud_limit", "request_failed"
]);
const invalidatingFilesystemErrors = new Set([
  "import_conflict", "import_filesystem_access_denied", "import_filesystem_unavailable",
  "import_filesystem_incomplete", "import_filesystem_limit", "request_failed"
]);
const previewIcons = {text: "text", image: "image"};
const fileLimit = 1500;
const metadataLimit = 2 * 1024 * 1024;

function element(tag, className, text) {
  const result = document.createElement(tag);
  if (className) result.className = className;
  if (text !== undefined) result.textContent = text;
  return result;
}

function icon(name) {
  const namespace = "http://www.w3.org/2000/svg";
  const result = document.createElementNS(namespace, "svg");
  const use = document.createElementNS(namespace, "use");
  result.setAttribute("class", "icon");
  result.setAttribute("aria-hidden", "true");
  use.setAttribute("href", "#i-" + name);
  result.append(use);
  return result;
}

function button(text, onClick, className = "button outline") {
  const result = element("button", className, text);
  result.type = "button";
  result.addEventListener("click", onClick);
  return result;
}

function field(id, label, control) {
  const result = element("div", "import-field");
  const caption = element("label", "", label);
  control.id = id;
  caption.htmlFor = id;
  result.append(caption, control);
  return result;
}

function sizeLabel(size) {
  if (size === null) return "Größe unbekannt";
  for (const [unit, scale] of [["GiB", 1024 ** 3], ["MiB", 1024 ** 2], ["KiB", 1024]]) {
    if (size >= scale) return bytes.format(size / scale) + " " + unit;
  }
  return bytes.format(size) + " B";
}

function folderTree(items) {
  const root = {children: new Map(), path: "", label: "Alle Ordner"};
  for (const {path} of items) {
    const segments = path.split("/");
    segments.pop();
    let parent = root;
    for (const segment of segments) {
      if (!parent.children.has(segment)) parent.children.set(segment, {
        label: segment, path: parent.path + segment + "/", children: new Map()
      });
      parent = parent.children.get(segment);
    }
  }
  return root;
}

export function createImportReview({container, request, onPickFolder, announce}) {
  let visible = false, cleared = false, initialized = false;
  let sources = [], catalog = null, busy = false, notice = "", tone = "";
  let folder = "", expanded = new Set(), checked = new Set(), current = "";
  let cachedFolder = null, undo = null, work = null, pending = null, preview = null, dispose = null;
  let nextcloudConfig, nextcloudPending, filesystemConfig, filesystemPending;
  const targetDrafts = new Map();
  const staleSources = new Set();

  const source = element("select");
  const reload = button("Neu laden", () => void loadSources());
  const newFolder = button("Neuen Ordner wählen", () => onPickFolder());
  const refreshFolder = button("Ordner erneut wählen", () => onPickFolder(catalog.source.id));
  const status = element("p", "import-status");
  status.setAttribute("role", "status");
  const toolbar = element("div", "import-toolbar");
  toolbar.append(field("import-source", "Quelle", source), reload, newFolder, refreshFolder);
  const summary = element("p", "import-summary");
  const body = element("div", "import-layout");
  const tree = element("ul", "plain-list import-tree");
  const folders = element("nav", "import-folders");
  folders.setAttribute("aria-label", "Ordner");
  folders.append(element("h2", "", "Ordner"), tree);

  const listing = element("section", "import-listing");
  listing.setAttribute("aria-label", "Dateiliste zur Sichtung");
  listing.tabIndex = -1;
  const previousPage = button("Zurück", () => void changePage(catalog.page.index - 1));
  previousPage.setAttribute("aria-label", "Vorherige Dateiseite");
  const nextPage = button("Weiter", () => void changePage(catalog.page.index + 1));
  nextPage.setAttribute("aria-label", "Nächste Dateiseite");
  const pageLabel = element("span", "import-note");
  pageLabel.setAttribute("role", "status");
  pageLabel.tabIndex = -1;
  const pager = element("nav", "import-pager");
  pager.setAttribute("aria-label", "Nextcloud-Dateiseiten");
  pager.append(previousPage, pageLabel, nextPage);
  const pageScope = element("p", "import-note",
    "Filter und Sammelauswahl gelten für diese Seite. Die Übersicht zählt alle Dateien direkt im gewählten Ordner.");
  const search = element("input");
  search.type = "search";
  search.placeholder = "Name oder Pfad";
  const decisionFilter = element("select");
  for (const [value, label] of Object.entries({all: "Alle Dateien", open: "Offen", ...labels})) {
    decisionFilter.add(new Option(label, value));
  }
  const filters = element("div", "import-filters");
  filters.append(field("import-filter", "Dateien filtern", search),
    field("import-decision-filter", "Entscheidung", decisionFilter));

  const selectVisible = button("Sichtbare auswählen", () => selectBatch(visibleItems()));
  const selectFolder = button("Ordner auswählen", () => selectBatch(folderItems()));
  const deselect = button("Auswahl aufheben", () => {
    checked.clear();
    updateChecks();
  });
  const selection = element("div", "import-actions");
  selection.append(selectVisible, selectFolder, deselect);
  const selectionCount = element("p", "import-note");
  selectionCount.setAttribute("role", "status");
  const explain = element("p", "import-note", "Die Auswahl speichert eine Entscheidung pro Datei. Eine spätere Einzelentscheidung ersetzt sie.");
  const batchButtons = Object.entries(labels).map(([choice, label]) =>
    button(label, () => void save(decisionEntries(checked, choice)), choice === "take" ? "button primary" : "button outline"));
  const undoButton = button("Rückgängig", () => void save(undo, true), "button outline");
  const batchActions = element("div", "import-actions");
  batchActions.setAttribute("role", "group");
  batchActions.setAttribute("aria-label", "Entscheidung für die Auswahl");
  batchActions.append(...batchButtons, undoButton);
  const rows = element("ul", "plain-list import-rows");
  const empty = element("p", "import-empty");
  listing.append(pager, pageScope, filters, selection, selectionCount, batchActions, explain, rows, empty);

  const inspector = element("section", "import-inspector");
  const previewHeading = element("h2", "", "Vorschau");
  previewHeading.id = "import-preview-heading";
  inspector.setAttribute("aria-labelledby", previewHeading.id);
  previewHeading.tabIndex = -1;
  const returnButton = button("Zur Dateiliste", () => {
    const row = Array.from(rows.children).find(entry => entry.dataset.id === current);
    (row?.querySelector("button") || search).focus();
  }, "link-button import-back");
  const details = element("div", "import-detail");
  const pathLabel = element("p", "import-path");
  pathLabel.dir = "auto";
  const currentChoice = element("p", "import-note");
  const target = element("input");
  target.type = "text";
  target.maxLength = 4096;
  const targetField = field("import-target", "Zielpfad", target);
  const itemActions = element("div", "import-actions");
  itemActions.setAttribute("role", "group");
  itemActions.setAttribute("aria-label", "Entscheidung für diese Datei");
  const itemButtons = Object.entries(labels).map(([choice, label]) =>
    button(label, () => {
      const item = currentItem();
      if (item) void save(decisionEntries([item.id], choice, target.value));
    }, choice === "take" ? "button primary" : "button outline"));
  itemActions.append(...itemButtons);
  details.append(pathLabel, currentChoice, targetField, itemActions);
  const media = element("div", "import-preview");
  inspector.append(previewHeading, returnButton, details, media);
  body.append(folders, listing, inspector);
  const nextcloudPanel = element("section", "import-nextcloud");
  const filesystemPanel = element("section", "import-filesystem");
  function openReview(next) {
    if (!visible || cleared) return;
    current = "";
    adopt(next);
    showStatus("");
    render(true);
    listing.focus();
  }
  const filesystem = createFilesystemSource({
    container: filesystemPanel, request,
    onReview: openReview,
    onFolderOpened: () => void refreshActivePaged("local_filesystem"),
    onPending(task) {
      filesystemPending = task;
      if (visible) updateActions();
    }
  });
  const nextcloud = createNextcloudSource({
    container: nextcloudPanel, request,
    onReview: openReview,
    onConnectionChange: handleNextcloudConnection,
    onFolderOpened: () => void refreshActivePaged("nextcloud"),
    onPending(task) {
      nextcloudPending = task;
      if (visible) updateActions();
    }
  });
  container.replaceChildren(toolbar, filesystemPanel, nextcloudPanel, status, summary, body);

  source.addEventListener("change", () => void loadSources(source.value));
  search.addEventListener("input", renderRows);
  decisionFilter.addEventListener("change", renderRows);
  target.addEventListener("input", () => {
    const item = currentItem();
    if (!item) return;
    const sourceId = catalog.source.id;
    const drafts = targetDrafts.get(sourceId) || new Map();
    if (target.value === (item.target_path ?? item.path)) drafts.delete(item.id);
    else drafts.set(item.id, {revision: item.revision, value: target.value});
    if (drafts.size) targetDrafts.set(sourceId, drafts);
    else targetDrafts.delete(sourceId);
  });

  function currentItem() {
    return catalog?.items.find(item => item.id === current);
  }

  function folderItems() {
    return (catalog?.items || []).filter(item => item.path.startsWith(folder));
  }

  function visibleItems() {
    const term = search.value.trim().toLocaleLowerCase("de");
    return folderItems().filter(item => item.path.toLocaleLowerCase("de").includes(term)
      && (decisionFilter.value === "all" || (item.choice ?? "open") === decisionFilter.value));
  }

  function showStatus(text, nextTone = "") {
    notice = text;
    tone = nextTone;
    if (!visible) {
      if (nextTone === "error") announce(text, true);
      return;
    }
    status.textContent = notice;
    status.dataset.tone = tone;
  }

  function canRepick() {
    return catalog?.source.kind === "local_folder" && catalog.items.length > 0
      && catalog.items.every(item => item.path.startsWith(catalog.source.label + "/"));
  }

  function canTake(item) {
    return Boolean(item && catalog?.capabilities.download_binary && item.conflict !== "native_unavailable");
  }

  function isNextcloud(state = catalog) {
    return state?.source.kind === "nextcloud";
  }

  function isFilesystem(state = catalog) {
    return state?.source.kind === "local_filesystem";
  }

  function isPaged(state = catalog) {
    return isNextcloud(state) || isFilesystem(state);
  }

  function sourceReady(state = catalog) {
    return (!isNextcloud(state) || nextcloudConfig?.connected) && (!isFilesystem(state) || filesystemConfig?.configured);
  }

  function sourceProblem(state) {
    if (isNextcloud(state) && !nextcloudConfig?.connected) {
      return "Verbinde Nextcloud erneut, um diese Quelle zu öffnen.";
    }
    if (isFilesystem(state) && filesystemConfig?.configured && state.source.status === "unavailable") {
      return "Öffne den lokalen Ordner erneut zur Sichtung.";
    }
    return sourceErrors[state.source.status];
  }

  function invalidatePaged(sourceId) {
    staleSources.add(sourceId);
    undo = null;
    stopPreview();
  }

  function handleNextcloudConnection(connected) {
    if (!visible || cleared) return;
    nextcloudConfig = {...nextcloudConfig, connected};
    nextcloud.update(nextcloudConfig);
    if (isNextcloud()) {
      invalidatePaged(catalog.source.id);
      const unavailable = {...catalog.source, status: "unavailable"};
      catalog = {...catalog, source: unavailable, items: []};
      checked.clear();
      current = "";
      sources = sources.map(entry => entry.id === unavailable.id ? unavailable : entry);
      render();
    }
    void loadSources();
  }

  function canWrite() {
    return !busy && !sourcePending() && catalog?.source.status === "available" && Boolean(catalog.publication)
      && sourceReady() && !staleSources.has(catalog.source.id);
  }

  function sourcePending() {
    return nextcloudPending || filesystemPending;
  }

  function updateActions() {
    const items = catalog?.items || [];
    const selected = items.filter(item => checked.has(item.id));
    const eligible = canWrite();
    const item = currentItem();
    const working = busy || Boolean(sourcePending());
    source.disabled = working || !sources.length;
    reload.disabled = working;
    newFolder.disabled = working;
    refreshFolder.disabled = working;
    nextcloudPanel.inert = busy || Boolean(filesystemPending);
    filesystemPanel.inert = busy || Boolean(nextcloudPending);
    if (isPaged()) {
      for (const row of rows.children) {
        row.querySelector(".import-row-name").disabled = working;
        row.querySelector("input").disabled = !eligible;
      }
      const retry = media.querySelector(".import-preview-retry");
      if (retry) retry.disabled = working;
    }
    const page = catalog?.page;
    previousPage.disabled = working || !page || page.index === 0;
    nextPage.disabled = working || !page || page.index + 1 >= page.count;
    selectVisible.disabled = !eligible || !visibleItems().length;
    selectFolder.disabled = !eligible || !folder || !folderItems().length;
    deselect.disabled = !checked.size;
    const blocked = selected.some(item => !canTake(item));
    selectionCount.textContent = selected.length
      ? selected.length + " ausgewählt · " + sizeLabel(selected.reduce((sum, item) => sum + item.size_bytes, 0))
        + (selected.some(item => item.size_bytes === null) ? " bekannte Größe" : "")
        + (blocked ? " · Nicht alle Dateien können übernommen werden." : "")
      : "Keine Dateien ausgewählt.";
    for (const [index, control] of batchButtons.entries()) control.disabled = !eligible || !checked.size || (index === 0 && blocked);
    for (const [index, control] of itemButtons.entries()) control.disabled = !eligible || !item || (index === 0 && !canTake(item));
    undoButton.disabled = !eligible || !undo;
    target.disabled = !eligible || !canTake(item);
  }

  function updateChecks() {
    for (const row of rows.children) row.firstElementChild.firstElementChild.checked = checked.has(row.dataset.id);
    updateActions();
  }

  function selectBatch(items) {
    for (const item of items) checked.add(item.id);
    updateChecks();
  }

  function renderTree() {
    const root = folderTree(catalog.items);
    if (!catalog.items.some(item => item.path.startsWith(folder))) folder = "";
    function appendFolder(list, entry, depth) {
      const li = element("li");
      const line = element("div", "import-folder-line");
      if (depth) li.classList.toggle("import-folder-indent", depth < 5);
      const select = button(entry.label, () => {
        folder = entry.path;
        for (const control of tree.querySelectorAll("[data-folder]")) {
          control.setAttribute("aria-pressed", String(control.dataset.folder === folder));
        }
        renderRows();
      }, "import-folder-name");
      select.prepend(icon("folder"));
      select.dataset.folder = entry.path;
      select.setAttribute("aria-pressed", String(entry.path === folder));
      line.append(select);
      if (entry.path && entry.children.size) {
        const isOpen = expanded.has(entry.path);
        const expand = button("", () => {
          if (isOpen) expanded.delete(entry.path);
          else expanded.add(entry.path);
          renderTree();
          Array.from(tree.querySelectorAll("[data-expand]")).find(control => control.dataset.expand === entry.path)?.focus();
        }, "import-folder-expand");
        expand.dataset.expand = entry.path;
        expand.setAttribute("aria-label", "Unterordner von " + entry.label);
        expand.setAttribute("aria-expanded", String(isOpen));
        expand.append(icon("down"));
        line.prepend(expand);
      }
      li.append(line);
      if ((!entry.path || expanded.has(entry.path)) && entry.children.size) {
        const children = element("ul", "plain-list");
        for (const child of [...entry.children.values()].sort((a, b) => a.label.localeCompare(b.label, "de"))) {
          appendFolder(children, child, depth + 1);
        }
        li.append(children);
      }
      list.append(li);
    }
    tree.replaceChildren();
    appendFolder(tree, root, 0);
  }

  function conflictLabel(item) {
    if (item.conflict === "target_collision") return "Zielpfad wird mehrfach verwendet.";
    if (item.conflict === "native_unavailable" || !catalog.capabilities.download_binary) {
      return "Für diese Datei steht kein Original zum Übernehmen bereit.";
    }
    return "";
  }

  function renderRows() {
    const items = visibleItems();
    const active = document.activeElement;
    const focusedId = active?.closest(".import-rows li")?.dataset.id;
    const fragment = document.createDocumentFragment();
    for (const item of items) {
      const row = element("li", "import-row");
      row.dataset.id = item.id;
      const checkboxLabel = element("label", "import-check");
      const checkbox = element("input");
      checkbox.type = "checkbox";
      checkbox.checked = checked.has(item.id);
      checkbox.setAttribute("aria-label", "Auswählen " + item.path);
      checkbox.addEventListener("change", () => {
        if (checkbox.checked) checked.add(item.id);
        else checked.delete(item.id);
        updateActions();
      });
      checkboxLabel.append(checkbox);
      const name = button("", () => selectItem(item.id), "import-row-name");
      name.setAttribute("aria-pressed", String(item.id === current));
      name.setAttribute("aria-label", item.path);
      const text = element("span");
      text.append(element("bdi", "", item.name));
      if (item.path !== item.name) text.append(element("small", "import-path", item.path));
      name.append(icon(previewIcons[formatOf(item.name)?.kind] || "file"), text);
      const info = element("div", "import-row-info");
      info.append(element("span", "", item.choice ? labels[item.choice] : "Offen"), element("span", "", sizeLabel(item.size_bytes)));
      row.append(checkboxLabel, name, info);
      if (item.target_path) row.append(element("small", "import-row-target", "Ziel: " + item.target_path));
      const conflict = conflictLabel(item);
      if (conflict) row.append(element("small", "import-row-target import-conflict", conflict));
      fragment.append(row);
    }
    rows.replaceChildren(fragment);
    if (focusedId) {
      const match = Array.from(rows.children).find(row => row.dataset.id === focusedId);
      (match?.querySelector(active.tagName === "INPUT" ? "input" : "button") || search).focus({preventScroll: true});
    }
    empty.hidden = Boolean(items.length);
    empty.textContent = catalog?.items.length ? "Keine Dateien für diesen Filter." : "Diese Quelle enthält keine Dateien.";
    updateActions();
  }

  function stopPreview() {
    dispose?.();
    dispose = null;
    preview?.abort();
    preview = null;
    media.replaceChildren();
  }

  async function renderPreview() {
    if (isPaged() && (busy || sourcePending())) return;
    stopPreview();
    const item = currentItem();
    if (!item) {
      media.append(element("p", "import-empty", "Wähle eine Datei für die Vorschau."));
      return;
    }
    const format = formatOf(item.name);
    const remote = isNextcloud();
    const paged = isPaged();
    const invalidatingErrors = remote ? invalidatingNextcloudErrors : invalidatingFilesystemErrors;
    const sourceId = catalog.source.id;
    if (paged && (!sourceReady() || staleSources.has(sourceId))) {
      media.append(element("p", "import-empty", "Lade die Quelle neu, um eine Vorschau zu öffnen."));
      return;
    }
    if (item.preview === "unavailable" || !["pdf", "image", "text"].includes(format?.kind)) {
      const message = remote && ["pdf", "image", "text"].includes(format?.kind)
        ? "Für die Vorschau muss Nextcloud eine überprüfbare Dateiversion innerhalb des Größenlimits liefern."
        : "Für diese Datei ist keine Vorschau verfügbar.";
      media.append(element("p", "import-empty", message));
      return;
    }
    const entry = cachedFolder?.source === sourceId && cachedFolder.files.get(item.id);
    const local = entry?.revision === item.revision ? entry.file : null;
    if (item.preview === "local" && !local) {
      media.append(element("p", "import-empty", canRepick()
        ? "Wähle den Ordner erneut, um eine lokale Vorschau zu öffnen."
        : "Lege die vollständige Ordnerauswahl erneut ab, um lokale Vorschauen zu öffnen."));
      return;
    }
    const controller = new AbortController();
    preview = controller;
    const publication = catalog.publication;
    const read = (kind, maxBytes) => {
      if (local) return kind === "text" ? local.slice(0, maxBytes) : local;
      const params = new URLSearchParams({source: sourceId, item: item.id, publication});
      return request("import/preview?" + params, {format: "blob", maxBytes, signal: controller.signal});
    };
    media.append(element("p", "import-empty", "Vorschau wird geladen …"));
    try {
      const result = await preparePreview(item, format, read, controller.signal);
      if (visible && !controller.signal.aborted) dispose = mountPreview(media, result);
    } catch (error) {
      if (controller.signal.aborted || !visible) return;
      const code = error.message;
      if (remote && code === "import_nextcloud_disconnected") {
        handleNextcloudConnection(false);
        showStatus(nextcloudErrors[code], "error");
        return;
      }
      if (paged && invalidatingErrors.has(code)) {
        invalidatePaged(sourceId);
        const reason = code === "import_conflict" ? "Die Datei oder die Sichtung hat sich geändert."
          : previewErrors[code] || "Die Datei konnte nicht geladen werden.";
        media.replaceChildren(element("p", "import-empty", reason + " Öffne den Ordner erneut zur Sichtung."));
        updateActions();
        return;
      }
      const message = code === "preview_limit" ? "Die Datei überschreitet das Vorschaulimit."
        : code === "password_pdf" ? "Dieses PDF ist passwortgeschützt."
        : Object.hasOwn(previewErrors, code) ? previewErrors[code]
        : "Die Vorschau konnte nicht dargestellt werden.";
      const retry = button("Vorschau erneut laden", renderPreview, "button outline import-preview-retry");
      retry.disabled = paged && (busy || Boolean(sourcePending()));
      media.replaceChildren(element("p", "import-empty", message), retry);
    }
  }

  function renderDetails() {
    const item = currentItem();
    details.hidden = !item;
    returnButton.hidden = !item;
    if (item) {
      pathLabel.textContent = item.path;
      currentChoice.textContent = [item.choice ? labels[item.choice] : "Offen", sizeLabel(item.size_bytes), conflictLabel(item)]
        .filter(Boolean).join(" · ");
      const draft = targetDrafts.get(catalog.source.id)?.get(item.id);
      target.value = draft?.revision === item.revision ? draft.value : item.target_path ?? item.path;
    }
    updateActions();
  }

  function selectItem(id) {
    if (isPaged() && (busy || sourcePending())) return;
    current = id;
    for (const row of rows.children) row.querySelector("button").setAttribute("aria-pressed", String(row.dataset.id === id));
    renderDetails();
    void renderPreview();
    if (matchMedia("(max-width: 820px)").matches) previewHeading.focus();
  }

  function render(reloadPreview = false) {
    if (!visible) return;
    source.replaceChildren(...sources.map(entry => new Option(
      entry.label + (entry.status === "available" ? "" : " (nicht verfügbar)"), entry.id
    )));
    if (sources.length) source.value = catalog?.source.id || source.value;
    else source.add(new Option("Keine Quelle", ""));
    source.title = source.selectedOptions[0]?.textContent || "";
    refreshFolder.hidden = !canRepick();
    const remote = isNextcloud();
    const paged = isPaged();
    const readable = catalog?.source.status === "available" && sourceReady();
    body.hidden = !readable;
    body.classList.toggle("import-layout-paged", paged);
    folders.hidden = paged;
    selectFolder.hidden = paged;
    selectVisible.textContent = paged ? "Sichtbare Dateien auswählen" : "Sichtbare auswählen";
    pageScope.hidden = !paged;
    explain.textContent = remote
      ? "Übernehmen merkt Dateien in der Inbox vor. Die Sichtung verändert keine Dateien in Nextcloud."
      : paged ? "Übernehmen merkt Dateien in der Inbox vor. Die Originale bleiben im lokalen Ordner."
      : "Die Auswahl speichert eine Entscheidung pro Datei. Eine spätere Einzelentscheidung ersetzt sie.";
    pager.hidden = !paged || !catalog.page || catalog.page.count <= 1;
    pager.setAttribute("aria-label", remote ? "Nextcloud-Dateiseiten" : "Lokale Dateiseiten");
    if (paged && catalog.page) pageLabel.textContent = "Seite " + (catalog.page.index + 1) + " von " + catalog.page.count;
    summary.hidden = !readable;
    showStatus(notice, tone);
    if (readable) {
      const s = catalog.summary;
      const stale = catalog.stale_decisions.length;
      const unknown = catalog.items.filter(item => item.size_bytes === null);
      const totalSize = (value, partial) => sizeLabel(value) + (partial ? " bekannt" : "");
      summary.textContent = [
        s.files + (s.files === 1 ? " Datei" : " Dateien"), totalSize(s.total_bytes, remote || unknown.length),
        s.selected + " vorgemerkt (" + totalSize(s.selected_bytes, remote || unknown.some(item => item.choice === "take")) + ")",
        s.undecided + " offen",
        s.later + " später", s.skipped + " übersprungen",
        s.conflicts ? s.conflicts + (s.conflicts === 1 ? " Konflikt" : " Konflikte") : "",
        stale ? stale + (stale === 1 ? " frühere Entscheidung" : " frühere Entscheidungen") + " zu geänderten Dateien" : ""
      ].filter(Boolean).join(" · ");
      if (!paged) renderTree();
      renderRows();
      renderDetails();
      if (reloadPreview || (paged && !current)) void renderPreview();
    } else {
      stopPreview();
      if (paged) {
        rows.replaceChildren();
        details.hidden = true;
        pathLabel.textContent = "";
        currentChoice.textContent = "";
        target.value = "";
        summary.textContent = "";
      }
      updateActions();
    }
  }

  function adopt(next) {
    const sourceId = next.source.id;
    staleSources.delete(sourceId);
    const drafts = targetDrafts.get(sourceId);
    const paged = isPaged(next);
    if (drafts) {
      const revisions = new Map(next.items.map(item => [item.id, item.revision]));
      for (const [id, draft] of drafts) {
        if ((!paged || revisions.has(id)) && revisions.get(id) !== draft.revision) drafts.delete(id);
      }
      if (!drafts.size) targetDrafts.delete(sourceId);
    }
    if (sourceId !== catalog?.source.id) {
      folder = "";
      expanded.clear();
      checked.clear();
      current = "";
      search.value = "";
      decisionFilter.value = "all";
    } else if (paged && (next.page?.index !== catalog.page?.index || next.publication !== catalog.publication)) {
      checked.clear();
      current = "";
    } else {
      const before = new Map(catalog.items.map(item => [item.id, item.revision]));
      const unchanged = new Set(next.items.filter(item => before.get(item.id) === item.revision).map(item => item.id));
      checked = new Set([...checked].filter(id => unchanged.has(id)));
      if (!unchanged.has(current)) current = "";
    }
    if (next.selection_etag !== catalog?.selection_etag || next.publication !== catalog?.publication) undo = null;
    catalog = next;
    const known = sources.some(entry => entry.id === next.source.id);
    sources = known ? sources.map(entry => entry.id === next.source.id ? next.source : entry) : [...sources, next.source];
  }

  async function run(loading, fail, operation, reloadPreview = true) {
    if (cleared || busy || sourcePending()) return;
    const controller = new AbortController();
    work = controller;
    busy = true;
    showStatus(loading, "busy");
    if (visible) updateActions();
    try {
      pending = operation(controller.signal);
      await pending;
    } catch (error) {
      if (!controller.signal.aborted) showStatus(
        Object.hasOwn(saveErrors, error.message) ? saveErrors[error.message] : fail, "error"
      );
    } finally {
      busy = false;
      pending = null;
      work = null;
      if (!controller.signal.aborted) render(reloadPreview);
    }
  }

  async function loadSources(preferred = catalog?.source.id) {
    await run("Quellen werden geladen …", "Quellen konnten nicht geladen werden. Versuche es erneut.", async signal => {
      stopPreview();
      const activeFilesystem = isFilesystem() ? catalog.source.id : null;
      const read = (path, requestedId = activeFilesystem) => request(path, {signal}).catch(error => {
        if (activeFilesystem && requestedId === activeFilesystem && !signal.aborted) {
          invalidatePaged(activeFilesystem);
          current = "";
        }
        throw error;
      });
      const result = await read("import/sources");
      signal.throwIfAborted();
      initialized = true;
      nextcloudConfig = result.nextcloud;
      nextcloud.update(nextcloudConfig);
      filesystemConfig = result.filesystem;
      filesystem.update(filesystemConfig);
      sources = result.sources;
      const id = sources.find(entry => entry.id === preferred)?.id ?? sources[0]?.id;
      if (!id) {
        catalog = null;
        undo = null;
        cachedFolder = null;
        showStatus(nextcloudConfig?.configured || filesystemConfig?.configured
          ? "" : "Noch keine Quelle. Wähle einen Ordner oder lege ihn im Fenster ab.");
        return;
      }
      const next = await read("import/catalog?" + new URLSearchParams({source: id}), id);
      signal.throwIfAborted();
      if (isPaged(next)) current = "";
      adopt(next);
      const unavailable = sourceProblem(next);
      showStatus(unavailable || "", unavailable ? "error" : "");
    });
  }

  async function refreshActivePaged(kind) {
    if (!visible || catalog?.source.kind !== kind || !sourceReady() || catalog.source.status !== "available") return;
    const {source: active, page} = catalog;
    await run("Sichtung wird geprüft …", "Die Sichtung konnte nicht geprüft werden. Lade die Quelle neu.", async signal => {
      const params = new URLSearchParams({source: active.id});
      if (page?.index) params.set("page", page.index);
      let next;
      try {
        next = await request("import/catalog?" + params, {signal}).catch(error => {
          if (error.message !== "import_conflict" || !params.has("page")) throw error;
          params.delete("page");
          return request("import/catalog?" + params, {signal});
        });
      } catch (error) {
        if (!signal.aborted) {
          invalidatePaged(active.id);
          current = "";
        }
        throw error;
      }
      signal.throwIfAborted();
      adopt(next);
      const unavailable = sourceErrors[next.source.status];
      showStatus(unavailable || "", unavailable ? "error" : "");
    }, false);
  }

  async function changePage(page) {
    if (!isPaged() || !catalog.page || page < 0 || page >= catalog.page.count) return;
    await run("Dateiseite wird geladen …", "Dateiseite konnte nicht geladen werden. Versuche es erneut.", async signal => {
      const params = new URLSearchParams({source: catalog.source.id, page});
      const next = await request("import/catalog?" + params, {signal}).catch(error => {
        if (!signal.aborted && isFilesystem() && invalidatingFilesystemErrors.has(error.message)) {
          invalidatePaged(catalog.source.id);
          current = "";
        }
        throw error;
      });
      signal.throwIfAborted();
      adopt(next);
      rows.scrollTop = 0;
      if (visible) pageLabel.focus();
      const unavailable = sourceErrors[next.source.status];
      showStatus(unavailable || "", unavailable ? "error" : "");
    }, false);
  }

  function decisionEntries(ids, choice, customTarget) {
    const selected = new Set(ids);
    return catalog.items.filter(item => selected.has(item.id)).map(item => ({
      id: item.id, revision: item.revision, choice,
      ...(choice === "take" ? {target_path: (customTarget ?? item.target_path ?? item.path)} : {})
    }));
  }

  async function save(decisions, reverse = false) {
    if (!canWrite() || !decisions?.length) return;
    const {source, publication, selection_etag, items} = catalog;
    const page = isPaged() ? catalog.page?.index : undefined;
    const selected = new Set(decisions.map(({id}) => id));
    const before = reverse ? null : items.filter(item => selected.has(item.id)).map(({id, revision, choice, target_path}) => ({
      id, revision, choice, ...(target_path ? {target_path} : {})
    }));
    await run("Entscheidung wird gespeichert …", "Entscheidung konnte nicht gespeichert werden.", async signal => {
      const next = await request("import/decisions", {
        method: "POST", signal, data: {source: source.id, publication, selection_etag, decisions, page}
      }).catch(error => {
        const conflict = error.message === "import_conflict";
        const filesystemFailure = source.kind === "local_filesystem" && invalidatingFilesystemErrors.has(error.message);
        if (!signal.aborted && (conflict || filesystemFailure)) {
          if (isPaged()) {
            invalidatePaged(source.id);
            current = "";
          } else staleSources.add(source.id);
        }
        throw error;
      });
      signal.throwIfAborted();
      const drafts = targetDrafts.get(source.id);
      if (!reverse) for (const {id} of decisions) drafts?.delete(id);
      adopt(next);
      undo = before;
      showStatus(reverse ? "Letzte Entscheidung rückgängig gemacht." : "Entscheidung gespeichert.", "saved");
    }, false);
  }

  async function acceptFolder({files, incomplete, name, source: refresh}) {
    while ((pending || sourcePending()) && !cleared) await (pending || sourcePending()).catch(() => {});
    if (cleared) return;
    if (incomplete || files.length > fileLimit) {
      showStatus("Der Ordner konnte nicht vollständig gelesen werden. Wähle einen kleineren Ordner oder prüfe den Zugriff.", "error");
      return;
    }
    if (!files.length) {
      showStatus("Der Ordner enthält keine lesbaren Dateien.", "error");
      return;
    }
    if (refresh && (catalog?.source.id !== refresh || !canRepick() || catalog.source.label !== name)) {
      showStatus("Wähle den ursprünglichen Ordner erneut oder lege die Auswahl als neue Quelle an.", "error");
      return;
    }
    const references = new Map();
    const metadata = files.map(({file, relative}) => {
      const path = relative || file.name;
      references.set(path, file);
      return {path, size_bytes: file.size, last_modified: file.lastModified};
    });
    if (refresh) {
      // Reopening grants local preview handles; it must never republish a subset.
      const snapshot = catalog;
      await run("Lokale Vorschauen werden verbunden ...", "Die Auswahl passt nicht zur gespeicherten Sichtung.", async signal => {
        const attached = cachedFolder?.source === refresh ? new Map(cachedFolder.files) : new Map();
        let matched = 0;
        for (const item of snapshot.items) {
          const file = references.get(item.path);
          if (!file || file.size !== item.size_bytes) continue;
          const bytes = new TextEncoder().encode(file.size + ":" + file.lastModified);
          const hash = Array.from(new Uint8Array(await crypto.subtle.digest("SHA-256", bytes)), value => value.toString(16).padStart(2, "0")).join("");
          signal.throwIfAborted();
          if (hash !== item.revision) continue;
          attached.set(item.id, {file, revision: item.revision}); matched++;
        }
        if (!matched || catalog !== snapshot) throw new Error("import_conflict");
        cachedFolder = {source: refresh, files: attached};
        showStatus(matched + " lokale Vorschauen verbunden. Gespeicherte Entscheidungen bleiben erhalten.", "saved");
      });
      return;
    }
    const data = {name, files: metadata};
    if (new TextEncoder().encode(JSON.stringify(data)).byteLength > metadataLimit) {
      showStatus("Die Ordnerliste ist zu groß. Wähle einen kleineren Ordner.", "error");
      return;
    }
    await run("Ordnerliste wird gespeichert …", "Der Ordner konnte nicht zur Sichtung geöffnet werden.", async signal => {
      stopPreview();
      const next = await request("import/folders", {method: "POST", signal, data});
      signal.throwIfAborted();
      adopt(next);
      cachedFolder = {source: next.source.id, files: new Map()};
      for (const item of next.items) {
        const file = references.get(item.path);
        if (file) cachedFolder.files.set(item.id, {file, revision: item.revision});
      }
      initialized = true;
      showStatus("Ordnerliste gespeichert.", "saved");
    });
  }

  return {
    show() {
      if (cleared) return;
      if (visible) return;
      visible = true;
      render(true);
      if ((!initialized || nextcloudConfig?.configured || filesystemConfig?.configured) && !busy) void loadSources();
    },
    hide() {
      visible = false;
      nextcloud.hide();
      filesystem.hide();
      if (isPaged()) current = "";
      if (isNextcloud()) nextcloudConfig = {...nextcloudConfig, connected: false};
      stopPreview();
    },
    clear() {
      cleared = true;
      visible = false;
      work?.abort();
      nextcloud.clear();
      filesystem.clear();
      nextcloudConfig = null;
      filesystemConfig = null;
      stopPreview();
      cachedFolder = null;
      sources = [];
      catalog = null;
      undo = null;
      current = "";
      checked.clear();
      expanded.clear();
      targetDrafts.clear();
      staleSources.clear();
      container.replaceChildren();
    },
    acceptFolder
  };
}
