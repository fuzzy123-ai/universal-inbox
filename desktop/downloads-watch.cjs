"use strict";

const fs = require("node:fs/promises");
const path = require("node:path");
const {createHash, randomUUID} = require("node:crypto");
const {Readable} = require("node:stream");
const {createSourceRecycler, snapshot, sameFile, validLocalSource} = require("./source-recycle.cjs");

const PARTIAL = /(?:^\.|\.(?:crdownload|part|partial|download|tmp|filepart)$)/i;
const HISTORY_LIMIT = 200;
const decisions = new Set(["copied", "moved", "skipped", "error", "waiting"]);
const reasons = new Set(["existing", "already_processed", "partial", "unsafe", "unreadable", "pending_nextcloud",
  "transfer_failed", "nextcloud_review", "duplicate", "", "paused", "source_missing", "move_unconfirmed"]);
const fingerprint = info => [info.dev, info.ino, info.size, info.mtimeNs, info.ctimeNs].join(":");
const within = (root, file) => {
  const relative = path.relative(root, file);
  return !relative || (relative !== ".." && !relative.startsWith(".." + path.sep) && !path.isAbsolute(relative));
};

async function saveWatchConfig(config, value) {
  const temp = config + "." + randomUUID() + ".tmp";
  try {
    await fs.writeFile(temp, JSON.stringify(value), {flag: "wx", mode: 0o600});
    await fs.rename(temp, config);
  } finally {
    await fs.unlink(temp).catch(() => {});
  }
}

function watchOptions(value) {
  return Boolean(value && ["copy", "move"].includes(value.action) &&
    typeof value.recursive === "boolean" && typeof value.enabled === "boolean");
}

