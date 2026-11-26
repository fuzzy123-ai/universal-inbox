import {confirmUpload, loadDraft, loadUploadHistory, removeFiles, saveDraftEntry, stage, MAX_BYTES} from "./drafts.mjs";
import {intakeEditor, intakeHeader} from "../intake-fields.mjs";
import {connectScanner} from "./scanner.mjs";
import {connectHistory} from "./history.mjs";
import {mountAppDownload} from "../app-download.mjs";

const $ = id => document.getElementById(id);
const num = new Intl.NumberFormat("de-DE", {maximumFractionDigits: 1});
const confirmationTime = new Intl.DateTimeFormat("de-DE", {dateStyle: "medium", timeStyle: "short"});
const openHistoryEntry = connectHistory({element: $, api, sizeLabel, confirmationTime});
const state = {paired: false, rows: [], batchId: null, busy: false, stopped: false, xhr: null, limit: MAX_BYTES};
const errors = {
  files: "Es wurden keine gültigen Dateien übergeben. Teile einen Anhang oder wähle Dateien hier aus.",
  limit: "Die Warteschlange fasst 12 Dateien mit insgesamt bis zu 64 MiB. Lade zuerst vorgemerkte Dateien hoch oder entferne welche.",
  pending: "Teile die Datei erneut, um sie zur Warteschlange hinzuzufügen.",
  storage: "Die Auswahl konnte lokal nicht geöffnet werden. Teile die Dateien erneut oder wähle sie hier aus."
};
const protectedOrigin = document.body.hasAttribute("data-intranet");
const fragment = new URLSearchParams(location.hash.slice(1));
const shareId = fragment.get("share");
const shareError = fragment.get("share-error");
if (location.hash) history.replaceState(null, "", location.pathname);
let prompt;

function status(message = "", tone = "") {
  $("status").textContent = message;
  $("status").dataset.tone = tone;
}

function sizeLabel(bytes) {
  if (bytes < 1024) return num.format(bytes) + " B";
  if (bytes < 1024 ** 2) return num.format(bytes / 1024) + " KiB";
  return num.format(bytes / 1024 ** 2) + " MiB";
}

function element(tag, text = "") {
  const result = document.createElement(tag);
  result.textContent = text;
  return result;
}

function showUploadHistory(entries) {
  $("history-count").textContent = entries.length ? String(entries.length) : "";
  $("history-empty").textContent = "Hier erscheinen deine bestätigten Uploads.";
  $("history-empty").hidden = entries.length !== 0;
  $("history-entries").replaceChildren(...entries.map(entry => {
    const item = element("li");
    item.className = "android-history-entry";
    const name = Object.assign(element("button"), {type: "button", className: "history-file"});
    name.append(element("strong", entry.filename), mobileIcon("right"));
    name.addEventListener("click", () => openHistoryEntry(entry, name));
    const date = new Date(entry.confirmedAt);
    const time = element("time", confirmationTime.format(date));
    time.dateTime = date.toISOString();
    const result = element("span", entry.duplicate ? "Bereits vorhanden" : "Gespeichert");
    item.append(name, time, result);
    return item;
  }));
}

async function refreshUploadHistory() {
  try {
    const entries = await loadUploadHistory();
    if (state.paired) showUploadHistory(entries);
  } catch {
    if (!state.paired) return;
    $("history-empty").hidden = false;
    $("history-empty").textContent = "Der Verlauf konnte auf diesem Gerät nicht geöffnet werden. Lade die Seite neu.";
  }
}

function mobileIcon(name) {
  const namespace = "http://www.w3.org/2000/svg";
  const icon = document.createElementNS(namespace, "svg");
  icon.setAttribute("class", "mobile-icon");
  icon.setAttribute("aria-hidden", "true");
  const use = document.createElementNS(namespace, "use");
  use.setAttribute("href", "#mobile-" + name);
  icon.append(use);
  return icon;
}

