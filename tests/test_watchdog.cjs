"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs/promises");
const os = require("node:os");
const path = require("node:path");
const {EventEmitter} = require("node:events");
const {createHash} = require("node:crypto");
const {setTimeout: delay} = require("node:timers/promises");
const {test} = require("node:test");
const {createWatchdog, installWatchdog} = require("../desktop/watchdog.cjs");

const baseOptions = {action: "copy", enabled: true, recursive: false};
const itemId = "a".repeat(32);

async function eventually(check) {
  for (let i = 0; i < 175; i++) {
    if (await check()) return;
    await delay(15);
  }
  assert.fail("Expected watchdog state was not reached");
}

async function fixture(t) {
  const tmp = await fs.realpath(os.tmpdir());
  const root = await fs.mkdtemp(path.join(tmp, "universal-inbox-watchdog-test-"));
  const directory = path.join(root, "config");
  const downloads = path.join(root, "downloads");
  const office = path.join(root, "office");
  const protectedRoot = path.join(root, "protected");
  const legacy = path.join(root, "legacy.json");
  await Promise.all([downloads, office, protectedRoot].map(folder => fs.mkdir(folder)));
  const sent = [];
  const recycled = [];
  const state = {verified: false, transfer: "pending", contents: Buffer.alloc(0), rejected: new Set(), duplicates: new Set()};
  const active = [];
  const create = () => {
    const watchdog = createWatchdog({
      directory, origin: "http://127.0.0.1:38179", token: "synthetic",
      interval: 20, retryDelay: 20, protectedRoots: [directory, protectedRoot], moveAllowed: true,
      trashItem: async file => { recycled.push(path.basename(file)); await fs.unlink(file); },
      request: async (address, options) => {
        const url = new URL(address);
        if (options.method === "POST") {
          state.contents = Buffer.from(await new Response(options.body).arrayBuffer());
          const name = url.searchParams.get("filename");
          sent.push(name);
          if (state.rejected.has(name)) return new Response(null, {status: 503});
          return Response.json({item: {id: itemId, size_bytes: state.contents.length}, duplicate: state.duplicates.has(name)});
        }
        if (url.pathname.endsWith("/nextcloud")) {
          return Response.json({transfer: state.transfer ? {state: state.verified ? "verified" : state.transfer} : null});
        }
        if (url.pathname.endsWith("/verify")) return Response.json({verified: state.verified});
        return Response.json({item: {id: itemId, size_bytes: state.contents.length,
          sha256: createHash("sha256").update(state.contents).digest("hex")}});
      },
    });
    active.push(watchdog);
    return watchdog;
  };
  t.after(async () => {
    await Promise.all(active.map(watchdog => watchdog.stop()));
    const resolved = await fs.realpath(root);
    assert.equal(path.dirname(resolved), tmp);
    assert.match(path.basename(resolved), /^universal-inbox-watchdog-test-[a-zA-Z0-9]+$/);
    await fs.rm(resolved, {recursive: true});
  });
  return {directory, downloads, office, protectedRoot, legacy, sent, recycled, state, create};
}

test("migrates Downloads, handles separate settings and keeps the ledger when paused or restarted", async t => {
  const {downloads, office, legacy, sent, create} = await fixture(t);
  const old = path.join(downloads, "old.txt");
  await fs.writeFile(old, "baseline");
  const info = await fs.stat(old, {bigint: true});
  const stamp = [info.dev, info.ino, info.size, info.mtimeNs, info.ctimeNs].join(":");
  await fs.writeFile(legacy, JSON.stringify({folder: downloads, mode: "copy", since: Date.now(),
    files: [["old.txt", stamp]]}));
  const child = path.join(office, "project");
  await fs.mkdir(child);
  await fs.writeFile(path.join(child, "include.txt"), "present by choice");
  await fs.writeFile(path.join(child, "partial.crdownload"), "incomplete");
  const first = create();
  await first.start({legacy, downloads, autoCopy: true});
  assert.equal(first.list().folders[0].action, "copy");
  assert.deepEqual(await first.add([office], {...baseOptions, recursive: true}, true), ["ok"]);
  assert.deepEqual(await first.add([child], baseOptions, false), ["overlapping_folder"]);
  await fs.writeFile(path.join(downloads, "new.txt"), "new");
  await eventually(() => sent.length === 2);
  assert.deepEqual([...sent].sort(), ["include.txt", "new.txt"]);
  const {id} = first.list().folders.find(folder => folder.path === downloads);
  await first.update(id, {...baseOptions, enabled: false}, false);
  await fs.writeFile(path.join(downloads, "paused.txt"), "catch up after resume");
  await first.stop();
  const second = create();
  await second.start({legacy, downloads, autoCopy: true});
  assert.equal(second.list().folders.find(folder => folder.id === id).enabled, false);
  await second.update(id, baseOptions, false);
  await eventually(() => sent.length === 3);
  assert.equal(sent[2], "paused.txt");
  await second.remove(id);
  await second.stop();
  const third = create();
  await third.start({legacy, downloads, autoCopy: true});
  assert.ok(!third.list().folders.some(folder => folder.path === downloads));
});