function createFolderWatch({folder, config, origin, token, protectedRoots, trashItem, request = fetch,
  onChange = () => {}, interval = 3000, retryDelay = 15000}) {
  const recycler = createSourceRecycler({origin, token, protectedRoots, trashItem, request});
  const headers = {Authorization: "Bearer " + token};
  const optionsDefault = {enabled: false, action: "copy", recursive: false};
  let options = optionsDefault;
  let status = "off";
  let completed = new Map();
  let pending = new Map();
  let history = [];
  let confirmedOutcome = null;
  const excludedBefore = new Map();
  const observed = new Map();
  const retryAt = new Map();
  let timer;
  let closing = false;
  let started = false;
  let timerRunning = false;
  let current;
  let task = Promise.resolve();

  function show(value, force = false) {
    if (status !== value || force) {
      status = value;
      onChange();
    }
  }

  async function entries(recursive, signal) {
    const root = await fs.realpath(folder);
    if (path.relative(folder, root) || !validLocalSource(root, process.platform)) throw new Error("folder");
    const found = new Map();
    const excluded = new Map();
    let incomplete = false;
    const directories = [root];
    let count = 0;
    while (directories.length) {
      signal?.throwIfAborted();
      const directory = directories.pop();
      try {
        if (path.relative(directory, await fs.realpath(directory)) ||
            protectedRoots.some(protectedRoot => within(protectedRoot, directory))) continue;
        const stream = await fs.opendir(directory);
        for await (const entry of stream) {
          signal?.throwIfAborted();
          if (++count > 25000) throw new Error("too_many_entries");
          const filename = path.join(directory, entry.name);
          const name = path.relative(folder, filename);
          if (PARTIAL.test(entry.name) || !validLocalSource(filename, process.platform) || entry.isSymbolicLink()) {
            if (entry.isFile() || entry.isSymbolicLink()) excluded.set(name, PARTIAL.test(entry.name) ? "partial" : "unsafe");
            continue;
          }
          if (entry.isDirectory() && recursive) directories.push(filename);
          if (!entry.isFile()) continue;
          try {
            const info = await snapshot(filename, protectedRoots);
            if (info) found.set(name, info);
            else excluded.set(name, "unsafe");
          } catch (error) {
            if (error.code === "ENOENT") continue;
            if (!["EACCES", "EPERM", "EBUSY"].includes(error.code)) throw error;
            excluded.set(name, "unreadable");
            incomplete = true;
          }
        }
      } catch (error) {
        if (directory === root || !["ENOENT", "EACCES", "EPERM", "EBUSY"].includes(error.code)) throw error;
        excluded.set(path.relative(folder, directory), "unreadable");
        incomplete = true;
      }
    }
    return {found, excluded, incomplete};
  }

  async function persist(nextOptions, files, receipts, changes = []) {
    const last = new Map(history.map(entry => [entry.name, entry]));
    const nextHistory = history.slice();
    for (const entry of changes) {
      const previous = last.get(entry.name);
      if (previous && ["state", "reason", "mark", "action"].every(key => previous[key] === entry[key])) continue;
      nextHistory.push(entry);
      last.set(entry.name, entry);
    }
    if (nextHistory.length === history.length && nextOptions === options && files === completed && receipts === pending) return;
    const retained = nextHistory.slice(-HISTORY_LIMIT);
    await saveWatchConfig(config, {folder, options: nextOptions, files: [...files], pending: [...receipts], history: retained});
    history = retained;
  }

  function event(name, state, reason, mark, action, itemId = null) {
    return {name, state, reason, mark, action, itemId, at: Date.now()};
  }

  function excludedEvent(name, reason, action) {
    return event(name, reason === "unreadable" ? "error" : "skipped", reason, "excluded", action);
  }

  async function flushConfirmed() {
    if (!confirmedOutcome) return;
    const {name, mark} = confirmedOutcome;
    const next = new Map(completed).set(name, mark);
    const left = new Map(pending);
    left.delete(name);
    await persist(options, next, left, [confirmedOutcome]);
    completed = next;
    pending = left;
    confirmedOutcome = null;
  }

  function queue(operation) {
    const next = task.then(operation);
    task = next.catch(() => {});
    return next;
  }

  function expanded(next, fresh) {
    return fresh || (next.recursive && !options.recursive) || (next.action === "move" && options.action !== "move");
  }

  function configuration(next, {includeExisting = false, fresh = false}, present) {
    const files = new Map(completed);
    const receipts = new Map(pending);
    const changes = [];
    if (present && (expanded(next, fresh) || includeExisting)) {
      const all = fresh || next.action !== options.action;
      for (const [name, info] of present.found) {
        const mark = fingerprint(info);
        if (includeExisting) {
          if (files.get(name)?.startsWith("skip:")) files.delete(name);
        } else if ((all || path.dirname(name) !== ".") && files.get(name) !== mark) {
          files.set(name, "skip:" + mark);
          receipts.delete(name);
          changes.push(event(name, "skipped", "existing", mark, next.action));
        }
      }
    }
    if (next.action === "copy") receipts.clear();
    return {files, receipts, changes};
  }

  function describePreview(next, plan, present) {
    const rows = [...present.excluded].map(([name, reason]) => ({
      name, decision: reason === "unreadable" ? "error" : "skipped", reason, mark: "excluded",
    }));
    for (const [name, info] of present.found) {
      const mark = fingerprint(info);
      const saved = plan.files.get(name);
      const reason = saved === mark ? "already_processed" : saved === "skip:" + mark ? "existing" : !next.enabled ? "paused" : "";
      rows.push({name, decision: reason ? "skipped" : "included", reason, mark});
    }
    const counts = {included: 0, skipped: 0, error: 0};
    for (const row of rows) counts[row.decision]++;
    rows.sort((a, b) => a.name < b.name ? -1 : a.name > b.name ? 1 : 0);
    const seal = createHash("sha256").update(JSON.stringify([rows, present.incomplete])).digest("hex");
    // Put eligible files first while still showing reasons for skipped files.
    rows.sort((a, b) => Number(b.decision === "included") - Number(a.decision === "included"));
    return {counts, rows: rows.map(({mark, ...row}) => row), incomplete: present.incomplete, seal};
  }

  async function configure(next, flags = {}) {
    if (!watchOptions(next) || closing) throw new Error("options");
    await flushConfirmed();
    const present = expanded(next, flags.fresh) || flags.includeExisting || flags.expected ?
      await entries(next.recursive) : null;
    const plan = configuration(next, flags, present);
    if (present?.incomplete && (expanded(next, flags.fresh) || flags.includeExisting || flags.expected)) {
      throw new Error("folder_unavailable");
    }
    if (flags.expected && describePreview(next, plan, present).seal !== flags.expected) throw new Error("preview_changed");
    const {files, receipts, changes} = plan;
    await persist(next, files, receipts, changes);
    options = next;
    completed = files;
    pending = receipts;
    observed.clear();
    retryAt.clear();
    show(next.enabled ? "checking" : "off", true);
  }

  async function transfer(name, info, abort) {
    const filename = path.join(folder, name);
    const signal = AbortSignal.any([abort, AbortSignal.timeout(180_000)]);
    const mark = fingerprint(info);
    const opts = {headers, signal, redirect: "error", cache: "no-store", credentials: "omit"};
    const now = await snapshot(filename, protectedRoots);
    if (!now || !sameFile(info, now)) return "retry";
    let itemId = pending.get(name)?.[0] === mark ? pending.get(name)[1] : null;
    let duplicate = false;
    if (!itemId) {
      const file = await fs.open(filename, "r");
      try {
        if (!sameFile(info, await file.stat({bigint: true}))) return "retry";
        const body = Readable.toWeb(file.createReadStream({autoClose: false, signal}));
        const url = new URL("/api/items", origin);
        url.searchParams.set("filename", path.basename(name));
        const response = await request(url.href, {...opts, method: "POST", body, duplex: "half",
          headers: {...headers, "Content-Type": "application/octet-stream", "Content-Length": String(info.size)}});
        if (!response.ok) return "retry";
        const result = await response.json();
        if (BigInt(result.item?.size_bytes ?? -1) !== info.size ||
            !/^[a-f0-9]{32}$/.test(result.item?.id || "") || !sameFile(info, await file.stat({bigint: true}))) return "retry";
        itemId = result.item.id;
        duplicate = result.duplicate === true;
      } finally {
        await file.close();
      }
      if (options.action === "move") {
        const next = new Map(pending).set(name, [mark, itemId]);
        await persist(options, completed, next);
        pending = next;
      }
    }
    if (options.action === "copy") return {result: duplicate ? "duplicate" : "copied", itemId};
    const target = new URL("/api/items/" + itemId + "/nextcloud", origin);
    const response = await request(target.href, opts);
    if (response.status === 404) {
      const next = new Map(pending);
      next.delete(name);
      await persist(options, completed, next);
      pending = next;
    }
    if (!response.ok) return "retry";
    const delivery = (await response.json()).transfer?.state;
    if (delivery !== "verified") return delivery === "pending" ? "confirmation" : "delivery_error";
    const grant = await recycler.remember(filename, Number(info.size), Number(info.mtimeNs / 1000000n));
    if (!grant) return "retry";
    const cancel = () => recycler.discard(grant);
    abort.addEventListener("abort", cancel, {once: true});
    try {
      abort.throwIfAborted();
      const unchanged = await snapshot(filename, protectedRoots);
      if (!unchanged || !sameFile(info, unchanged)) return "retry";
      return (await recycler.finish(grant, itemId)) === "recycled" ? {result: "moved", itemId} : "retry";
    } finally {
      abort.removeEventListener("abort", cancel);
      recycler.discard(grant);
    }
  }

  async function scan(signal) {
    if (!options.enabled || closing) return;
    await flushConfirmed();
    const {found, excluded, incomplete} = await entries(options.recursive, signal);
    const exclusions = [...excluded].filter(([name, reason]) => excludedBefore.get(name) !== reason)
      .map(([name, reason]) => excludedEvent(name, reason, options.action));
    const ignoredSubdirectory = name => !options.recursive && path.dirname(name) !== ".";
    const missing = name => !incomplete && !found.has(name) && !excluded.has(name) && !ignoredSubdirectory(name);
    for (const [name, [mark, itemId]] of pending) {
      if (missing(name)) exclusions.push(event(name, "error", "move_unconfirmed", mark, options.action, itemId));
    }
    for (const [name, mark] of observed) {
      if (missing(name) && !pending.has(name) && ![mark, "skip:" + mark].includes(completed.get(name))) {
        exclusions.push(event(name, "error", "source_missing", mark, options.action));
      }
    }
    const kept = incomplete ? completed : new Map([...completed].filter(([name]) =>
      found.has(name) || ignoredSubdirectory(name)));
    const receipts = new Map([...pending].filter(([name, [mark]]) =>
      found.has(name) ? fingerprint(found.get(name)) === mark : !missing(name)));
    if (kept.size !== completed.size || receipts.size !== pending.size || exclusions.length) {
      await persist(options, kept, receipts, exclusions);
      completed = kept;
      pending = receipts;
    }
    const disappeared = name => !found.has(name) && (!incomplete || excluded.has(name)) && !ignoredSubdirectory(name);
    for (const name of observed.keys()) if (disappeared(name)) observed.delete(name);
    for (const name of retryAt.keys()) if (disappeared(name)) retryAt.delete(name);
    excludedBefore.clear();
    for (const [name, reason] of excluded) excludedBefore.set(name, reason);
    let waiting = false;
    let failed = false;
    let deliveryError = false;
    for (const [name, info] of found) {
      signal.throwIfAborted();
      const mark = fingerprint(info);
      if (mark === completed.get(name) || "skip:" + mark === completed.get(name)) continue;
      if (mark !== observed.get(name)) {
        observed.set(name, mark);
        retryAt.delete(name);
        waiting = true;
        continue;
      }
      const retry = retryAt.get(name);
      if (retry && retry.time > Date.now()) {
        if (retry.result === "retry") failed = true;
        else if (retry.result === "delivery_error") deliveryError = true;
        else waiting = true;
        continue;
      }
      show("uploading");
      let result = "retry";
      let itemId;
      try {
        const outcome = await transfer(name, info, signal);
        result = typeof outcome === "string" ? outcome : outcome.result;
        itemId = typeof outcome === "string" ? pending.get(name)?.[1] : outcome.itemId;
      } catch { /* retry without changing the source */ }
      if (["copied", "moved", "duplicate"].includes(result)) {
        confirmedOutcome = event(name, result === "duplicate" ? "skipped" : result,
          result === "duplicate" ? "duplicate" : "", mark, options.action, itemId);
        await flushConfirmed();
        retryAt.delete(name);
      } else {
        signal.throwIfAborted();
        const reason = {retry: "transfer_failed", delivery_error: "nextcloud_review", confirmation: "pending_nextcloud"}[result];
        await persist(options, completed, pending, [event(name, result === "confirmation" ? "waiting" : "error",
          reason, mark, options.action, itemId)]);
        retryAt.set(name, {time: Date.now() + retryDelay, result});
        if (result === "retry") failed = true;
        else if (result === "delivery_error") deliveryError = true;
        else waiting = true;
      }
    }
    show(incomplete ? "incomplete" : deliveryError ? "delivery_error" : failed ? "retry" : waiting ? "waiting" : "watching");
  }

  function schedule() {
    if (closing || !started || timer || timerRunning || !options.enabled) return;
    timer = setTimeout(() => {
      timer = null;
      timerRunning = true;
      void queue(async () => {
        if (!options.enabled || closing) return;
        current = new AbortController();
        try { await scan(current.signal); }
        catch { if (!current.signal.aborted) show("unavailable"); }
        finally { current = undefined; }
      }).finally(() => {
        timerRunning = false;
        schedule();
      });
    }, interval);
  }

  return {
    describe: () => ({...options, status}),
    history: () => history.slice().reverse().map(({name, state, reason, action, at, itemId}) => ({name, state, reason,
      action, at, itemId: /^[a-f0-9]{32}$/.test(itemId || "") ? itemId : null})),
    preview(next, flags = {}) {
      return queue(async () => {
        if (!watchOptions(next) || closing) throw new Error("options");
        const present = await entries(next.recursive);
        return describePreview(next, configuration(next, flags, present), present);
      });
    },
    async start(saved) {
      if (!watchOptions(saved?.options) || saved.folder !== folder || !Array.isArray(saved.files) ||
          !Array.isArray(saved.pending)) throw new Error("watch configuration");
      options = saved.options;
      completed = new Map(saved.files);
      pending = new Map(saved.pending);
      if (Array.isArray(saved.history)) {
        history = saved.history.slice(-HISTORY_LIMIT).filter(entry => entry && typeof entry.name === "string" &&
          !path.isAbsolute(entry.name) && within(folder, path.resolve(folder, entry.name)) &&
          decisions.has(entry.state) && reasons.has(entry.reason) && ["copy", "move"].includes(entry.action) &&
          Number.isSafeInteger(entry.at) && entry.at >= 0 && entry.at <= 8.64e15 && typeof entry.mark === "string");
        for (const entry of history) if (entry.mark === "excluded") excludedBefore.set(entry.name, entry.reason);
      }
      started = true;
      show(options.enabled ? "checking" : "off", true);
      schedule();
    },
    setOptions(next, flags) {
      current?.abort();
      return queue(async () => {
        await configure(next, flags);
        started = true;
        schedule();
      });
    },
    stop() {
      closing = true;
      current?.abort();
      clearTimeout(timer);
      recycler.close();
      return task.then(flushConfirmed).catch(() => {});
    },
  };
}

module.exports = {createFolderWatch, saveWatchConfig, watchOptions, within};
