"use strict";

const byId = (id) => document.getElementById(id);
const previewModule = import("./file-preview.mjs");
const fileActionsModule = import("./desktop-file-actions.mjs");
let fileActions;
void fileActionsModule.then(module => {
  fileActions = module;
  const queue = button("outline file-deletion-queue-trigger", "Vorgemerkte Löschungen");
  queue.id = "deletion-queue-open";
  queue.prepend(icon("clock"));
  queue.setAttribute("aria-haspopup", "dialog");
  queue.addEventListener("click", () => {
    if (!token) return;
    void module.openDeletionQueue({anchor: queue, request, signal: sessionController.signal, onChanged: deletionChanged});
  });
  byId("list-bottom").append(queue);
  if (token) renderList();
}).catch(() => {});
let uploadIntake;
let intakeEditing;
void import("./intake-fields.mjs").then(module => {
  intakeEditing = module;
  renderUploadIntake();
}).catch(() => {});
let previewFormats = [];
void previewModule.then(module => {
  previewFormats = module.previewRules;
  renderRules();
}).catch(() => {});
const remoteOwner = document.body.hasAttribute("data-remote-owner");
const apiRoot = new URL(remoteOwner ? "/api/" : "./api/", window.location.href);
const mobile = matchMedia("(max-width: 960px)");
const pageSize = 60;
const folderLimits = {files: 1500, entries: 4500, depth: 32};
const importErrors = new Set([
  "import_conflict", "import_request_too_large", "import_take_unavailable", "invalid_request",
  "import_nextcloud_access_denied", "import_nextcloud_unavailable", "import_nextcloud_incomplete",
  "import_nextcloud_disconnected", "import_nextcloud_busy", "import_nextcloud_limit",
  "import_filesystem_access_denied", "import_filesystem_unavailable", "import_filesystem_incomplete",
  "import_filesystem_busy", "import_filesystem_limit"
]);
let importReview, loadingImportReview;
let pickedImportSource = "";
const transferLimit = 2;
const tokenKey = "universal-inbox.launch-token";
const quantity = new Intl.NumberFormat("de-DE", {maximumFractionDigits: 1});
const dateTime = new Intl.DateTimeFormat("de-DE", {dateStyle: "medium", timeStyle: "short"});

const statuses = {
  stored: {label: "Gespeichert", icon: "check"},
  processing: {label: "In Arbeit", icon: "clock"},
  ready: {label: "Bereit", icon: "check"},
  needs_review: {label: "Prüfen", icon: "question"},
  failed: {label: "Fehlgeschlagen", icon: "cross"}
};
const families = {
  text: ["Text", "text"],
  document: ["Dokument", "file"],
  image: ["Bild", "image"],
  audio: ["Audio", "audio"],
  video: ["Video", "video"],
  archive: ["Archiv", "archive"],
  message: ["Nachricht", "mail"],
  asset: ["Projektdatei", "box"],
  dangerous: ["Ausführbare oder aktive Datei", "file"],
  unknown: ["Unbekanntes Format", "file"]
};
const reasons = {
  analysis_pending: "Die lokale Analyse wurde noch nicht gestartet.",
  analysis_interrupted: "Die Analyse wurde unterbrochen. Du kannst sie erneut starten.",
  dangerous_type_blocked: "Dateien mit ausführbarem oder aktivem Inhalt werden nur gespeichert.",
  type_mismatch: "Die Dateiendung passt nicht zum erkannten Inhalt.",
  document_parser_isolation_unavailable: "Für dieses Format ist die lokale Inhaltsanalyse nicht verfügbar.",
  document_extractor_pending: "Die lokale Inhaltsanalyse für dieses Dokument steht noch aus.",
  metadata_only: "Für dieses Format stehen Dateidetails zur Verfügung.",
  text_encoding_unsupported: "Dieser Text konnte nicht als unterstütztes Textformat gelesen werden.",
  text_empty: "Die Datei enthält keinen Text.",
  preview_truncated: "Die Vorschau wurde gekürzt.",
  original_read_failed: "Das gespeicherte Original konnte nicht gelesen werden.",
  image_metadata_only: "Die lokale Analyse erfasst bei Bildern nur Dateidetails.",
  audio_transcription_required: "Für Audiodateien ist eine Transkription erforderlich.",
  video_metadata_only: "Für Videos stehen Dateidetails zur Verfügung.",
  archive_needs_review: "Archive werden als Original gespeichert.",
  structured_message_needs_parser: "Für dieses Format ist die lokale Nachrichtenanalyse nicht verfügbar.",
  asset_analysis_pending: "Für dieses Projektformat ist eine Analyse noch nicht verfügbar.",
  unsupported_type: "Für dieses Format ist die lokale Inhaltsanalyse nicht verfügbar."
};
const connectorLabels = {
  paperless: ["Paperless", "leaf"],
  nextcloud: ["Nextcloud", "cloud"],
  telegram: ["Telegram", "send"]
};
const views = {
  inbox: ["Eingang", ""],
  review: ["Prüfen", "Dateien, bei denen ein Eingriff nötig ist."],
  files: ["Alle Dateien", "Gespeicherte Originale in dieser Inbox."],
  import: ["Import", "Sichtung — noch keine Übertragung"],
  rules: ["Regeln", "So speichert und verarbeitet die Inbox deine Dateien."],
  connections: ["Verbindungen", "Ablageziele und Wege in die Inbox."]
};
const state = {
  view: "inbox",
  family: "all",
  reviewStatus: "needs_review",
  query: "",
  items: [],
  total: 0,
  nextOffset: 0,
  busy: false,
  listError: false,
  listRequest: null,
  selected: null,
  previewRequest: null,
  selectionSource: null,
  capabilities: null,
  capabilitiesError: false,
  countsRequest: null,
  analyses: new Set(),
  downloads: new Set(),
  downloadUrls: new Map()
};

function launchToken() {
  const fragment = new URLSearchParams(location.hash.slice(1));
  if (fragment.has("token")) {
    const candidate = fragment.get("token");
    history.replaceState(history.state, "", location.pathname + location.search);
    const valid = /^[A-Za-z0-9_-]{43}$/.test(candidate) ? candidate : "";
    try {
      if (valid) sessionStorage.setItem(tokenKey, valid);
      else sessionStorage.removeItem(tokenKey);
    } catch {
      // This view can still work when session storage is restricted.
    }
    return valid;
  }
  try {
    return sessionStorage.getItem(tokenKey) || "";
  } catch {
    return "";
  }
}

// In owner-web mode authentication remains in Cloudflare's HttpOnly cookie.
// This boolean only enables UI state; it is never sent as a credential.
let token = remoteOwner ? true : launchToken();
const sessionController = new AbortController();

function node(tag, className, label) {
  const element = document.createElement(tag);
  if (className) element.className = className;
  if (label !== undefined) element.textContent = label;
  return element;
}

function icon(name, className = "") {
  const namespace = "http://www.w3.org/2000/svg";
  const element = document.createElementNS(namespace, "svg");
  const use = document.createElementNS(namespace, "use");
  element.setAttribute("class", ["icon", className].filter(Boolean).join(" "));
  element.setAttribute("aria-hidden", "true");
  use.setAttribute("href", "#i-" + name);
  element.append(use);
  return element;
}

function button(className, label, iconName) {
  const element = node("button", "button " + className, iconName ? undefined : label);
  element.type = "button";
  if (iconName) {
    element.append(icon(iconName));
    element.setAttribute("aria-label", label);
    element.title = label;
  }
  return element;
}

function sizeLabel(bytes) {
  if (bytes < 1024) return quantity.format(bytes) + " B";
  for (const [scale, unit] of [[1024 ** 3, "GiB"], [1024 ** 2, "MiB"], [1024, "KiB"]]) {
    if (bytes >= scale) return quantity.format(bytes / scale) + " " + unit;
  }
  return "";
}

function formattedTotal(total) {
  return quantity.format(total);
}

function report(element, message, error = false) {
  element.textContent = message;
  element.classList.toggle("is-error", error);
}

function loseSession() {
  if (sessionController.signal.aborted) return;
  token = "";
  setBackendStatus("session");
  renderIndicators();
  if (watchdogTimer) clearInterval(watchdogTimer);
  if (indicatorsTimer) clearInterval(indicatorsTimer);
  if (backendTimer) clearInterval(backendTimer);
  sessionController.abort();
  fileActions?.closeFileActions();
  localFolderPreparation?.close();
  localFolderPreparation = null;
  importReview?.clear();
  importReview = null;
  pickedImportSource = "";
  if (state.view === "import") state.view = "inbox";
  try { sessionStorage.removeItem(tokenKey); } catch { /* storage unavailable */ }
  clearTimeout(searchTimer);
  clearTimeout(refreshTimer);
  clearTimeout(processingTimer);
  clearTimeout(externalIntakeTimer);
  state.listRequest?.abort();
  state.countsRequest?.abort();
  clearTransfers();
  for (const [url, timer] of state.downloadUrls) {
    clearTimeout(timer);
    URL.revokeObjectURL(url);
  }
  state.downloadUrls.clear();
  state.downloads.clear();
  state.analyses.clear();
  state.query = "";
  state.items = [];
  state.total = 0;
  state.nextOffset = 0;
  state.busy = false;
  state.listError = false;
  state.capabilities = null;
  state.capabilitiesError = false;
  closeDetail();
  for (const id of ["inbox-count", "review-count"]) {
    byId(id).textContent = "";
    byId(id).hidden = true;
  }
  if (remoteOwner) {
    byId("session-title").textContent = "Anmeldung abgelaufen";
    const message = byId("session-message").querySelector("p");
    message.textContent = "Melde dich erneut an, um die Desktop-Ansicht zu verwenden. ";
    const link = node("a", "", "Erneut anmelden");
    link.href = "/desktop/";
    message.append(link);
  }
  byId("session-message").hidden = false;
  byId("search").value = "";
  byId("search").disabled = true;
  closeGlobalSearch();
  report(byId("feedback"), "");
  clearConnectionSettings();
  closeWatchEditor();
  if (byId("watchdog-history").open) byId("watchdog-history").close();
  byId("watchdog-folders").replaceChildren();
  watchdog.payload = null;
  renderCapabilities();
  renderView();
}

async function request(path, {signal, method = "GET", format = "json", range, maxBytes, data} = {}) {
  if (!token) throw new Error("unauthorized");
  const requestSignal = signal ? AbortSignal.any([signal, sessionController.signal]) : sessionController.signal;
  const response = await fetch(new URL(path, apiRoot), {
    method, signal: requestSignal, cache: "no-store", redirect: "error", credentials: remoteOwner ? "same-origin" : "omit",
    body: data === undefined ? undefined : JSON.stringify(data),
    headers: {...(remoteOwner ? {} : {Authorization: "Bearer " + token}), ...(range ? {Range: range} : {}),
      ...(data === undefined ? {} : {"Content-Type": "application/json"})}
  });
  requestSignal.throwIfAborted();
  if (!response.ok) {
    if (response.status === 401) {
      loseSession();
      throw new Error("unauthorized");
    }
    const importRequest = path.startsWith("import/");
    if (data !== undefined || importRequest) {
      const failure = await response.json().catch(() => null);
      requestSignal.throwIfAborted();
      const code = failure?.error?.code;
      if (Object.hasOwn(connectionErrors, code) || (importRequest && importErrors.has(code))) {
        throw new Error(code);
      }
    }
    throw new Error("request_failed");
  }
  if (format === "blob" && maxBytes) {
    if (Number(response.headers.get("content-length")) > maxBytes) throw new Error("preview_limit");
    const reader = response.body?.getReader();
    if (!reader) throw new Error("invalid_preview");
    const parts = [];
    let size = 0;
    try {
      while (true) {
        const {value, done} = await reader.read();
        if (done) break;
        size += value.byteLength;
        if (size > maxBytes) throw new Error("preview_limit");
        parts.push(value);
      }
      requestSignal.throwIfAborted();
      return new Blob(parts);
    } finally {
      await reader.cancel().catch(() => {});
    }
  }
  const result = await (format === "blob" ? response.blob() : response.json());
  requestSignal.throwIfAborted();
  return result;
}

function itemPath(id, action = "") {
  return "items/" + encodeURIComponent(id) + action;
}

function listPath(query, status, limit, offset = 0) {
  const params = new URLSearchParams({limit, offset, receipt: "1"});
  if (query) params.set("q", query);
  if (status) params.set("status", status);
  return "items?" + params.toString();
}

function currentStatus() {
  return state.view === "review" ? state.reviewStatus : "";
}

function isLibrary() {
  return ["inbox", "review", "files"].includes(state.view);
}

function canUse(operation) {
  return Boolean(token && state.capabilities?.operations?.includes(operation));
}

function familyMatches(item) {
  if (state.family === "all") return true;
  if (state.family === "documents") return ["document", "text"].includes(item.family);
  if (state.family === "other") return ["dangerous", "unknown"].includes(item.family);
  return item.family === state.family;
}

function visibleItems() {
  return state.items.filter(familyMatches);
}

function renderView() {
  const [heading, description] = views[state.view];
  document.body.dataset.surface = state.view;
  byId("main-heading").textContent = state.view === "inbox" ? "Zuletzt eingeworfen" : heading;
  byId("main-description").textContent = description;
  byId("main-description").hidden = !description;
  for (const entry of document.querySelectorAll("[data-view]")) {
    if (entry.dataset.view === state.view) entry.setAttribute("aria-current", "page");
    else entry.removeAttribute("aria-current");
  }
  byId("add-files").hidden = state.view !== "inbox";
  renderDropZone();
  byId("upload-intake").hidden = state.view !== "inbox" || !token || !uploadIntake;
  byId("library").hidden = !token || !isLibrary();
  byId("review-filters").hidden = state.view !== "review";
  byId("import-review").hidden = state.view !== "import" || !canReviewImports();
  byId("rules-panel").hidden = state.view !== "rules" || !token;
  byId("connections-panel").hidden = state.view !== "connections" || !token;
  document.body.classList.toggle("connections-open", state.view === "connections" && Boolean(token));
  renderFilters();
  renderList();
}

function setView(view) {
  if (view === "import" && !canReviewImports()) return;
  if (state.view === "import" && view === "import") {
    void showImportReview();
    return;
  }
  if (view !== "import") importReview?.hide();
  closeGlobalSearch();
  if (state.view === "connections") clearConnectionSettings();
  closeWatchEditor();
  state.view = view;
  state.family = "all";
  state.reviewStatus = "needs_review";
  state.query = "";
  byId("search").value = "";
  closeDetail();
  state.listRequest?.abort();
  state.items = [];
  state.total = 0;
  state.nextOffset = 0;
  state.listError = false;
  state.busy = false;
  renderView();
  if (token && isLibrary()) void loadItems();
  if (view === "import") void showImportReview();
  if (token && view === "connections") {
    renderWatchdog(true);
    void loadConnectionSettings();
    if (state.capabilities?.android_web_app) void refreshAndroidOwner();
  }
  if (token && !state.capabilities) void loadCapabilities();
}

function renderFilters() {
  for (const filter of document.querySelectorAll("[data-family], [data-status]")) {
    const active = filter.dataset.family === state.family || filter.dataset.status === state.reviewStatus;
    filter.classList.toggle("active", active);
    filter.setAttribute("aria-pressed", String(active));
  }
  const other = byId("other-filter");
  other.value = ["all", "documents", "image"].includes(state.family) ? "" : state.family;
  byId("other-filter-wrap").classList.toggle("active", Boolean(other.value));
}

function makeFileRow(item) {
  const row = node("tr");
  row.dataset.itemId = item.id;
  const nameCell = row.insertCell();
  const name = node("button", "file-name");
  name.type = "button";
  name.dataset.action = "preview";
  name.title = item.filename;
  name.setAttribute("aria-label", item.filename);
  const fileLabel = node("span");
  fileLabel.append(node("bdi", "", item.filename), node("small", "file-meta",
    (families[item.family] || families.unknown)[0] + " · " + sizeLabel(item.size_bytes)));
  name.append(fileActions ? fileActions.createFileIcon(item.filename) : icon((families[item.family] || families.unknown)[1]), fileLabel);
  name.addEventListener("click", () => selectItem(item, "preview", name));
  nameCell.append(name);
  row.addEventListener("dblclick", event => {
    if (event.target.closest("[data-action='details']")) return;
    selectItem(item, "preview", name);
    openPreviewOverlay();
  });
  const size = row.insertCell();
  size.className = "file-time";
  const date = new Date(item.created_at);
  size.textContent = Number.isFinite(+date) ? hourMinute.format(date) : "";
  const providers = providerLines(item);
  const [status, statusClass] = listReceiptState(item, providers);
  const statusCell = row.insertCell();
  const statusWrap = node("div", "file-status-wrap");
  const statusElement = button("icon-button file-state " + statusClass, status.label, status.icon);
  statusElement.removeAttribute("title");
  statusElement.dataset.action = "status";
  statusElement.addEventListener("click", () => selectItem(item, "details", statusElement));
  const tooltip = node("div", "file-status-tooltip");
  tooltip.id = "file-status-" + item.id;
  tooltip.setAttribute("role", "tooltip");
  tooltip.append(node("strong", "", status.label), node("span", "", "Inbox · Original gespeichert"),
    ...providers.map(line => node("span", line.tone, line.name + " · " + line.label)));
  statusElement.setAttribute("aria-describedby", tooltip.id);
  statusWrap.append(statusElement, tooltip);
  statusCell.append(statusWrap);
  const details = button("icon-button", "Dateiaktionen für " + item.filename, "dots");
  details.dataset.action = "details";
  details.setAttribute("aria-haspopup", "menu");
  details.setAttribute("aria-expanded", "false");
  details.addEventListener("click", () => {
    if (details.getAttribute("aria-expanded") === "true") {
      fileActions?.closeFileActions();
      return;
    }
    void fileActionsModule.then(module => {
      if (sessionController.signal.aborted || !details.isConnected) return;
      module.openFileMenu({anchor: details, item, request, signal: sessionController.signal, onChanged: deletionChanged,
        onDetails: () => selectItem(item, "details", details)});
    }).catch(() => report(byId("feedback"), "Dateiaktionen konnten nicht geladen werden. Bitte lade die Seite neu.", true));
  });
  row.insertCell().append(details);
  return row;
}

