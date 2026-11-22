import {scanPdf} from "./scan-pdf.mjs";
import {connectCrop, suggestCrop} from "./crop.mjs";

const MAX_PAGES = 30;
const MAX_PHOTO_BYTES = 24 * 1024 ** 2;
const MAX_PHOTO_PIXELS = 30_000_000;
const MAX_PDF_BYTES = 50 * 1024 ** 2;
const LONG_EDGE = 2500;

function jpegSize(header) {
  // Walk metadata segments until the first baseline or progressive frame.
  let position = 2;
  while (position + 4 <= header.byteLength && header.getUint8(position++) === 0xff) {
    while (position < header.byteLength && header.getUint8(position) === 0xff) position++;
    if (position + 3 > header.byteLength) break;
    const marker = header.getUint8(position++);
    if (marker === 0xda || marker === 0xd9 || marker === 0) break;
    const length = header.getUint16(position);
    if (length < 2 || position + length > header.byteLength) break;
    if (marker >= 0xc0 && marker <= 0xc2 && length >= 8) {
      return [header.getUint16(position + 5), header.getUint16(position + 3)];
    }
    position += length;
  }
  throw new Error("photo_type");
}

async function checkedPhotoSize(file) {
  if (!file.size || file.size > MAX_PHOTO_BYTES) throw new Error("photo_size");
  const header = new DataView(await file.slice(0, 512 * 1024).arrayBuffer());
  if (header.byteLength < 24) throw new Error("photo_type");
  const isPng = header.getUint32(0) === 0x89504e47 && header.getUint32(4) === 0x0d0a1a0a &&
    header.getUint32(8) === 13 && header.getUint32(12) === 0x49484452;
  if (!isPng && header.getUint16(0) !== 0xffd8) throw new Error("photo_type");
  const [width, height] = isPng ? [header.getUint32(16), header.getUint32(20)] : jpegSize(header);
  if (!width || !height || Math.max(width, height) > 12000 || width * height > MAX_PHOTO_PIXELS) {
    throw new Error("photo_pixels");
  }
  return {width, height, mime: isPng ? "image/png" : "image/jpeg"};
}

async function normalizePhoto(file) {
  const {width: sourceWidth, height: sourceHeight, mime} = await checkedPhotoSize(file);
  const url = URL.createObjectURL(file.slice(0, file.size, mime));
  let canvas;
  try {
    const image = new Image();
    image.src = url;
    await image.decode();
    const {naturalWidth, naturalHeight} = image;
    // EXIF orientation may swap width and height.
    if (!((naturalWidth === sourceWidth && naturalHeight === sourceHeight) ||
          (naturalWidth === sourceHeight && naturalHeight === sourceWidth))) throw new Error("photo_type");
    const scale = Math.min(1, LONG_EDGE / Math.max(naturalWidth, naturalHeight));
    const width = Math.max(1, Math.round(naturalWidth * scale));
    const height = Math.max(1, Math.round(naturalHeight * scale));
    canvas = document.createElement("canvas");
    canvas.width = width;
    canvas.height = height;
    const context = canvas.getContext("2d", {alpha: false});
    context.fillStyle = "#fff";
    context.fillRect(0, 0, width, height);
    context.imageSmoothingQuality = "high";
    context.drawImage(image, 0, 0, width, height);
    const jpeg = await new Promise(resolve => canvas.toBlob(resolve, "image/jpeg", 0.86));
    if (jpeg?.type !== "image/jpeg") throw new Error("photo_type");
    let suggestion = null;
    try {
      suggestion = suggestCrop(canvas);
    } catch {
      // A canvas read failure can disable the suggestion while the photo remains usable.
    }
    return {jpeg, width, height, turn: 0, suggestion};
  } finally {
    URL.revokeObjectURL(url);
    if (canvas) canvas.width = canvas.height = 0;
  }
}

function scanName() {
  const date = new Date();
  const two = value => String(value).padStart(2, "0");
  return `Scan ${date.getFullYear()}-${two(date.getMonth() + 1)}-${two(date.getDate())} ` +
    `${two(date.getHours())}-${two(date.getMinutes())}-${two(date.getSeconds())}.pdf`;
}

