const folderErrors = {
  access_denied: "Auf diesen Ordner kann nicht zugegriffen werden.",
  incomplete: "Die Ordnerliste konnte nicht vollständig erfasst werden.",
  unavailable: "Dieser Ordner ist nicht verfügbar. Lade ihn erneut oder öffne den Ausgangsordner.",
  import_filesystem_limit: "Dieser Ordner überschreitet das Limit für die Sichtung. Wähle beim Start einen kleineren Ausgangsordner."
};

function folderProblem(listing) {
  const reason = Object.hasOwn(folderErrors, listing.error_code) ? listing.error_code : listing.status;
  if (reason !== "incomplete") return folderErrors[reason];
  const {unreadable, page} = listing;
  const detail = unreadable === 1 ? "1 Eintrag konnte nicht gelesen werden."
    : unreadable > 1 ? unreadable + " Einträge konnten nicht gelesen werden." : folderErrors.incomplete;
  return detail + (page.total > 0 ? " Verfügbare Unterordner lassen sich öffnen."
    : " Lade den Ordner erneut.");
}

export const filesystemErrors = {
  import_filesystem_access_denied: "Auf diesen Ordner oder diese Datei kann nicht zugegriffen werden.",
  import_filesystem_unavailable: "Der lokale Ordner oder die Datei ist nicht mehr verfügbar.",
  import_filesystem_incomplete: "Der lokale Ordner konnte nicht vollständig gelesen werden.",
  import_filesystem_limit: "Diese Sichtung überschreitet das Limit für lokale Ordner.",
  import_filesystem_busy: "Der lokale Ordner wird gerade gelesen. Versuche es gleich erneut."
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

function namedButton(name, action, className) {
  const node = button("", action, className);
  node.append(element("bdi", "", name));
  return node;
}

export function createFilesystemSource({container, request, onReview, onFolderOpened, onPending}) {
  let config, listing, work, cleared = false;
  const title = element("h2", "", "Lokaler Ordner");
  title.id = "import-filesystem-heading";
  container.setAttribute("aria-labelledby", title.id);
  const rootName = element("p", "import-note");
  rootName.dir = "auto";
  const identity = element("div");
  identity.append(title, rootName);
  const open = button("Ordner öffnen", () => loadFolder());
  const heading = element("div", "import-filesystem-heading");
  heading.append(identity, open);
  const status = element("p", "import-status");
  status.setAttribute("role", "status");

  const navigation = element("div");
  const crumbs = element("nav", "import-filesystem-crumbs");
  crumbs.setAttribute("aria-label", "Lokaler Ordnerpfad");
  const scope = element("p", "import-note");
  const review = button("Dateien dieses Ordners sichten", startReview, "button primary");
  const direct = element("div", "import-filesystem-direct");
  direct.append(scope, review);
  const exclusions = element("p", "import-note");
  const retry = button("Ordner erneut laden", () => loadFolder(
    listing.breadcrumbs.length > 1 ? listing.folder.id : undefined
  ));
  const folders = element("ul", "plain-list import-filesystem-folders");
  folders.setAttribute("aria-label", "Lokale Unterordner");
  const empty = element("p", "import-note", "Dieser Ordner enthält keine Unterordner.");
  const back = button("Zurück", () => loadFolder(listing.folder.id, listing.page.index - 1));
  back.setAttribute("aria-label", "Vorherige Ordnerseite");
  const forward = button("Weiter", () => loadFolder(listing.folder.id, listing.page.index + 1));
  forward.setAttribute("aria-label", "Nächste Ordnerseite");
  const pageLabel = element("span", "import-note");
  pageLabel.setAttribute("role", "status");
  pageLabel.tabIndex = -1;
  const pager = element("nav", "import-pager");
  pager.setAttribute("aria-label", "Lokale Ordnerseiten");
  pager.append(back, pageLabel, forward);
  navigation.append(crumbs, direct, exclusions, retry, folders, empty, pager);
  container.replaceChildren(heading, status, navigation);

  function setStatus(message, tone = "") {
    status.textContent = message;
    status.dataset.tone = tone;
  }

  function render() {
    const busy = Boolean(work);
    const readable = listing?.status === "available";
    const page = listing?.page;
    container.hidden = !config?.configured;
    rootName.textContent = config?.label || "";
    rootName.hidden = Boolean(listing);
    open.hidden = Boolean(listing);
    navigation.hidden = !listing;
    direct.hidden = !readable;
    exclusions.hidden = !exclusions.textContent;
    empty.hidden = !readable || listing.folders.length > 0;
    pager.hidden = !page || page.count <= 1;
    review.hidden = !readable || listing.file_count === 0;
    for (const control of [open, retry, review, ...crumbs.querySelectorAll("button"),
      ...folders.querySelectorAll("button")]) control.disabled = busy;
    back.disabled = busy || !page || page.index === 0;
    forward.disabled = busy || !page || page.index + 1 >= page.count;
    navigation.setAttribute("aria-busy", String(busy));
  }

  function drawFolder(next) {
    listing = next;
    const ancestors = next?.breadcrumbs || [];
    crumbs.replaceChildren(...ancestors.map(({id, name}, index) => {
      if (index < ancestors.length - 1) return namedButton(name, () => loadFolder(id), "link-button");
      const current = element("bdi", "", name);
      current.setAttribute("aria-current", "location");
      current.tabIndex = -1;
      return current;
    }));
    folders.replaceChildren(...(next?.folders || []).map(({id, name}) => {
      const row = element("li");
      row.append(namedButton(name, () => loadFolder(id)));
      return row;
    }));
    folders.scrollTop = 0;
    const count = next?.file_count;
    scope.textContent = count === 0 ? "Keine Dateien direkt in diesem Ordner."
      : count ? count + (count === 1 ? " Datei direkt in diesem Ordner." : " Dateien direkt in diesem Ordner.") : "";
    const skipped = [
      [next?.excluded?.links, "Verknüpfungen"],
      [next?.excluded?.sync_metadata, "Sync-Metadaten"],
      [next?.excluded?.unsupported, "sonstige Einträge"]
    ].filter(([total]) => total).map(([total, label]) => total + " " + label);
    const complete = next?.status === "available";
    const exclusionLabel = complete ? "Ausgelassen" : "Bekannte Ausnahmen";
    exclusions.textContent = skipped.length ? exclusionLabel + " · " + skipped.join(" · ") : "";
    const page = next?.page;
    pageLabel.textContent = page
      ? "Seite " + (page.index + 1) + " von " + page.count + " · " + page.total
        + (complete ? " Unterordner" : " erfasste Unterordner") : "";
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
      if (settle()) failure(error.message);
    }));
    render();
  }

  function loadFolder(id, page) {
    const query = new URLSearchParams();
    if (id) query.set("folder", id);
    if (page !== undefined) query.set("page", page);
    const params = query.toString();
    run("Ordner wird geladen …", signal =>
      request("import/filesystem/folder" + (params ? "?" + params : ""), {signal}), next => {
      drawFolder(next);
      const failure = folderProblem(next);
      setStatus(failure || "", failure ? "error" : "");
      if (page === undefined) {
        crumbs.querySelector("[aria-current]")?.focus();
        onFolderOpened();
      } else pageLabel.focus();
    }, code => {
      handleFailure(code, "Ordner konnte nicht geladen werden. Öffne den Ausgangsordner erneut.");
      if (page === undefined) onFolderOpened();
    });
  }

  function startReview() {
    if (listing?.status !== "available" || !listing.file_count) return;
    const data = {folder: listing.folder.id};
    run("Dateiliste wird zur Sichtung geöffnet …", signal =>
      request("import/filesystem/review", {method: "POST", data, signal}), next => {
      setStatus("");
      onReview(next);
    }, code => {
      handleFailure(code, "Dateiliste konnte nicht zur Sichtung geöffnet werden. Öffne den Ordner erneut.");
      onFolderOpened();
    });
  }

  function handleFailure(code, fallback) {
    if (code !== "import_filesystem_busy" && code !== "import_filesystem_limit") {
      drawFolder(null);
      open.focus();
    }
    setStatus(Object.hasOwn(filesystemErrors, code) ? filesystemErrors[code] : fallback, "error");
  }

  function hide() {
    if (work) {
      work.abort();
      work = null;
      onPending(null);
    }
    setStatus("");
    drawFolder(null);
  }

  render();
  return {
    update(next) {
      const changed = next?.configured !== config?.configured || next?.label !== config?.label;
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