function updateSelectionMark() {
  for (const row of byId("file-rows").rows) {
    const active = row.dataset.itemId === state.selected?.id;
    row.classList.toggle("is-selected", active);
    if (active) row.querySelector(".file-name").setAttribute("aria-current", "true");
    else row.querySelector(".file-name").removeAttribute("aria-current");
  }
}

function rowAction(id, action) {
  const row = Array.from(byId("file-rows").rows).find((entry) => entry.dataset.itemId === id);
  return row && Array.from(row.querySelectorAll("button")).find((entry) => entry.dataset.action === action);
}

function renderList() {
  const active = document.activeElement;
  const activeRow = active?.closest("#file-rows tr");
  const items = visibleItems();
  let previousDay;
  byId("file-rows").replaceChildren(...items.map(item => {
    const row = makeFileRow(item);
    if (state.view === "inbox") {
      const day = receiptDay(item.created_at);
      if (day && day !== previousDay) {
        row.cells[0].prepend(node("span", "day-label kopf", day));
        row.classList.add("day-start");
      }
      previousDay = day;
    }
    return row;
  }));
  updateSelectionMark();
  if (activeRow) {
    (rowAction(activeRow.dataset.itemId, active.dataset.action) || byId("main-heading")).focus({preventScroll: true});
  }

  const more = state.nextOffset < state.total;
  const listState = byId("list-state");
  listState.hidden = items.length > 0 && !state.listError;
  listState.classList.toggle("is-error", state.listError);
  byId("list-state-icon").firstElementChild.setAttribute("href", state.listError ? "#i-warning" : "#i-inbox");
  byId("list-retry").hidden = !state.listError;
  byId("list-message").textContent = listMessage(more);
  byId("load-more").hidden = !more;
  byId("load-more").disabled = state.busy;
  byId("load-more").textContent = state.busy ? "Wird geladen …" : "Mehr Dateien laden";
  byId("list-bottom").hidden = !token;
  const visible = formattedTotal(items.length);
  byId("list-count").textContent = state.family === "all"
    ? visible + " von " + formattedTotal(state.total) + " Dateien"
    : visible + " angezeigt";
}

async function deletionChanged() {
  if (!token) return;
  closeDetail();
  closeGlobalSearch();
  await Promise.allSettled([loadItems(), loadCounts()]);
}

function listMessage(more) {
  if (state.listError) return "Dateien konnten nicht geladen werden. Versuche es erneut.";
  if (state.busy) return "Dateien werden geladen …";
  if (more) return "Keine Treffer unter den geladenen Dateien.";
  if (state.query || state.family !== "all") return "Keine Dateien für diese Suche oder diesen Filter.";
  if (state.view === "review") return "Keine Dateien mit diesem Prüfstatus.";
  return "Noch keine Dateien. Füge Dateien hinzu, um sie hier zu sehen.";
}

async function loadItems({append = false, preservePages = false} = {}) {
  if (!token || !isLibrary()) return;
  state.listRequest?.abort();
  const controller = new AbortController();
  state.listRequest = controller;
  state.busy = true;
  state.listError = false;
  if (state.items.length === 0) renderList();
  byId("load-more").disabled = true;
  try {
    const query = state.query;
    const status = currentStatus();
    const boundary = append ? state.items.at(-1) : null;
    let keepPage = Boolean(boundary);
    let offset = boundary ? state.nextOffset - 1 : 0;
    const requestOptions = {signal: controller.signal};
    let payload = await request(listPath(query, status, pageSize + (boundary ? 1 : 0), offset), requestOptions);
    if (boundary && pageShifted(payload, boundary.id)) {
      // An offset can move when another view stores or analyses a file.
      keepPage = false;
      offset = 0;
      payload = await request(listPath(query, status, pageSize), requestOptions);
    }
    const items = keepPage ? state.items.concat(payload.items.slice(1)) : payload.items;
    let nextOffset = offset + payload.items.length;
    if (preservePages) {
      const end = Math.min(state.nextOffset, payload.total);
      while (nextOffset < end) {
        const chunk = await request(listPath(query, status, Math.min(pageSize, end - nextOffset), nextOffset), requestOptions);
        if (!chunk.items.length) break;
        items.push(...chunk.items);
        nextOffset += chunk.items.length;
      }
    }
    if (controller.signal.aborted || !token) return;
    state.items = Array.from(new Map(items.map((item) => [item.id, item])).values());
    state.total = payload.total;
    state.nextOffset = nextOffset;
    const selected = state.items.find((item) => item.id === state.selected?.id);
    if (selected) updateDetail(selected);
    else if (!state.selected && !mobile.matches) {
      const first = visibleItems()[0];
      if (first) selectItem(first);
    }
    return true;
  } catch {
    if (controller.signal.aborted || !token) return;
    state.listError = true;
  } finally {
    if (state.listRequest === controller && !controller.signal.aborted && token) {
      state.busy = false;
      renderList();
      scheduleProcessingCheck();
    }
  }
}

function pageShifted(payload, boundaryId) {
  if (payload.total !== state.total || payload.items[0]?.id !== boundaryId) return true;
  const seen = new Set(state.items.map((item) => item.id));
  return payload.items.slice(1).some((item) => seen.has(item.id));
}

async function loadCounts() {
  if (!token) return;
  state.countsRequest?.abort();
  const controller = new AbortController();
  state.countsRequest = controller;
  try {
    const [all, review, failed] = await Promise.all(
      ["", "needs_review", "failed"].map((status) => request(listPath("", status, 1), {signal: controller.signal}))
    );
    if (controller.signal.aborted) return;
    const count = byId("inbox-count");
    const reviewCount = byId("review-count");
    count.textContent = formattedTotal(all.total);
    count.hidden = false;
    reviewCount.textContent = formattedTotal(review.total + failed.total);
    reviewCount.hidden = review.total + failed.total === 0;
  } catch {
    if (controller.signal.aborted) return;
    byId("inbox-count").hidden = true;
    byId("review-count").hidden = true;
  }
}

function entriesFor(values) {
  return values.map(([label, value, className]) => {
    const entry = node("div");
    const detail = node("dd", className, value);
    if (className === "intake-link" && /^https?:\/\//i.test(value)) {
      const link = node("a", "", value);
      link.href = value;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      detail.replaceChildren(link);
    }
    detail.dir = "auto";
    entry.append(node("dt", "", label), detail);
    return entry;
  });
}

const connectionSettings = {generation: 0, data: null, loading: false, failed: false, editor: null, operation: null};
const connectionCopy = {
  nextcloud: "Kopiert neue Originale in einen freigegebenen Ordner. Dein persönlicher Sync bleibt getrennt.",
  paperless: "Archiviert geeignete Dokumente. Die Originale bleiben in der Inbox.",
  telegram: "Anhänge aus einem privaten Chat empfangen."
};
const connectionStates = {
  active: "Verbunden", paused: "Pausiert", disconnected: "Getrennt", unconfigured: "Nicht verbunden",
  unavailable: "Nicht verbunden", server_managed: "Serververwaltet", storage_unavailable: "Speicher nicht verfügbar",
  profile_changed: "Ziel geändert"
};
const connectionErrors = {
  invalid_settings: "Prüfe die Angaben und versuche es erneut.",
  connection_unavailable: "Dieser Dienst lässt sich in dieser Inbox nicht einrichten.",
  target_locked: "Vorhandene Zustellungen sind an das bisherige Ziel gebunden. Verwende dieses Ziel weiter.",
  access_denied: "Der Dienst hat den Zugriff verweigert. Prüfe die Zugangsdaten und die Rechte des Dienstkontos.",
  target_missing: "Der Dienst oder Zielordner wurde nicht gefunden.",
  unavailable: "Der Dienst ist nicht erreichbar. Prüfe, ob er läuft, und versuche es erneut.",
  service_response: "Der Dienst hat unerwartet geantwortet. Prüfe, ob der richtige Dienst läuft.",
  content_mismatch: "Die zurückgelesene Testdatei stimmt nicht mit der gesendeten Datei überein.",
  storage_unavailable: "Die Einstellungen konnten nicht gelesen oder gespeichert werden."
};

let androidCodeTimer;
let androidOwnerPoll;
let androidOwnerGeneration = 0;

async function refreshAndroidOwner() {
  clearTimeout(androidOwnerPoll);
  if (!token || state.view !== "connections" || !state.capabilities?.android_web_app || document.hidden
      || byId("android-code-button").disabled) return;
  const generation = ++androidOwnerGeneration;
  const label = byId("android-device-status");
  try {
    const action = androidOwnerRun;
    const result = await request("android/owner", {signal: AbortSignal.timeout(5000)});
    if (generation !== androidOwnerGeneration) return;
    renderMobileAccess(result);
    renderIndicators();
    if (result.managed_by === "cloudflare") return;
    const message = result.paired ? "Handy gekoppelt · Upload erlaubt" : "Kein Handy gekoppelt";
    if (label.textContent !== message) label.textContent = message;
    if (action === androidOwnerRun && result.code_active === false && !byId("android-code").hidden) resetAndroidOwner();
  } catch {
    if (generation !== androidOwnerGeneration) return;
    if (label.textContent !== "Status des mobilen Zugangs nicht verfügbar") {
      label.textContent = "Status des mobilen Zugangs nicht verfügbar";
    }
  }
  androidOwnerPoll = setTimeout(refreshAndroidOwner, 3000);
}
let androidOwnerRun = 0;

function resetAndroidOwner() {
  androidOwnerRun++;
  clearTimeout(androidCodeTimer);
  byId("android-code").hidden = true;
  byId("android-code").textContent = "";
  byId("android-owner-status").textContent = "";
  byId("android-code-button").disabled = false;
  byId("android-revoke-button").disabled = false;
}

async function changeAndroidPairing(action) {
  if (!token || state.view !== "connections" || !state.capabilities?.android_web_app) return;
  resetAndroidOwner();
  const run = androidOwnerRun;
  androidOwnerGeneration++;
  clearTimeout(androidOwnerPoll);
  byId("android-code-button").disabled = byId("android-revoke-button").disabled = true;
  try {
    const result = await request("android/" + action, {method: "POST", data: {}});
    if (run !== androidOwnerRun || !token) return;
    if (action === "pair-code") {
      byId("android-code").textContent = result.code.match(/.{4}/g).join(" ");
      byId("android-code").hidden = false;
      byId("android-owner-status").textContent = "Der Code ist fünf Minuten gültig und kann einmal verwendet werden.";
      androidCodeTimer = setTimeout(resetAndroidOwner, result.expires_in * 1000);
    } else {
      byId("android-owner-status").textContent = "Der bisherige Handyzugang wurde widerrufen.";
    }
  } catch {
    if (run === androidOwnerRun) byId("android-owner-status").textContent = "Die Aktion konnte nicht abgeschlossen werden.";
  } finally {
    if (run === androidOwnerRun) {
      byId("android-code-button").disabled = byId("android-revoke-button").disabled = false;
      void refreshAndroidOwner();
    }
  }
}

function clearConnectionSettings() {
  androidOwnerGeneration++;
  clearTimeout(androidOwnerPoll);
  byId("android-device-status").textContent = "Status wird geladen …";
  resetAndroidOwner();
  connectionSettings.generation++;
  connectionSettings.data = null;
  connectionSettings.loading = false;
  connectionSettings.failed = false;
  connectionSettings.editor = null;
  byId("connection-settings").replaceChildren();
  byId("connection-status").textContent = "";
}

async function loadConnectionSettings() {
  const generation = ++connectionSettings.generation;
  connectionSettings.loading = true;
  connectionSettings.failed = false;
  renderConnectionSettings();
  try {
    if (connectionSettings.operation) await connectionSettings.operation.catch(() => {});
    if (generation !== connectionSettings.generation || !token) return;
    const payload = await request("connections?activity=1");
    if (generation !== connectionSettings.generation || !token) return;
    connectionSettings.data = payload.connections;
    updateProviderIndicators(payload.connections);
    setConnectionStatus("");
  } catch {
    if (generation !== connectionSettings.generation || !token) return;
    connectionSettings.failed = true;
  }
  if (generation !== connectionSettings.generation || !token) return;
  connectionSettings.loading = false;
  renderConnectionSettings();
}

function connectionButton(label, action, className = "button outline") {
  const button = node("button", className, label);
  button.type = "button";
  button.addEventListener("click", action);
  return button;
}

function setConnectionStatus(message, error = false) {
  const status = byId("connection-status");
  status.textContent = message;
  status.classList.toggle("is-error", error);
}

function connectionDate(value) {
  return value && Number.isFinite(Date.parse(value)) ? dateTime.format(new Date(value)) : "";
}

function renderConnectionSettings(focus = "") {
  if (!token || state.view !== "connections") return;
  const view = connectionSettings;
  const list = byId("connection-settings");
  list.replaceChildren();
  if (!view.data) {
    if (view.loading) setConnectionStatus("Verbindungen werden geladen …");
    else if (view.failed) {
      setConnectionStatus("Verbindungen konnten nicht geladen werden.", true);
      const retry = node("li", "connection-retry");
      retry.append(connectionButton("Erneut laden", loadConnectionSettings));
      list.append(retry);
    }
    return;
  }
  for (const id of ["nextcloud", "paperless"]) {
    const [label, glyph] = connectorLabels[id];
    const config = view.data[id] || {};
    const editable = !remoteOwner && ["active", "paused", "disconnected", "unconfigured"].includes(config.state);
    const selected = view.editor === id;
    const li = node("li", "service-entry");
    const section = node("section", "service-section");
    const header = node("div", "connection service-header");
    const labelWrap = node("div", "service-label");
    const title = node("h2", "", label);
    title.id = "service-" + id;
    section.setAttribute("aria-labelledby", title.id);
    labelWrap.append(title, node("p", "", connectionCopy[id]));
    const badge = node("span", "service-state", id === "telegram" ? "Geplant" : connectionStates[config.state] || "Nicht verbunden");
    badge.dataset.state = config.state || "planned";
    header.append(icon(glyph), labelWrap, badge);
    section.append(header);
    if (config.state === "server_managed") {
      const account = id === "nextcloud" ? "Dienstkonto mit App-Passwort" : "Importkonto mit API-Token";
      section.append(node("p", "service-note", account + " ist auf dem Server hinterlegt."));
      if (id === "paperless") {
        section.append(node("p", "service-note",
          "Für die persönliche Anmeldung am Archiv muss der private SSH-Tunnel für Paperless geöffnet sein."));
      } else if (!config.login_url) {
        section.append(node("p", "service-note",
          "Deinen persönlichen Zugang öffnest du in deiner Nextcloud oder im Nextcloud-Sync-Client."));
      }
    } else if (config.state === "unavailable" && id !== "telegram") {
      section.append(node("p", "service-note", "Für diese lokale Inbox ist kein Ziel freigegeben."));
    } else if (config.state === "profile_changed") {
      section.append(node("p", "service-note", "Verwende das bisherige lokale Ziel, damit vorhandene Zustellungen dort bleiben."));
    } else if (config.state === "storage_unavailable") {
      section.append(node("p", "service-note", "Die gespeicherten Einstellungen konnten nicht geöffnet werden."));
    }
    const details = [];
    if (config.username) details.push(["Dienstkonto", config.username]);
    else if (["active", "server_managed"].includes(config.state)) details.push(["Dienstkonto", "Benutzer derzeit nicht ermittelbar"]);
    if (config.folder) details.push(["Zielordner", config.folder]);
    if (id === "paperless" && config.mode && config.state !== "disconnected") {
      details.push(["Archivierung", config.mode === "automatic" ? "Automatisch" : "Manuell"]);
    }
    const checked = connectionDate(config.last_success);
    if (checked) details.push(["Zuletzt erfolgreich geprüft", checked]);
    if (config.pending) details.push(["Offene Zustellungen", String(config.pending)]);
    if (details.length) {
      const facts = node("dl", "service-facts");
      for (const [term, value] of details) {
        const item = node("div", "");
        item.append(node("dt", "", term), node("dd", "", value));
        facts.append(item);
      }
      section.append(facts);
    }
    if (editable && !selected) {
      const actions = node("div", "service-actions");
      const edit = connectionButton(config.has_credential ? "Bearbeiten" : "Einrichten", () => {
        view.editor = id;
        setConnectionStatus("");
        renderConnectionSettings("field");
      });
      edit.id = "configure-" + id;
      edit.disabled = Boolean(view.editor || view.operation);
      edit.setAttribute("aria-label", label + " " + edit.textContent.toLowerCase());
      actions.append(edit);
      if (config.state === "active" || config.state === "paused") {
        const resume = config.state === "paused";
        const toggle = connectionButton(resume ? "Fortsetzen" : "Pausieren",
          () => mutateConnection(id, resume ? "resume" : "pause", {}, actions), "link-button");
        toggle.setAttribute("aria-label", label + " " + toggle.textContent.toLowerCase());
        toggle.disabled = Boolean(view.editor || view.operation);
        actions.append(toggle);
      }
      section.append(actions);
    }
    if (remoteOwner && config.state !== "server_managed") section.append(node("p", "service-hint", "Diese Verbindung wird auf dem Server verwaltet."));
    if (config.state === "server_managed") section.append(managedConnectionActions(id, label, config));
    if (selected && editable) section.append(connectionEditor(id, config));
    li.append(section);
    list.append(li);
  }
  if (focus === "field") list.querySelector("form input")?.focus();
  else if (focus) byId(focus)?.focus();
}