function row(entry) {
  const item = element("li");
  item.className = "android-file";
  const name = element("strong", entry.file.name);
  name.className = "android-file-name";
  const size = element("small", sizeLabel(entry.file.size));
  const info = element("span");
  info.className = "file-outcome";
  const progress = element("progress");
  progress.setAttribute("aria-label", "Upload-Fortschritt: " + entry.file.name);
  const mark = element("span");
  mark.className = "android-file-mark";
  mark.append(mobileIcon("file"));
  const details = element("div");
  details.className = "android-file-info";
  details.append(name, size, info);
  const retry = Object.assign(element("button", "Erneut versuchen"), {className: "button outline android-file-retry", type: "button", hidden: true});
  retry.setAttribute("aria-label", "Erneut versuchen: " + entry.file.name);
  const remove = Object.assign(element("button"), {className: "mobile-quiet android-file-remove", type: "button"});
  remove.title = "Aus Warteschlange entfernen";
  remove.append(mobileIcon("trash"));
  remove.setAttribute("aria-label", entry.file.name + " aus Warteschlange entfernen");
  const view = {...entry, item, info, progress, retry, remove, state: "waiting", write: Promise.resolve(true)};
  const editor = intakeEditor(entry.file.name, entry.intake || {}, intake => {
    view.write = saveDraftEntry(entry.id, {intake}).then(() => true, () => {
      status("Die optionalen Angaben konnten nicht auf diesem Gerät gespeichert werden.", "error");
      return false;
    });
  }, async () => {
    const response = await api("paperless-tags", {signal: AbortSignal.timeout(18000)});
    if (!response.ok) throw new Error("tags");
    return response.json();
  });
  view.editor = editor;
  retry.addEventListener("click", () => sendBatch(entry.id));
  remove.addEventListener("click", async () => {
    if (state.busy) return;
    try {
      await view.write;
      await removeFiles(state.batchId, entry.id);
      await readCurrent();
      (state.rows.length ? $("pick-more") : $("pick")).focus();
    } catch { status(errors.storage, "error"); }
  });
  item.append(mark, details, remove, progress, retry, editor.section);
  return view;
}

function fileStatus(entry, next, label) {
  entry.state = next;
  entry.item.dataset.state = next;
  entry.info.textContent = label;
  entry.retry.hidden = next !== "failed";
  entry.remove.hidden = next === "saved";
  entry.editor.section.hidden = next === "saved";
  entry.progress.hidden = next !== "sending";
  if (next === "sending") entry.progress.removeAttribute("value");
}

function render() {
  $("pairing").hidden = !state.needsPair;
  $("ready").hidden = !state.paired;
  $("recheck").hidden = !state.unreachable;
  $("android-sign-in").hidden = !state.needsLogin && !(state.unreachable && protectedOrigin);
  const batch = state.rows.length > 0;
  $("batch").hidden = !batch;
  $("empty").hidden = batch;
  const done = batch && state.rows.every(entry => entry.state === "saved");
  $("batch-heading").textContent = done ? "Hochgeladene Dateien" : "Zum Upload vorgemerkt";
  $("count").textContent = state.rows.length + (state.rows.length === 1 ? " Datei" : " Dateien");
  $("send").querySelector("span").textContent = state.rows.some(entry => entry.state === "failed") ? "Erneut versuchen" : "Dateien hochladen";
  $("send").hidden = done || state.busy;
  $("queue-add").hidden = done;
  $("pick-more").disabled = state.busy;
  $("scan-more").disabled = state.busy;
  $("discard").hidden = done || state.busy;
  $("stop").hidden = !state.busy;
  $("finish").hidden = !done;
  $("keep-open").hidden = !state.busy;
  for (const entry of state.rows) {
    entry.retry.disabled = entry.remove.disabled = state.busy;
    entry.editor.section.inert = state.busy;
  }
  const stamp = $("mobile-stamp");
  if (!stamp) return;
  $("mobile-stamp-space").hidden = !done;
  if (done && !stamp.hasChildNodes()) {
    const checks = element("ul");
    checks.append(element("li", "Inbox: Original bestätigt"));
    stamp.append(element("strong", "Upload bestätigt"), checks);
  } else if (!done) {
    stamp.replaceChildren();
  }
}

async function readCurrent(expected) {
  const draft = await loadDraft();
  state.batchId = draft?.id || null;
  state.rows = draft ? draft.entries.map(row) : [];
  for (const entry of state.rows) restoreFileStatus(entry);
  $("entries").replaceChildren(...state.rows.map(entry => entry.item));
  render();
  if (expected && draft?.id !== expected) {
    status("Diese Auswahl ist nicht mehr verfügbar. Teile die Dateien erneut.", "error");
  }
  return Boolean(draft);
}

function restoreFileStatus(entry) {
  fileStatus(entry, entry.failure ? "failed" : "waiting", entry.failure || "Auf diesem Gerät vorgemerkt.");
}

async function markFailed(entry, message) {
  fileStatus(entry, "failed", message);
  await saveDraftEntry(entry.id, {failure: message});
}

