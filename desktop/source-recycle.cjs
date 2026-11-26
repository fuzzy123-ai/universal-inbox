"use strict";

const { createHash, randomUUID } = require("node:crypto");
const fs = require("node:fs/promises");
const path = require("node:path");

const limit = 1500;
const lifetime = 30 * 60 * 1000;

function within(root, filename) {
  const relative = path.relative(root, filename);
  return relative === "" || (relative !== ".." && !relative.startsWith(".." + path.sep) && !path.isAbsolute(relative));
}

function sameFile(before, after) {
  return after.isFile() && before.ino !== 0n &&
    ["dev", "ino", "size", "mtimeNs", "ctimeNs"].every(key => before[key] === after[key]);
}

async function snapshot(filename, protectedRoots) {
  // Refuse aliases, links and ambiguous Windows paths. Never recycle a
  // directory, a UNC path, or anything inside a declared sync tree.
  const canonical = await fs.realpath(filename);
  const compare = value => process.platform === "win32" ? value.toLowerCase() : value;
  if (compare(canonical) !== compare(filename)) return null;
  for (const root of protectedRoots) {
    if (within(root, filename)) return null;
    try {
      if (within(await fs.realpath(root), filename)) return null;
    } catch (error) {
      // Inbox's optional local store may not exist in server mode.
      if (error.code !== "ENOENT") throw error;
    }
  }
  const info = await fs.lstat(filename, { bigint: true });
  return info.isFile() && !info.isSymbolicLink() && info.ino !== 0n ? info : null;
}

function validLocalSource(filename, platform) {
  if (typeof filename !== "string" || filename.length > 32767 || filename.includes("\0")) return false;
  if (platform !== "win32") return path.isAbsolute(filename);
  return /^[A-Za-z]:\\/.test(filename) && !/[<>:"|?*]/.test(filename.slice(2)) &&
    !filename.split("\\").some(part => /[. ]$/.test(part) || part.toLowerCase() === "$recycle.bin");
}

function createSourceRecycler({ origin, token, protectedRoots, trashItem, request = fetch, platform = process.platform }) {
  const jobs = new Map();
  const running = new Map();
  const headers = { Authorization: "Bearer " + token };
  let closed = false;

  async function read(relative, signal, timeout = 5000) {
    const response = await request(origin + relative, {
      headers, redirect: "error", cache: "no-store", credentials: "omit",
      signal: AbortSignal.any([signal, AbortSignal.timeout(timeout)]),
    });
    if (!response.ok) throw new Error("RECEIPT_UNAVAILABLE");
    return response.json();
  }

  async function remember(filename, size, lastModified) {
    if (closed || !validLocalSource(filename, platform) || path.normalize(filename) !== filename ||
        !Number.isSafeInteger(size) || size < 0 || !Number.isSafeInteger(lastModified)) return null;
    const now = performance.now();
    for (const [id, job] of jobs) {
      if (now - job.started > lifetime) jobs.delete(id);
    }
    if (jobs.size + running.size >= limit) return null;
    try {
      const info = await snapshot(filename, protectedRoots);
      if (closed || !info || info.size !== BigInt(size) || info.mtimeNs / 1000000n !== BigInt(lastModified) ||
          jobs.size + running.size >= limit) return null;
      const id = randomUUID();
      jobs.set(id, { filename, info, started: now });
      return id;
    } catch {
      return null;
    }
  }

  function discard(id) {
    jobs.delete(id);
    running.get(id)?.abort();
  }

  async function finish(id, itemId) {
    if (closed || typeof id !== "string" || typeof itemId !== "string" || !/^[a-f0-9]{32}$/.test(itemId)) {
      return "kept";
    }
    const job = jobs.get(id);
    if (!job) return "kept";
    if (running.size >= 2) return "busy";
    jobs.delete(id);
    if (performance.now() - job.started > lifetime) return "kept";
    const controller = new AbortController();
    const { signal } = controller;
    running.set(id, controller);
    const itemPath = "/api/items/" + itemId;
    try {
      const { item } = await read(itemPath, signal);
      if (!item || item.id !== itemId || !/^[a-f0-9]{64}$/.test(item.sha256) ||
          !Number.isSafeInteger(item.size_bytes) || item.size_bytes < 0 ||
          BigInt(item.size_bytes) !== job.info.size) return "kept";
      const { filename, info } = job;
      const before = await snapshot(filename, protectedRoots);
      if (!before || !sameFile(info, before)) return "kept";
      const handle = await fs.open(filename, "r");
      try {
        if (!sameFile(info, await handle.stat({ bigint: true }))) return "kept";
        const hash = createHash("sha256");
        let size = 0;
        for await (const chunk of handle.createReadStream({ autoClose: false, signal })) {
          size += chunk.length;
          if (size > item.size_bytes) return "kept";
          hash.update(chunk);
        }
        if (size !== item.size_bytes || hash.digest("hex") !== item.sha256 ||
            !sameFile(info, await handle.stat({ bigint: true }))) return "kept";
      } finally {
        await handle.close();
      }
      const { verified } = await read(itemPath + "/nextcloud/verify", signal, 180_000);
      if (verified !== true) return "kept";
      const current = await snapshot(filename, protectedRoots);
      if (!current || !sameFile(info, current) || signal.aborted) return "kept";
      await trashItem(filename);
      return "recycled";
    } catch {
      return "kept";
    } finally {
      running.delete(id);
    }
  }

  function close() {
    closed = true;
    jobs.clear();
    for (const controller of running.values()) controller.abort();
  }

  return { remember, discard, finish, close };
}

function installSourceRecycler(ipcMain, contents, options) {
  const recycler = createSourceRecycler(options);
  const handlers = [
    ["inbox:remember-drop", recycler.remember, null],
    ["inbox:finish-drop", recycler.finish, "kept"],
    ["inbox:discard-drop", recycler.discard, null],
  ];
  for (const [channel, operation, denied] of handlers) {
    ipcMain.handle(channel, (event, ...args) => {
      if (event.sender !== contents || !event.senderFrame || event.senderFrame !== contents.mainFrame) return denied;
      try {
        const url = new URL(event.senderFrame.url);
        if (url.origin !== options.origin || url.pathname !== "/" || url.search) return denied;
      } catch {
        return denied;
      }
      return operation(...args);
    });
  }
  const close = () => {
    recycler.close();
    for (const [channel] of handlers) ipcMain.removeHandler(channel);
  };
  contents.once("destroyed", close);
  return close;
}

module.exports = { createSourceRecycler, installSourceRecycler, sameFile, snapshot, validLocalSource };