function managedConnectionActions(id, label, config) {
  const actions = node("div", "service-actions");
  if (config.login_url) {
    const link = node("a", "button outline", "Bei " + label + " anmelden");
    link.href = config.login_url;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    actions.append(link);
  }
  const check = connectionButton("Dienstzugang prüfen", async () => {
    check.disabled = true;
    feedback.classList.remove("is-error");
    feedback.textContent = label + " wird geprüft …";
    try {
      const result = await request("connections/" + id + "/test", {method: "POST", data: {}});
      if (result.verified !== true) throw new Error("request_failed");
      void refreshIndicators();
      feedback.textContent = id === "nextcloud"
        ? "Dienstkonto angemeldet. Der Zielordner ist lesbar."
        : "Importkonto angemeldet. Dokumente und Importstatus sind lesbar.";
    } catch (error) {
      void refreshIndicators();
      feedback.classList.add("is-error");
      feedback.textContent = error.message === "access_denied"
        ? "Zugriff verweigert. Prüfe auf dem Server den hinterlegten Zugang und seine Rechte."
        : connectionErrors[error.message] || "Die Prüfung ist fehlgeschlagen. Versuche es erneut.";
    } finally {
      check.disabled = false;
    }
  });
  check.setAttribute("aria-label", label + " Dienstzugang prüfen");
  const feedback = node("p", "service-feedback");
  feedback.setAttribute("role", "status");
  actions.append(check);
  const group = node("div", "");
  group.append(actions);
  if (config.login_url) group.append(node("p", "service-note", config.login_url));
  group.append(feedback);
  return group;
}

function connectionEditor(id, config) {
  const editor = node("form", "service-editor");
  const nextcloud = id === "nextcloud";
  const fields = node("div", "service-fields");
  const local = node("p", "service-note", "Freigegebenes lokales Ziel · Port " + config.port);
  const status = node("p", "service-feedback");
  status.setAttribute("role", "status");
  status.setAttribute("aria-live", "polite");
  let user, folder, mode;
  function field(label, control) {
    const wrap = node("label", "service-field");
    wrap.append(node("span", "", label), control);
    fields.append(wrap);
  }
  function choice(options, selected) {
    const select = node("select", "");
    for (const [value, label] of options) {
      const option = node("option", "", label);
      option.value = value;
      select.append(option);
    }
    if (selected) select.value = selected;
    return select;
  }
  if (nextcloud) {
    user = node("input", "");
    user.autocomplete = "off";
    user.spellcheck = false;
    user.required = true;
    user.maxLength = 128;
    user.value = config.username || "";
    field("Nextcloud-Dienstkonto", user);
    folder = choice(config.folders.map(name => [name, name]), config.folder);
    field("Freigegebener Zielordner", folder);
  } else {
    mode = choice([["manual", "Manuell · pro Datei starten"], ["automatic", "Automatisch · nur neue geeignete Dateien"]], config.mode);
  }
  const secret = node("input", "");
  secret.type = "password";
  secret.autocomplete = "new-password";
  secret.spellcheck = false;
  secret.maxLength = nextcloud ? 160 : 40;
  secret.required = !config.has_credential;
  const hint = node("span", "service-hint", config.has_credential
    ? "Leer lassen, um den gespeicherten Zugang weiterzuverwenden."
    : nextcloud ? "App-Passwort des Dienstkontos verwenden." : "API-Token des Importkontos verwenden.");
  hint.id = "credential-note-" + id;
  secret.setAttribute("aria-describedby", hint.id);
  field(nextcloud ? "App-Passwort" : "Paperless-API-Token", secret);
  fields.lastElementChild.append(hint);
  if (!nextcloud) field("Archivierung", mode);
  const buttons = node("div", "service-actions");
  const controls = node("div", "service-action-rail");
  const save = node("button", "button primary", "Speichern");
  save.type = "submit";
  save.disabled = true;
  function payload() {
    return nextcloud ? {username: user.value.trim(), folder: folder.value, secret: secret.value.trim()}
      : {mode: mode.value, secret: secret.value.trim()};
  }
  let passed = false;
  function message(text, isError = false) {
    status.textContent = text;
    status.classList.toggle("is-error", isError);
  }
  function checkCredentials() {
    if (nextcloud) secret.required = !config.has_credential || user.value.trim() !== config.username || folder.value !== config.folder;
  }
  function lock(locked) {
    editor.setAttribute("aria-busy", String(locked));
    for (const control of editor.querySelectorAll("button, input, select")) control.disabled = locked;
    if (!locked) save.disabled = !passed;
  }
  async function run(action, trigger) {
    if (connectionSettings.operation) return;
    const valid = action === "disconnect" || editor.reportValidity();
    if (!valid) return;
    const values = action === "disconnect" ? {} : payload();
    const generation = connectionSettings.generation;
    const before = passed;
    lock(true);
    message(action === "save" ? "Verbindung wird gespeichert …" : action === "disconnect" ? "Verbindung wird getrennt …" : "Verbindung wird geprüft …");
    const operation = request("connections/" + id + "/" + action, {method: "POST", data: values});
    connectionSettings.operation = operation;
    try {
      const result = await operation;
      if (!token || generation !== connectionSettings.generation || !editor.isConnected) return;
      connectionSettings.data[id] = result.connection;
      invalidateProviderReachability();
      updateProviderIndicators(connectionSettings.data);
      if (action === "test" || action === "write-test") {
        passed = true;
        message(action === "test" ? "Verbindung geprüft. Du kannst jetzt speichern."
          : "Testdatei angelegt und bytegleich gelesen: " + result.fixture);
        return;
      }
      secret.value = "";
      connectionSettings.editor = null;
      connectionSettings.operation = null;
      setConnectionStatus(action === "save" ? "Verbindung gespeichert." : "Verbindung getrennt. Originale und offene Zustellungen bleiben erhalten.");
      renderConnectionSettings("configure-" + id);
      void loadCapabilities();
    } catch (err) {
      if (!token || generation !== connectionSettings.generation || !editor.isConnected) return;
      passed = action === "disconnect" ? before : false;
      message(connectionErrors[err.message] || "Die Aktion konnte nicht abgeschlossen werden. Versuche es erneut.", true);
    } finally {
      if (connectionSettings.operation === operation) connectionSettings.operation = null;
      if (editor.isConnected) {
        lock(false);
        if (document.activeElement === document.body || editor.contains(document.activeElement)) {
          (trigger?.disabled ? test : trigger)?.focus({preventScroll: true});
        }
      }
    }
  }
  editor.addEventListener("input", () => {
    passed = false;
    checkCredentials();
    save.disabled = true;
    message("");
  });
  editor.addEventListener("submit", (event) => {
    event.preventDefault();
    if (passed) void run("save", event.submitter || save);
  });
  const test = connectionButton("Verbindung testen", event => run("test", event.currentTarget));
  const cancel = connectionButton("Abbrechen", () => {
    secret.value = "";
    connectionSettings.editor = null;
    renderConnectionSettings("configure-" + id);
  }, "link-button");
  buttons.append(test, save, cancel);
  controls.append(buttons, status);
  if (nextcloud) {
    const write = node("details", "service-extra");
    write.append(node("summary", "", "Optional: Schreibrecht prüfen"),
      node("p", "service-hint", "Der Test legt eine kleine Testdatei im Zielordner ab. Sie bleibt dort zur Kontrolle erhalten."),
      connectionButton("Testdatei anlegen", event => run("write-test", event.currentTarget)));
    controls.append(write);
  }
  if (config.has_credential) {
    const disconnect = node("details", "service-extra");
    disconnect.append(node("summary", "", "Verbindung trennen"),
      node("p", "service-hint", "Der lokale Zugang wird entfernt. Originale und offene Zustellungen bleiben erhalten."),
      connectionButton("Zugang entfernen", event => run("disconnect", event.currentTarget)));
    controls.append(disconnect);
  }
  editor.append(local, fields, controls);
  return editor;
}

async function mutateConnection(id, action, data, area) {
  if (connectionSettings.editor || connectionSettings.operation) return;
  const generation = connectionSettings.generation;
  const trigger = document.activeElement;
  const buttons = byId("connection-settings").querySelectorAll(".service-actions button");
  for (const button of buttons) button.disabled = true;
  setConnectionStatus("Verbindung wird aktualisiert …");
  const operation = request("connections/" + id + "/" + action, {method: "POST", data});
  connectionSettings.operation = operation;
  try {
    const result = await operation;
    if (!token || generation !== connectionSettings.generation || !area.isConnected) return;
    connectionSettings.data[id] = result.connection;
    invalidateProviderReachability();
    updateProviderIndicators(connectionSettings.data);
    connectionSettings.operation = null;
    setConnectionStatus(action === "pause" ? "Verbindung pausiert. Offene Zustellungen bleiben erhalten." : "Verbindung fortgesetzt.");
    renderConnectionSettings("configure-" + id);
    void loadCapabilities();
  } catch (err) {
    if (!token || generation !== connectionSettings.generation || !area.isConnected) return;
    setConnectionStatus(connectionErrors[err.message] || "Die Verbindung konnte nicht aktualisiert werden.", true);
    for (const button of buttons) button.disabled = false;
    if (document.activeElement === document.body && area.contains(trigger)) trigger.focus({preventScroll: true});
  } finally {
    if (connectionSettings.operation === operation) connectionSettings.operation = null;
  }
}

function connectorRows() {
  if (!state.capabilities) {
    const label = state.capabilitiesError ? "Verbindungsstatus konnte nicht geladen werden." : "Verbindungsstatus wird geladen …";
    return [node("li", "connection-note", label)];
  }
  return Object.entries(connectorLabels).filter(([id]) => id in state.capabilities.connectors).map(([id, [name, glyph]]) => {
    const row = node("li", "connection");
    const status = state.capabilities.connectors[id] === "configured" ? "Eingerichtet" : "Nicht verbunden";
    row.append(icon(glyph), node("span", "connection-name", name), node("span", "connection-state", status));
    return row;
  });
}

function renderCapabilities() {
  const androidEnabled = Boolean(token && state.capabilities?.android_web_app);
  if (!androidEnabled) byId("mobile-connections").hidden = true;
  byId("drop-source-note").textContent = window.inboxDesktop && state.capabilities?.connectors?.nextcloud === "configured"
    ? "Direkt abgelegte Dateien können nach der Nextcloud-Prüfung in den Papierkorb wandern."
    : "Originale bleiben erhalten.";
  const limit = state.capabilities?.upload_limit_bytes;
  byId("storage-limit").textContent = limit ? "Bis " + sizeLabel(limit) + " pro Datei" : "Lokaler Speicher";
  byId("add-files").disabled = !token;
  byId("import-nav").hidden = !canReviewImports();
  byId("add-folder").disabled = !canReviewImports();
  byId("add-folder").hidden = !canReviewImports() || !(typeof window.showDirectoryPicker === "function" || "webkitdirectory" in byId("folder-picker"));
  byId("drop-ready-message").textContent = canReviewImports() ? "Dateien einwerfen oder Ordner zur Sichtung ablegen." : "Dateien hier ablegen.";
  byId("detail-connections").replaceChildren(...connectorRows());
  renderRules();
  renderDetailActions();
  if (state.selected) renderArchiveAction(state.selected);
}

function ruleRows(values, fixed = false) {
  return values.map(([name, description]) => {
    const row = node("div", "rule-row" + (fixed ? " is-fixed" : ""));
    const title = node("dt", "", name);
    if (fixed) title.append(node("span", "rule-lock", "Fest"));
    row.append(title, node("dd", "", description));
    return row;
  });
}

function renderRules() {
  const cfg = state.capabilities;
  const fixed = [
    ["Originale", "Die Inbox speichert Dateien unverändert. Dateinamen bestimmen keinen Speicherpfad."],
    ["Duplikate", "Identischer Dateiinhalt wird anhand von SHA-256 erkannt und in der Inbox einmal gespeichert."],
    ["Aktive Inhalte", "Ausführbare Dateien, HTML und SVG werden als Original abgelegt."],
    ["Vorschau", "Die Vorschau bleibt in der Inbox und führt keine Makros, Skripte oder externen Modellressourcen aus."],
  ];
  if (cfg?.upload_limit_bytes !== undefined) fixed.push(["Uploadlimit", sizeLabel(cfg.upload_limit_bytes) + " pro Datei"]);
  if (cfg?.analysis) fixed.push(["Lokale Textanalyse", "Bis " + sizeLabel(cfg.analysis.input_limit_bytes) + " für " + cfg.analysis.suffixes.join(", ")]);
  const settings = [];
  if (cfg?.connectors?.nextcloud === "configured") {
    settings.push(["Nextcloud", "Neue Originale werden kopiert und nach der Übertragung bytegleich geprüft. Bestehende Zieldateien bleiben erhalten."]);
    if (window.inboxDesktop) settings.push(["Windows-Papierkorb", "Bei direkt abgelegten Dateien erst nach geprüfter Nextcloud-Kopie. Geschützte Syncordner bleiben erhalten."]);
  }
  if (cfg?.connectors?.paperless === "configured") {
    const policy = cfg.paperless_policy;
    const mode = policy?.mode === "automatic" ? "Neue geeignete Dateien werden automatisch archiviert." : "Du startest die Archivierung pro Datei.";
    settings.push(["Paperless", mode + (policy ? " Bis " + sizeLabel(policy.limit_bytes) + " für " + policy.suffixes.join(", ") + "." : "")]);
  }
  if (!cfg) settings.push(["Serverregeln", state.capabilitiesError ? "Serverregeln konnten nicht geladen werden." : "Serverregeln werden geladen …"]);
  byId("rule-values").replaceChildren(...ruleRows(fixed, true), ...ruleRows(settings));
  byId("preview-rules").replaceChildren(...ruleRows(previewFormats, true));
  const routing = cfg?.routing_templates;
  const draft = (routing?.routes || []).map(route => [route.domain + " · " + route.document_type, route.target_template]);
  if (routing) {
    draft.push(["Mindestvertrauen", new Intl.NumberFormat("de-DE", {style: "percent"}).format(routing.confidence)]);
    draft.push(["Prüffälle", routing.review_triggers.join(", ")]);
  }
  byId("routing-values").replaceChildren(...ruleRows(draft));
}

const watchdogBridge = window.inboxWatchdog;
const watchdog = {payload: null, editor: null, history: null, busy: false, loading: false, structure: ""};
const providerReachability = new Map();
let indicatorGeneration = 0;
let serviceIndicators = [];
let providerConfigs = {};
let mobileIndicator = false;
let headerKey = "";
let indicatorRefresh = false;
let watchdogTimer;
let indicatorsTimer;
let backendTimer;
let backendProbePending = false;
let backendStatus = "checking";

const backendStates = {
  checking: ["busy", "Inbox-Backend wird geprüft"],
  connected: ["ok", "Mit Inbox-Backend verbunden"],
  unavailable: ["error", "Inbox-Backend nicht verfügbar"],
  session: ["busy", "Keine aktive Inbox-Sitzung"],
};
const providerStates = {
  ok: ["ok", "Dienstzugang erreichbar · Lesetest bestanden"],
  busy: ["busy", "Dienstzugang gerade belegt · Prüfung folgt"],
  inactive: ["busy", "Dienstzugang inaktiv"],
  access_denied: ["error", "Dienstzugang verweigert"],
  target_missing: ["error", "Ziel für Dienstzugang fehlt"],
  unavailable: ["error", "Dienst nicht erreichbar"],
  service_response: ["error", "Unerwartete Antwort vom Dienst"],
  unknown: ["busy", "Aktueller Dienststatus nicht verfügbar"],
};

const watchStates = {
  watching: ["ok", "Überwacht"], checking: ["busy", "Wird geprüft"],
  uploading: ["busy", "Datei wird verarbeitet"], waiting: ["busy", "Datei oder Bestätigung ausstehend"],
  retry: ["error", "Fehler · neuer Versuch folgt"], unavailable: ["error", "Ordner nicht erreichbar"],
  incomplete: ["error", "Ein Teil des Ordners ist nicht lesbar"],
  delivery_error: ["error", "Nextcloud-Zustellung prüfen · Original bleibt erhalten"],
  off: ["off", "Pausiert"],
};
const watchMessages = {
  preview_changed: "Der Ordner oder die Regel hat sich seit der Vorschau geändert. Prüfe die aktuelle Vorschau und speichere erneut.",
  invalid_settings: "Die Auswahl ist abgelaufen oder die Einstellung ist nicht verfügbar. Wähle den Ordner erneut.",
  unsafe_folder: "Dieser Ordner ist geschützt oder verweist auf einen anderen Pfad.",
  overlapping_folder: "Dieser Ordner überschneidet sich mit einer bestehenden Überwachung.",
  folder_limit: "Es lassen sich höchstens zwölf Ordner überwachen.",
  folder_unavailable: "Der Ordner konnte nicht gelesen oder eingerichtet werden.",
  busy: "Watchdog speichert noch eine andere Änderung.",
  unavailable: "Watchdog konnte die Änderung nicht speichern.",
};

function statusDot(tone) {
  const dot = node("span", "activity-dot");
  dot.dataset.tone = tone;
  dot.setAttribute("aria-hidden", "true");
  return dot;
}

function renderIndicators() {
  const nav = byId("connection-indicators");
  const indicators = token ? [...serviceIndicators] : [];
  if (token && mobileIndicator) indicators.push(["Mobilgeräte", "ok", "Handy gekoppelt", "connection-mobile-heading"]);
  if (token && watchdog.payload) {
    const active = watchdog.payload.folders.filter(folder => folder.enabled);
    if (active.length || watchdog.payload.unavailable) {
      const levels = active.map(folder => (watchStates[folder.status] || watchStates.checking)[0]);
      const tone = watchdog.payload.unavailable || levels.includes("error") ? "error" : levels.includes("busy") ? "busy" : "ok";
      const count = active.length + " Ordner";
      const label = tone === "error" ? "Prüfung nötig" : tone === "busy" ? count + " · Verarbeitung läuft" : count + " lokal überwacht";
      indicators.push(["Watchdog", tone, label, "watchdog-heading"]);
    }
  }
  const key = JSON.stringify(indicators);
  if (key === headerKey) return;
  headerKey = key;
  const existing = new Map(Array.from(nav.children, entry => [entry.dataset.service, entry]));
  for (const [name, tone, label, target] of indicators) {
    let link = existing.get(name);
    if (!link) {
      link = node("button", "indicator-button");
      link.type = "button";
      link.dataset.service = name;
      link.append(statusDot(tone), node("span", "", name));
      link.addEventListener("click", () => {
        const key = name === "Nextcloud" ? "nextcloud" : name === "Paperless" ? "paperless" : null;
        const login = key && providerConfigs[key]?.login_url;
        if (login) {
          window.open(login, "_blank", "noopener,noreferrer");
          return;
        }
        if (state.view !== "connections") setView("connections");
        const section = byId(target) || byId("connections-panel");
        section.setAttribute("tabindex", "-1");
        section.focus();
        section.scrollIntoView({block: "nearest"});
      });
      nav.append(link);
    }
    existing.delete(name);
    link.firstElementChild.dataset.tone = tone;
    link.title = name + " · " + label;
    let detail = link.querySelector(".indicator-detail");
    if (!detail) { detail = node("span", "indicator-detail"); detail.setAttribute("role", "tooltip"); link.append(detail); }
    detail.textContent = label;
    link.setAttribute("aria-label", link.title);
  }
  for (const entry of existing.values()) entry.remove();
  nav.hidden = !indicators.length;
  document.body.classList.toggle("has-connection-indicators", !nav.hidden);
}