async function api(path, options) {
  return fetch("/api/android/" + path, {cache: "no-store", credentials: "same-origin", redirect: "error", ...options});
}

function requireLogin() {
  state.paired = false;
  state.needsPair = false;
  state.unreachable = false;
  state.needsLogin = true;
  status("Deine Inbox-Anmeldung ist abgelaufen. Öffne die Inbox erneut, um dich anzumelden. Vorgemerkte Dateien bleiben auf dem Handy.", "error");
  render();
}

function requirePair() {
  state.needsLogin = false;
  state.paired = false;
  state.needsPair = true;
  state.rows = [];
  $("entries").replaceChildren();
  status("");
  render();
}

async function checkSession({initial = false} = {}) {
  $("recheck").disabled = true;
  state.unreachable = false;
  state.needsLogin = false;
  try {
    const response = await api("session", {signal: AbortSignal.timeout(6000)});
    if (response.status === 401) {
      const detail = await response.json().catch(() => null);
      if (detail?.error?.code === "login_required") requireLogin();
      else requirePair();
      return;
    }
    if (!response.ok) throw new Error("session");
    const data = await response.json();
    state.limit = data.limit_bytes;
    state.paired = true;
    state.needsPair = false;
    status("");
    void refreshUploadHistory();
    try {
      const found = await readCurrent(initial ? shareId : null);
      if (initial && shareError && Object.hasOwn(errors, shareError)) status(errors[shareError], "error");
      if (found && initial && shareId) $("batch-heading").focus({preventScroll: true});
    } catch {
      status(errors.storage, "error");
      render();
    }
  } catch {
    state.paired = false;
    state.needsPair = false;
    state.unreachable = true;
    status("Die Inbox antwortet nicht. Prüfe die Verbindung oder öffne die Inbox erneut, um dich anzumelden.", "error");
    render();
  } finally {
    $("recheck").disabled = false;
  }
}

function upload(entry, metadata) {
  return new Promise(resolve => {
    const xhr = new XMLHttpRequest();
    state.xhr = xhr;
    xhr.open("POST", "/api/android/upload?filename=" + encodeURIComponent(entry.file.name.toWellFormed()));
    xhr.responseType = "json";
    xhr.timeout = 180000;
    xhr.setRequestHeader("Content-Type", "application/octet-stream");
    xhr.setRequestHeader("X-Inbox-History", "1");
    if (metadata) xhr.setRequestHeader("X-Inbox-Intake", metadata);
    xhr.upload.onprogress = event => {
      if (event.lengthComputable) {
        entry.progress.max = event.total || 1;
        entry.progress.value = event.loaded;
      }
    };
    xhr.upload.onload = () => {
      fileStatus(entry, "sending", "Übertragen. Warte auf Speicherbestätigung …");
    };
    xhr.onload = () => resolve({status: xhr.status, receipt: xhr.response});
    xhr.onabort = () => resolve({stopped: true});
    xhr.onerror = xhr.ontimeout = () => resolve({status: 0});
    xhr.send(entry.file);
  });
}

