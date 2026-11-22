const entriesLimit = 3000;
const metadataLimit = 2 * 1024 * 1024;
const displayLimit = 32_768;
const decoder = new TextDecoder("utf-8", {fatal: true});

function findDirectory(data) {
  const view = new DataView(data);
  for (let p = view.byteLength - 22; p >= Math.max(0, view.byteLength - 65557); p--) {
    if (view.getUint32(p, true) === 0x06054b50 && p + 22 + view.getUint16(p + 20, true) === view.byteLength) return p;
  }
  throw new Error("zip");
}

function zipEntries(data) {
  const bytes = new Uint8Array(data), view = new DataView(data);
  const end = findDirectory(data);
  let offset = view.getUint32(end + 16, true);
  const count = view.getUint16(end + 10, true);
  const limit = offset + view.getUint32(end + 12, true);
  if (view.getUint32(end + 4, true) || view.getUint16(end + 8, true) !== count || count > entriesLimit || limit > end) throw new Error("zip");
  const entries = new Map();
  for (let i = 0; i < count; i++) {
    if (offset + 46 > limit || view.getUint32(offset, true) !== 0x02014b50) throw new Error("zip");
    const start = offset + 46;
    const length = view.getUint16(offset + 28, true);
    const next = start + length + view.getUint16(offset + 30, true) + view.getUint16(offset + 32, true);
    if (next > limit || length > 1024) throw new Error("zip");
    const name = decoder.decode(bytes.subarray(start, start + length));
    if (entries.has(name)) throw new Error("zip");
    entries.set(name, {method: view.getUint16(offset + 10, true), flags: view.getUint16(offset + 8, true),
      compressed: view.getUint32(offset + 20, true), size: view.getUint32(offset + 24, true),
      local: view.getUint32(offset + 42, true), limit});
    offset = next;
  }
  return entries;
}

async function xmlEntry(data, entry, signal) {
  const view = new DataView(data);
  const {local, size, method, flags, compressed, limit} = entry;
  if (size > metadataLimit || ![0, 8].includes(method) || flags & 1 ||
      local + 30 > limit || view.getUint32(local, true) !== 0x04034b50) throw new Error("office_limit");
  const offset = local + 30 + view.getUint16(local + 26, true) + view.getUint16(local + 28, true);
  if (offset + compressed > limit) throw new Error("zip");
  const payload = new Uint8Array(data, offset, compressed);
  let value;
  if (method === 0) {
    if (compressed !== size) throw new Error("zip");
    value = payload;
  } else {
    let offset = 0;
    const source = new ReadableStream({
      pull(controller) {
        if (signal.aborted) return controller.error(signal.reason);
        if (offset >= payload.length) return controller.close();
        const next = Math.min(offset + 1024, payload.length);
        controller.enqueue(payload.subarray(offset, next));
        offset = next;
      },
    });
    const reader = source.pipeThrough(new DecompressionStream("deflate-raw")).getReader();
    const result = new Uint8Array(size);
    let index = 0;
    try {
      while (true) {
        signal.throwIfAborted();
        const chunk = await reader.read();
        if (chunk.done) break;
        if (index + chunk.value.length > size) throw new Error("office_limit");
        result.set(chunk.value, index);
        index += chunk.value.length;
      }
    } finally {
      await reader.cancel().catch(() => {});
    }
    if (index !== size) throw new Error("zip");
    value = result;
  }
  const xml = decoder.decode(value);
  if (/<!DOCTYPE|<!ENTITY/i.test(xml)) throw new Error("office_markup");
  let tags = 0;
  for (const _ of xml.matchAll(/</g)) if (++tags > 25_000) throw new Error("office_limit");
  const document = new DOMParser().parseFromString(xml, "application/xml");
  if (document.getElementsByTagName("parsererror").length) throw new Error("office_markup");
  return document;
}

function names(element, tag) {
  return element.getElementsByTagNameNS("*", tag);
}

function strings(element) {
  let value = "";
  for (const text of names(element, "t")) {
    value += text.textContent.slice(0, displayLimit - value.length);
    if (value.length >= displayLimit) break;
  }
  return value;
}