function updateProviderIndicators(configs = providerConfigs) {
  providerConfigs = configs || {};
  serviceIndicators = ["nextcloud", "paperless"].flatMap(id => {
    const config = providerConfigs[id];
    if (!["active", "server_managed", "profile_changed", "storage_unavailable"].includes(config?.state)) return [];
    const reachability = providerReachability.get(id);
    const [tone, status] = backendStatus === "unavailable" ? ["busy", "Über die Inbox derzeit nicht prüfbar"] :
      ["profile_changed", "storage_unavailable"].includes(config.state) ? ["error", connectionStates[config.state]] :
      (providerStates[reachability] || ["busy", "Dienstzugang wird geprüft"]);
    const account = config.username ? "Dienstkonto: " + config.username : "Dienstbenutzer derzeit nicht ermittelbar";
    return [[connectorLabels[id][0], tone, account + " \u00b7 " + status, "service-" + id]];
  });
  renderIndicators();
}

function invalidateProviderReachability() {
  indicatorGeneration++;
  providerReachability.clear();
}

function setBackendStatus(status) {
  if (backendStatus === status) return;
  backendStatus = status;
  const [tone, label] = backendStates[status];
  const indicator = byId("backend-connection");
  indicator.querySelector(".activity-dot").dataset.tone = tone;
  byId("backend-connection-label").textContent = label;
  if (status === "unavailable") {
    invalidateProviderReachability();
    updateProviderIndicators();
  } else if (status === "connected") {
    updateProviderIndicators();
    void refreshIndicators();
  }
}

async function probeBackend() {
  if (backendProbePending || !token || document.hidden) return;
  backendProbePending = true;
  try {
    const payload = await request("capabilities", {signal: AbortSignal.timeout(3000)});
    if (token) setBackendStatus(Array.isArray(payload?.operations) && payload.operations.includes("list") ?
      "connected" : "unavailable");
  } catch {
    if (token) setBackendStatus("unavailable");
  } finally {
    backendProbePending = false;
  }
}

function renderMobileAccess(result) {
  const managed = result.managed_by === "cloudflare";
  byId("mobile-connections").hidden = managed;
  mobileIndicator = !managed && result.paired === true;
}

async function refreshIndicators() {
  if (indicatorRefresh || !token || document.hidden || backendStatus !== "connected") return;
  indicatorRefresh = true;
  const generation = indicatorGeneration;
  try {
    const [services, mobile] = await Promise.allSettled([
      request("connections", {signal: AbortSignal.timeout(5000)}),
      state.capabilities?.android_web_app && state.view !== "connections" ?
        request("android/owner", {signal: AbortSignal.timeout(5000)}) : null,
    ]);
    if (!token || generation !== indicatorGeneration) return;
    if (mobile.status === "fulfilled" && mobile.value) renderMobileAccess(mobile.value);
    if (services.status !== "fulfilled") {
      for (const id of providerReachability.keys()) providerReachability.set(id, "unknown");
      updateProviderIndicators();
      return;
    }
    const configs = services.value.connections;
    updateProviderIndicators(configs);
    await Promise.all(["nextcloud", "paperless"].map(async id => {
      if (!["active", "server_managed"].includes(configs?.[id]?.state)) {
        providerReachability.delete(id);
        return;
      }
      let status = "unknown";
      try {
        const result = await request("connections/" + id + "/reachability", {signal: AbortSignal.timeout(8000)});
        if (Object.hasOwn(providerStates, result?.status)) status = result.status;
      } catch { /* No current result from the Inbox API. */ }
      if (!token || generation !== indicatorGeneration) return;
      providerReachability.set(id, status);
      updateProviderIndicators();
    }));
  } finally {
    indicatorRefresh = false;
    if (generation !== indicatorGeneration) void refreshIndicators();
  }
}

function closeWatchEditor() {
  watchdog.editor = null;
  byId("watchdog-editor").replaceChildren();
  byId("watchdog-choose").disabled = !watchdogBridge;
}

function watchMessage(text, error = false) {
  const feedback = byId("watchdog-status");
  feedback.textContent = text;
  feedback.classList.toggle("is-error", error);
}

function watchButton(label, action) {
  return connectionButton(label, action);
}

const watchReasons = {
  existing: "Bereits vorhanden und von dieser Regel ausgenommen.",
  already_processed: "Diese Dateiversion wurde bereits verarbeitet.",
  partial: "Temporäre oder versteckte Datei.",
  unsafe: "Geschützter Pfad oder Verknüpfung.",
  unreadable: "Der Ordner oder die Datei ist gerade nicht lesbar.",
  paused: "Die Regel ist pausiert.",
  duplicate: "Der Inhalt ist bereits in der Inbox vorhanden.",
  transfer_failed: "Die Übertragung wurde nicht bestätigt. Neuer Versuch folgt.",
  nextcloud_review: "Nextcloud-Kopie konnte nicht bestätigt werden. Das Original bleibt am bisherigen Ort.",
  pending_nextcloud: "Wartet auf die bestätigte Nextcloud-Kopie.",
  source_missing: "Die Datei war vor der bestätigten Verarbeitung nicht mehr im Ordner.",
  move_unconfirmed: "Die Quelldatei fehlt. Das Verschieben in den Papierkorb konnte nicht bestätigt werden.",
};
const watchResults = {
  included: "Würde erfasst", skipped: "Übersprungen", error: "Nicht verarbeitet",
  copied: "Kopiert", moved: "In den Papierkorb verschoben", waiting: "Wartet auf Nextcloud",
};

function watchFileRow(entry, preview) {
  const item = node("li", "watchdog-record");
  const state = preview ? entry.decision : entry.state;
  const name = node("bdi", "watchdog-record-name", entry.name);
  const result = node("strong", "watchdog-result", watchResults[state] || "Unbekannt");
  result.dataset.state = state;
  item.append(name, result);
  if (!preview) {
    const date = new Date(entry.at);
    if (Number.isFinite(date.getTime())) {
      const time = node("time", "watchdog-record-note", dateTime.format(date));
      time.dateTime = date.toISOString();
      item.append(time);
    }
  }
  if (watchReasons[entry.reason]) item.append(node("span", "watchdog-record-note", watchReasons[entry.reason]));
  return item;
}

function countWatchRows(counts, labels) {
  return labels.map(([state, label]) => quantity.format(counts[state] || 0) + " " + label).join(" · ");
}

async function loadWatchHistory() {
  const history = watchdog.history;
  const dialog = byId("watchdog-history");
  const refresh = byId("watchdog-history-refresh");
  if (!dialog.open || !history || refresh.disabled) return;
  const summary = byId("watchdog-history-summary");
  const rows = byId("watchdog-history-rows");
  refresh.disabled = true;
  summary.textContent = "Verlauf wird geladen …";
  try {
    const result = await watchdogBridge.history(history.id);
    if (watchdog.history !== history || !dialog.open) return;
    if (result.status !== "ok" || !Array.isArray(result.entries)) throw new Error("history");
    const latest = new Map();
    for (const entry of result.entries) if (!latest.has(entry.name)) latest.set(entry.name, entry.state);
    const counts = {};
    for (const state of latest.values()) counts[state] = (counts[state] || 0) + 1;
    const labels = [["copied", "kopiert"], ["skipped", "übersprungen"], ["error", "nicht verarbeitet"]];
    if (counts.moved) labels.push(["moved", "in den Papierkorb verschoben"]);
    if (counts.waiting) labels.push(["waiting", "warten auf Nextcloud"]);
    summary.textContent = latest.size ? countWatchRows(counts, labels) : "Für diesen Ordner gibt es noch keine neuen Einträge.";
    rows.replaceChildren(...result.entries.map(entry => watchFileRow(entry, false)));
  } catch {
    if (watchdog.history === history && dialog.open) {
      summary.textContent = "Der Verlauf konnte nicht geladen werden. Versuche es erneut.";
    }
  } finally {
    if (watchdog.history === history) refresh.disabled = false;
  }
}

function openWatchHistory(folder) {
  const dialog = byId("watchdog-history");
  if (dialog.open) return;
  watchdog.history = {id: folder.id};
  byId("watchdog-history-folder").textContent = folder.path;
  byId("watchdog-history-rows").replaceChildren();
  byId("watchdog-history-refresh").disabled = false;
  dialog.showModal();
  void loadWatchHistory();
}

function watchPreviewFolder(first, id, folderIndex) {
  const folder = node("section", "watchdog-preview-folder");
  const heading = node("h4", "", first.folder);
  const counts = node("p", "service-note", countWatchRows(first.counts,
    [["included", "würden erfasst"], ["skipped", "würden übersprungen"], ["error", "nicht lesbar"]]));
  if (first.incomplete) counts.textContent += ". Prüfe die Leserechte und lade die Vorschau erneut.";
  const list = node("ul", "plain-list watchdog-records");
  const range = node("p", "service-note");
  range.setAttribute("role", "status");
  const navigation = node("div", "watchdog-preview-pages");
  let page = first;
  let busy = false;
  const previous = watchButton("Vorherige Dateien", () => void load(Math.max(0, page.offset - 100)));
  const next = watchButton("Weitere Dateien", () => void load(page.offset + page.rows.length));
  navigation.append(previous, next);
  navigation.hidden = first.total <= first.rows.length;
  folder.append(heading, counts, list, range, navigation);
  function renderPage() {
    list.replaceChildren(...page.rows.map(entry => watchFileRow(entry, true)));
    range.textContent = page.total ? `${page.offset + 1}–${page.offset + page.rows.length} von ${page.total} Einträgen` :
      "Keine passenden Dateien vorhanden.";
    previous.disabled = page.offset === 0;
    next.disabled = page.offset + page.rows.length >= page.total;
  }
  async function load(offset) {
    if (busy) return;
    busy = previous.disabled = next.disabled = true;
    try {
      const result = await watchdogBridge.previewPage(id, folderIndex, offset);
      if (result.status !== "ok") throw new Error("preview");
      page = result.page;
      renderPage();
      (next.disabled ? previous : next).focus({preventScroll: true});
    } catch {
      range.textContent = "Diese Seite ist abgelaufen. Lade die Vorschau erneut.";
    } finally { busy = false; }
  }
  renderPage();
  return folder;
}

function renderWatchdog(force = false) {
  if (!token || state.view !== "connections" || !watchdogBridge || !watchdog.payload) return;
  const {folders, moveAllowed, unavailable} = watchdog.payload;
  const signature = JSON.stringify([moveAllowed, folders.map(({status, ...folder}) => folder)]);
  const list = byId("watchdog-folders");
  const choose = byId("watchdog-choose");
  choose.hidden = false;
  if (force || signature !== watchdog.structure) {
    watchdog.structure = signature;
    if (force || !byId("watchdog-status").textContent) watchMessage(unavailable ?
      "Einige Watchdog-Einstellungen konnten nicht geladen werden." : folders.length ? "" : "Noch keine Ordner ausgewählt.", unavailable);
    const rows = folders.map(folder => {
      const row = node("li", "watchdog-folder");
      row.id = "watch-" + folder.id;
      const detail = node("div", "watchdog-folder-detail");
      detail.append(node("strong", "", folder.path),
        node("span", "service-note", (folder.action === "move" ? "Nach Nextcloud-Kopie in den Papierkorb" : "Kopieren")
          + " · " + (folder.recursive ? "Mit Unterordnern" : "Nur dieser Ordner")));
      const badge = node("span", "watchdog-status-label");
      badge.append(statusDot("off"), node("span", ""));
      const actions = node("div", "watchdog-actions");
      actions.append(
        watchButton("Bearbeiten", () => showWatchEditor({folder})),
        watchButton(folder.enabled ? "Pausieren" : "Fortsetzen", event => {
          void runWatchChange(event.currentTarget, () => watchdogBridge.update(folder.id, {
            action: folder.action, recursive: folder.recursive, enabled: !folder.enabled, includeExisting: false,
          }), folder.enabled ? "Überwachung pausiert." : "Überwachung fortgesetzt.", folder.id);
        }),
      );
      if (!moveAllowed && !folder.enabled && folder.action === "move") actions.lastElementChild.disabled = true;
      if (typeof watchdogBridge.history === "function") {
        const history = connectionButton("", () => openWatchHistory(folder), "button outline watchdog-history-button");
        history.append(icon("clock"));
        history.title = "Verlauf ansehen";
        history.setAttribute("aria-label", "Verlauf ansehen für " + folder.path);
        history.setAttribute("aria-haspopup", "dialog");
        actions.append(history);
      }
      row.append(detail, badge, actions);
      return row;
    });
    list.replaceChildren(...rows);
  }
  for (const folder of folders) {
    const badge = byId("watch-" + folder.id)?.querySelector(".watchdog-status-label");
    if (!badge) continue;
    const [tone, label] = watchStates[folder.status] || watchStates.checking;
    badge.firstElementChild.dataset.tone = tone;
    badge.lastElementChild.textContent = label;
  }
}

async function loadWatchdog() {
  if (!watchdogBridge || !token || watchdog.loading) return;
  watchdog.loading = true;
  try {
    const payload = await watchdogBridge.list();
    if (payload.status !== "ok") throw new Error("unavailable");
    const first = !watchdog.payload;
    watchdog.payload = payload;
    renderWatchdog(first);
    renderIndicators();
  } catch {
    if (state.view === "connections") watchMessage("Watchdog ist in dieser Sitzung nicht verfügbar.", true);
  } finally {
    watchdog.loading = false;
  }
}

function showWatchEditor(editor) {
  if (watchdog.busy) return;
  const {folder, count, selection, paths} = editor;
  watchdog.editor = editor;
  byId("watchdog-choose").disabled = true;
  const form = node("form", "service-editor watchdog-editor");
  const heading = node("h3", "", folder ? "Ordner bearbeiten" : count + (count === 1 ? " Ordner einrichten" : " Ordner einrichten"));
  const actionLabel = node("label", "service-field", "Aktion für alle Dateien");
  const select = node("select", "");
  select.append(node("option", "", "Kopieren · Original behalten"),
    node("option", "", "Verschieben · nach bestätigter Nextcloud-Kopie in den Papierkorb"));
  select.options[0].value = "copy";
  select.options[1].value = "move";
  select.options[1].disabled = !watchdog.payload.moveAllowed;
  select.value = folder?.action || "copy";
  actionLabel.append(select);
  if (!watchdog.payload.moveAllowed) actionLabel.append(node("span", "service-hint",
    "Automatisches Verschieben ist auf diesem Windows-Client noch gesperrt. Kopieren lässt das Original am bisherigen Ort."));
  function checkbox(caption, checked = false) {
    const label = node("label", "watchdog-check");
    const input = node("input", "");
    input.type = "checkbox";
    input.checked = checked;
    label.append(input, document.createTextNode(caption));
    return [label, input];
  }
  const [recursiveLabel, recursive] = checkbox("Unterordner einbeziehen", folder?.recursive);
  const [existingLabel, existing] = checkbox("Bereits vorhandene Dateien einbeziehen");
  const hasPreview = typeof watchdogBridge.preview === "function";
  if (!hasPreview && folder) {
    const updateExisting = () => {
      existingLabel.hidden = !(!folder.recursive && recursive.checked || folder.action !== select.value && select.value === "move");
      if (existingLabel.hidden) existing.checked = false;
    };
    recursive.addEventListener("change", updateExisting);
    select.addEventListener("change", updateExisting);
    updateExisting();
  }
  const actions = node("div", "service-actions");
  const save = node("button", "button primary", "Speichern");
  save.type = "submit";
  const values = () => ({action: select.value, enabled: folder ? folder.enabled : true, recursive: recursive.checked,
    includeExisting: existing.checked});
  let previewId;
  const previewResult = node("div", "watchdog-preview");
  const previewNotice = node("p", "service-note");
  const previewFiles = node("div", "watchdog-preview-folders");
  if (hasPreview) {
    previewNotice.setAttribute("role", "status");
    const previewButton = watchButton("Vorschau prüfen", async () => {
      if (watchdog.busy) return;
      const options = values();
      editor.invalidatePreview();
      watchdog.busy = previewButton.disabled = true;
      previewNotice.textContent = "Ordner werden geprüft …";
      try {
        const result = await watchdogBridge.preview(folder ? "edit" : "add", folder?.id || selection, options);
        if (watchdog.editor !== editor || JSON.stringify(options) !== JSON.stringify(values())) return;
        if (result.status !== "ok") throw new Error(result.status);
        previewFiles.replaceChildren(...result.folders.map((entry, index) => watchPreviewFolder(entry, result.preview, index)));
        previewNotice.textContent = result.folders.some(entry => entry.incomplete) ? "Die Vorschau konnte nicht alle Dateien prüfen." :
          options.enabled ? "Diese Vorschau zeigt die vorhandenen Dateien. Neue Dateien erfasst die laufende Regel." : "Die Regel ist pausiert.";
        if (!result.folders.some(entry => entry.incomplete)) previewId = result.preview;
      } catch (error) {
        if (watchdog.editor === editor) previewNotice.textContent = watchMessages[error.message] || watchMessages.unavailable;
      } finally {
        watchdog.busy = previewButton.disabled = false;
        editor.refreshActions();
      }
    });
    editor.refreshActions = () => { save.disabled = watchdog.busy || !previewId; };
    editor.invalidatePreview = () => {
      previewId = undefined;
      previewFiles.replaceChildren();
      previewNotice.textContent = "Prüfe die Vorschau, bevor du die Regel speicherst.";
      editor.refreshActions();
    };
    for (const input of [select, existing, recursive]) input.addEventListener("change",editor.invalidatePreview);
    previewResult.append(previewButton, previewNotice, previewFiles);
    editor.invalidatePreview();
  }
  actions.append(save, watchButton("Abbrechen", () => {
    closeWatchEditor();
    (folder ? byId("watch-" + folder.id)?.querySelector("button") : byId("watchdog-choose"))?.focus();
  }));
  if (folder) actions.append(watchButton(typeof watchdogBridge.history === "function" ? "Ordner und Verlauf entfernen" : "Ordner entfernen", event => {
    void runWatchChange(event.currentTarget, () => watchdogBridge.remove(folder.id), "Ordnerüberwachung entfernt.");
  }));
  form.append(heading);
  const selectedPaths = folder ? [folder.path] : paths;
  if (Array.isArray(selectedPaths) && selectedPaths.length) {
    const chosen = node("ul", "watchdog-selection");
    for (const selected of selectedPaths) chosen.append(node("li", "", selected));
    form.append(chosen);
  }
  form.append(actionLabel, recursiveLabel, existingLabel);
  if (hasPreview) form.append(previewResult);
  form.append(actions);
  form.addEventListener("submit", event => {
    event.preventDefault();
    if (hasPreview && !previewId) return;
    void runWatchChange(save, () => folder ? watchdogBridge.update(folder.id, values(), previewId) :
      watchdogBridge.add(selection, values(), previewId), "Watchdog-Einstellungen gespeichert.", folder?.id);
  });
  byId("watchdog-editor").replaceChildren(form);
  select.focus();
  form.scrollIntoView({block: "nearest"});
}

