const el = (tag, text = "") => Object.assign(document.createElement(tag), {textContent: text});

export function intakeHeader(details) {
  if (!details || !Object.keys(details).length) return "";
  const bytes = new TextEncoder().encode(JSON.stringify(details));
  if (bytes.length > 4125) throw new Error("intake-too-long");
  return btoa(String.fromCharCode(...bytes));
}

export function intakeEditor(filename, initial, save, loadTags) {
  const section = el("details");
  section.className = "intake-fields";
  const summary = el("summary", "Angaben hinzufügen");
  summary.setAttribute("aria-label", "Optionale Angaben für " + filename);
  const fields = el("div");
  const link = Object.assign(el("input"), {type: "url", maxLength: 1024, value: initial.link || "", placeholder: "https://…"});
  const note = Object.assign(el("textarea"), {maxLength: 1000, rows: 3, value: initial.note || ""});
  const tags = Object.assign(el("input"), {type: "text", maxLength: 590, value: (initial.tags || []).join(", "), placeholder: "Mit Komma trennen"});
  const picker = Object.assign(el("select"), {disabled: true});
  const chosen = new Map((initial.paperless_tags || []).map(tag => [tag.id, tag]));
  const added = el("div");
  added.className = "intake-tag-actions";
  const feedback = el("p", "Wähle Tags aus deiner Paperless-Verbindung.");
  feedback.setAttribute("role", "status");
  const refresh = Object.assign(el("button", "Paperless-Tags laden"), {type: "button", className: "button outline"});

  function label(text, control) {
    const field = el("label", text);
    field.append(control);
    return field;
  }

  function value() {
    const result = {};
    if (link.value.trim()) result.link = link.value.trim();
    if (note.value.trim()) result.note = note.value.trim();
    const names = Array.from(new Set(tags.value.split(",").map(tag => tag.trim()).filter(Boolean)));
    if (names.length) result.tags = names;
    if (chosen.size) result.paperless_tags = Array.from(chosen.values());
    return result;
  }

  function renderSelected() {
    added.replaceChildren(...Array.from(chosen.values(), tag => {
      const remove = Object.assign(el("button", tag.name + " entfernen"), {type: "button", className: "button outline"});
      remove.addEventListener("click", () => {
        chosen.delete(tag.id);
        renderSelected();
        changed();
        summary.focus();
      });
      return remove;
    }));
    for (const option of Array.from(picker.options).slice(1)) option.disabled = chosen.has(Number(option.value));
  }

  function changed() {
    const details = value();
    summary.textContent = Object.keys(details).length ? "Angaben bearbeiten" : "Angaben hinzufügen";
    return save(details);
  }

  for (const field of [link, note, tags]) field.addEventListener("input", changed);
  let catalogue = [];
  function setOptions() {
    picker.replaceChildren(new Option("Tag auswählen", ""), ...catalogue.map(tag => new Option(tag.name, String(tag.id))));
    picker.disabled = !catalogue.length;
    renderSelected();
  }
  picker.addEventListener("change", () => {
    const tag = catalogue.find(tag => tag.id === Number(picker.value));
    if (!tag) return;
    chosen.set(tag.id, tag);
    changed();
    setOptions();
  });
  refresh.addEventListener("click", async () => {
    refresh.disabled = true;
    feedback.textContent = "Paperless-Tags werden geladen …";
    try {
      const result = await loadTags();
      catalogue = result.tags || [];
      setOptions();
      feedback.textContent = ({
        denied: "Der Paperless-Dienstzugang darf keine Tags lesen.",
        unconfigured: "Paperless ist nicht verbunden.",
        partial: "Die ersten 500 verfügbaren Paperless-Tags werden angezeigt.",
        busy: "Paperless wird gerade abgefragt. Versuche es erneut.",
      })[result.state] || (result.state === "ready" ? (catalogue.length ? "" : "Keine Paperless-Tags verfügbar.")
        : "Paperless-Tags konnten nicht geladen werden.");
    } catch {
      feedback.textContent = "Paperless-Tags konnten nicht geladen werden.";
    } finally { refresh.disabled = false; }
  });
  setOptions();
  summary.textContent = Object.keys(value()).length ? "Angaben bearbeiten" : "Angaben hinzufügen";
  fields.append(label("Link", link), label("Begleitnotiz", note), label("Freie Tags", tags),
    refresh, label("Vorhandene Paperless-Tags", picker), added, feedback);
  section.append(summary, fields);

  function validate() {
    const details = value();
    let host;
    try { host = details.link ? new URL(details.link) : null; } catch { return "Gib einen vollständigen Link ein."; }
    if (host && (!/^https?:\/\//i.test(details.link) || host.username || host.password || /[\\\s]/.test(details.link))) {
      return "Gib einen HTTP- oder HTTPS-Link ohne Zugangsdaten ein.";
    }
    if ((details.tags?.length || 0) + chosen.size > 12 || details.tags?.some(tag => tag.length > 48)) {
      return "Gib höchstens 12 Tags mit jeweils höchstens 48 Zeichen für freie Tags ein.";
    }
    try { intakeHeader(details); } catch { return "Kürze die Begleitnotiz oder die Tags."; }
    return "";
  }

  return {section, validate, value};
}
