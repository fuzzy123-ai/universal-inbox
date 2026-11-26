// Only bundled passive images can become file icons; user SVGs are never loaded here.
export const fileIconNames = Object.freeze("blank pdf doc docx xls xlsx ppt pptx txt csv odt ods jpg jpeg png gif webp svg bmp tif tiff zip 7z rar tar gz mp3 wav ogg flac mp4 mov avi mkv eml msg stl step dxf dwg psd json xml html css js py exe".split(" "));
const known = new Set(fileIconNames);
export function fileIconName(filename) {
  const extension = String(filename || "").split(".").pop().toLowerCase();
  return String(filename || "").includes(".") && known.has(extension) ? extension : "blank";
}
export function createFileIcon(filename) {
  const image = document.createElement("img");
  image.className = "file-type-icon";
  image.src = new URL(`./file-icons/${fileIconName(filename)}.svg`, import.meta.url).href;
  image.alt = "";
  image.width = 32;
  image.height = 32;
  image.setAttribute("aria-hidden", "true");
  return image;
}

let closeActive = () => {};
export function closeFileActions() { closeActive(); }
function element(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

export function openFileMenu({anchor, item, onDetails, request, signal, onChanged}) {
  closeActive();
  const menu = element("div", "file-context-menu");
  menu.setAttribute("role", "menu");
  menu.setAttribute("aria-label", "Dateiaktionen");
  const controller = new AbortController();
  const observer = new MutationObserver(() => { if (!anchor.isConnected) close(); });
  let closed = false;
  const close = (restoreFocus = false) => {
    if (closed) return;
    closed = true; controller.abort(); observer.disconnect(); menu.remove();
    anchor.setAttribute("aria-expanded", "false");
    if (restoreFocus && anchor.isConnected) anchor.focus();
  };
  closeActive = close;
  const action = (label, handler, danger = false) => {
    const button = element("button", danger ? "file-menu-danger" : "", label);
    button.type = "button"; button.setAttribute("role", "menuitem");
    button.addEventListener("click", () => { close(); handler(); });
    menu.append(button); return button;
  };
  action("Details anzeigen", onDetails);
  action("Überall löschen …", () => void showDeletion({item, anchor, request, signal, onChanged}), true);
  document.body.append(menu);
  observer.observe(document.body, {childList: true, subtree: true});
  anchor.setAttribute("aria-expanded", "true");
  const box = anchor.getBoundingClientRect();
  menu.style.left = `${Math.max(8, Math.min(box.right - menu.offsetWidth, innerWidth - menu.offsetWidth - 8))}px`;
  menu.style.top = `${Math.max(8, Math.min(box.bottom + 4, innerHeight - menu.offsetHeight - 8))}px`;
  const options = [...menu.querySelectorAll("button")];
  options[0].focus();
  menu.addEventListener("keydown", event => {
    const current = options.indexOf(document.activeElement);
    if (["ArrowDown", "ArrowUp", "Home", "End"].includes(event.key)) {
      event.preventDefault();
      options[event.key === "Home" ? 0 : event.key === "End" ? options.length - 1 :
        (current + (event.key === "ArrowDown" ? 1 : -1) + options.length) % options.length].focus();
    } else if (event.key === "Escape") { event.preventDefault(); close(true); }
    else if (event.key === "Tab") close();
  });
  document.addEventListener("pointerdown", event => {
    if (!menu.contains(event.target) && !anchor.contains(event.target)) close();
  }, {signal: controller.signal});
  document.addEventListener("focusin", event => {
    if (!menu.contains(event.target) && !anchor.contains(event.target)) close();
  }, {signal: controller.signal});
  window.addEventListener("resize", () => close(), {signal: controller.signal});
  window.addEventListener("scroll", () => close(), {signal: controller.signal, capture: true});
  signal?.addEventListener("abort", () => close(), {once: true, signal: controller.signal});
}

const targetLabels = {inbox: "Inbox", nextcloud: "Nextcloud", paperless: "Paperless"};
const targetStates = {stored: "Original gespeichert", associated: "Kopie zugeordnet", processing: "Noch in Bearbeitung", not_linked: "Keine Kopie zugeordnet", ready: "Zur Löschung vorgemerkt", purge_intent: "Löschung wird geprüft", confirmed_absent: "Löschung bestätigt", unlink_intent: "Original wird entfernt", purging: "Endgültiges Löschen läuft", purged: "Endgültig gelöscht", restored: "Wiederhergestellt", failed: "Eingriff erforderlich"};
function deadlineLabel(value) {
  const date = new Date(value);
  return value && Number.isFinite(+date) ? new Intl.DateTimeFormat("de-DE", {dateStyle: "medium", timeStyle: "short"}).format(date) : "Zeitpunkt nicht bestätigt";
}
function createDialog(title, anchor, signal) {
  closeActive();
  const dialog = element("dialog", "file-deletion-dialog");
  dialog.setAttribute("aria-label", title);
  dialog.append(element("h2", "", title));
  const controller = new AbortController();
  const close = () => { if (dialog.open) dialog.close(); };
  closeActive = close;
  dialog.addEventListener("close", () => {
    controller.abort(); dialog.remove();
    if (!signal?.aborted && anchor?.isConnected) anchor.focus();
  }, {once: true});
  signal?.addEventListener("abort", close, {once: true, signal: controller.signal});
  document.body.append(dialog);
  dialog.showModal();
  return {dialog, controller, close};
}
function textButton(label, action, className = "button outline") {
  const button = element("button", className, label);
  button.type = "button";
  button.addEventListener("click", action);
  return button;
}

async function showDeletion({item, anchor, request, signal, onChanged}) {
  const {dialog, controller, close} = createDialog("Überall löschen", anchor, signal);
  const filename = element("p", "file-deletion-name", item.filename);
  const message = element("p", "", "Löschmöglichkeiten werden geprüft …");
  message.setAttribute("role", "status");
  const targets = element("ul", "file-deletion-targets");
  const policy = element("p", "file-deletion-policy", "24 Stunden ab der Vormerkung kannst du den Vorgang aufheben. Bis dahin bleiben die zugeordneten Kopien in Nextcloud und Paperless erhalten. Danach werden sie endgültig gelöscht. Andere Kopien und Backups behalten ihre eigenen Aufbewahrungsregeln.");
  const confirmation = element("label", "file-deletion-confirm");
  const checkbox = document.createElement("input"); checkbox.type = "checkbox";
  confirmation.append(checkbox, document.createTextNode("Diese Datei und ihre zugeordneten Kopien für die Löschung vormerken."));
  confirmation.hidden = true;
  const actions = element("div", "file-deletion-actions");
  const cancel = textButton("Schließen", close);
  const schedule = textButton("Für Löschung vormerken", () => void mutate("schedule"), "button file-delete-action");
  const restore = textButton("Wiederherstellen", () => void mutate("restore"));
  schedule.disabled = true; restore.hidden = true;
  actions.append(cancel, restore, schedule);
  dialog.append(filename, message, targets, policy, confirmation, actions);
  cancel.focus();
  let current, busy = false;
  const render = result => {
    current = result;
    checkbox.checked = false;
    const active = result.state === "active";
    confirmation.hidden = !(active && result.can_schedule === true);
    schedule.hidden = !active;
    schedule.disabled = true;
    restore.hidden = active;
    restore.disabled = result.can_restore !== true;
    targets.replaceChildren();
    for (const target of Array.isArray(result.targets) ? result.targets.slice(0, 3) : []) {
      if (Object.hasOwn(targetLabels, target.provider)) targets.append(element("li", "", `${targetLabels[target.provider]} · ${targetStates[target.state] || "Status nicht bestätigt"}`));
    }
    if (result.state === "pending") {
      message.textContent = result.can_restore === true
        ? `Zur Löschung vorgemerkt. Du kannst die Datei bis ${deadlineLabel(result.delete_after)} wiederherstellen.`
        : "Die Rückholfrist ist abgelaufen. Die endgültige Löschung steht an; Wiederherstellen ist nicht mehr möglich.";
    } else if (result.state === "purging") {
      message.textContent = result.reason_code
        ? "Die endgültige Löschung ist noch nicht für alle Ziele bestätigt. Die Inbox behält das Original bis zur Bestätigung; der Hintergrunddienst versucht es erneut."
        : "Die endgültige Löschung läuft. Die Inbox entfernt das Original erst, wenn die zugeordneten Ziele bestätigt sind.";
    } else if (active && result.can_schedule === true) {
      message.textContent = "Die Datei wird aus der Inbox-Dateiliste ausgeblendet und nach 24 Stunden samt ihren zugeordneten Kopien endgültig gelöscht. Bestätige, bevor du sie zur Löschung vormerkst.";
    } else {
      message.textContent = "Die plattformübergreifende Löschung ist in dieser Installation noch nicht freigeschaltet. Ein geprüfter Löschzugang fehlt. Es wurde nichts gelöscht oder vorgemerkt.";
    }
  };
  checkbox.addEventListener("change", () => {
    schedule.disabled = busy || current?.state !== "active" || current?.can_schedule !== true || !checkbox.checked;
  });
  async function mutate(action) {
    if (busy || !dialog.open || (action === "schedule"
      ? current?.state !== "active" || current?.can_schedule !== true || !checkbox.checked
      : current?.can_restore !== true)) return;
    busy = true; schedule.disabled = true; restore.disabled = true; checkbox.disabled = true;
    message.textContent = action === "schedule" ? "Löschung wird vorgemerkt …" : "Datei wird wiederhergestellt …";
    try {
      const result = await request(`items/${item.id}/deletion${action === "restore" ? "/restore" : ""}`, {
        method: "POST", data: action === "schedule" ? {confirm: true} : {}, signal: controller.signal
      });
      if (!dialog.open) return;
      render(result);
      void onChanged?.();
    } catch {
      if (!dialog.open || controller.signal.aborted) return;
      // A lost response may follow a committed action. Re-read, never blindly repeat.
      try {
        const result = await request(`items/${item.id}/deletion`, {signal: controller.signal});
        if (!dialog.open) return;
        render(result);
        message.textContent += " Die Antwort auf deine Aktion war unklar; dies ist der neu geprüfte Stand.";
        void onChanged?.();
      } catch {
        if (dialog.open && !controller.signal.aborted) {
          current = undefined;
          message.textContent = "Der aktuelle Stand konnte nicht bestätigt werden. Schließe das Fenster und prüfe die vorgemerkten Löschungen, bevor du erneut handelst.";
        }
      }
    } finally {
      busy = false; checkbox.disabled = false;
      // A fresh explicit check is required for each destructive request.
      checkbox.checked = false; schedule.disabled = true;
      restore.disabled = current?.can_restore !== true;
    }
  }
  try {
    const result = await request(`items/${item.id}/deletion`, {signal: controller.signal});
    if (dialog.open) render(result);
  } catch {
    if (dialog.open && !controller.signal.aborted) message.textContent = "Die Löschmöglichkeiten konnten nicht geprüft werden. Schließe dieses Fenster und versuche es erneut. Es wurde nichts gelöscht oder vorgemerkt.";
  }
}

export async function openDeletionQueue({anchor, request, signal, onChanged}) {
  const {dialog, controller, close} = createDialog("Vorgemerkte Löschungen", anchor, signal);
  dialog.classList.add("file-deletion-queue");
  const header = element("header", "file-deletion-queue-header");
  const dismiss = textButton("", close, "button icon-button");
  dismiss.setAttribute("aria-label", "Vorgemerkte Löschungen schließen");
  dismiss.title = "Schließen";
  const namespace = "http://www.w3.org/2000/svg";
  const closeIcon = document.createElementNS(namespace, "svg");
  closeIcon.setAttribute("class", "icon"); closeIcon.setAttribute("aria-hidden", "true");
  const closeUse = document.createElementNS(namespace, "use"); closeUse.setAttribute("href", "#i-close");
  closeIcon.append(closeUse); dismiss.append(closeIcon);
  header.append(dialog.querySelector("h2"), dismiss);
  dialog.prepend(header);
  const message = element("p", "", "Vorgemerkte Löschungen werden geladen …");
  message.setAttribute("role", "status");
  const list = element("ul", "file-deletion-targets");
  const actions = element("div", "file-deletion-actions");
  const more = textButton("Weitere 100 laden", () => void load(true)); more.hidden = true;
  const refresh = textButton("Aktualisieren", () => void load(false));
  actions.append(textButton("Schließen", close), refresh, more);
  dialog.append(message, list, actions);
  let offset = 0, busy = false;
  async function load(append) {
    if (busy || !dialog.open) return;
    busy = true; refresh.disabled = true; more.disabled = true;
    try {
      const result = await request(`deletions?limit=100&offset=${append ? offset : 0}`, {signal: controller.signal});
      if (!dialog.open) return;
      if (!append) { list.replaceChildren(); offset = 0; }
      for (const item of Array.isArray(result.items) ? result.items.slice(0, 100) : []) {
        if (!/^[0-9a-f]{32}$/.test(item.item_id)) continue;
        const entry = element("li", "file-deletion-entry");
        const inspect = textButton(String(item.filename || "Datei"), () => {
          close(); void showDeletion({item: {id: item.item_id, filename: item.filename}, anchor, request, signal, onChanged});
        }, "file-deletion-inspect");
        const status = item.state === "purging" ? "Endgültige Löschung läuft" : item.can_restore === true
          ? "Wiederherstellbar bis " + deadlineLabel(item.delete_after) : "Rückholfrist abgelaufen";
        entry.append(inspect, element("small", "", status));
        list.append(entry);
      }
      offset += Array.isArray(result.items) ? Math.min(100, result.items.length) : 0;
      const total = Number.isSafeInteger(result.total) && result.total >= 0 ? result.total : offset;
      message.textContent = total ? `${offset} von ${total} vorgemerkten Löschungen. Wähle eine Datei für Details oder zum Wiederherstellen.` : "Keine Löschungen vorgemerkt.";
      more.hidden = offset >= total || !result.items?.length;
    } catch {
      if (dialog.open && !controller.signal.aborted) message.textContent = "Vorgemerkte Löschungen konnten nicht geladen werden. Versuche es mit Aktualisieren erneut.";
    } finally { busy = false; refresh.disabled = false; more.disabled = false; }
  }
  await load(false);
}