async function runWatchChange(source, operation, message, id) {
  if (watchdog.busy) return;
  watchdog.busy = source.disabled = true;
  const editor = watchdog.editor;
  try {
    const result = await operation();
    if (!token || state.view !== "connections" || editor !== watchdog.editor) return;
    if (result.status === "cancelled") return;
    if (result.status !== "ok") throw new Error(result.status);
    const failures = (result.results || []).filter(code => code !== "ok");
    if (failures.length && !result.results.includes("ok")) {
      throw new Error(failures[0]);
    }
    closeWatchEditor();
    await loadWatchdog();
    watchMessage(failures.length ? "Einige Ordner hinzugefügt. " + watchMessages[failures[0]] : message, !!failures.length);
    (id ? byId("watch-" + id)?.querySelector("button") : byId("watchdog-choose"))?.focus();
  } catch (error) {
    if (editor === watchdog.editor && error.message === "preview_changed") editor?.invalidatePreview?.();
    watchMessage(watchMessages[error.message] || watchMessages.unavailable, true);
  } finally {
    watchdog.busy = source.disabled = false;
    if (editor === watchdog.editor) editor?.refreshActions?.();
  }
}

byId("watchdog-choose").addEventListener("click", async event => {
  if (!watchdogBridge || watchdog.busy) return;
  const button = event.currentTarget;
  watchdog.busy = button.disabled = true;
  try {
    const result = await watchdogBridge.choose();
    watchdog.busy = false;
    if (!token || state.view !== "connections" || result.status === "cancelled") return;
    if (result.status !== "ok") throw new Error(result.status);
    showWatchEditor(result);
  } catch (error) {
    watchMessage(watchMessages[error.message] || watchMessages.unavailable, true);
  } finally {
    watchdog.busy = false;
    button.disabled = !!watchdog.editor;
  }
});
byId("watchdog-info").addEventListener("click", event => {
  const button = event.currentTarget;
  button.setAttribute("aria-expanded", String(button.getAttribute("aria-expanded") !== "true"));
});
byId("watchdog-info").addEventListener("keydown", event => {
  if (event.key !== "Escape") return;
  event.currentTarget.setAttribute("aria-expanded", "false");
  event.currentTarget.blur();
});
byId("watchdog-history-close").addEventListener("click", () => byId("watchdog-history").close());
byId("watchdog-history-refresh").addEventListener("click", loadWatchHistory);
byId("watchdog-history").addEventListener("close", event => {
  if (event.currentTarget.open) return;
  const history = watchdog.history;
  watchdog.history = null;
  byId("watchdog-history-folder").textContent = "";
  byId("watchdog-history-summary").textContent = "";
  byId("watchdog-history-rows").replaceChildren();
  if (history && token && state.view === "connections") {
    byId("watch-" + history.id)?.querySelector(".watchdog-history-button")?.focus();
  }
});
if (!watchdogBridge) byId("watchdog-choose").disabled = true;
if (!watchdogBridge) watchMessage("Öffne die Windows-App, um Ordner auszuwählen.");
if (token) {
  void loadWatchdog();
  if (watchdogBridge) watchdogTimer = setInterval(() => { if (!document.hidden) void loadWatchdog(); }, 2000);
  indicatorsTimer = setInterval(refreshIndicators, 30000);
  backendTimer = setInterval(probeBackend, 5000);
}

async function loadCapabilities() {
  if (!token) return;
  try {
    const payload = await request("capabilities");
    if (!token) return;
    state.capabilities = payload;
    state.capabilitiesError = false;
  } catch {
    if (!token) return;
    state.capabilitiesError = true;
  }
  renderCapabilities();
  if (state.selected) displayReceipt(state.selected);
  refreshIndicators();
  if (state.view === "connections" && state.capabilities?.android_web_app) void refreshAndroidOwner();
}

function selectTab(tab) {
  const isPreview = tab === "preview";
  for (const [name, active] of [["preview", isPreview], ["detail", !isPreview]]) {
    const button = byId(name + "-tab");
    button.setAttribute("aria-selected", String(active));
    button.tabIndex = active ? 0 : -1;
    byId(name + "-panel").hidden = !active;
  }
}

function renderDetailActions() {
  const item = state.selected;
  if (!item) return;
  const download = byId("download");
  download.disabled = !canUse("download") || state.downloads.has(item.id);
  download.title = state.downloads.has(item.id) ? "Download läuft …" : "Original herunterladen";
  const pending = state.analyses.has(item.id) || item.status === "processing";
  byId("analysis-action").hidden = !canUse("analyse") || (!pending && !["stored", "failed"].includes(item.status));
  byId("analyse").disabled = pending;
  byId("analyse").textContent = pending ? "Datei wird geprüft …" : item.status === "failed" ? "Prüfung erneut starten" : "Datei lokal prüfen";
}

const hourMinute = new Intl.DateTimeFormat("de-DE", {hour: "2-digit", minute: "2-digit"});
const dayFormat = new Intl.DateTimeFormat("de-DE", {dateStyle: "medium"});

function receiptDay(value) {
  const date = new Date(value);
  if (!Number.isFinite(+date)) return "";
  const now = new Date();
  if (date.toDateString() === now.toDateString()) return "Heute";
  now.setDate(now.getDate() - 1);
  return date.toDateString() === now.toDateString() ? "Gestern" : dayFormat.format(date);
}

function receiptSteps(item) {
  const receipt = item.receipt;
  if (!receipt?.inbox) return [];
  return [
    ["Inbox", receipt.inbox, "confirmed"],
    ["Paperless", receipt.paperless, "archived"],
    ["Nextcloud", receipt.nextcloud, "verified"],
  ].filter(([, check]) => check).map(([name, check, finished]) => ({
    name, at: check.at, state: check.state,
    phase: check.state === finished ? "yes" : ["review", "failed"].includes(check.state) ? "no" : "wait",
  }));
}

function listReceiptState(item, providers) {
  if (item.status === "failed") return [statuses.failed, "failed"];
  if (providers.some(line => line.tone === "attention")) {
    return [{icon: "cross", label: "Ablageproblem"}, "failed"];
  }
  if (item.status === "needs_review") return [statuses.needs_review, "needs_review"];
  if (providers.some(line => line.tone === "warning")) {
    return [{icon: "question", label: "Ablage prüfen"}, "delivery-review"];
  }
  const steps = receiptSteps(item);
  if (steps.some(check => check.phase === "no")) return [{icon: "cross", label: "Ablageproblem"}, "failed"];
  if (steps.length > 1) {
    if (steps.every(check => check.phase === "yes")) return [{icon: "check", label: "Abgelegt"}, "ready"];
    return [{icon: "clock", label: "Wird abgelegt"}, "processing"];
  }
  return [statuses[item.status] || statuses.stored, item.status];
}

const providerLabels = {
  pending: ["Wartet auf Übertragung"],
  queued: ["Import läuft"],
  submitting: ["Übergabe läuft"],
  verified: ["Kopie bestätigt"],
  archived: ["Archiviert"],
  not_scheduled: ["Nicht vorgemerkt"],
  review: ["Prüfen", "Prüfe in Paperless, ob der Import bereits erfolgt ist. Eine erneute Einreichung könnte ihn doppelt anlegen."],
  failed: ["Import fehlgeschlagen", "Öffne die Aufgaben in Paperless und prüfe den Importfehler."],
  changed: ["Geändert"],
  moved: ["Umbenannt oder verschoben", "Die bestätigte Datei wurde unter einem anderen Namen im Inbox-Ordner gefunden."],
  missing: ["Nicht gefunden"],
  access_denied: ["Kein Lesezugriff", "Prüfe unter Verbindungen den Dienstzugang und die Leserechte."],
  disconnected: ["Verbindung inaktiv", "Prüfe den Dienstzugang unter Verbindungen."],
  unavailable: ["Prüfung ausstehend", "Der Dienst antwortet gerade nicht oder liefert keinen auswertbaren Status. Die Inbox prüft erneut."],
  conflict: ["Kopie nicht eindeutig", "Vergleiche die sichtbare Datei in Nextcloud mit dem Inbox-Original."],
};

const deliveryProblems = {
  storage_limit: ["Speicherlimit erreicht", "Prüfe den freien Nextcloud-Speicher und das Upload-Limit. Die Inbox versucht die Übertragung erneut."],
  access_denied: ["Zugriff verweigert", "Prüfe den Dienstzugang und die Freigabe unter Verbindungen."],
  folder_unavailable: ["Zielordner fehlt", "Prüfe die Freigabe des Inbox-Ordners in Nextcloud."],
  content_mismatch: ["Kopie weicht ab", "Vergleiche die Datei in Nextcloud mit dem Inbox-Original."],
  source_unavailable: ["Original nicht lesbar", "Prüfe den Zugriff der Inbox auf den lokalen Dateispeicher."],
  unavailable: ["Dienst nicht erreichbar", "Die Inbox versucht es erneut. Prüfe die Verbindung, falls der Status bestehen bleibt."],
  task_unknown: ["Importstatus unklar", "Prüfe die Aufgabe in Paperless. Die Inbox fragt ihren Status weiter ab."],
  verification_unavailable: ["Originalprüfung ausstehend", "Der Import wurde gemeldet. Die Inbox prüft erneut, ob das Original in Paperless lesbar ist."],
  original_mismatch: ["Archivoriginal weicht ab", "Vergleiche das Paperless-Dokument mit dem Inbox-Original."],
  upload_rejected: ["Datei von Paperless abgelehnt", "Prüfe das Dateiformat, die Upload-Grenze und den Dienstzugang in Paperless."],
  import_failed: ["Import fehlgeschlagen", "Öffne die Aufgaben in Paperless und prüfe die Meldung zum Import."],
  submission_uncertain: ["Übergabe unbestätigt", "Prüfe zuerst in Paperless, ob die Datei bereits angekommen ist."],
};

function providerLines(item) {
  const providers = [["nextcloud", "Nextcloud", "verified"], ["paperless", "Paperless", "archived"]];
  return providers.flatMap(([key, name, confirmed]) => {
    const delivery = item.receipt?.[key];
    if (!delivery) return [];
    const readback = delivery.state === confirmed ? item.provider_status?.checks?.[key] : null;
    const reason = item.provider_status?.reasons?.[key];
    const problem = Object.hasOwn(deliveryProblems, reason) ? deliveryProblems[reason] : null;
    const current = readback?.state;
    const phase = current && current !== "pending" && current !== "current" ? current : delivery.state;
    let [label, action] = problem || providerLabels[phase] || providerLabels.unavailable;
    if (phase === "not_scheduled") {
      if (key === "paperless") {
        const automatic = state.capabilities?.paperless_policy?.mode === "automatic";
        label = automatic ? "Kein Archivauftrag vorhanden" : "Manuelle Archivierung";
        action = automatic
          ? "Für diese Datei ist kein automatischer Auftrag gespeichert. Der Grund wurde nicht protokolliert. Wenn die Datei noch nicht in Paperless liegt, kannst du sie hier archivieren."
          : "Wenn die Datei ins Archiv soll, starte den Import über „In Paperless archivieren“.";
      } else {
        label = "Kein Kopierauftrag vorhanden";
        action = "Für diese Datei wurde keine Übertragung nach Nextcloud erfasst.";
      }
    } else if (phase === "changed") {
      label = key === "nextcloud" ? "Andere Version" : "Titel oder Tags geändert";
      action = key === "nextcloud"
        ? "Vergleiche die aktuelle Nextcloud-Version mit dem gespeicherten Original."
        : "Die aktuellen Angaben stehen im Dateidetail.";
    } else if (phase === "missing") {
      action = key === "nextcloud"
        ? "Prüfe, ob die bestätigte Kopie aus dem Inbox-Ordner verschoben oder gelöscht wurde."
        : "Prüfe in Paperless, ob das Dokument noch vorhanden ist und das Dienstkonto es sehen darf.";
    }
    const error = ["failed", "missing", "access_denied", "disconnected", "conflict"].includes(phase) ||
      ["access_denied", "folder_unavailable", "storage_limit", "content_mismatch", "source_unavailable", "original_mismatch"].includes(reason);
    const tone = error ? "attention" : problem || (key === "nextcloud" && phase === "changed") ||
      ["not_scheduled", "review", "unavailable"].includes(phase) ? "warning" :
      ["changed", "moved", "submitting", "queued", "pending"].includes(phase) ? "working" : "";
    return [{name, label, action, tone, readback, delivery, key}];
  });
}

function makeReceiptStamp(stamp, item, steps, providers) {
  const inspect = item.status === "needs_review";
  const failed = item.status === "failed" || providers.some(line => line.tone === "attention");
  const warning = providers.some(line => line.tone === "warning") || steps.some(check => check.phase === "no");
  const finished = steps.length > 1 && steps.every(check => check.phase === "yes");
  const visible = inspect || failed || steps.length > 1;
  stamp.parentElement.hidden = !visible;
  const key = JSON.stringify([item.id, inspect, failed, warning, steps]);
  if (stamp.dataset.key === key) return;
  stamp.dataset.key = key;
  stamp.replaceChildren();
  if (!visible) return;
  const red = inspect || failed;
  stamp.classList.toggle("halt", red);
  stamp.classList.toggle("warn", !red && warning);
  stamp.classList.toggle("gut", !red && !warning && finished);
  stamp.append(node("strong", "", inspect ? "Prüfen" : failed ? "Nicht abgelegt" :
    warning ? "Ablage prüfen" : finished ? "Erfolgreich abgelegt" : "In Bearbeitung"));
  if (!red && !warning && finished) {
    const dates = steps.map(check => Date.parse(check.at || ""));
    const last = Math.max(...dates);
    stamp.append(node("span", "receipt-date", Number.isFinite(last) ? dateTime.format(new Date(last)) : "Uhrzeit nicht erfasst"));
  } else if (steps.length) {
    const checks = node("ul");
    for (const check of steps) {
      const li = node("li");
      const picture = icon(check.phase === "yes" ? "check" : check.phase === "no" ? "warning" : "clock");
      picture.classList.add("box");
      li.append(picture, node("span", "", check.name),
        node("span", "aus", check.phase === "yes" ? ": bestätigt" : check.phase === "no" ? ": nicht bestätigt" : ": ausstehend"));
      checks.append(li);
    }
    stamp.append(checks);
  }
}

function displayReceipt(item) {
  const steps = receiptSteps(item);
  const providers = providerLines(item);
  makeReceiptStamp(byId("detail-stamp"), item, steps, providers);
  makeReceiptStamp(byId("overlay-stamp"), item, steps, providers);
  const inbox = steps[0];
  const entries = [];
  if (inbox) {
    const entry = node("li", "provider-receipt confirmed");
    entry.append(node("strong", "", "Inbox · Original gespeichert"));
    if (inbox.at) entry.append(node("small", "", connectionDate(inbox.at)));
    entries.push(entry);
  }
  const alerts = providers.filter(line => ["attention", "warning"].includes(line.tone)).map(line => {
    const alert = node("li", "delivery-alert " + line.tone);
    const message = node("div", "");
    message.append(node("strong", "", line.name + " · " + line.label));
    if (line.action) message.append(node("p", "", line.action));
    alert.append(icon(line.tone === "attention" ? "cross" : "question"), message);
    return alert;
  });
  if (["needs_review", "failed"].includes(item.status)) {
    const alert = node("li", "delivery-alert " + (item.status === "failed" ? "attention" : "warning"));
    const message = node("div", "", item.reason_codes?.map(reason => reasons[reason]).find(Boolean) || statuses[item.status].label);
    alert.append(icon(statuses[item.status].icon), message);
    alerts.push(alert);
  }
  byId("delivery-alerts").replaceChildren(...alerts);
  byId("delivery-alerts").hidden = !alerts.length;
  for (const line of providers) {
    const entry = node("li", "provider-receipt " + line.tone);
    entry.append(node("strong", "", line.name + " · " + line.label));
    if (line.action) entry.append(node("p", "", line.action));
    if (line.key === "nextcloud" && line.readback?.last_seen?.renamed) {
      entry.append(node("p", "", "Zuletzt gesehen als " + line.readback.last_seen.name));
    }
    if (line.delivery.at) entry.append(node("small", "", "Ablage bestätigt " + connectionDate(line.delivery.at)));
    if (line.readback?.at) entry.append(node("small", "", "Zuletzt geprüft " + connectionDate(line.readback.at)));
    entries.push(entry);
  }
  byId("receipt-times").replaceChildren(...entries);
}

let receiptRequest;
async function refreshReceipt(item) {
  if (!item || receiptRequest?.id === item.id) return;
  const current = {id: item.id};
  receiptRequest = current;
  try {
    const {receipt, provider_status} = await request(itemPath(item.id, "/receipt"), {signal: AbortSignal.timeout(5000)});
    if (!receipt || state.selected?.id !== item.id || receiptRequest !== current) return;
    state.selected.receipt = receipt;
    if (provider_status) state.selected.provider_status = provider_status;
    displayReceipt(state.selected);
    renderProviderMetadata(state.selected);
  } catch {
    // Keep the last evidence. The file and its preview remain available.
  } finally {
    if (receiptRequest === current) receiptRequest = null;
  }
}