function excerpt() {
  let text = "";
  let truncated = false;
  return {
    get full() { return text.length >= displayLimit; },
    cut() { truncated = true; },
    add(value, suffix = "\n") {
      const remaining = displayLimit - text.length;
      text += value.slice(0, remaining);
      text += suffix.slice(0, displayLimit - text.length);
      truncated ||= value.length + suffix.length > remaining;
    },
    result(label) {
      if (!text.trim()) throw new Error("empty_preview");
      return {kind: "text", text: text.trim(), truncated, label};
    },
  };
}

export async function readOffice(data, suffix, signal) {
  const entries = zipEntries(data);
  const output = excerpt();
  if (suffix === ".zip") {
    let count = 0;
    for (const name of entries.keys()) {
      if (count++ >= 400 || output.full) { output.cut(); break; }
      output.add(name);
    }
    return output.result("Dateiliste im ZIP-Archiv");
  }
  const get = (name) => {
    signal.throwIfAborted();
    const entry = entries.get(name);
    if (!entry) throw new Error("office_markup");
    return xmlEntry(data, entry, signal);
  };
  function paragraphs(document, project) {
    const nodes = names(document, "p");
    for (let index = 0; index < nodes.length; index++) {
      if (output.full || index >= 500) { output.cut(); break; }
      output.add(project(nodes[index]));
    }
  }
  if (suffix === ".docx") {
    paragraphs(await get("word/document.xml"), strings);
  } else if (suffix === ".pptx") {
    const slides = Array.from(entries.keys()).filter(name => /^ppt\/slides\/slide\d+\.xml$/.test(name))
      .sort((a, b) => a.localeCompare(b, undefined, {numeric: true}));
    if (slides.length > 12) output.cut();
    for (const [index, file] of slides.slice(0, 12).entries()) {
      if (output.full) { output.cut(); break; }
      output.add("Folie " + (index + 1));
      paragraphs(await get(file), strings);
      output.add("");
    }
  } else if (suffix === ".xlsx") {
    const tables = Array.from(entries.keys()).filter(name => /^xl\/worksheets\/sheet\d+\.xml$/.test(name))
      .sort((a, b) => a.localeCompare(b, undefined, {numeric: true}));
    const shared = entries.has("xl/sharedStrings.xml") ? names(await get("xl/sharedStrings.xml"), "si") : [];
    const sharedCache = new Map();
    if (tables.length > 5) output.cut();
    for (const [index, file] of tables.slice(0, 5).entries()) {
      if (output.full) { output.cut(); break; }
      const rows = names(await get(file), "row");
      if (rows.length > 80) output.cut();
      output.add("Tabelle " + (index + 1));
      for (let r = 0; r < Math.min(rows.length, 80) && !output.full; r++) {
        const cells = names(rows[r], "c");
        if (cells.length > 16) output.cut();
        const count = Math.min(cells.length, 16);
        for (let c = 0; c < count && !output.full; c++) {
          const cell = cells[c];
          const value = names(cell, "v")[0]?.textContent || "";
          const type = cell.getAttribute("t");
          let text = value;
          if (type === "s") {
            const item = Number(value);
            if (shared[item] && !sharedCache.has(item)) sharedCache.set(item, strings(shared[item]));
            text = sharedCache.get(item) ?? "";
          } else if (type === "inlineStr") text = strings(cell);
          output.add(text, c + 1 === count ? "\n" : "\t");
        }
      }
      output.add("");
    }
  } else {
    const xml = await get("content.xml");
    if (suffix === ".ods") {
      const rows = names(xml, "table-row");
      if (rows.length > 80) output.cut();
      for (let r = 0; r < Math.min(rows.length, 80) && !output.full; r++) {
        const cells = names(rows[r], "table-cell");
        if (cells.length > 16) output.cut();
        const count = Math.min(cells.length, 16);
        for (let c = 0; c < count && !output.full; c++) {
          output.add(cells[c].textContent, c + 1 === count ? "\n" : "\t");
        }
      }
    } else {
      paragraphs(xml, paragraph => paragraph.textContent);
    }
  }
  if (output.full) output.cut();
  return output.result("Textvorschau · Layout und Makros bleiben außen vor");
}
