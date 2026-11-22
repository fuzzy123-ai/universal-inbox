export const MAX_BYTES = 64 * 1024 ** 2;
export const MAX_FILES = 12;
const DB = "universal-inbox-android-share-v1";

function openDrafts() {
  return new Promise((resolve, reject) => {
    const request = indexedDB.open(DB, 1);
    request.onupgradeneeded = () => request.result.createObjectStore("draft");
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(new Error("storage"));
    request.onblocked = () => reject(new Error("storage"));
  });
}

async function edit(change, key = "current") {
  const db = await openDrafts();
  try {
    return await new Promise((resolve, reject) => {
      const tx = db.transaction("draft", "readwrite");
      const store = tx.objectStore("draft");
      let output;
      let failure;
      tx.oncomplete = () => resolve(output);
      tx.onabort = () => reject(failure || new Error("storage"));
      const read = store.get(key);
      read.onsuccess = () => {
        try {
          output = change(read.result || null, store);
        } catch (error) {
          failure = error;
          tx.abort();
        }
      };
    });
  } finally {
    db.close();
  }
}

export function validateFiles(files) {
  if (!files.length || files.some(file => !(file instanceof File) || !file.name || file.name.length > 1024)) {
    throw new Error("files");
  }
  if (files.length > MAX_FILES || files.reduce((total, file) => total + file.size, 0) > MAX_BYTES) {
    throw new Error("limit");
  }
}

export async function stage(files) {
  validateFiles(files);
  // Store bytes and metadata separately because some WebKit builds cannot persist Blobs.
  const entries = await Promise.all(files.map(async file => ({
    id: crypto.randomUUID(),
    bytes: await file.arrayBuffer(),
    name: file.name,
    type: file.type,
    lastModified: file.lastModified,
  })));
  return edit((current, store) => {
    const queue = [...(current?.entries || []), ...entries];
    if (queue.length > MAX_FILES || queue.reduce((sum, entry) => sum + (entry.bytes?.byteLength ?? entry.file.size), 0) > MAX_BYTES) {
      throw new Error("limit");
    }
    const id = current?.id || crypto.randomUUID();
    for (const entry of entries) store.put({}, "file:" + entry.id);
    if (current?.expires) {
      for (const entry of current.entries) store.put({}, "file:" + entry.id);
    }
    store.put({id, entries: queue}, "current");
    return id;
  });
}

export async function loadDraft() {
  const draft = await edit((current, store) => {
    if (!current?.expires) return current;
    for (const entry of current.entries) store.put({}, "file:" + entry.id);
    const migrated = {id: current.id, entries: current.entries};
    store.put(migrated, "current");
    return migrated;
  });
  if (!draft) return null;
  return {...draft, entries: await Promise.all(draft.entries.map(async entry => {
    const details = await edit(value => value || {}, "file:" + entry.id);
    // Drafts created before the storage change already contain a File.
    if (entry.file instanceof File) return {...entry, ...details};
    const {id, bytes, name, type, lastModified} = entry;
    return {id, file: new File([bytes], name, {type, lastModified}), ...details};
  }))};
}

export function saveDraftEntry(fileId, patch) {
  return edit((current, store) => {
    if (!current) throw new Error("missing");
    store.put({...current, ...patch}, "file:" + fileId);
  }, "file:" + fileId);
}

export function removeFiles(batchId, fileId) {
  return edit((current, store) => {
    if (current?.id !== batchId) return;
    const entries = fileId ? current.entries.filter(entry => entry.id !== fileId) : [];
    for (const entry of current.entries) {
      if (!fileId || entry.id === fileId) store.delete("file:" + entry.id);
    }
    if (entries.length) store.put({...current, entries}, "current");
    else store.delete("current");
  });
}

const HISTORY_LIMIT = 30;

export function loadUploadHistory() {
  return edit(history => history || [], "history");
}

export function confirmUpload(batchId, fileId, filename, duplicate, details = {}) {
  return edit((history, store) => {
    const {receipt, size} = details;
    const rows = [{id: fileId, filename, duplicate, confirmedAt: Date.now(), receipt, size},
      ...(history || []).filter(entry => entry.id !== fileId)].slice(0, HISTORY_LIMIT);
    store.put(rows, "history");

    // Save the confirmation and remove the draft bytes in the same transaction.
    const pending = store.get("current");
    pending.onsuccess = () => {
      const current = pending.result;
      if (current?.id !== batchId) return;
      store.delete("file:" + fileId);
      const entries = current.entries.filter(entry => entry.id !== fileId);
      if (entries.length) store.put({...current, entries}, "current");
      else store.delete("current");
    };
    return rows;
  }, "history");
}