async function loadPaperlessSummary(selection) {
  if (selection.summaryFetched) return;
  selection.summaryFetched = true;
  try {
    const {summary} = await request(itemPath(selection.id, "/paperless/summary"), {signal: AbortSignal.timeout(10000)});
    if (!summary || archiveSelection !== selection || state.selected?.id !== selection.id) return;
    selection.summary = summary;
    renderProviderMetadata(state.selected);
  } catch {
    // Metadata is optional and never affects the archive receipt.
  }
}

function renderProviderMetadata(item) {
  const check = item.provider_status?.checks?.paperless;
  const cached = check?.last_seen;
  const fallback = archiveSelection?.id === item.id ? archiveSelection.summary : null;
  const summary = cached?.title !== undefined ? cached : fallback;
  const title = summary?.title || "";
  byId("detail-filename").textContent = title || item.filename;
  const suffix = /\.([a-z\d]{1,12})$/i.exec(item.filename)?.[1].toUpperCase();
  const family = (families[item.family] || families.unknown)[0];
  byId("detail-meta").textContent = (title ? item.filename + " · " : "") + (suffix || family) + " · " + sizeLabel(item.size_bytes);
  const tags = byId("paperless-tags");
  tags.replaceChildren(...(summary?.tags || []).map(tag => node("li", "tag", tag)));
  tags.hidden = !tags.childElementCount;
  const note = byId("paperless-tags-note");
  note.textContent = summary?.tags_unavailable ? "Paperless-Tags konnten nur teilweise geprüft werden." : "";
  note.hidden = !summary?.tags_unavailable;
}

let nextcloudSelection = null;

function renderNextcloudStatus(item) {
  const status = byId("nextcloud-status");
  status.hidden = Boolean(item.provider_status) || state.capabilities?.connectors?.nextcloud !== "configured";
  if (status.hidden || nextcloudSelection?.id === item.id) return;
  nextcloudSelection = {id: item.id};
  status.textContent = "Nextcloud-Status wird geladen …";
  void refreshNextcloudStatus(nextcloudSelection);
}

async function refreshNextcloudStatus(selection) {
  const status = byId("nextcloud-status");
  const labels = {
    verified: "In Nextcloud gespeichert und geprüft.",
    pending: "Übertragung nach Nextcloud ausstehend.",
    review: "Nextcloud-Kopie bitte prüfen."
  };
  try {
    const {transfer} = await request(itemPath(selection.id, "/nextcloud"));
    if (nextcloudSelection !== selection) return;
    const receipt = state.selected?.receipt;
    if (transfer?.state !== receipt?.nextcloud?.state) void refreshReceipt(state.selected);
    const failureLabels = {
      storage_limit: "Nextcloud hat den Upload abgelehnt. Prüfe den freien Speicher und das Upload-Limit.",
      access_denied: "Nextcloud verweigert den Zugriff. Prüfe den Dienstzugang und die Ordnerfreigabe.",
      folder_unavailable: "Der Nextcloud-Ordner ist nicht erreichbar. Prüfe die Freigabe und das Ziel.",
      content_mismatch: "Die Nextcloud-Kopie weicht vom Original ab. Prüfe beide Dateien.",
      source_unavailable: "Das Original konnte für die Nextcloud-Kopie nicht gelesen werden.",
      unavailable: "Nextcloud ist gerade nicht erreichbar. Die Inbox versucht es erneut."
    };
    status.textContent = transfer
      ? (Object.hasOwn(failureLabels, transfer.reason) ? failureLabels[transfer.reason] : labels[transfer.state]) || labels.review
      : "Für diese Datei ist keine Nextcloud-Übertragung vorgemerkt.";
    if (transfer?.state === "pending") {
      setTimeout(() => {
        if (nextcloudSelection === selection) void refreshNextcloudStatus(selection);
      }, 3000);
    }
  } catch {
    if (nextcloudSelection === selection) status.textContent = "Nextcloud-Status konnte nicht geladen werden.";
  }
}

let archiveSelection = null;

const archiveLabels = {
  submitting: "Übergabe läuft …",
  queued: "Paperless verarbeitet die Kopie.",
  archived: "In Paperless archiviert. Original geprüft.",
  failed: "Paperless konnte die Kopie nicht importieren. Prüfe die Aufgaben in Paperless.",
  review: "Der Importstatus ist unklar. Prüfe in Paperless, ob das Dokument bereits vorhanden ist."
};

function renderArchiveAction(item) {
  const panel = byId("paperless-action");
  panel.hidden = state.capabilities?.connectors?.paperless !== "configured";
  if (panel.hidden) return;
  if (archiveSelection?.id !== item.id) {
    clearTimeout(archiveSelection?.timer);
    archiveSelection = {id: item.id, busy: false, result: null, error: false};
    void loadArchive("GET");
    return;
  }
  const current = archiveSelection;
  const job = current.result?.job;
  panel.hidden = !current.error && (job?.state === "archived" || Boolean(current.result && !current.result.available && !job));
  byId("paperless-copy").hidden = !current.result?.available || !!job || current.result?.automatic === true;
  byId("paperless-copy").disabled = current.busy;
  byId("paperless-refresh").hidden = !current.error && !["queued", "submitting", "failed", "review"].includes(job?.state);
  byId("paperless-refresh").disabled = current.busy;
  byId("paperless-status").textContent = current.busy && !job
    ? "Paperless-Status wird geladen …"
    : current.error ? "Paperless-Status konnte nicht geladen werden."
    : job ? archiveLabels[job.state] || "Bitte den Import in Paperless prüfen."
    : current.result?.automatic ? "Wartet auf automatische Archivierung."
    : current.result?.available ? "" : "Für diese Datei ist kein Paperless-Import verfügbar.";
}

async function loadArchive(method) {
  const current = archiveSelection;
  if (!current || current.busy || state.selected?.id !== current.id) return;
  current.busy = true;
  current.error = false;
  renderArchiveAction(state.selected);
  try {
    const previous = current.result?.job?.state;
    current.result = await request(itemPath(current.id, "/paperless"), {method});
    if (archiveSelection === current && previous !== "archived" && current.result?.job?.state === "archived"
        && /\.(doc|xls|ppt|tiff?)$/i.test(state.selected?.filename || "")) void loadPreview();
  } catch {
    current.error = true;
  } finally {
    current.busy = false;
    if (archiveSelection === current && state.selected?.id === current.id) {
      renderArchiveAction(state.selected);
      if (current.result?.job?.state !== state.selected.receipt?.paperless?.state) void refreshReceipt(state.selected);
      if (current.result?.job?.state === "archived" && !state.selected.provider_status?.checks?.paperless) {
        void loadPaperlessSummary(current);
      }
      const phase = current.result?.job?.state;
      if (!current.error && (["queued", "submitting"].includes(phase) || (current.result?.automatic && !phase))) {
        clearTimeout(current.timer);
        current.timer = setTimeout(() => { if (archiveSelection === current) void loadArchive("GET"); }, 3500);
      }
    }
  }
}

function updateDetail(item) {
  const oldItem = state.selected;
  if (oldItem?.id === item.id) {
    item.receipt ??= oldItem.receipt;
    item.provider_status ??= oldItem.provider_status;
  }
  state.selected = item;
  if (oldItem?.id !== item.id) {
    byId("processing-heading").parentElement.open = false;
    byId("paperless-tags").replaceChildren();
    byId("paperless-tags").hidden = true;
    byId("paperless-tags-note").hidden = true;
    if (!item.receipt) void refreshReceipt(item);
  }
  displayReceipt(item);
  renderProviderMetadata(item);
  const family = (families[item.family] || families.unknown)[0];
  const values = [
    ["Format", family],
    ["Größe", sizeLabel(item.size_bytes)],
    ["Erhalten", dateTime.format(new Date(item.created_at))],
    ["Status", (statuses[item.status] || statuses.stored).label]
  ];
  if (item.relative_path) values.push(["Ordnerpfad", item.relative_path]);
  const intake = item.intake;
  if (intake?.link) values.push(["Zugehöriger Link", intake.link, "intake-link"]);
  if (intake?.note) values.push(["Begleitnotiz", intake.note, "intake-value"]);
  if (intake?.tags?.length) values.push(["Freie Tags", intake.tags.join(", ")]);
  if (intake?.paperless_tags?.length) values.push(["Ausgewählte Paperless-Tags", intake.paperless_tags.map(tag => tag.name).join(", ")]);
  for (const reason of item.reason_codes || []) {
    if (Object.hasOwn(reasons, reason)) values.push(["Verarbeitung", reasons[reason]]);
  }
  values.push(["SHA-256", item.sha256, "digest"]);
  byId("detail-values").replaceChildren(...entriesFor(values));
  renderDetailActions();
  renderArchiveAction(item);
  renderNextcloudStatus(item);
  if (oldItem?.id !== item.id || oldItem.status !== item.status || oldItem.text_available !== item.text_available) {
    void loadPreview();
  }
}

function selectItem(item, tab = "preview", source = null) {
  state.selectionSource = source ? {id: item.id, action: source.dataset.action} : null;
  byId("inspector-empty").hidden = true;
  byId("inspector-content").hidden = false;
  report(byId("detail-feedback"), "");
  updateDetail(item);
  selectTab(tab);
  updateSelectionMark();
  if (source) {
    document.body.classList.toggle("detail-open", mobile.matches);
    byId("detail-filename").focus();
  }
}

function closeDetail(restoreFocus = false) {
  state.previewRequest?.abort();
  if (byId("preview-overlay").open) byId("preview-overlay").close();
  byId("preview-overlay-title").textContent = "";
  clearTimeout(archiveSelection?.timer);
  state.selected = null;
  archiveSelection = null;
  nextcloudSelection = null;
  byId("nextcloud-status").textContent = "";
  byId("paperless-status").textContent = "";
  showPreview("", "");
  byId("detail-filename").textContent = "";
  byId("detail-meta").textContent = "";
  byId("paperless-tags").replaceChildren();
  byId("paperless-tags").hidden = true;
  byId("paperless-tags-note").hidden = true;
  byId("receipt-times").replaceChildren();
  byId("delivery-alerts").replaceChildren();
  byId("delivery-alerts").hidden = true;
  byId("processing-heading").parentElement.open = false;
  for (const id of ["detail-stamp", "overlay-stamp"]) {
    const stamp = byId(id);
    stamp.replaceChildren();
    delete stamp.dataset.key;
    stamp.parentElement.hidden = true;
  }
  byId("detail-values").replaceChildren();
  report(byId("detail-feedback"), "");
  byId("inspector-empty").hidden = false;
  byId("inspector-content").hidden = true;
  document.body.classList.remove("detail-open");
  updateSelectionMark();
  if (restoreFocus && state.selectionSource) {
    (rowAction(state.selectionSource.id, state.selectionSource.action) || byId("main-heading")).focus();
  }
  state.selectionSource = null;
}

let renderedPreview = null;
let disposeSmallPreview = null;
let disposeLargePreview = null;
let overlayFocus = null;
let previewDisplayMessage = "";

function showPreview(message, reason, retry = false) {
  disposeSmallPreview?.();
  disposeSmallPreview = null;
  renderedPreview = null;
  byId("preview-content").replaceChildren();
  byId("preview-content").hidden = true;
  byId("preview-text-label").hidden = true;
  previewDisplayMessage = [message, reason].filter(Boolean).join(" ");
  renderOverlayPreview();
  byId("preview-text").hidden = true;
  byId("preview-text").textContent = "";
  byId("preview-limit").hidden = true;
  byId("preview-empty").hidden = false;
  byId("preview-message").textContent = message;
  byId("preview-reason").textContent = reason;
  byId("preview-reason").hidden = !reason;
  byId("preview-retry").hidden = !retry;
}

function renderOverlayPreview() {
  if (!byId("preview-overlay").open) return;
  disposeLargePreview?.();
  disposeLargePreview = null;
  const box = byId("preview-overlay-content");
  if (renderedPreview) disposeLargePreview = renderedPreview.module.mountPreview(box, renderedPreview.model, {expanded: true});
  else box.replaceChildren(node("p", "preview-caption", previewDisplayMessage || "Vorschau wird geladen …"));
}

function openPreviewOverlay() {
  if (!state.selected || byId("preview-overlay").open) return;
  overlayFocus = document.activeElement;
  byId("preview-overlay-title").textContent = state.selected.filename;
  byId("preview-overlay").showModal();
  renderOverlayPreview();
}

function presentPreview(model, module) {
  byId("preview-empty").hidden = true;
  renderedPreview = {model, module};
  if (model.kind === "text") {
    byId("preview-text").textContent = model.text;
    byId("preview-text").hidden = false;
    byId("preview-text-label").textContent = model.label || "";
    byId("preview-text-label").hidden = !model.label;
    byId("preview-limit").hidden = !model.truncated;
  } else {
    const box = byId("preview-content");
    box.hidden = false;
    disposeSmallPreview = module.mountPreview(box, model);
  }
  renderOverlayPreview();
}

async function loadPreview() {
  const item = state.selected;
  if (!item || !token) return;
  state.previewRequest?.abort();
  const controller = new AbortController();
  state.previewRequest = controller;
  showPreview("Vorschau wird geladen …", "");
  try {
    const module = await previewModule;
    if (controller.signal.aborted) return;
    const format = module.formatOf(item.filename);
    if (format && item.family !== "dangerous" && !(item.reason_codes || []).includes("type_mismatch")) {
      const read = (source, maxBytes) => request(
        itemPath(item.id, source === "archive" ? "/paperless/preview" : "/download"),
        {format: "blob", signal: controller.signal, maxBytes,
          ...(source === "text" ? {range: "bytes=0-" + (maxBytes - 1)} : {})},
      );
      try {
        const model = await module.preparePreview(item, format, read, controller.signal);
        if (!controller.signal.aborted) presentPreview(model, module);
      } catch (error) {
        if (controller.signal.aborted) return;
        const note = format.kind === "archive" ? "Für dieses Format erscheint die Vorschau, sobald Paperless ein geprüftes Archiv-PDF bereitstellt."
          : error.message === "preview_limit" ? "Die Datei überschreitet das Vorschaulimit. Das Original ist verfügbar."
          : error.message === "password_pdf" ? "Dieses PDF ist passwortgeschützt."
          : error.message === "geometry_external" ? "Diese glTF-Datei verweist auf externe Ressourcen. Für die Vorschau als GLB exportieren."
          : "Die Datei konnte nicht als " + format.suffix.toUpperCase().slice(1) + " dargestellt werden.";
        showPreview("Keine Vorschau verfügbar", note, format.kind !== "archive");
      }
      return;
    }
    const preview = await request(itemPath(item.id, "/preview"), {signal: controller.signal});
    if (controller.signal.aborted) return;
    if (preview.kind === "text") presentPreview(preview, module);
    else {
      const fallback = item.status === "processing" ? "Die lokale Analyse läuft." : "Das Original ist weiterhin verfügbar.";
      const reason = Object.hasOwn(reasons, preview.reason) ? reasons[preview.reason] : fallback;
      showPreview("Keine Vorschau verfügbar", reason);
    }
  } catch {
    if (controller.signal.aborted || !token) return;
    showPreview("Vorschau konnte nicht geladen werden", "", true);
  }
}

