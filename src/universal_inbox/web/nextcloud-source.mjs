const folderErrors = {
  access_denied: "Auf diesen Ordner kann nicht zugegriffen werden.",
  incomplete: "Die Ordnerliste ist unvollständig. Lade den Ordner erneut.",
  unavailable: "Dieser Ordner ist derzeit nicht verfügbar."
};

export const nextcloudErrors = {
  import_nextcloud_access_denied: "Nextcloud hat den Zugriff abgelehnt. Prüfe Anmeldung oder Ordnerzugriff.",
  import_nextcloud_unavailable: "Nextcloud ist derzeit nicht erreichbar. Versuche es erneut.",
  import_nextcloud_incomplete: "Nextcloud hat eine unvollständige Antwort geliefert. Versuche es erneut.",
  import_nextcloud_disconnected: "Die Nextcloud-Verbindung wurde getrennt. Melde dich erneut an.",
  import_nextcloud_busy: "Nextcloud bearbeitet gerade eine Anfrage. Versuche es gleich erneut.",
  import_nextcloud_limit: "Dieser Ordner ist zu groß für die Sichtung. Wähle einen kleineren Ordner."
};

function element(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text) node.textContent = text;
  return node;
}

function button(text, action, className = "button outline") {
  const node = element("button", className, text);
  node.type = "button";
  node.addEventListener("click", action);
  return node;
}

function field(label, type) {
  const caption = element("label", "import-field", label);
  const input = element("input");
  input.type = type;
  input.required = true;
  input.autocomplete = "off";
  caption.append(input);
  return [caption, input];
}

