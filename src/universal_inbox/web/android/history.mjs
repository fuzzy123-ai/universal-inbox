import {formatOf, mountPreview, preparePreview} from "../file-preview.mjs";

const FILE_LIMIT = 64 * 1024 ** 2;

export function connectHistory({element, api, sizeLabel, confirmationTime}) {
  const dialog = element("history-detail");
  const output = element("history-preview-content");
  const feedback = element("history-feedback");
  const preview = element("history-preview");
  const download = element("history-download");
  let current;

  function release() {
    if (!current) return;
    current.dispose?.();
    current.controller.abort();
    const anchor = current.opener.isConnected ? current.opener : element("upload-history").querySelector("summary");
    current = null;
    output.replaceChildren();
    anchor.focus();
  }
  element("history-close").addEventListener("click", () => dialog.close());
  dialog.addEventListener("close", release);

  function request(job, path, extra = {}) {
    return api("history" + path, {signal: job.controller.signal,
      headers: {"X-Inbox-Receipt": job.entry.receipt, ...extra}});
  }

  async function read(job, kind, max) {
    if (kind !== "text" && job.blob) {
      if (job.blob.size > max) throw new Error("limit");
      return job.blob;
    }
    const extra = kind === "text" ? {Range: "bytes=0-" + (max - 1)} : {};
    const response = await request(job, "/file", extra);
    const length = Number(response.headers.get("content-length"));
    if (!response.ok || (kind === "text" && job.size > max && response.status !== 206)
        || length > max) throw new Error("unavailable");
    const blob = await response.blob();
    if (blob.size > max) throw new Error("limit");
    if (kind !== "text") job.blob = blob;
    return blob;
  }

  async function withFile(action) {
    const job = current;
    if (!job || job.busy) return;
    job.busy = true;
    preview.disabled = download.disabled = true;
    feedback.textContent = "Datei wird geladen …";
    try {
      await action(job);
      if (current === job) feedback.textContent = "";
    } catch {
      if (current === job && !job.controller.signal.aborted) {
        feedback.textContent = "Die Datei konnte nicht geöffnet werden. Prüfe die Verbindung oder lade das Original herunter.";
      }
    } finally {
      if (current === job) {
        job.busy = false;
        preview.disabled = download.disabled = false;
      }
    }
  }

  preview.addEventListener("click", () => withFile(async job => {
    const model = await preparePreview({size_bytes: job.size}, job.format,
      (kind, max) => read(job, kind, max), job.controller.signal);
    if (current !== job || job.controller.signal.aborted) return;
    job.dispose?.();
    job.dispose = mountPreview(output, model, {expanded: true});
    preview.hidden = true;
  }));
  download.addEventListener("click", () => withFile(async job => {
    const blob = await read(job, "original", FILE_LIMIT);
    if (current !== job || job.controller.signal.aborted) return;
    const url = URL.createObjectURL(blob.slice(0, blob.size, "application/octet-stream"));
    const link = document.createElement("a");
    link.href = url;
    link.download = job.entry.filename;
    dialog.append(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 30_000);
  }));

  return async (entry, opener) => {
    if (dialog.open || current) return;
    const job = {entry, opener, controller: new AbortController(), format: formatOf(entry.filename), size: entry.size};
    current = job;
    element("history-name").textContent = entry.filename;
    element("history-time").textContent = confirmationTime.format(new Date(entry.confirmedAt));
    element("history-result").textContent = entry.duplicate ? "Bereits vorhanden" : "Upload bestätigt";
    element("history-size").textContent = Number.isFinite(job.size) ? sizeLabel(job.size) : "Größe nicht erfasst";
    feedback.textContent = "";
    preview.hidden = download.hidden = true;
    preview.disabled = download.disabled = false;
    dialog.showModal();
    if (!/^[A-Za-z0-9_-]{43}$/.test(entry.receipt || "")) {
      feedback.textContent = "Für diesen älteren Upload ist nur der Verlaufeintrag verfügbar.";
      return;
    }
    try {
      const result = await request(job, "");
      if (current !== job) return;
      if (result.status === 404) {
        feedback.textContent = "Das Original ist für diese Anmeldung nicht verfügbar.";
        return;
      }
      if (!result.ok) throw new Error("unavailable");
      const model = await result.json();
      if (current !== job) return;
      if (!model.available) {
        feedback.textContent = "Das Original ist nicht mehr verfügbar.";
        return;
      }
      job.size = model.size_bytes;
      element("history-size").textContent = sizeLabel(job.size);
      preview.hidden = !["pdf", "image", "text"].includes(job.format?.kind);
      download.hidden = false;
    } catch {
      if (current === job && !job.controller.signal.aborted) feedback.textContent = "Die Verfügbarkeit konnte nicht geprüft werden.";
    }
  };
}