async function downloadOriginal() {
  const item = state.selected;
  if (!item || state.downloads.has(item.id)) return;
  state.downloads.add(item.id);
  report(byId("detail-feedback"), "");
  renderDetailActions();
  try {
    const blob = await request(itemPath(item.id, "/download"), {format: "blob"});
    if (!token) return;
    const url = URL.createObjectURL(blob);
    try {
      const link = node("a");
      link.href = url;
      link.download = item.filename.replace(/[<>:"/\\|?*]/g, "_");
      document.body.append(link);
      link.click();
      link.remove();
    } finally {
      const timer = setTimeout(() => {
        state.downloadUrls.delete(url);
        URL.revokeObjectURL(url);
      }, 30_000);
      state.downloadUrls.set(url, timer);
    }
  } catch {
    if (token && state.selected?.id === item.id) {
      report(byId("detail-feedback"), "Download fehlgeschlagen. Versuche es erneut.", true);
    }
  } finally {
    state.downloads.delete(item.id);
    renderDetailActions();
  }
}

async function analyseItem() {
  const item = state.selected;
  if (!item || !canUse("analyse") || state.analyses.has(item.id)) return;
  state.analyses.add(item.id);
  renderDetailActions();
  report(byId("detail-feedback"), "");
  try {
    const result = await request(itemPath(item.id, "/analyse"), {method: "POST"});
    if (token && state.selected?.id === item.id) updateDetail(result.item);
  } catch {
    if (token && state.selected?.id === item.id) {
      report(byId("detail-feedback"), "Analyse konnte nicht gestartet werden. Versuche es erneut.", true);
    }
  } finally {
    state.analyses.delete(item.id);
    renderDetailActions();
    refreshSoon();
  }
}

let refreshTimer;
function refreshSoon() {
  if (!token) return;
  clearTimeout(refreshTimer);
  refreshTimer = setTimeout(() => {
    void loadItems();
    void loadCounts();
  }, 120);
}

let externalIntakeTimer;
let externalIntakePending = false;
let lastObservedIntakeTotal;

async function refreshVisibleProviderStatus(view, current) {
  const ids = [...new Set([...visibleItems().map(item => item.id), state.selected?.id].filter(Boolean))];
  let listChanged = false;
  for (let start = 0; start < ids.length; start += 100) {
    const query = new URLSearchParams({ids: ids.slice(start, start + 100).join(",")});
    const {receipts, statuses: result} = await request("provider-status?" + query, {signal: AbortSignal.timeout(5000)});
    if (!token || document.hidden || view !== state.view || current !== state.listRequest || state.busy) break;
    const items = new Set([...state.items, state.selected].filter(Boolean));
    for (const item of items) {
      const receipt = receipts?.[item.id];
      const status = result?.[item.id];
      if (!receipt || !status) continue;
      receipt.nextcloud ??= item.receipt?.nextcloud;
      receipt.paperless ??= item.receipt?.paperless;
      if (JSON.stringify([item.receipt, item.provider_status]) === JSON.stringify([receipt, status])) continue;
      item.receipt = receipt;
      item.provider_status = status;
      if (item === state.selected) {
        displayReceipt(item);
        renderProviderMetadata(item);
      }
      listChanged = true;
    }
  }
  if (listChanged && view === state.view && current === state.listRequest && !state.busy) renderList();
}

function scheduleExternalIntake(delay = 7000) {
  clearTimeout(externalIntakeTimer);
  if (!token || document.hidden) return;
  externalIntakeTimer = setTimeout(async () => {
    if (!token || document.hidden) return;
    if (!externalIntakePending && !state.busy) {
      const view = state.view;
      const query = state.query;
      const current = state.listRequest;
      externalIntakePending = true;
      try {
        const payload = await request(listPath("", "", 1), {signal: AbortSignal.timeout(5000)});
        if (token && !document.hidden && payload.total !== lastObservedIntakeTotal
            && view === state.view && query === state.query && current === state.listRequest && !state.busy) {
          if (!isLibrary() || await loadItems({preservePages: true})) {
            lastObservedIntakeTotal = payload.total;
            await loadCounts();
          }
        } else if (token && isLibrary() && view === state.view && query === state.query
                   && current === state.listRequest && !state.busy) {
          await refreshVisibleProviderStatus(view, current);
        }
      } catch {
        // A background check should leave the visible files available.
      } finally {
        externalIntakePending = false;
      }
    }
    scheduleExternalIntake();
  }, delay);
}

let processingTimer;
function scheduleProcessingCheck() {
  clearTimeout(processingTimer);
  const selected = state.selected;
  if (selected?.status !== "processing" && !state.items.some((item) => item.status === "processing")) return;
  processingTimer = setTimeout(async () => {
    if (!token) return;
    if (state.selected?.status === "processing") {
      const id = state.selected.id;
      try {
        const result = await request(itemPath(id));
        if (token && state.selected?.id === id) updateDetail(result.item);
      } catch {
        // The list and its retry action cover service availability.
      }
    }
    await loadItems();
  }, 1000);
}

const transfers = new Set();
const completedTransfers = new Set();
let activeTransfers = 0;
let readingDrop = false;
let fileDragDepth = 0;
let activeCleanups = 0;

function discardSource(transfer) {
  const source = transfer.source;
  transfer.source = null;
  if (source) void source.then(id => id && window.inboxDesktop.discardDrop(id)).catch(() => {});
}

function clearTransfers() {
  for (const transfer of [...transfers, ...completedTransfers]) {
    const xhr = transfer.xhr;
    transfer.xhr = null;
    xhr?.abort();
    discardSource(transfer);
    clearTimeout(transfer.deliveryTimer);
    transfer.deliveryController?.abort();
  }
  transfers.clear();
  completedTransfers.clear();
  activeTransfers = 0;
  byId("transfer-list").replaceChildren();
  byId("completed-transfer-list").replaceChildren();
  renderUploadSummary();
  byId("file-picker").value = "";
  byId("folder-picker").value = "";
}

function renderUploadSummary() {
  const active = [...transfers].filter(transfer => ["queued", "sending", "awaiting-nextcloud", "checking-nextcloud", "recycling"].includes(transfer.state)).length;
  const needsAttention = transfers.size - active;
  const completed = completedTransfers.size;
  const summary = [active && active + " in Arbeit", completed && completed + " gespeichert",
    needsAttention && needsAttention + " mit Hinweis"].filter(Boolean).join(" · ");
  const display = byId("transfer-summary");
  if (display.textContent !== summary) display.textContent = summary;
  byId("transfer-section").hidden = !summary;
  const history = byId("completed-transfers");
  history.hidden = completed === 0;
  if (!completed) history.open = false;
}

function renderTransfer(transfer) {
  const {row, label, progress, cancel, retry} = transfer;
  const retryable = ["failed", "cancelled"].includes(transfer.state);
  const stopped = retryable || ["retained", "complete"].includes(transfer.state);
  const cleanup = ["awaiting-nextcloud", "checking-nextcloud"].includes(transfer.state);
  row.classList.toggle("is-failed", transfer.state === "failed");
  label.textContent = transfer.message;
  progress.hidden = stopped;
  if (transfer.percent === null) progress.removeAttribute("value");
  else progress.value = transfer.percent;
  retry.hidden = !retryable;
  retry.disabled = !token;
  const title = stopped ? "Übertragung ausblenden"
    : cleanup ? "Lokale Datei behalten"
      : transfer.state === "recycling" ? "Papierkorb wird geprüft" : "Übertragung abbrechen";
  cancel.setAttribute("aria-label", title + " für " + transfer.file.name);
  cancel.title = title;
  cancel.disabled = transfer.state === "recycling";
  renderUploadSummary();
}

function addTransfer(file, relative, fromDrop, metadata) {
  const row = node("li", "transfer");
  const body = node("div");
  const line = node("div", "transfer-line");
  const name = node("bdi", "transfer-name", file.name);
  name.title = file.name;
  const label = node("span", "transfer-status");
  const progress = node("progress");
  progress.max = 100;
  progress.setAttribute("aria-label", "Übertragung für " + file.name);
  line.append(name, label);
  const route = node("p", "transfer-route");
  route.hidden = true;
  body.append(line, progress, route);
  const actions = node("div", "transfer-actions");
  const cancel = button("icon-button", "Übertragung abbrechen", "close");
  const retry = button("outline", "Wiederholen");
  actions.append(retry, cancel);
  row.append(icon("archive", "transfer-icon"), body, actions);
  let source = null;
  if (fromDrop && window.inboxDesktop && state.capabilities?.connectors?.nextcloud === "configured") {
    try {
      const grant = window.inboxDesktop.rememberDrop(file);
      if (grant) source = Promise.resolve(grant).catch(() => null);
    } catch { /* no native source */ }
  }
  const transfer = {file, relative, metadata, row, label, progress, cancel, retry, route, xhr: null, source};
  cancel.addEventListener("click", () => {
    if (transfer.xhr) transfer.xhr.abort();
    else removeTransfer(transfer);
  });
  retry.addEventListener("click", () => {
    queueTransfer(transfer);
    cancel.focus();
    pumpTransfers();
  });
  byId("transfer-list").append(row);
  byId("transfer-section").hidden = false;
  transfers.add(transfer);
  queueTransfer(transfer);
}

function queueTransfer(transfer) {
  transfer.state = "queued";
  transfer.percent = 0;
  transfer.message = "Wartet";
  if (state.capabilities?.upload_limit_bytes < transfer.file.size) {
    transfer.state = "failed";
    transfer.message = "Datei überschreitet das Größenlimit.";
  }
  renderTransfer(transfer);
}

function removeTransfer(transfer) {
  discardSource(transfer);
  const restoreFocus = transfer.row.contains(document.activeElement);
  transfer.row.remove();
  transfers.delete(transfer);
  completedTransfers.delete(transfer);
  clearTimeout(transfer.deliveryTimer);
  transfer.deliveryController?.abort();
  renderUploadSummary();
  if (restoreFocus) {
    const fallback = state.view === "inbox" && token ? byId("add-files") : byId("main-heading");
    (byId("transfer-list").querySelector("button:not([hidden])") || fallback).focus();
  }
}

function finishTransferRow(transfer, message, itemId) {
  const restoreFocus = transfer.row.contains(document.activeElement);
  discardSource(transfer);
  transfers.delete(transfer);
  transfer.state = "complete";
  transfer.percent = 100;
  transfer.message = message;
  completedTransfers.add(transfer);
  byId("completed-transfer-list").append(transfer.row);
  renderTransfer(transfer);
  if (restoreFocus) byId("completed-transfers-toggle").focus();
  if (completedTransfers.size > 12) removeTransfer(completedTransfers.values().next().value);
  if (itemId) void watchDelivery(transfer, itemId);
}

async function watchDelivery(transfer, itemId) {
  const cfg = state.capabilities;
  const cloud = cfg?.connectors?.nextcloud === "configured";
  const archive = cfg?.connectors?.paperless === "configured" && cfg.paperless_policy?.mode === "automatic";
  if (!cloud && !archive) return;
  const controller = new AbortController();
  transfer.deliveryController = controller;
  const labels = {};
  let cloudPending = cloud, archivePending = archive;
  const end = Date.now() + 5 * 60 * 1000;
  async function step() {
    if (!completedTransfers.has(transfer) || controller.signal.aborted || !token) return;
    const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(7000)]);
    const jobs = [];
    if (cloudPending) jobs.push((async () => {
      try {
        const {transfer: copy} = await request(itemPath(itemId, "/nextcloud"), {signal});
        labels.cloud = copy?.state === "verified" ? "Nextcloud geprüft"
          : copy?.state === "review" ? "Nextcloud prüfen"
          : copy?.state === "pending" ? "Nextcloud ausstehend" : "";
        cloudPending = copy?.state === "pending";
      } catch {
        labels.cloud = "Nextcloud-Status ausstehend";
      }
    })());
    if (archivePending) jobs.push((async () => {
      try {
        const {job, automatic} = await request(itemPath(itemId, "/paperless"), {signal});
        labels.archive = job ? "Paperless: " + (archiveLabels[job.state] || "Status prüfen")
          : automatic ? "Paperless ausstehend" : "";
        archivePending = job ? ["queued", "submitting"].includes(job.state) : automatic === true;
      } catch {
        labels.archive = "Paperless-Status ausstehend";
      }
    })());
    await Promise.all(jobs);
    if (!completedTransfers.has(transfer) || controller.signal.aborted) return;
    const message = Object.values(labels).filter(Boolean).join(" · ");
    transfer.route.hidden = !message;
    transfer.route.textContent = message;
    if ((cloudPending || archivePending) && Date.now() < end) {
      transfer.deliveryTimer = setTimeout(() => void step(), 4000);
    }
  }
  await step();
}

function startTransfer(transfer) {
  const params = new URLSearchParams({filename: transfer.file.name});
  if (transfer.relative) params.set("relative_path", transfer.relative);
  const xhr = new XMLHttpRequest();
  transfer.xhr = xhr;
  transfer.state = "sending";
  transfer.message = "Wird übertragen · 0 %";
  activeTransfers++;
  renderTransfer(transfer);
  const finish = (result, message, itemId) => {
    if (transfer.xhr !== xhr || !token) return;
    transfer.xhr = null;
    activeTransfers--;
    if (result === "stored") {
      if (itemId && transfer.source) {
        transfer.itemId = itemId;
        transfer.state = "awaiting-nextcloud";
        transfer.percent = null;
        transfer.message = "Gespeichert · wartet auf Nextcloud";
        renderTransfer(transfer);
        pumpCleanups();
      } else {
        finishTransferRow(transfer, message, itemId);
        report(byId("feedback"), message);
      }
    } else {
      transfer.state = result;
      transfer.message = message;
      renderTransfer(transfer);
      report(byId("feedback"), message, result === "failed");
    }
    refreshSoon();
    pumpTransfers();
  };
  xhr.upload.addEventListener("progress", (event) => {
    if (transfer.xhr !== xhr || !token) return;
    transfer.percent = event.lengthComputable && event.total > 0
      ? Math.min(100, Math.floor(event.loaded / event.total * 100))
      : null;
    transfer.message = transfer.percent === null ? "Wird übertragen" : "Wird übertragen · " + transfer.percent + " %";
    renderTransfer(transfer);
  });
  xhr.upload.addEventListener("load", () => {
    if (transfer.xhr !== xhr || !token) return;
    transfer.percent = 100;
    transfer.message = "Wird gespeichert";
    renderTransfer(transfer);
  });
  xhr.addEventListener("load", () => {
    if (transfer.xhr !== xhr || !token) return;
    if (xhr.status === 401) {
      loseSession();
      return;
    }
    if (xhr.status >= 200 && xhr.status < 300 && xhr.response?.item) {
      const {item, duplicate, intake_saved} = xhr.response;
      if (intake_saved === false) {
        finish("failed", "Diese Datei ist bereits gespeichert. Abweichende Angaben wurden nicht übernommen.");
        return;
      }
      finish("stored", duplicate ? "Diese Datei ist bereits gespeichert." : "Original gespeichert.",
        /^[a-f0-9]{32}$/.test(item.id) ? item.id : null);
    } else {
      const message = xhr.status === 413 ? "Datei überschreitet das Größenlimit."
        : "Übertragung fehlgeschlagen. Versuche es erneut.";
      finish("failed", message);
    }
  });
  xhr.addEventListener("error", () => finish("failed", "Verbindung unterbrochen. Versuche es erneut."));
  xhr.addEventListener("abort", () => finish("cancelled", "Übertragung abgebrochen."));
  try {
    xhr.open("POST", new URL("items?" + params.toString(), apiRoot));
    xhr.responseType = "json";
    if (!remoteOwner) xhr.setRequestHeader("Authorization", "Bearer " + token);
    xhr.setRequestHeader("Content-Type", "application/octet-stream");
    if (transfer.metadata) xhr.setRequestHeader("X-Inbox-Intake", transfer.metadata);
    xhr.send(transfer.file);
  } catch {
    finish("failed", "Übertragung konnte nicht gestartet werden. Versuche es erneut.");
  }
}

function pumpCleanups() {
  if (!token) return;
  for (const transfer of transfers) {
    if (activeCleanups >= transferLimit) break;
    if (transfer.state !== "awaiting-nextcloud") continue;
    activeCleanups++;
    transfer.state = "checking-nextcloud";
    void settleSource(transfer).finally(() => {
      activeCleanups--;
      pumpCleanups();
    });
  }
}

async function settleSource(transfer) {
  const active = () => Boolean(token && transfers.has(transfer) && transfer.source);
  const deadline = performance.now() + 5 * 60 * 1000;
  let message = "Nextcloud-Kopie noch nicht bestätigt · lokale Datei bleibt erhalten.";
  try {
    const id = await transfer.source;
    if (!active()) return;
    if (!id) {
      message = "Gespeichert · lokale Datei bleibt erhalten.";
    } else {
      while (active() && performance.now() < deadline) {
        const status = await request(itemPath(transfer.itemId, "/nextcloud"), {signal: AbortSignal.timeout(5000)});
        if (!active()) return;
        if (status.transfer?.state === "verified") {
          transfer.state = "recycling";
          transfer.message = "Nextcloud und lokale Datei werden abschließend geprüft";
          renderTransfer(transfer);
          const result = await window.inboxDesktop.finishDrop(id, transfer.itemId);
          if (!active()) return;
          if (result === "recycled") {
            finishTransferRow(transfer, "Nextcloud-Kopie geprüft · lokale Datei im Papierkorb.", transfer.itemId);
            report(byId("feedback"), "Nextcloud-Kopie geprüft · lokale Datei im Papierkorb.");
            return;
          }
          if (result !== "busy") {
            message = "Gespeichert · lokale Datei bleibt erhalten.";
            break;
          }
          transfer.state = "checking-nextcloud";
          renderTransfer(transfer);
        } else if (status.transfer?.state !== "pending") {
          break;
        }
        await new Promise(resolve => setTimeout(resolve, 3000));
      }
    }
  } catch { /* retain source when verification cannot complete */ }
  if (!active()) return;
  discardSource(transfer);
  transfer.state = "retained";
  transfer.message = message;
  renderTransfer(transfer);
  report(byId("feedback"), message);
}

function pumpTransfers() {
  if (!token) return;
  for (const transfer of transfers) {
    if (activeTransfers >= transferLimit) break;
    if (transfer.state === "queued") startTransfer(transfer);
  }
}

function renderUploadIntake() {
  uploadIntake = intakeEditing.intakeEditor("die nächste Dateiauswahl", {}, () => {}, () => request("intake/paperless-tags"));
  const section = uploadIntake.section;
  const summary = section.querySelector("summary");
  summary.setAttribute("aria-label", "Angaben zur nächsten Dateiauswahl");
  const scope = node("p", "intake-scope", "Diese Angaben gelten für alle Dateien in der nächsten Auswahl.");
  section.insertBefore(scope, summary.nextSibling);
  const holder = byId("upload-intake");
  holder.replaceChildren(section);
  holder.hidden = !token || state.view !== "inbox";
}

function queueFiles(files, incomplete = false, fromDrop = false) {
  if (!token) return;
  const limit = Math.max(0, folderLimits.files - transfers.size);
  const problem = uploadIntake?.validate();
  if (problem) {
    report(byId("feedback"), problem + " Wähle die Dateien anschließend erneut.", true);
    uploadIntake.section.open = true;
    uploadIntake.section.querySelector("summary").focus();
    return;
  }
  const metadata = uploadIntake ? intakeEditing.intakeHeader(uploadIntake.value()) : "";
  for (const {file, relative} of files.slice(0, limit)) addTransfer(file, relative, fromDrop, metadata);
  if (files.length && limit && metadata) renderUploadIntake();
  if (incomplete || files.length > limit) {
    report(byId("feedback"), "Ein Teil der Auswahl konnte nicht übernommen werden. Füge fehlende Dateien einzeln oder in kleineren Gruppen hinzu.", true);
  } else if (files.length === 0) {
    report(byId("feedback"), "Keine Dateien in der Auswahl gefunden.", true);
  } else {
    report(byId("feedback"), "");
  }
  pumpTransfers();
}

function canReviewImports() {
  return Boolean(token && state.capabilities?.import_review?.enabled);
}

function explainDisabledFolder() {
  report(byId("feedback"), state.capabilities ? "Die Ordnersichtung ist in dieser Inbox deaktiviert."
    : "Der Status der Ordnersichtung ist noch nicht verfügbar. Warte kurz und lege den Ordner erneut ab.", true);
}

let localFolderPreparation;
async function prepareLocalFolder(handle, source = "") {
  const {openLocalFolder} = await import("./local-folder.mjs");
  if (!canReviewImports()) return;
  localFolderPreparation?.close();
  localFolderPreparation = openLocalFolder(handle, {source, onReview: stageImportFolder, onClose: () => { localFolderPreparation = null; }});
}

