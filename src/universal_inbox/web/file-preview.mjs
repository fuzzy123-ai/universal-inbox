const MiB = 1024 * 1024;
const previewLimits = {pdf: 64 * MiB, image: 32 * MiB, model: 16 * MiB, office: 24 * MiB, media: 64 * MiB};
const images = {
  ".png": ["image/png", bytes => bytes[0] === 137 && ascii(bytes, 1, 4) === "PNG"],
  ".jpg": ["image/jpeg", bytes => bytes[0] === 255 && bytes[1] === 216 && bytes[2] === 255],
  ".jpeg": ["image/jpeg", bytes => bytes[0] === 255 && bytes[1] === 216 && bytes[2] === 255],
  ".gif": ["image/gif", bytes => /^GIF8[79]a$/.test(ascii(bytes, 0, 6))],
  ".webp": ["image/webp", bytes => ascii(bytes, 0, 4) === "RIFF" && ascii(bytes, 8, 12) === "WEBP"],
  ".bmp": ["image/bmp", bytes => ascii(bytes, 0, 2) === "BM"],
  ".avif": ["image/avif", bytes => ascii(bytes, 4, 8) === "ftyp" && /avif|avis/.test(ascii(bytes, 8, 32))],
};
const media = {
  ".wav": ["audio/wav", bytes => ascii(bytes, 0, 4) === "RIFF" && ascii(bytes, 8, 12) === "WAVE"],
  ".mp3": ["audio/mpeg", bytes => ascii(bytes, 0, 3) === "ID3" || (bytes[0] === 255 && (bytes[1] & 224) === 224)],
  ".ogg": ["audio/ogg", bytes => ascii(bytes, 0, 4) === "OggS"],
  ".opus": ["audio/ogg", bytes => ascii(bytes, 0, 4) === "OggS"],
  ".flac": ["audio/flac", bytes => ascii(bytes, 0, 4) === "fLaC"],
  ".mp4": ["video/mp4", bytes => ascii(bytes, 4, 8) === "ftyp"],
  ".m4a": ["audio/mp4", bytes => ascii(bytes, 4, 8) === "ftyp"],
  ".mov": ["video/quicktime", bytes => ascii(bytes, 4, 8) === "ftyp"],
  ".webm": ["video/webm", bytes => ascii(bytes, 0, 4) === "\x1a\x45\xdf\xa3"],
};
const modelSuffixes = [".obj", ".stl", ".glb", ".gltf", ".dxf"];
const officeSuffixes = [".docx", ".xlsx", ".pptx", ".odt", ".ods", ".odp", ".zip"];
const textSuffixes = [".txt", ".md", ".markdown", ".csv", ".tsv", ".json", ".xml", ".eml", ".ics", ".vcf"];
const archiveSuffixes = [".doc", ".xls", ".ppt", ".tif", ".tiff"];
export const previewRules = [
  ["PDF", "Seitenvorschau · bis 64 MiB"],
  ["Bilder", "PNG, JPEG, GIF, WebP, BMP, AVIF · bis 32 MiB"],
  ["2D-Zeichnungen", "ASCII-DXF · Linien, Polylinien, Kreise und Bögen"],
  ["3D-Geometrie", "OBJ, STL, GLB und eigenständige glTF-Dateien · bis 16 MiB"],
  ["Office und ZIP", "DOCX, XLSX, PPTX, ODT, ODS, ODP als Text, ZIP als Dateiliste · bis 24 MiB"],
  ["Weitere Office-Dateien und TIFF", "DOC, XLS, PPT und TIFF mit geprüftem Paperless-Archiv-PDF"],
  ["Text und Nachrichten", "TXT, Markdown, CSV, TSV, JSON, XML, EML, ICS, VCF"],
  ["Audio und Video", "WAV, MP3, Ogg, Opus, FLAC, MP4, M4A, MOV, WebM · bis 64 MiB, je nach Browser-Codec"],
];

const here = new URL("./vendor/pdfjs/", import.meta.url);
const ascii = (bytes, begin, end) => String.fromCharCode(...bytes.subarray(begin, end));

export function formatOf(filename) {
  const suffix = /\.[a-z0-9]+$/i.exec(filename)?.[0].toLowerCase() || "";
  if (suffix === ".pdf") return {kind: "pdf", suffix};
  if (Object.hasOwn(images, suffix)) return {kind: "image", suffix};
  if (Object.hasOwn(media, suffix)) return {kind: "media", suffix};
  if (modelSuffixes.includes(suffix)) return {kind: "model", suffix};
  if (officeSuffixes.includes(suffix)) return {kind: "office", suffix};
  if (textSuffixes.includes(suffix)) return {kind: "text", suffix};
  if (archiveSuffixes.includes(suffix)) return {kind: "archive", suffix};
  return null;
}

