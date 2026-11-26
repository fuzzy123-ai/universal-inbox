"use strict";

const fs = require("node:fs/promises");
const path = require("node:path");
const {randomUUID} = require("node:crypto");
const {createFolderWatch, saveWatchConfig, watchOptions, within} = require("./downloads-watch.cjs");
const {validLocalSource} = require("./source-recycle.cjs");

const legacyId = "00000000-0000-4000-8000-000000000000";
const idPattern = /^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/;
const limit = 12;
const pageSize = 100;
const defaults = {action: "copy", enabled: true, recursive: false};

function createWatchdog({directory, protectedRoots, moveAllowed, ...transport}) {
  const watches = new Map();
  let closed = false;
  let unavailable = false;
  let task = Promise.resolve();
  const configPath = id => path.join(directory, id + ".json");
  const folderSafe = folder => validLocalSource(folder, process.platform) && path.normalize(folder) === folder &&
    folder !== path.parse(folder).root && !protectedRoots.some(root => within(root, folder) || within(folder, root));

  function list() {
    return {folders: [...watches].map(([id, entry]) => ({id, path: entry.folder, ...entry.watch.describe()})),
      moveAllowed, unavailable};
  }

  function queue(operation) {
    const next = task.then(() => {
      if (closed) throw new Error("closed");
      return operation();
    });
    task = next.catch(() => {});
    return next;
  }

  function worker(id, folder) {
    return createFolderWatch({...transport, folder, protectedRoots, config: configPath(id)});
  }

  function overlaps(folder) {
    return [...watches.values()].some(entry => within(entry.folder, folder) || within(folder, entry.folder));
  }

  function canSave(options) {
    return watchOptions(options) && (options.action === "copy" || moveAllowed || !options.enabled);
  }

  async function resolveFolder(folder, selected = []) {
    const canonical = await fs.realpath(path.resolve(folder));
    if (path.relative(path.resolve(folder), canonical) || !folderSafe(canonical) ||
        !(await fs.stat(canonical)).isDirectory()) throw new Error("unsafe_folder");
    if (overlaps(canonical) || selected.some(other => within(other, canonical) || within(canonical, other))) {
      throw new Error("overlapping_folder");
    }
    if (watches.size + selected.length >= limit) throw new Error("folder_limit");
    return canonical;
  }

  async function add(folder, options, includeExisting, id = randomUUID(), expected) {
    const canonical = await resolveFolder(folder);
    const watch = worker(id, canonical);
    await watch.setOptions(options, {includeExisting, fresh: true, expected});
    watches.set(id, {folder: canonical, watch});
    return "ok";
  }

  async function start({legacy, downloads, autoCopy = false} = {}) {
    await fs.mkdir(directory, {recursive: true});
    for (const entry of await fs.readdir(directory, {withFileTypes: true})) {
      if (!entry.isFile() || !entry.name.endsWith(".json")) continue;
      const id = entry.name.slice(0, -5);
      if (!idPattern.test(id)) continue;
      try {
        const saved = JSON.parse(await fs.readFile(configPath(id), "utf8"));
        if (!folderSafe(saved.folder) || overlaps(saved.folder) || watches.size >= limit ||
            !watchOptions(saved.options)) throw new Error("configuration");
        if (saved.options.action === "move" && !moveAllowed) saved.options.enabled = false;
        const watch = worker(id, saved.folder);
        await watch.start(saved);
        watches.set(id, {folder: saved.folder, watch});
      } catch { unavailable = true; }
    }
    if (!legacy) return;
    // Keep the previous file ledger intact; the marker also prevents a deleted
    // Watchdog connection from being recreated by the old launcher flag.
    const marker = path.join(directory, "legacy-migrated");
    try { await fs.access(marker); return; }
    catch (error) { if (error.code !== "ENOENT") throw error; }
    if (!watches.has(legacyId)) {
      let saved;
      try { saved = JSON.parse(await fs.readFile(legacy, "utf8")); }
      catch (error) { if (error.code !== "ENOENT") throw error; }
      if (saved) {
        if (path.relative(downloads, saved.folder) || !folderSafe(saved.folder) ||
            !Array.isArray(saved.files) || !["copy", "move", "off"].includes(saved.mode) ||
            !Number.isSafeInteger(saved.since)) throw new Error("legacy configuration");
        if (overlaps(saved.folder)) throw new Error("legacy overlap");
        const options = {...defaults, enabled: saved.mode !== "off" && (saved.mode !== "move" || moveAllowed),
          action: saved.mode === "move" ? "move" : "copy"};
        const watch = worker(legacyId, saved.folder);
        if (saved.mode === "move" && moveAllowed) {
          // Preserve the previous move eligibility: old unprocessed files are
          // never newly authorized for recycling just by updating the client.
          await watch.setOptions(options, {fresh: true});
        } else {
          const migrated = {folder: saved.folder, options, files: saved.files, pending: []};
          await saveWatchConfig(configPath(legacyId), migrated);
          await watch.start(migrated);
        }
        watches.set(legacyId, {folder: saved.folder, watch});
      } else if (autoCopy && await add(downloads, defaults, false, legacyId) !== "ok") {
        throw new Error("downloads unavailable");
      }
    }
    await fs.writeFile(marker, "", {flag: "wx"});
  }

  return {
    list,
    history: id => watches.get(id)?.watch.history(),
    preview: (kind, target, options, includeExisting) => queue(async () => {
      if (!canSave(options)) throw new Error("invalid_settings");
      if (kind === "edit") {
        const entry = watches.get(target);
        if (!entry) throw new Error("invalid_settings");
        return [{folder: entry.folder, ...await entry.watch.preview(options, {includeExisting})}];
      }
      if (!target.length || target.length > limit) throw new Error("folder_limit");
      const selected = [];
      const reports = [];
      for (const folder of target) {
        const canonical = await resolveFolder(folder, selected);
        const watch = worker(randomUUID(), canonical);
        try { reports.push({folder: canonical, ...await watch.preview(options, {includeExisting, fresh: true})}); }
        finally { await watch.stop(); }
        selected.push(canonical);
      }
      return reports;
    }),
    async start(options) {
      try { await queue(() => start(options)); }
      catch { unavailable = true; }
    },
    add: (paths, options, includeExisting, seals) => queue(async () => {
      if (!canSave(options)) return ["invalid_settings"];
      const result = [];
      for (const [index, folder] of paths.slice(0, limit).entries()) {
        try { result.push(await add(folder, options, includeExisting, randomUUID(), seals?.[index])); }
        catch (error) { result.push(watchError(error)); }
      }
      if (paths.length > limit) result.push("folder_limit");
      return result;
    }),
    update: (id, options, includeExisting, expected) => queue(async () => {
      const entry = watches.get(id);
      if (!entry || !canSave(options)) return "invalid_settings";
      await entry.watch.setOptions(options, {includeExisting, expected});
      return "ok";
    }),
    remove: id => queue(async () => {
      const entry = watches.get(id);
      if (!entry) return "invalid_settings";
      // Persist the stopped state before removal so a failed unlink cannot
      // reactivate the connection on restart.
      await entry.watch.setOptions({...entry.watch.describe(), enabled: false});
      await fs.unlink(configPath(id));
      await entry.watch.stop();
      watches.delete(id);
      return "ok";
    }),
    async stop() {
      closed = true;
      await Promise.all([...watches.values()].map(entry => entry.watch.stop()));
      await task;
      await Promise.all([...watches.values()].map(entry => entry.watch.stop()));
    },
  };
}

