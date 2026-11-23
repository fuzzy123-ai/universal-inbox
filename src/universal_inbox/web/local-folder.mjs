// Local handles only. No recursive walk, file contents, network or persistent paths.
export const LOCAL_PAGE_SIZE = 100;
export const LOCAL_SELECTION_LIMIT = 1500;

export function directory(handle) {
  if (handle.kind === "directory") return {
    name: handle.name,
    async *entries() {
      for await (const child of handle.values()) yield child.kind === "directory"
        ? {name: child.name, directory: () => directory(child)}
        : {name: child.name, file: () => child.getFile()};
    }
  };
  if (!handle.isDirectory) throw new Error("directory_required");
  return {
    name: handle.name,
    async *entries() {
      const reader = handle.createReader();
      while (true) {
        const batch = await new Promise((resolve, reject) => reader.readEntries(resolve, reject));
        if (!batch.length) return;
        for (const child of batch) yield child.isDirectory
          ? {name: child.name, directory: () => directory(child)}
          : {name: child.name, file: () => new Promise((resolve, reject) => child.file(resolve, reject))};
      }
    }
  };
}

export async function page(iterator, size = LOCAL_PAGE_SIZE) {
  const entries = [];
  for (let i = 0; i < size; i++) {
    const next = await iterator.next();
    if (next.done) return {entries, done: true};
    entries.push(next.value);
  }
  return {entries, done: false};
}

export function openLocalFolder(handle, {onReview, source = "", onError = () => {}, onClose = () => {}}) {
  const root = directory(handle), selected = new Map();
  let trail = [{folder: root, path: root.name}], iterator, busy = false, generation = 0, closed = false;
  const el = (tag, text, cls) => {
    const n = document.createElement(tag);
    if (text !== undefined) n.textContent = text;
    if (cls) n.className = cls;
    return n;
  };
  const dialog = el("dialog", undefined, "local-folder-dialog");
  dialog.setAttribute("aria-labelledby", "local-folder-title");
  const title = el("h2", "Ordner lokal vorbereiten"); title.id = "local-folder-title";
  const note = el("p", "Öffne Unterordner und wähle gezielt Dateien aus. Hier wird nichts hochgeladen. Pro Seite werden höchstens 100 Einträge angezeigt.");
  const crumbs = el("nav", undefined, "local-folder-crumbs"); crumbs.setAttribute("aria-label", "Lokaler Ordner");
  const status = el("p", ""); status.setAttribute("role", "status");
  const list = el("ul", undefined, "plain-list local-folder-rows");
  const actions = el("div", undefined, "local-folder-actions");
  function button(label, callback) {
    const b = el("button", label, "button outline"); b.type = "button"; b.addEventListener("click", callback); return b;
  }
  const next = button("Weitere 100 Einträge", () => void load(false));
  const first = button("Zum Ordneranfang", () => void load(true));
  const review = button("Auswahl sichten", async () => {
    if (busy || !selected.size) return;
    const ticket = generation; busy = true; update(); status.textContent = "Auswahl wird vorbereitet …";
    try {
      const files = [];
      for (const [relative, entry] of selected) {
        const file = await entry.file(); // File metadata/reference; contents remain untouched.
        if (closed || ticket !== generation) return;
        files.push({file, relative});
      }
      close();
      await onReview({files, name: root.name, source, incomplete: false});
    } catch { if (!closed) { busy = false; status.textContent = "Eine Datei ist nicht mehr lesbar. Prüfe die Auswahl oder öffne den Ordner erneut."; update(); } }
  });
  const cancel = button("Abbrechen", close);
  review.classList.remove("outline"); review.classList.add("primary");
  actions.append(first, next, review, cancel);
  dialog.append(title, note, crumbs, status, list, actions);
  const opener = document.activeElement;
  function close() {
    if (closed) return;
    closed = true; generation++; selected.clear(); iterator?.return?.(); dialog.close(); dialog.remove(); trail = []; list.replaceChildren(); onClose(); opener?.focus();
  }
  function update() {
    review.disabled = busy || !selected.size;
    review.textContent = selected.size ? `${selected.size} ${selected.size === 1 ? "Datei" : "Dateien"} sichten` : "Auswahl sichten";
    first.disabled = next.disabled = busy;
    list.inert = crumbs.inert = busy;
  }
  async function load(reset) {
    if (busy || closed) return;
    busy = true; update(); const ticket = ++generation;
    const current = trail.at(-1);
    if (reset) { iterator?.return?.(); iterator = current.folder.entries()[Symbol.asyncIterator](); }
    try {
      const result = await page(iterator);
      if (closed || ticket !== generation) return;
      crumbs.replaceChildren(...trail.map((part, index) => {
        const b = button(part.folder.name, () => { if (busy) return; trail = trail.slice(0, index + 1); void load(true); });
        if (index === trail.length - 1) b.setAttribute("aria-current", "location");
        return b;
      }));
      list.replaceChildren(...result.entries.map(entry => {
        const row = el("li");
        if (entry.directory) {
          const b = button(entry.name, () => {
            if (busy) return;
            if (trail.length >= 32) { status.textContent = "Öffne diesen tiefen Unterordner direkt als Ausgangsordner."; return; }
            trail.push({folder: entry.directory(), path: current.path + "/" + entry.name}); void load(true);
          });
          b.setAttribute("aria-label", "Ordner öffnen: " + entry.name); row.append(b, el("span", "Ordner"));
        } else {
          const path = current.path + "/" + entry.name, label = el("label"), check = el("input");
          check.type = "checkbox"; check.checked = selected.has(path);
          check.addEventListener("change", () => {
            if (check.checked && selected.size >= LOCAL_SELECTION_LIMIT) {
              check.checked = false; status.textContent = "Die Auswahl ist auf 1.500 Dateien begrenzt. Sichere dieses Paket zuerst zur Sichtung."; return;
            }
            if (check.checked) selected.set(path, entry); else selected.delete(path);
            update();
          });
          label.append(check, el("span", entry.name)); row.append(label);
        }
        return row;
      }));
      next.hidden = result.done;
      status.textContent = result.entries.length ? "Nur dieser Ordner · Auswahl bleibt beim Wechsel erhalten." : "Keine weiteren Einträge in diesem Ordner.";
    } catch { if (!closed) { list.replaceChildren(); next.hidden = true; status.textContent = "Der Ordner konnte nicht gelesen werden. Öffne ihn erneut oder wähle einen anderen Ordner."; onError(); } }
    finally { if (!closed && ticket === generation) { busy = false; update(); } }
  }
  dialog.addEventListener("cancel", event => { event.preventDefault(); close(); });
  document.body.append(dialog); dialog.showModal(); void load(true);
  return {close};
}