async function pdfPreview(blob, signal) {
  if (blob.size > previewLimits.pdf) throw new Error("preview_limit");
  const data = new Uint8Array(await blob.arrayBuffer());
  if (ascii(data, 0, 5) !== "%PDF-") throw new Error("invalid_preview");
  signal.throwIfAborted();
  const pdfjs = await import("./vendor/pdfjs/pdf.min.mjs");
  signal.throwIfAborted();
  pdfjs.GlobalWorkerOptions.workerSrc = new URL("pdf.worker.min.mjs", here).href;
  const loading = pdfjs.getDocument({
    data, enableXfa: false, isEvalSupported: false, disableFontFace: true, useWasm: false,
    isOffscreenCanvasSupported: false, maxImageSize: 32_000_000, canvasMaxAreaInBytes: 64 * MiB,
    cMapUrl: new URL("cmaps/", here).href, cMapPacked: true,
    standardFontDataUrl: new URL("standard_fonts/", here).href,
    wasmUrl: new URL("wasm/", here).href,
  });
  const dispose = () => { void loading.destroy().catch(() => {}); };
  signal.addEventListener("abort", dispose, {once: true});
  try {
    const doc = await loading.promise;
    signal.throwIfAborted();
    return {kind: "pdf", doc, annotationMode: pdfjs.AnnotationMode.DISABLE};
  } catch (error) {
    signal.removeEventListener("abort", dispose);
    dispose();
    if (error?.name === "PasswordException") throw new Error("password_pdf");
    throw error;
  }
}

export async function preparePreview(item, format, read, signal) {
  const {kind, suffix} = format;
  if (previewLimits[kind] && item.size_bytes > previewLimits[kind]) throw new Error("preview_limit");
  if (kind === "text") {
    const blob = await read("text", 128 * 1024);
    const bytes = await blob.arrayBuffer();
    const truncated = item.size_bytes > bytes.byteLength;
    const text = new TextDecoder("utf-8", {fatal: true}).decode(bytes, {stream: truncated}).replace(/\r\n?/g, "\n");
    if (!text.trim() || /[\u0000-\u0008\u000e-\u001f]/.test(text)) throw new Error("invalid_preview");
    return {kind: "text", text: text.slice(0, 32_768), truncated: truncated || text.length > 32_768, label: ""};
  }
  const blob = await read(kind === "archive" ? "archive" : "original", previewLimits[kind] || previewLimits.pdf);
  signal.throwIfAborted();
  if (kind === "pdf" || kind === "archive") {
    const result = await pdfPreview(blob, signal);
    return {...result, label: kind === "archive" ? "PDF aus Paperless" : ""};
  }
  if (kind === "image" || kind === "media") {
    const [mime, check] = (kind === "image" ? images : media)[suffix];
    const head = new Uint8Array(await blob.slice(0, 32).arrayBuffer());
    if (!check(head)) throw new Error("invalid_preview");
    signal.throwIfAborted();
    const url = URL.createObjectURL(blob.slice(0, blob.size, mime));
    signal.addEventListener("abort", () => URL.revokeObjectURL(url), {once: true});
    return {kind, url, mime};
  }
  const data = await blob.arrayBuffer();
  signal.throwIfAborted();
  if (kind === "office") {
    const {readOffice} = await import("./office-preview.mjs");
    return readOffice(data, suffix, signal);
  }
  const {readModel, drawModel} = await import("./model-preview.mjs");
  signal.throwIfAborted();
  return {...readModel(data, suffix), drawModel};
}

function element(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text) node.textContent = text;
  return node;
}

function action(label, run) {
  const button = element("button", "button outline", label);
  button.type = "button";
  button.addEventListener("click", run);
  return button;
}