async function pickImportFolder(source = "") {
  if (!token) return;
  if (!canReviewImports()) { explainDisabledFolder(); return; }
  if (typeof window.showDirectoryPicker === "function") {
    try {
      const handle = await window.showDirectoryPicker({mode: "read"});
      await prepareLocalFolder(handle, source);
    } catch (error) {
      if (error.name !== "AbortError") report(byId("feedback"), "Der Ordner konnte nicht ge\u00f6ffnet werden. Lege ihn alternativ im Fenster ab.", true);
    }
    return;
  }
  const picker = byId("folder-picker");
  if (!("webkitdirectory" in picker)) {
    report(byId("feedback"), "Lege einen einzelnen Ordner im Fenster ab, um ihn lokal zu sichten.", true);
    return;
  }
  if (!window.confirm("Dieser Browser liest bei der Ordnerauswahl alle Unterordner ein. W\u00e4hle nur einen kleinen Unterordner oder lege einen einzelnen Ordner im Fenster ab, um ihn seitenweise lokal zu sichten. Es wird noch nichts zu Nextcloud hochgeladen. Fortfahren?")) return;
  pickedImportSource = source;
  picker.click();
}
function loadImportReview() {
  if (!canReviewImports()) return Promise.resolve(null);
  if (importReview) return Promise.resolve(importReview);
  if (!loadingImportReview) {
    loadingImportReview = import("./import-review.mjs").then(({createImportReview}) => {
      if (!canReviewImports()) return null;
      importReview = createImportReview({
        container: byId("import-review"), request, onPickFolder: pickImportFolder,
        announce: (message, error) => report(byId("feedback"), message, error)
      });
      return importReview;
    }).catch(() => {
      if (canReviewImports()) report(byId("import-review-load"), "Die Sichtung konnte nicht geöffnet werden. Wähle den Import-Tab erneut.", true);
      return null;
    }).finally(() => { loadingImportReview = null; });
  }
  return loadingImportReview;
}

async function showImportReview() {
  const review = await loadImportReview();
  if (canReviewImports() && state.view === "import") review?.show();
}

async function stageImportFolder(selection) {
  if (!token) return;
  if (!canReviewImports()) {
    explainDisabledFolder();
    return;
  }
  const review = await loadImportReview();
  if (!token) return;
  if (!review) {
    report(byId("feedback"), "Die Sichtung konnte nicht geöffnet werden. Versuche es erneut.", true);
    return;
  }
  report(byId("feedback"), "");
  if (state.view !== "import") {
    setView("import");
    byId("main-heading").focus();
  }
  review.show();
  await review.acceptFolder(selection);
}

function fromPicker(picker) {
  const folderPicker = picker.id === "folder-picker";
  const source = folderPicker ? pickedImportSource : "";
  if (folderPicker) pickedImportSource = "";
  const files = Array.prototype.slice.call(picker.files, 0, folderLimits.files)
    .map(file => ({file, relative: file.webkitRelativePath || ""}));
  const incomplete = picker.files.length > files.length;
  picker.value = "";
  if (folderPicker) {
    const name = files[0]?.relative.split("/")[0] || "Ordnerimport";
    void stageImportFolder({files, incomplete: incomplete || files.some(entry => !entry.relative.includes("/")), name, source});
  } else {
    queueFiles(files, incomplete);
  }
}

function isAmbiguousDropFile(file) {
  return file?.size === 0 && !file.type && !file.webkitRelativePath;
}

function captureDrop(dataTransfer) {
  const roots = [];
  let hasDirectories = false;
  let uncertain = false;
  let unreadable = false;
  let fileItems = 0;
  let incomplete = false;
  for (const item of dataTransfer.items || []) {
    if (item.kind !== "file") continue;
    fileItems++;
    try {
      const entry = item.webkitGetAsEntry?.();
      hasDirectories ||= Boolean(entry?.isDirectory);
      if (roots.length >= folderLimits.entries) {
        incomplete = true;
        continue;
      }
      const file = !entry || entry.isFile ? item.getAsFile() : null;
      if (!entry && !file) unreadable = true;
      if (!entry && isAmbiguousDropFile(file)) uncertain = true;
      if (entry || file) roots.push({entry, file, path: "", depth: 0});
    } catch {
      uncertain = true;
    }
  }
  if ((!roots.length || unreadable) && !uncertain && !hasDirectories
      && (!unreadable || dataTransfer.files.length === fileItems)) {
    const fallback = Array.prototype.slice.call(dataTransfer.files, 0, folderLimits.files);
    incomplete ||= dataTransfer.files.length > fallback.length;
    uncertain ||= fallback.some(isAmbiguousDropFile);
    roots.length = 0;
    for (const file of fallback) roots.push({entry: null, file, path: "", depth: 0});
  } else if (unreadable) {
    uncertain = true;
  }
  const name = hasDirectories && roots.length === 1 ? roots[0].entry.name : "Ordnerauswahl";
  return {roots, incomplete, hasDirectories, uncertain, name};
}

function readEntry(read, signal) {
  return new Promise((resolve, reject) => {
    signal.throwIfAborted();
    const abort = () => reject(signal.reason);
    signal.addEventListener("abort", abort, {once: true});
    const finish = callback => value => {
      signal.removeEventListener("abort", abort);
      callback(value);
    };
    try {
      read(finish(resolve), finish(reject));
    } catch (error) {
      finish(reject)(error);
    }
  });
}

async function readDroppedFiles(roots, incomplete, signal) {
  const files = [];
  let visited = 0;
  while (!signal.aborted && roots.length > 0) {
    if (files.length >= folderLimits.files || visited >= folderLimits.entries) {
      incomplete = true;
      break;
    }
    const {entry, file, path, depth} = roots.pop();
    visited++;
    try {
      if (file) {
        files.push({file, relative: ""});
      } else if (entry.isFile) {
        const relative = path ? path + entry.name : "";
        if (relative.length > 4096) {
          incomplete = true;
          continue;
        }
        const found = await readEntry((resolve, reject) => entry.file(resolve, reject), signal);
        if (!signal.aborted) files.push({file: found, relative});
      } else if (entry.isDirectory && depth < folderLimits.depth) {
        const reader = entry.createReader();
        while (!signal.aborted) {
          const batch = await readEntry((resolve, reject) => reader.readEntries(resolve, reject), signal);
          if (!batch.length) break;
          for (const child of batch) {
            if (roots.length + visited >= folderLimits.entries) {
              incomplete = true;
              break;
            }
            roots.push({entry: child, file: null, path: path + entry.name + "/", depth: depth + 1});
          }
          if (incomplete) break;
        }
      } else {
        incomplete = true;
      }
    } catch {
      incomplete = true;
    }
  }
  return {files, incomplete: incomplete || signal.aborted};
}

function isFileDrag(event) {
  return event.dataTransfer?.types.includes("Files");
}

function renderDropZone() {
  const drop = byId("drop-zone");
  const active = Boolean(fileDragDepth && token && !readingDrop);
  drop.hidden = !token || (state.view !== "inbox" && !active);
  drop.classList.toggle("is-dragging", active);
  document.body.classList.toggle("dragging-files", active);
}

function resetFileDrag() {
  fileDragDepth = 0;
  renderDropZone();
}

async function onDrop(event) {
  if (!isFileDrag(event)) return;
  event.preventDefault();
  resetFileDrag();
  pickedImportSource = "";
  const drop = byId("drop-zone");
  if (!token || readingDrop) return;
  const {roots, hasDirectories, uncertain, incomplete, name} = captureDrop(event.dataTransfer);
  if (hasDirectories && !canReviewImports()) {
    explainDisabledFolder();
    return;
  }
  if (uncertain) {
    report(byId("feedback"), "Die Dateiauswahl konnte nicht vollständig erkannt werden. Wähle die Dateien oder den Ordner erneut.", true);
    return;
  }
  if (hasDirectories) {
    if (roots.length !== 1 || !roots[0].entry?.isDirectory || incomplete) {
      report(byId("feedback"), "Lege bitte einen einzelnen Ordner zur lokalen Vorbereitung ab. Einzelne Dateien kannst du separat einwerfen.", true);
      return;
    }
    try { await prepareLocalFolder(roots[0].entry); }
    catch { report(byId("feedback"), "Die lokale Vorbereitung konnte nicht ge\u00f6ffnet werden. Versuche es erneut.", true); }
    return;
  }
  readingDrop = true;
  drop.classList.add("is-reading");
  report(byId("feedback"), "Dateiauswahl wird gelesen …");
  try {
    const signal = AbortSignal.any([sessionController.signal, AbortSignal.timeout(30000)]);
    const selection = await readDroppedFiles(roots, incomplete, signal);
    if (!token) return;
    const preview = byId("preview-overlay");
    if ((hasDirectories || selection.files.length) && preview.open) preview.close();
    if (hasDirectories) await stageImportFolder({...selection, name});
    else queueFiles(selection.files, selection.incomplete, event.isTrusted);
  } catch {
    if (token) report(byId("feedback"), "Die Auswahl konnte nicht gelesen werden. Wähle die Dateien oder den Ordner erneut.", true);
  } finally {
    readingDrop = false;
    drop.classList.remove("is-reading");
  }
}

function changeFamily(family) {
  state.family = family;
  closeDetail();
  const first = visibleItems()[0];
  if (!mobile.matches && first) selectItem(first);
  renderFilters();
  renderList();
}

const globalSearch = {request: null, query: "", offset: 0};
const searchPageSize = 12;

function closeGlobalSearch() {
  clearTimeout(searchTimer);
  globalSearch.request?.abort();
  globalSearch.request = null;
  globalSearch.query = "";
  globalSearch.offset = 0;
  byId("global-search-results").hidden = true;
  byId("global-search-list").replaceChildren();
  byId("global-search-message").textContent = "";
  byId("global-search-more").hidden = true;
}

function searchResult(item) {
  const entry = node("li");
  entry.dataset.id = item.id;
  const result = button("search-hit", "");
  const [family, glyph] = families[item.family] || families.unknown;
  const label = node("span", "search-hit-label");
  label.append(node("bdi", "", item.filename), node("small", "", [family, receiptDay(item.created_at),
    sizeLabel(item.size_bytes)].filter(Boolean).join(" · ")));
  result.append(icon(glyph), label);
  result.addEventListener("click", () => {
    if (!isLibrary()) setView("files");
    closeGlobalSearch();
    selectItem(item, "preview", byId("search"));
  });
  entry.append(result);
  return entry;
}

async function updateSearch(append = false) {
  const query = byId("search").value.trim();
  if (!token || !query) { closeGlobalSearch(); return; }
  if (!append || globalSearch.query !== query) closeGlobalSearch();
  globalSearch.query = query;
  const controller = new AbortController();
  globalSearch.request = controller;
  const panel = byId("global-search-results");
  const list = byId("global-search-list");
  const message = byId("global-search-message");
  const more = byId("global-search-more");
  const offset = globalSearch.offset;
  panel.hidden = false;
  message.textContent = "Suche läuft …";
  more.disabled = true;
  try {
    const {items, total} = await request(listPath(query, "", searchPageSize, offset), {signal: controller.signal});
    if (globalSearch.request !== controller) return;
    const ids = new Set(Array.from(list.children, item => item.dataset.id));
    const added = items.filter(item => !ids.has(item.id)).map(searchResult);
    list.append(...added);
    globalSearch.offset += items.length;
    more.hidden = !items.length || globalSearch.offset >= total;
    if (append) added[0]?.firstElementChild.focus();
    message.textContent = total ? quantity.format(total) + (total === 1 ? " Treffer" : " Treffer · Neueste zuerst") : "Keine Treffer in der Inbox.";
  } catch {
    if (globalSearch.request === controller) message.textContent = "Suche fehlgeschlagen. Drücke Enter, um es erneut zu versuchen.";
  } finally {
    if (globalSearch.request === controller) {
      globalSearch.request = null;
      more.disabled = false;
    }
  }
}

function resetList() {
  closeDetail();
  state.items = [];
  state.total = 0;
  state.nextOffset = 0;
  state.listError = false;
  renderView();
  void loadItems();
}

function installEvents() {
  for (const entry of document.querySelectorAll("[data-view]")) {
    entry.addEventListener("click", () => {
      clearTimeout(searchTimer);
      setView(entry.dataset.view);
      byId("main-heading").focus();
    });
  }
  for (const filter of document.querySelectorAll("[data-family]")) {
    filter.addEventListener("click", () => changeFamily(filter.dataset.family));
  }
  for (const filter of document.querySelectorAll("[data-status]")) {
    filter.addEventListener("click", () => {
      state.reviewStatus = filter.dataset.status;
      resetList();
    });
  }
  byId("other-filter").addEventListener("change", (event) => changeFamily(event.target.value || "all"));
  byId("search").maxLength = 255;
  byId("search").addEventListener("input", () => {
    closeGlobalSearch();
    searchTimer = setTimeout(updateSearch, 210);
  });
  const searchForm = byId("search").form;
  searchForm.addEventListener("submit", (event) => {
    event.preventDefault();
    clearTimeout(searchTimer);
    void updateSearch();
  });
  searchForm.addEventListener("keydown", event => {
    if (event.key === "Escape" && !byId("global-search-results").hidden) {
      event.preventDefault();
      byId("search").focus();
      closeGlobalSearch();
    } else if (["ArrowDown", "ArrowUp"].includes(event.key) && !byId("global-search-results").hidden) {
      const hits = [...byId("global-search-list").querySelectorAll("button")];
      if (!hits.length) return;
      event.preventDefault();
      const current = hits.indexOf(document.activeElement);
      const next = event.key === "ArrowDown" ? Math.min(current + 1, hits.length - 1) : current < 0 ? hits.length - 1 : current - 1;
      (hits[next] || byId("search")).focus();
    }
  });
  document.addEventListener("pointerdown", event => { if (!searchForm.contains(event.target)) closeGlobalSearch(); });
  byId("global-search-more").addEventListener("click", () => void updateSearch(true));
  byId("open-settings").addEventListener("click", () => {
    setView("connections");
    byId("main-heading").focus();
  });
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) {
      void refreshAndroidOwner();
      void probeBackend();
      void refreshIndicators();
    }
    scheduleExternalIntake(0);
  });
  window.addEventListener("focus", () => {
    scheduleExternalIntake(0);
    void probeBackend();
  });
  window.addEventListener("online", () => void probeBackend());
  window.addEventListener("offline", () => void probeBackend());
  byId("android-code-button").addEventListener("click", () => changeAndroidPairing("pair-code"));
  byId("android-revoke-button").addEventListener("click", () => changeAndroidPairing("revoke"));
  byId("add-files").addEventListener("click", () => byId("file-picker").click());
  byId("add-folder").addEventListener("click", () => pickImportFolder());
  byId("folder-picker").addEventListener("cancel", () => { pickedImportSource = ""; });
  for (const id of ["file-picker", "folder-picker"]) {
    byId(id).addEventListener("change", (event) => fromPicker(event.target));
  }
  window.addEventListener("dragenter", (event) => {
    if (!isFileDrag(event)) return;
    event.preventDefault();
    fileDragDepth++;
    renderDropZone();
  });
  window.addEventListener("dragover", (event) => {
    if (!isFileDrag(event)) return;
    event.preventDefault();
    event.dataTransfer.dropEffect = token && !readingDrop ? "copy" : "none";
    if (!fileDragDepth) {
      fileDragDepth = 1;
      renderDropZone();
    }
  });
  window.addEventListener("dragleave", (event) => {
    if (!fileDragDepth) return;
    fileDragDepth--;
    if (!fileDragDepth || event.clientX <= 0 || event.clientY <= 0 ||
        event.clientX >= innerWidth || event.clientY >= innerHeight) resetFileDrag();
  });
  window.addEventListener("dragend", resetFileDrag);
  window.addEventListener("blur", resetFileDrag);
  window.addEventListener("drop", onDrop);
  byId("list-retry").addEventListener("click", () => {
    byId("main-heading").focus();
    void loadItems();
    void loadCounts();
    void loadCapabilities();
  });
  byId("load-more").addEventListener("click", () => void loadItems({append: true}));
  byId("clear-completed").addEventListener("click", () => {
    for (const transfer of [...completedTransfers]) removeTransfer(transfer);
    (state.view === "inbox" ? byId("add-files") : byId("main-heading")).focus();
  });
  byId("preview-tab").addEventListener("click", () => selectTab("preview"));
  byId("detail-tab").addEventListener("click", () => selectTab("details"));
  document.querySelector(".inspector-tabs").addEventListener("keydown", (event) => {
    if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
    event.preventDefault();
    const preview = event.key === "Home" || (event.key !== "End" && event.target.id === "detail-tab");
    selectTab(preview ? "preview" : "details");
    byId(preview ? "preview-tab" : "detail-tab").focus();
  });
  byId("close-detail").addEventListener("click", () => closeDetail(true));
  byId("preview-retry").addEventListener("click", () => {
    byId("preview-panel").focus();
    void loadPreview();
  });
  byId("preview-expand").addEventListener("click", openPreviewOverlay);
  byId("preview-overlay-close").addEventListener("click", () => byId("preview-overlay").close());
  byId("preview-overlay-download").addEventListener("click", downloadOriginal);
  byId("preview-overlay").addEventListener("close", () => {
    if (byId("preview-overlay").open) return;
    byId("preview-overlay-title").textContent = "";
    disposeLargePreview?.();
    disposeLargePreview = null;
    byId("preview-overlay-content").replaceChildren();
    if (overlayFocus?.isConnected) overlayFocus.focus();
    overlayFocus = null;
  });
  byId("download").addEventListener("click", downloadOriginal);
  byId("analyse").addEventListener("click", analyseItem);
  byId("paperless-copy").addEventListener("click", () => void loadArchive("POST"));
  byId("paperless-refresh").addEventListener("click", () => void loadArchive("GET"));
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && !byId("preview-overlay").open && document.body.classList.contains("detail-open")) closeDetail(true);
  });
  mobile.addEventListener("change", () => {
    if (!mobile.matches) document.body.classList.remove("detail-open");
  });
}

let searchTimer;
installEvents();
if (token) {
  byId("search").disabled = false;
  renderView();
  renderCapabilities();
  void loadItems();
  void loadCounts();
  void loadCapabilities();
  void probeBackend();
  scheduleExternalIntake();
} else {
  loseSession();
}