async function sendBatch(onlyId = null) {
  if (state.busy || !state.paired || !state.batchId) return;
  state.busy = true;
  state.stopped = false;
  const id = state.batchId;
  status("");
  render();
  $("stop").focus({preventScroll: true});
  try {
    const run = async () => {
      const current = await loadDraft();
      if (current?.id !== id) throw new Error("expired");
      const pending = new Set(current.entries.map(entry => entry.id));
      state.rows = state.rows.filter(entry => {
        if (entry.state === "saved" || pending.has(entry.id)) return true;
        entry.item.remove();
        return false;
      });
      for (const selected of current.entries) {
        if (state.rows.some(entry => entry.id === selected.id)) continue;
        const entry = row(selected);
        restoreFileStatus(entry);
        state.rows.push(entry);
        $("entries").append(entry.item);
      }
      render();
      for (const entry of state.rows) {
        if (state.stopped || entry.state === "saved" || (onlyId && onlyId !== entry.id)) continue;
        if (entry.file.size > state.limit) {
          await markFailed(entry, "Zu groß für diese Inbox (" + sizeLabel(state.limit) + ").");
          continue;
        }
        const problem = entry.editor.validate();
        if (problem || !await entry.write) {
          await markFailed(entry, problem || "Öffne die optionalen Angaben und speichere sie erneut.");
          continue;
        }
        await saveDraftEntry(entry.id, {failure: "Upload unterbrochen. Datei erneut versuchen."});
        fileStatus(entry, "sending", "Wird hochgeladen …");
        const result = await upload(entry, intakeHeader(entry.editor.value()));
        state.xhr = null;
        if (result.status === 401) {
          if (result.receipt?.error?.code === "login_required") requireLogin();
          else requirePair();
          return;
        }
        if (protectedOrigin && result.status >= 200 && result.status < 300 && !result.receipt) {
          requireLogin();
          return;
        }
        if (result.status >= 200 && result.status < 300 && result.receipt?.saved === true) {
          if (result.receipt.intake_saved === false) {
            await markFailed(entry, "Datei schon vorhanden. Die abweichenden Angaben bleiben auf diesem Gerät.");
            continue;
          }
          fileStatus(entry, "saved", result.receipt.duplicate ? "Schon in der Inbox vorhanden." : "Original gespeichert.");
          try {
            showUploadHistory(await confirmUpload(id, entry.id, entry.file.name, result.receipt.duplicate === true, {
              receipt: result.receipt.history_receipt, size: entry.file.size,
            }));
          } catch {
            status("Datei gespeichert. Der Verlauf und die lokale Auswahl konnten nicht aktualisiert werden.", "error");
          }
        } else {
          await markFailed(entry, result.stopped ? "Übertragung gestoppt."
            : result.status === 413 ? "Zu groß für diese Inbox."
            : "Keine Bestätigung erhalten. Du kannst es erneut versuchen.");
          if (!result.stopped && !result.status && protectedOrigin) {
            state.unreachable = true;
            status("Die Übertragung wurde unterbrochen. Prüfe die Verbindung oder öffne die Inbox erneut, um dich anzumelden.", "error");
          }
          if (result.stopped || !result.status) break;
        }
      }
    };
    if (navigator.locks) {
      await navigator.locks.request("inbox-android-upload", {ifAvailable: true}, lock => {
        if (!lock) throw new Error("busy");
        return run();
      });
    } else await run();
    if (state.paired && state.rows.length && state.rows.every(entry => entry.state === "saved") && !$("status").textContent) {
      status("Alles in der Inbox angekommen.", "success");
    }
  } catch (error) {
    if (error.message === "expired") {
      await readCurrent().catch(() => {});
      status("Die Auswahl ist nicht mehr verfügbar. Teile die Dateien erneut.", "error");
    } else status(error.message === "busy" ? "Diese Auswahl wird bereits in einem anderen Fenster hochgeladen." : errors.storage, "error");
  } finally {
    state.busy = false;
    state.xhr = null;
    render();
    const next = state.needsLogin ? $("android-sign-in")
      : !$("pairing").hidden ? $("pair-code") : !$("finish").hidden ? $("finish") : !$("batch").hidden ? $("send") : $("pick");
    next.focus({preventScroll: true});
  }
}

$("pair-form").addEventListener("submit", async event => {
  event.preventDefault();
  const form = event.currentTarget;
  const input = $("pair-code");
  const button = form.querySelector("button");
  if (button.disabled) return;
  const code = input.value.replace(/[\s-]/g, "");
  if (!/^[0-9A-Fa-f]{12}$/.test(code)) {
    status("Gib den zwölfstelligen Code aus der Inbox ein.", "error");
    input.focus();
    return;
  }
  button.disabled = true;
  try {
    const response = await api("pair", {method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({code}), signal: AbortSignal.timeout(6000)});
    if (response.status === 401) {
      const detail = await response.json().catch(() => null);
      if (detail?.error?.code === "login_required") {
        requireLogin();
        return;
      }
    }
    if (response.status === 403) {
      status("Der Code ist ungültig, abgelaufen oder bereits benutzt. Erstelle bei Bedarf einen neuen.", "error");
      input.select();
      return;
    }
    if (!response.ok) throw new Error("pair");
    input.value = "";
    await checkSession({initial: true});
    if (!state.paired && !state.unreachable) status("Chrome konnte die Gerätesitzung nicht speichern. Öffne die lokale Adresse in Chrome und versuche es erneut.", "error");
    else if (state.paired) ($("batch").hidden ? $("pick") : $("batch-heading")).focus({preventScroll: true});
  } catch {
    status("Die Inbox konnte das Handy nicht verbinden. Versuche es erneut.", "error");
  } finally {
    button.disabled = false;
  }
});
$("recheck").addEventListener("click", () => checkSession());