export function connectScanner({element, canOpen, limit, sizeLabel, enqueue, queued, queueError}) {
  const dialog = element("scanner");
  const camera = element("scan-camera");
  const picker = element("scan-file");
  const save = element("scan-save");
  const discard = element("scan-discard");
  const capture = element("scan-capture");
  const choose = element("scan-pick");
  const list = element("scan-pages");
  const preview = new Image();
  element("scan-preview").append(preview);
  const openCrop = connectCrop(element);
  const crop = element("scan-crop");
  const edit = ["rotate", "earlier", "later", "retake", "remove"].map(name => element("scan-" + name));
  const [rotate, earlier, later, retake, remove] = edit;
  let pages = [];
  let selected = 0;
  let replacing = null;
  let busy = false;
  let opener;
  let visibleJpeg;
  let previewUrl;
  const maxSize = () => Math.min(MAX_PDF_BYTES, limit());

  function message(text = "", error = false) {
    const output = element("scan-message");
    output.textContent = text;
    output.dataset.tone = error ? "error" : "";
  }

  function showPhoto(page) {
    if (visibleJpeg !== page?.jpeg) {
      preview.removeAttribute("src");
      if (previewUrl) URL.revokeObjectURL(previewUrl);
      visibleJpeg = page?.jpeg;
      previewUrl = visibleJpeg ? URL.createObjectURL(visibleJpeg) : null;
      if (previewUrl) preview.src = previewUrl;
    }
    preview.alt = page ? `Aufnahme von Seite ${selected + 1}` : "";
    preview.dataset.turn = page?.turn ?? 0;
  }

  function render({focusPage = false} = {}) {
    const count = pages.length;
    element("scan-review").hidden = !count;
    element("scan-order").hidden = count < 2;
    const size = count ? scanPdf(pages).size : 0;
    element("scan-summary").textContent = count ? `Seite ${selected + 1} von ${count} · PDF ${sizeLabel(size)}` : "";
    list.replaceChildren(...pages.map((_, index) => {
      const li = document.createElement("li");
      const button = document.createElement("button");
      button.type = "button";
      button.className = "button outline";
      button.textContent = `Seite ${index + 1}`;
      button.dataset.index = index;
      button.disabled = busy;
      if (index === selected) button.setAttribute("aria-current", "true");
      li.append(button);
      return li;
    }));
    showPhoto(pages[selected]);
    capture.querySelector("span").textContent = count ? "Weitere Seite" : "Seite aufnehmen";
    capture.setAttribute("aria-label", count ? "Weitere Seite aufnehmen" : "Seite aufnehmen");
    capture.disabled = choose.disabled = busy || count >= MAX_PAGES;
    discard.textContent = count ? "Scan verwerfen" : "Abbrechen";
    discard.disabled = busy;
    for (const button of edit) button.disabled = busy || !count;
    crop.disabled = busy || !count;
    crop.dataset.suggested = String(Boolean(pages[selected]?.suggestion && !pages[selected]?.crop));
    earlier.disabled ||= selected === 0;
    later.disabled ||= selected >= count - 1;
    save.hidden = !count;
    save.disabled = busy || !count || size > maxSize();
    if (focusPage && count > 1) list.querySelector('[aria-current="true"]')?.focus();
    if (focusPage && count === 1) capture.focus();
  }

  function openPicker(input, position = null) {
    if (busy || (position === null && pages.length >= MAX_PAGES)) return;
    replacing = position;
    message();
    input.click();
  }

  async function acceptPhoto(event) {
    const input = event.currentTarget;
    const file = input.files[0];
    const position = replacing;
    replacing = null;
    input.value = "";
    if (!file || !dialog.open || busy || (position === null && pages.length >= MAX_PAGES)) return;
    busy = true;
    message("Foto wird vorbereitet …");
    render();
    try {
      const page = await normalizePhoto(file);
      const revised = pages.slice();
      const index = position ?? revised.length;
      revised[index] = page;
      if (scanPdf(revised).size > maxSize()) {
        message(`Das PDF wäre größer als ${sizeLabel(maxSize())}. Entferne eine Seite oder beginne ein zweites PDF.`, true);
        return;
      }
      pages = revised;
      selected = index;
      message(pages.length === MAX_PAGES ? `Maximal ${MAX_PAGES} Seiten pro PDF. Du kannst die Seiten noch bearbeiten.` : "");
    } catch (error) {
      const reason = {
        photo_size: "Das Foto ist leer oder größer als 24 MiB. Nimm die Seite erneut auf.",
        photo_pixels: "Die Auflösung ist zu hoch. Nimm die Seite mit höchstens 30 Megapixeln erneut auf.",
      }[error.message];
      message(reason || "Dieses Foto konnte nicht geöffnet werden. Nimm die Seite erneut auf oder wähle JPEG oder PNG.", true);
    } finally {
      busy = false;
      render({focusPage: Boolean(pages.length)});
      if (!pages.length) capture.focus();
    }
  }

  function move(offset) {
    const target = selected + offset;
    [pages[selected], pages[target]] = [pages[target], pages[selected]];
    selected = target;
    render({focusPage: true});
  }
  function clear() {
    pages = [];
    selected = 0;
    replacing = null;
    busy = false;
    showPhoto();
    message();
  }

  for (const id of ["scan", "scan-more"]) element(id).addEventListener("click", event => {
    if (!canOpen() || dialog.open || busy) return;
    opener = event.currentTarget;
    dialog.returnValue = "";
    render();
    dialog.showModal();
    openPicker(camera);
  });
  for (const input of [camera, picker]) {
    input.addEventListener("change", acceptPhoto);
    input.addEventListener("cancel", () => { replacing = null; });
  }
  capture.addEventListener("click", () => openPicker(camera));
  choose.addEventListener("click", () => openPicker(picker));
  retake.addEventListener("click", () => openPicker(camera, selected));
  list.addEventListener("click", event => {
    const button = event.target.closest("button[data-index]");
    if (!button || busy) return;
    selected = Number(button.dataset.index);
    render({focusPage: true});
  });
  rotate.addEventListener("click", () => {
    pages[selected].turn = (pages[selected].turn + 90) % 360;
    render();
  });
  crop.addEventListener("click", async () => {
    if (busy || !pages[selected]) return;
    const index = selected;
    busy = true;
    render();
    try {
      await openCrop(pages[index], page => {
        const revised = pages.slice();
        revised[index] = page;
        if (scanPdf(revised).size > maxSize()) return false;
        pages = revised;
        render();
        return true;
      });
    } catch {
      message("Die Aufnahme konnte für den Zuschnitt nicht geöffnet werden.", true);
    } finally {
      busy = false;
      render();
    }
  });
  earlier.addEventListener("click", () => move(-1));
  later.addEventListener("click", () => move(1));
  remove.addEventListener("click", () => {
    pages.splice(selected, 1);
    selected = Math.max(0, Math.min(selected, pages.length - 1));
    message();
    render({focusPage: Boolean(pages.length)});
    if (!pages.length) capture.focus();
  });
  discard.addEventListener("click", () => {
    if (!busy) dialog.close();
  });
  dialog.addEventListener("cancel", event => {
    if (busy || pages.length) {
      event.preventDefault();
      if (!busy) discard.focus();
    }
  });
  dialog.addEventListener("close", () => {
    clear();
    if (dialog.returnValue !== "queued") opener?.focus();
  });
  save.addEventListener("click", async () => {
    if (!canOpen() || busy || !pages.length) return;
    const pdf = scanPdf(pages);
    if (pdf.size > maxSize()) return;
    busy = true;
    message("PDF wird auf diesem Gerät vorgemerkt …");
    render();
    let batch;
    try {
      batch = await enqueue(new File([pdf], scanName(), {type: pdf.type}));
    } catch (error) {
      message(queueError(error), true);
      busy = false;
      render();
      save.focus();
      return;
    }
    dialog.close("queued");
    await queued(batch);
  });
}