test("retains the source while Nextcloud is pending, resumes from a stored receipt and only then recycles", async t => {
  const {directory, downloads, protectedRoot, state, sent, recycled, create} = await fixture(t);
  const first = create();
  await first.start();
  assert.deepEqual(await first.add([protectedRoot], baseOptions, false), ["unsafe_folder"]);
  await fs.writeFile(path.join(downloads, "existing.txt"), "existing");
  assert.deepEqual(await first.add([downloads], {...baseOptions, action: "move"}, false), ["ok"]);
  const source = path.join(downloads, "move.txt");
  await fs.writeFile(source, "receipt-bound original");
  await eventually(() => first.list().folders[0]?.status === "waiting" && sent.length === 1);
  assert.deepEqual(recycled, []);
  assert.equal(await fs.readFile(source, "utf8"), "receipt-bound original");
  await first.stop();
  const second = create();
  await second.start();
  const {id} = second.list().folders[0];
  const rename = fs.rename;
  let failedOnce = false;
  t.mock.method(fs, "rename", async (source, target) => {
    if (!failedOnce && target === path.join(directory,id+".json")) {
      const saved = JSON.parse(await fs.readFile(source,"utf8"));
      if (saved.history.some(entry=>entry.state==="moved")) {
        failedOnce=true;
        throw new Error("synthetic temporary journal write failure");
      }
    }
    return rename(source,target);
  });
  state.verified = true;
  await eventually(() => recycled.length === 1);
  await eventually(() => second.history(id).some(entry => entry.name === "move.txt" && entry.state === "moved"));
  assert.equal(failedOnce, true);
  assert.deepEqual(sent, ["move.txt"]);
  assert.deepEqual(recycled, ["move.txt"]);
  assert.equal(await fs.readFile(path.join(downloads, "existing.txt"), "utf8"), "existing");
});

test("can explicitly include a skipped file when switching actions; terminal delivery review is an error", async t => {
  const {downloads, state, sent, recycled, create} = await fixture(t);
  const watchdog = create();
  await watchdog.start();
  const source = path.join(downloads, "initially-skipped.txt");
  await fs.writeFile(source, "opted in at a later time");
  await watchdog.add([downloads], baseOptions, false);
  await eventually(() => watchdog.list().folders[0]?.status === "watching");
  assert.equal(sent.length, 0);
  state.transfer = "review";
  await watchdog.update(watchdog.list().folders[0].id, {...baseOptions, action: "move"}, true);
  await eventually(() => watchdog.list().folders[0]?.status === "delivery_error");
  assert.deepEqual(sent, ["initially-skipped.txt"]);
  assert.deepEqual(recycled, []);
  assert.equal(await fs.readFile(source, "utf8"), "opted in at a later time");
  state.verified = true;
  await eventually(() => recycled.length === 1);
  assert.equal(sent.length, 1);
});