function watchError(error) {
  const allowed = ["unsafe_folder", "overlapping_folder", "folder_limit", "invalid_settings", "preview_changed"];
  return allowed.includes(error?.message) ? error.message : "folder_unavailable";
}

function installWatchdog(ipcMain, window, origin, watchdog, dialog, downloads) {
  const contents = window.webContents;
  let busy = false;
  let pending = null;
  let reviewed = null;
  function eventAllowed(event) {
    if (event.sender !== contents || !event.senderFrame || event.senderFrame !== contents.mainFrame) return false;
    try {
      const url = new URL(event.senderFrame.url);
      return url.origin === origin && url.pathname === "/" && !url.search;
    } catch { return false; }
  }
  function options(value) {
    if (!watchOptions(value) || typeof value.includeExisting !== "boolean") return null;
    return {action: value.action, enabled: value.enabled, recursive: value.recursive};
  }
  async function confirm(move, existing) {
    if (!move && !existing) return true;
    const {response} = await dialog.showMessageBox(window, {
      type: "warning", buttons: ["Abbrechen", "Übernehmen"], defaultId: 0, cancelId: 0,
      message: move ? "Quelldateien nach bestätigter Nextcloud-Kopie in den Papierkorb verschieben?"
        : "Auch Dateien verarbeiten, die bereits in den ausgewählten Ordnern liegen?",
      detail: [move ? "Bis zur geprüften Nextcloud-Kopie bleiben die Dateien an ihrem ursprünglichen Ort." : "",
        existing ? "Diese Einstellung erfasst auch bisher nicht verarbeitete vorhandene Dateien." : ""].filter(Boolean).join(" "),
    });
    return response === 1;
  }

  function currentSelection(id) {
    return pending && pending.id === id && pending.until >= Date.now() ? pending : null;
  }

  function settingsKey(value) {
    return JSON.stringify([value.action, value.enabled, value.recursive, value.includeExisting]);
  }

  function reviewedSeals(kind, target, value, id) {
    if (id === undefined) return undefined; // Existing portable clients can still change their rules.
    if (id !== reviewed?.id || reviewed.until < Date.now() || reviewed.kind !== kind || reviewed.target !== target ||
        reviewed.settings !== settingsKey(value) || reviewed.reports.some(report => report.incomplete)) throw new Error("preview_changed");
    return reviewed.reports.map(report => report.seal);
  }

  function previewPage(report, offset) {
    return {folder: report.folder, counts: report.counts, incomplete: report.incomplete, total: report.rows.length,
      offset, rows: report.rows.slice(offset, offset+pageSize)};
  }

  const operations = {
    list: () => ({status: "ok", ...watchdog.list()}),
    choose: async () => {
      pending = null;
      reviewed = null;
      const result = await dialog.showOpenDialog(window, {title: "Ordner für Watchdog auswählen",
        defaultPath: downloads, properties: ["openDirectory", "multiSelections"]});
      if (result.canceled || !result.filePaths.length) return {status: "cancelled"};
      pending = {id: randomUUID(), paths: result.filePaths, until: Date.now() + 600_000};
      return {status: "ok", selection: pending.id, count: pending.paths.length,
        paths: pending.paths.slice(0, limit)};
    },
    preview: async (kind, id, value) => {
      const next = options(value);
      const selection = kind === "add" ? currentSelection(id)?.paths : kind === "edit" && idPattern.test(id) ? id : null;
      if (!next || !selection) return {status: "invalid_settings"};
      reviewed = null;
      const reports = await watchdog.preview(kind, selection, next, value.includeExisting);
      reviewed = {id: randomUUID(), kind, target: id, settings: settingsKey(value), reports, until: Date.now()+600_000};
      return {status: "ok", preview: reviewed.id, folders: reports.map(report => previewPage(report,0))};
    },
    previewPage: (id, folderIndex, offset) => {
      if (!reviewed || reviewed.id !== id || reviewed.until < Date.now() || !Number.isInteger(folderIndex) || folderIndex < 0 ||
          !Number.isInteger(offset) || offset < 0) return {status:"preview_changed"};
      const report = reviewed.reports[folderIndex];
      if (!report || offset >= report.rows.length) {
        return {status:"preview_changed"};
      }
      return {status:"ok", page: previewPage(report,offset)};
    },
    history: id => {
      const entries = typeof id === "string" && idPattern.test(id) && watchdog.history(id);
      return entries ? {status:"ok",entries} : {status:"invalid_settings"};
    },
    add: async (id, value, previewId) => {
      const next = options(value);
      if (!next || !currentSelection(id)) return {status: "invalid_settings"};
      const seals = reviewedSeals("add",id,value,previewId);
      if (!(await confirm(next.action === "move", value.includeExisting))) return {status: "cancelled"};
      const paths = pending.paths;
      const results = await watchdog.add(paths, next, value.includeExisting, seals);
      if (results.includes("ok")) pending = null;
      reviewed = null;
      return {status: "ok", results};
    },
    update: async (id, value, previewId) => {
      const next = options(value);
      const before = typeof id === "string" && idPattern.test(id) && watchdog.list().folders.find(entry => entry.id === id);
      if (!next || !before) return {status: "invalid_settings"};
      const seals = reviewedSeals("edit",id,value,previewId);
      if (!(await confirm(next.action === "move" && (before.action !== "move" ||
          next.enabled && (!before.enabled || next.recursive && !before.recursive)), value.includeExisting))) {
        return {status: "cancelled"};
      }
      return {status: await watchdog.update(id, next, value.includeExisting, seals?.[0])};
    },
    remove: async id => ({status: typeof id === "string" && idPattern.test(id)
      ? await watchdog.remove(id) : "invalid_settings"}),
  };
  for (const [key, operation] of Object.entries(operations)) {
    ipcMain.handle("inbox:watchdog:" + key, async (event, ...args) => {
      if (!eventAllowed(event)) return {status: "unavailable"};
      if (["list","history","previewPage"].includes(key)) return operation(...args);
      if (busy) return {status: "busy"};
      busy = true;
      try { return await operation(...args); }
      catch (error) { return {status: watchError(error)}; }
      finally { busy = false; }
    });
  }
  const close = () => {
    pending = null;
    reviewed = null;
    for (const key of Object.keys(operations)) ipcMain.removeHandler("inbox:watchdog:" + key);
  };
  contents.once("destroyed", close);
}

module.exports = {createWatchdog, installWatchdog};