export function createNextcloudSource({
  container, request, onReview, onConnectionChange = () => {}, onFolderOpened = () => {}, onPending = () => {}
}) {
  let config, listing, work, cleared = false;
  const title = element("h2", "", "Nextcloud");
  title.id = "import-nextcloud-heading";
  container.setAttribute("aria-labelledby", title.id);
  const origin = element("p", "import-note");
  const status = element("p", "import-status");
  status.setAttribute("role", "status");
  const disconnect = button("Verbindung trennen", () => changeConnection(false, {}));
  const heading = element("div", "import-nextcloud-heading");
  const service = element("div");
  service.append(title, origin);
  heading.append(service, disconnect);

  const form = element("form");
  form.autocomplete = "off";
  const [usernameLabel, username] = field("Nextcloud-Anmeldename", "text");
  username.autocapitalize = "none";
  username.spellcheck = false;
  const [passwordLabel, password] = field("App-Passwort", "password");
  const connect = element("button", "button primary", "Verbinden");
  connect.type = "submit";
  const credentials = element("div", "import-toolbar import-nextcloud-credentials");
  credentials.append(usernameLabel, passwordLabel, connect);
  form.append(credentials, element("p", "import-note",
    "Nach einem Neustart der Inbox ist eine neue Anmeldung nötig."));
  form.addEventListener("submit", event => {
    event.preventDefault();
    const data = {username: username.value, app_password: password.value};
    password.value = "";
    if (!config?.connected) changeConnection(true, data);
  });

  const navigator = element("div");
  const open = button("Ordner öffnen", () => loadFolder());
  const retry = button("Ordner erneut laden", () => loadFolder(listing?.folder.id));
  const crumbs = element("nav", "import-nextcloud-crumbs");
  crumbs.setAttribute("aria-label", "Nextcloud-Ordnerpfad");
  const review = button("Dateien dieses Ordners sichten", startReview, "button primary");
  const scope = element("p", "import-note");
  const direct = element("div", "import-nextcloud-direct");
  direct.append(scope, review);
  const folders = element("ul", "plain-list import-nextcloud-folders");
  folders.setAttribute("aria-label", "Nextcloud-Unterordner");
  const empty = element("p", "import-note", "Dieser Ordner enthält keine Unterordner.");
  const back = button("Zurück", () => loadFolder(listing.folder.id, listing.page.index - 1));
  back.setAttribute("aria-label", "Vorherige Ordnerseite");
  const forward = button("Weiter", () => loadFolder(listing.folder.id, listing.page.index + 1));
  forward.setAttribute("aria-label", "Nächste Ordnerseite");
  const pageLabel = element("span", "import-note");
  pageLabel.setAttribute("role", "status");
  pageLabel.tabIndex = -1;
  const pager = element("nav", "import-pager");
  pager.setAttribute("aria-label", "Nextcloud-Ordnerseiten");
  pager.append(back, pageLabel, forward);
  navigator.append(open, crumbs, direct, retry, folders, empty, pager);
  container.replaceChildren(heading, form, status, navigator);

  function setStatus(text, tone = "") {
    status.textContent = text;
    status.dataset.tone = tone;
  }

  function render() {
    const configured = Boolean(config?.configured);
    const connected = configured && config.connected;
    const busy = Boolean(work);
    container.hidden = !configured;
    origin.textContent = configured ? config.origin : "";
    disconnect.hidden = !connected;
    form.hidden = connected;
    navigator.hidden = !connected;
    open.hidden = Boolean(listing);
    const readable = listing?.status === "available";
    direct.hidden = !readable;
    retry.hidden = !listing;
    empty.hidden = !readable || listing.folders.length > 0;
    pager.hidden = !readable || listing.page.count <= 1;
    for (const control of [disconnect, username, password, connect, open, retry, review,
      ...crumbs.querySelectorAll("button"), ...folders.querySelectorAll("button")]) {
      control.disabled = busy;
    }
    back.disabled = busy || !listing || listing.page.index === 0;
    forward.disabled = busy || !listing || listing.page.index + 1 >= listing.page.count;
    navigator.setAttribute("aria-busy", String(busy));
  }

  function drawFolder(next) {
    listing = next;
    const ancestors = next?.breadcrumbs || [];
    crumbs.replaceChildren(...ancestors.map(({id, name}, index) => {
      const label = name || "Nextcloud";
      if (index < ancestors.length - 1) return button(label, () => loadFolder(id), "link-button");
      const current = element("span", "", label);
      current.setAttribute("aria-current", "location");
      current.tabIndex = -1;
      return current;
    }));
    folders.replaceChildren(...(next?.folders || []).map(({id, name}) => {
      const row = element("li");
      row.append(button(name, () => loadFolder(id), "button outline"));
      return row;
    }));
    folders.scrollTop = 0;
    const count = next?.file_count;
    scope.textContent = count === undefined ? "" : count + (count === 1 ? " Datei" : " Dateien") +
      " direkt in diesem Ordner. Unterordner lassen sich einzeln öffnen.";
    const page = next?.page;
    pageLabel.textContent = page
      ? "Seite " + (page.index + 1) + " von " + page.count + " · " + page.total + " Unterordner"
      : "";
    render();
  }

  function run(loading, operation, success, failure) {
    if (!config?.configured || work || cleared || container.inert) return;
    const controller = new AbortController();
    work = controller;
    const settle = () => {
      if (work !== controller) return false;
      work = null;
      onPending(null);
      render();
      return !controller.signal.aborted;
    };
    setStatus(loading, "busy");
    onPending(operation(controller.signal).then(result => {
      if (settle()) success(result);
    }, error => {
      if (!settle()) return;
      if (error.message === "import_nextcloud_disconnected") {
        applyConnection(false);
        onConnectionChange(false);
      }
      setStatus(Object.hasOwn(nextcloudErrors, error.message) ? nextcloudErrors[error.message] : failure, "error");
    }));
    render();
  }

  function applyConnection(connected) {
    config = {...config, connected};
    username.value = "";
    password.value = "";
    drawFolder(null);
    setStatus(connected ? "Mit Nextcloud verbunden." : "Nextcloud-Verbindung getrennt.");
  }

  function changeConnection(connected, data) {
    if (connected === config?.connected) return;
    const action = connected ? "connect" : "disconnect";
    run(connected ? "Verbindung wird geprüft …" : "Verbindung wird getrennt …", signal =>
      request("import/nextcloud/" + action, {method: "POST", data, signal}), result => {
      applyConnection(result.connected);
      onConnectionChange(result.connected);
    }, connected ? "Die Anmeldung ist fehlgeschlagen. Prüfe deine Angaben."
      : "Die Verbindung konnte nicht getrennt werden. Versuche es erneut.");
    // The API helper serializes the request body before returning its promise.
    if (connected) data.app_password = "";
  }

  function loadFolder(id, page) {
    const query = new URLSearchParams();
    if (id) query.set("folder", id);
    if (Number.isInteger(page)) query.set("page", page);
    const params = query.toString();
    const path = "import/nextcloud/folder" + (params ? "?" + params : "");
    run("Ordner wird geladen …", signal =>
      request(path, {signal}), next => {
      const changedFolder = next.folder.id !== listing?.folder.id;
      const changedPage = next.page?.index !== listing?.page?.index;
      drawFolder(next);
      const failure = folderErrors[next.status];
      setStatus(failure || "", failure ? "error" : "");
      if (changedFolder) crumbs.querySelector("[aria-current]")?.focus();
      else if (changedPage) pageLabel.focus();
      if (page === undefined) onFolderOpened();
    }, "Ordner konnte nicht geladen werden. Versuche es erneut.");
  }

  function startReview() {
    if (listing?.status !== "available") return;
    const data = {folder: listing.folder.id};
    run("Dateiliste wird zur Sichtung geöffnet …", signal =>
      request("import/nextcloud/review", {method: "POST", data, signal}), next => {
      setStatus("Dateiliste zur Sichtung geöffnet.");
      onReview(next);
    }, "Dateiliste konnte nicht zur Sichtung geöffnet werden. Versuche es erneut.");
  }

  function hide() {
    if (work) {
      work.abort();
      work = null;
      onPending(null);
    }
    username.value = "";
    password.value = "";
    setStatus("");
    drawFolder(null);
  }

  render();
  return {
    update(next) {
      const changed = next?.origin !== config?.origin || next?.connected !== config?.connected;
      config = next;
      if (changed) hide();
      else render();
    },
    hide,
    clear() {
      cleared = true;
      config = null;
      hide();
      container.replaceChildren();
    }
  };
}