test("only the trusted Electron frame can choose folders and only native selections can be saved", async () => {
  const origin = "http://127.0.0.1:38179";
  const contents = new EventEmitter();
  contents.mainFrame = {url: origin + "/"};
  const event = {sender: contents, senderFrame: contents.mainFrame};
  const handlers = new Map();
  let dialogs = 0;
  let confirmed = false;
  const calls = [];
  const report = {folder:"fixture", counts:{included:101,skipped:0,error:0}, incomplete:false, seal:"snapshot",
    rows:Array.from({length:101}, (_,index)=>({name:`test-${index}.txt`,decision:"included",reason:""}))};
  installWatchdog({handle: (key, op) => handlers.set(key, op), removeHandler: key => handlers.delete(key)},
    {webContents: contents}, origin, {add: async (...args) => { calls.push(args); return ["ok"]; },
      preview: async () => [report]},
    {showOpenDialog: async () => { dialogs++; return {canceled: false, filePaths: ["fixture"]}; },
      showMessageBox: async () => ({response: confirmed ? 1 : 0})}, "default");
  const invoke = (method, sender, ...args) => handlers.get("inbox:watchdog:" + method)(sender, ...args);
  assert.equal((await invoke("choose", {...event, senderFrame: {url: origin + "/"}})).status, "unavailable");
  assert.equal(dialogs, 0);
  const params = {...baseOptions, action: "move", includeExisting: true};
  assert.equal((await invoke("add", event, "forged", params)).status, "invalid_settings");
  const {selection} = await invoke("choose", event);
  assert.equal((await invoke("preview", {...event,senderFrame:{url:origin+"/"}}, "add", selection, params)).status, "unavailable");
  const preview = await invoke("preview", event, "add", selection, params);
  assert.equal(preview.folders[0].rows.length,100);
  assert.equal((await invoke("previewPage",event,preview.preview,0,100)).page.rows[0].name,"test-100.txt");
  assert.equal((await invoke("add", event, selection, {...params,recursive:true}, preview.preview)).status, "preview_changed");
  assert.equal((await invoke("add", event, selection, params, preview.preview)).status, "cancelled");
  assert.equal(calls.length, 0);
  confirmed = true;
  assert.deepEqual(await invoke("add", event, selection, params, preview.preview), {status: "ok", results: ["ok"]});
  assert.deepEqual(calls[0][0], ["fixture"]);
  assert.deepEqual(calls[0][3], ["snapshot"]);
  assert.equal((await invoke("add", event, selection, params)).status, "invalid_settings");
  contents.emit("destroyed");
  assert.equal(handlers.size, 0);
});

test("preview cannot upload and rejects a stale selection; per-file outcomes survive source removal and restart", async t => {
  const {downloads, sent, state, create} = await fixture(t);
  const watcher = create();
  await watcher.start();
  await fs.writeFile(path.join(downloads, "verworfen.tmp"), "temp");
  await fs.writeFile(path.join(downloads, "bestand.txt"), "already present");
  const [initial] = await watcher.preview("add", [downloads], baseOptions, false);
  assert.deepEqual(initial.counts, {included:0, skipped:2, error:0});
  assert.deepEqual(initial.rows.map(row => row.reason), ["existing", "partial"]);
  assert.deepEqual(sent, []);
  assert.deepEqual(watcher.list().folders, []);

  await fs.writeFile(path.join(downloads, "seit-vorschau.txt"), "new while preview was open");
  assert.deepEqual(await watcher.add([downloads], baseOptions, false, [initial.seal]), ["preview_changed"]);
  assert.deepEqual(watcher.list().folders, []);
  const [current] = await watcher.preview("add", [downloads], baseOptions, false);
  assert.deepEqual(await watcher.add([downloads], baseOptions, false, [current.seal]), ["ok"]);
  const {id} = watcher.list().folders[0];
  state.rejected.add("fehler.pdf");
  state.duplicates.add("doppelt.pdf");
  await Promise.all(["kopie.pdf","fehler.pdf","doppelt.pdf"].map(name => fs.writeFile(path.join(downloads,name), name)));
  await eventually(() => {
    const history=watcher.history(id);
    return history.some(row=>row.name==="kopie.pdf" && row.state==="copied") &&
      history.some(row=>row.name==="fehler.pdf" && row.state==="error") &&
      history.some(row=>row.name==="doppelt.pdf" && row.reason==="duplicate") &&
      history.some(row=>row.name==="verworfen.tmp" && row.reason==="partial");
  });
  assert.ok(watcher.history(id).some(row=>row.name==="bestand.txt" && row.reason==="existing"));
  assert.ok(watcher.history(id).some(row=>row.name==="kopie.pdf" && row.itemId===itemId && row.at>0));
  assert.equal(await fs.readFile(path.join(downloads,"kopie.pdf"),"utf8"),"kopie.pdf");
  await fs.unlink(path.join(downloads,"kopie.pdf"));
  await watcher.stop();
  const restarted=create();
  await restarted.start();
  await eventually(()=>sent.filter(name=>name==="fehler.pdf").length>1);
  assert.equal(restarted.history(id).filter(row=>row.name==="fehler.pdf").length,1);
  assert.ok(restarted.history(id).some(row=>row.name==="kopie.pdf" && row.state==="copied"));
  assert.equal(sent.filter(name=>name==="kopie.pdf").length,1);

  const [include] = await restarted.preview("edit",id,baseOptions,true);
  assert.ok(include.rows.some(row=>row.name==="bestand.txt" && row.decision==="included"));
  assert.ok(include.rows.some(row=>row.name==="doppelt.pdf" && row.reason==="already_processed"));
});
