"use strict";

const { contextBridge, ipcRenderer, webUtils } = require("electron");

if (process.isMainFrame) {
  let selected = new Set();

  function filePath(file) {
    try {
      return webUtils.getPathForFile(file);
    } catch {
      return "";
    }
  }

  function key(file, filename) {
    return JSON.stringify([filename, file.size, file.lastModified]);
  }

  window.addEventListener("drop", event => {
    if (!event.isTrusted || !event.dataTransfer?.types.includes("Files")) return;
    const batch = new Set();
    for (const file of Array.from(event.dataTransfer.files).slice(0, 1500)) {
      const filename = filePath(file);
      if (filename) batch.add(key(file, filename));
    }
    selected = batch;
    setTimeout(() => { if (selected === batch) selected = new Set(); }, 5000);
  }, true);

  contextBridge.exposeInMainWorld("inboxWatchdog", {
    list: () => ipcRenderer.invoke("inbox:watchdog:list"),
    choose: () => ipcRenderer.invoke("inbox:watchdog:choose"),
    preview: (kind, id, options) => ipcRenderer.invoke("inbox:watchdog:preview", kind, id, options),
    previewPage: (id, folderIndex, offset) => ipcRenderer.invoke("inbox:watchdog:previewPage", id, folderIndex, offset),
    history: id => ipcRenderer.invoke("inbox:watchdog:history", id),
    add: (selection, options, preview) => ipcRenderer.invoke("inbox:watchdog:add", selection, options, preview),
    update: (id, options, preview) => ipcRenderer.invoke("inbox:watchdog:update", id, options, preview),
    remove: id => ipcRenderer.invoke("inbox:watchdog:remove", id),
  });

  if (process.argv.includes("--inbox-source-recycle")) contextBridge.exposeInMainWorld("inboxDesktop", {
    rememberDrop(file) {
      const filename = filePath(file);
      if (!filename || !selected.delete(key(file, filename))) return null;
      return ipcRenderer.invoke("inbox:remember-drop", filename, file.size, file.lastModified);
    },
    finishDrop: (id, itemId) => ipcRenderer.invoke("inbox:finish-drop", id, itemId),
    discardDrop: id => ipcRenderer.invoke("inbox:discard-drop", id),
  });
}