connectScanner({
  element: $,
  canOpen: () => state.paired && !state.busy,
  limit: () => state.limit,
  sizeLabel,
  enqueue: file => stage([file]),
  async queued(id) {
    try {
      status();
      await readCurrent(id);
      $("batch-heading").focus();
    } catch {
      status("Das PDF wurde vorgemerkt. Öffne die Inbox erneut, um die Warteschlange zu laden.", "error");
    }
  },
  queueError: error => error.message === "limit" ? errors.limit :
    "Das PDF konnte auf diesem Gerät nicht vorgemerkt werden. Prüfe den freien Speicher und versuche es erneut.",
});

for (const id of ["pick", "pick-more"]) $(id).addEventListener("click", () => $("files").click());
$("files").addEventListener("change", async event => {
  const input = event.currentTarget;
  const files = Array.from(input.files);
  input.value = "";
  if (!files.length || !state.paired || state.busy) return;
  try {
    const id = await stage(files);
    status("");
    await readCurrent(id);
    $("batch-heading").focus();
  } catch (error) { status(Object.hasOwn(errors, error.message) ? errors[error.message] : errors.storage, "error"); }
});
$("send").addEventListener("click", () => sendBatch());
$("stop").addEventListener("click", () => {
  state.stopped = true;
  state.xhr?.abort();
});
$("discard").addEventListener("click", async () => {
  if (state.busy) return;
  try {
    await removeFiles(state.batchId);
    await readCurrent();
    status("Auswahl verworfen. Die Quelldateien bleiben erhalten.");
    $("pick").focus();
  } catch { status(errors.storage, "error"); }
});
$("finish").addEventListener("click", async () => {
  status("");
  try { await readCurrent(); $("pick").focus(); } catch { status(errors.storage, "error"); }
});

const installButton = $("install");
const installGuide = $("install-guide");
const displayModes = ["standalone", "fullscreen"].map(mode => matchMedia("(display-mode: " + mode + ")"));
let appInstalled = false;
function inInstalledApp() {
  return appInstalled || displayModes.some(query => query.matches);
}
function showInstallGuide(open, focus = false) {
  installGuide.hidden = !open;
  installButton.setAttribute("aria-expanded", String(open));
  if (focus) (open ? installGuide : installButton).focus({preventScroll:true});
}
function updateInstall() {
  const inApp = inInstalledApp();
  installButton.hidden = inApp || (!protectedOrigin && !prompt);
  if (inApp) showInstallGuide(false);
  refreshDownloadInstall();
}
window.addEventListener("beforeinstallprompt", event => {
  event.preventDefault();
  prompt = event;
  showInstallGuide(false);
  updateInstall();
});
async function requestInstall() {
  const install = prompt;
  prompt = null;
  installButton.disabled = true;
  try {
    await install.prompt();
    return true;
  } catch {
    return false;
  } finally {
    installButton.disabled = false;
    updateInstall();
  }
}
const refreshDownloadInstall = mountAppDownload({
  installState: () => inInstalledApp() ? "installed" : prompt ? "ready" : "fallback",
  install: requestInstall,
});
installButton.addEventListener("click", async () => {
  if (prompt) {
    if (!await requestInstall()) showInstallGuide(true, true);
  } else {
    showInstallGuide(installGuide.hidden, true);
  }
});
installGuide.addEventListener("keydown", event => {
  if (event.key === "Escape") showInstallGuide(false, true);
});
window.addEventListener("appinstalled", () => {
  appInstalled = true;
  prompt = null;
  updateInstall();
});
for (const query of displayModes) query.addEventListener("change", updateInstall);
updateInstall();

const sessionMenu = document.querySelector(".session-menu");
sessionMenu?.addEventListener("keydown", event => {
  if (event.key !== "Escape" || !sessionMenu.open) return;
  sessionMenu.open = false;
  sessionMenu.querySelector("summary").focus();
});
document.addEventListener("pointerdown", event => {
  if (sessionMenu?.open && !sessionMenu.contains(event.target)) sessionMenu.open = false;
});

if (window.isSecureContext && "serviceWorker" in navigator) {
  const registration = protectedOrigin
    ? navigator.serviceWorker.register("/inbox-worker.js", {scope: "/"})
    : navigator.serviceWorker.register("/android/worker.js", {type: "module", scope: "/android/"});
  registration.catch(() => {
    $("install-help").textContent = "Der Teilen-Empfang konnte nicht gestartet werden. Du kannst Dateien hier auswählen.";
    $("install-help").hidden = false;
  });
}
document.addEventListener("visibilitychange", () => {
  if (!document.hidden && state.paired && !state.busy) void refreshUploadHistory();
});
void checkSession({initial: true});