function mountPdf(container, preview, expanded) {
  const canvas = element("canvas", "preview-canvas pdf-canvas");
  canvas.setAttribute("role", "img");
  const label = element("span", "preview-caption");
  label.setAttribute("aria-live", "polite");
  let number = 1, current, sequence = 0;
  const previous = action("Zurück", () => { number--; void render(); });
  const next = action("Weiter", () => { number++; void render(); });
  const nav = element("div", "preview-controls");
  nav.append(previous, label, next);
  container.append(nav, canvas);
  async function render() {
    const active = ++sequence;
    current?.cancel();
    previous.disabled = number <= 1;
    next.disabled = number >= preview.doc.numPages;
    label.textContent = "Seite " + number + " von " + preview.doc.numPages;
    canvas.setAttribute("aria-label", label.textContent);
    try {
      const page = await preview.doc.getPage(number);
      if (active !== sequence) return;
      const original = page.getViewport({scale: 1});
      if (!(original.width > 0 && original.height > 0)) throw new Error("page_size");
      const max = expanded ? 1700 : 620;
      const viewport = page.getViewport({scale: Math.min(max / original.width, max * 1.4 / original.height, 3)});
      canvas.width = Math.max(1, Math.ceil(viewport.width));
      canvas.height = Math.max(1, Math.ceil(viewport.height));
      current = page.render({canvas, canvasContext: canvas.getContext("2d"), viewport, annotationMode: preview.annotationMode});
      await current.promise;
      if (active === sequence) canvas.hidden = false;
    } catch {
      if (active === sequence) {
        canvas.hidden = true;
        label.textContent += " · Seite konnte nicht dargestellt werden";
      }
    }
  }
  void render();
  return () => { sequence++; current?.cancel(); };
}

function mountGeometry(container, preview, expanded) {
  const canvas = element("canvas", "preview-canvas geometry-canvas");
  canvas.width = expanded ? 1000 : 520;
  canvas.height = expanded ? 650 : 310;
  canvas.setAttribute("role", "img");
  canvas.setAttribute("aria-label", preview.kind === "drawing" ? "2D-Zeichnung" : "3D-Geometrie");
  let yaw = 0.52, pitch = -0.35;
  const draw = () => preview.drawModel(canvas, preview, yaw, pitch);
  container.append(canvas);
  if (preview.kind === "model") {
    const nav = element("div", "preview-controls");
    const rotate = step => { yaw += step; draw(); };
    nav.append(action("Links drehen", () => rotate(-0.45)), action("Rechts drehen", () => rotate(0.45)),
      action("Zurücksetzen", () => { yaw = 0.52; pitch = -0.35; draw(); }));
    container.append(nav, element("p", "preview-caption", "Geometrie ohne Materialien und Animationen"));
    if (expanded) {
      canvas.classList.add("is-rotatable");
      let pointer;
      canvas.addEventListener("pointerdown", event => {
        if (!event.isPrimary || event.button !== 0) return;
        pointer = {id: event.pointerId, x: event.clientX, y: event.clientY};
        canvas.setPointerCapture(event.pointerId);
      });
      let frame = 0;
      canvas.addEventListener("pointermove", event => {
        if (pointer?.id !== event.pointerId) return;
        yaw += (event.clientX - pointer.x) / 100;
        pitch = Math.max(-1.55, Math.min(1.55, pitch + (event.clientY - pointer.y) / 100));
        pointer.x = event.clientX;
        pointer.y = event.clientY;
        if (!frame) frame = requestAnimationFrame(() => { frame = 0; draw(); });
      });
      canvas.addEventListener("lostpointercapture", () => { pointer = null; });
      draw();
      return () => cancelAnimationFrame(frame);
    }
  } else {
    container.append(element("p", "preview-caption", "DXF · Linien, Polylinien, Kreise und Bögen"));
  }
  draw();
  return () => {};
}

export function mountPreview(container, preview, {expanded = false} = {}) {
  container.replaceChildren();
  if (preview.label) container.append(element("p", "preview-caption", preview.label));
  if (preview.kind === "pdf") return mountPdf(container, preview, expanded);
  if (preview.kind === "model" || preview.kind === "drawing") return mountGeometry(container, preview, expanded);
  if (preview.kind === "text") {
    container.append(element("pre", "preview-document-text", preview.text));
    if (preview.truncated) container.append(element("p", "preview-caption", "Die Vorschau wurde gekürzt."));
  } else {
    const tag = preview.kind === "image" ? "img" : preview.mime.startsWith("audio/") ? "audio" : "video";
    const rendered = element(tag, "preview-media");
    if (tag === "img") rendered.alt = "Dateivorschau";
    else {
      rendered.controls = true;
      rendered.preload = "metadata";
      if (tag === "video") rendered.playsInline = true;
    }
    rendered.addEventListener("error", () => {
      if (rendered.isConnected) rendered.replaceWith(element("p", "preview-caption", "Dieses Bild oder Medienformat konnte der Browser nicht darstellen."));
    }, {once: true});
    rendered.src = preview.url;
    container.append(rendered);
    return () => { rendered.removeAttribute("src"); };
  }
  return () => {};
}
