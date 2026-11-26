"use strict";

const assert = require("node:assert/strict");
const { randomBytes } = require("node:crypto");
const { EventEmitter } = require("node:events");
const fs = require("node:fs/promises");
const os = require("node:os");
const path = require("node:path");
const { setTimeout: delay } = require("node:timers/promises");
const { test } = require("node:test");

const { backendCommand, parseDescriptor, startBackend } = require("../desktop/backend.cjs");
const { dataDirectory, openProviderLogin, restrictWindow, runDesktop, trustedNavigation, trustedRequest, windowOptions } = require("../desktop/main.cjs");

const origin = "http://127.0.0.1:38179";

test("provider login opens only the configured personal service address in the default browser", async () => {
  const opened = [];
  const cloud = "https://cloud.example.test/";
  const archive = "http://127.0.0.1:18766/";
  const session = {fetch: async (url, options) => {
    assert.equal(url, origin + "/api/connections");
    assert.equal(options.redirect, "error");
    assert.equal(options.headers.Authorization, "Bearer synthetic-session");
    return {ok: true, json: async () => ({connections: {
      nextcloud: {login_url: cloud}, paperless: {login_url: archive},
    }})};
  }};
  for (const target of [cloud, archive, cloud + "elsewhere", "https://another.example.test/", origin,
    "file:///test", "https://guest@cloud.example.test/", cloud + "#fragment", "http://127.0.0.1:18765/"]) {
    await openProviderLogin(session, origin, "synthetic-session", target, async value => opened.push(value));
  }
  assert.deepEqual(opened, [cloud, archive]);
});

test("descriptor accepts only the canonical loopback endpoint and an opaque session", () => {
  const token = randomBytes(32).toString("base64url");
  const result = parseDescriptor(JSON.stringify({ url: origin + "/", token }));
  assert.equal(result.origin, origin);
  assert.ok(result.url.startsWith(origin + "/#token="));
  assert.ok(result.url.endsWith(token));
  for (const url of [
    "https://127.0.0.1:38179/", "http://localhost:38179/", "http://127.0.0.1:38179/api/health",
    "http://127.0.0.1:99999/", "http://127.0.0.1:38179/?token=x",
  ]) {
    assert.throws(() => parseDescriptor(JSON.stringify({ url, token })));
  }
  assert.throws(() => parseDescriptor(JSON.stringify({ url: origin + "/", token: "short" })));
});

test("launcher selects the app's packaged binary or own Python environment", () => {
  const project = path.resolve("fixture-project");
  const resources = path.resolve("fixture-resources");
  const packaged = backendCommand({ project, resources, packaged: true });
  assert.equal(packaged.file, path.join(resources, "backend", "universal-inbox-backend.exe"));
  const dev = backendCommand({ project, resources, packaged: false, platform: "win32" });
  assert.equal(dev.file, path.join(project, ".venv", "Scripts", "python.exe"));
  assert.deepEqual(dev.args, ["-I", "-m", "universal_inbox"]);
  assert.equal(dataDirectory(["--data-dir", "fixture-inbox"]), path.resolve("fixture-inbox"));
  assert.equal(dataDirectory([]), undefined);
  assert.throws(() => dataDirectory(["--data-dir"]));
  assert.throws(() => dataDirectory(["--data-dir", "a", "--data-dir", "b"]));
});

test("desktop renderer blocks navigation, new windows, remote content and permissions", () => {
  const preferences = windowOptions().webPreferences;
  assert.equal(preferences.sandbox, true);
  assert.equal(preferences.contextIsolation, true);
  assert.equal(preferences.nodeIntegration, false);
  assert.equal(preferences.webSecurity, true);
  assert.equal(preferences.webviewTag, false);
  assert.equal(preferences.preload, undefined);

  const events = new Map();
  const contents = {
    isDestroyed() { return false; },
    getURL() { return origin + "/"; },
    on(name, handler) { events.set(name, handler); },
    setWindowOpenHandler(handler) { this.openWindow = handler; },
    session: {
      setPermissionCheckHandler(handler) { this.permissionCheck = handler; },
      setPermissionRequestHandler(handler) { this.permissionRequest = handler; },
      setDevicePermissionHandler(handler) { this.devicePermission = handler; },
      setDisplayMediaRequestHandler(handler) { this.displayMedia = handler; },
      webRequest: { onBeforeRequest(handler) { this.beforeRequest = handler; } },
    },
  };
  restrictWindow({ webContents: contents }, origin);
  assert.deepEqual(contents.openWindow(), { action: "deny" });
  assert.equal(contents.session.permissionCheck(), false);
  const selected = {fileAccessType: "readable", filePath: path.resolve("fixture-selected"), isDirectory: true};
  assert.equal(contents.session.permissionCheck(null, "fileSystem", origin, selected), true);
  assert.equal(contents.session.permissionCheck(contents, "fileSystem", origin, selected), true);
  assert.equal(contents.session.permissionCheck({}, "fileSystem", origin, selected), false);
  assert.equal(contents.session.permissionCheck(null, "fileSystem", "https://example.invalid", selected), false);
  assert.equal(contents.session.permissionCheck(null, "fileSystem", origin, {...selected, fileAccessType: "writable"}), false);
  assert.equal(contents.session.permissionCheck(null, "fileSystem", origin, {...selected, filePath: "relative"}), false);
  contents.session.permissionRequest(contents, "fileSystem", result => assert.equal(result, true), {...selected, isMainFrame: true, requestingUrl: origin + "/"});
  contents.session.permissionRequest(contents, "fileSystem", result => assert.equal(result, false), {...selected, isMainFrame: false, requestingUrl: origin + "/"});
  contents.session.permissionRequest(contents, "fileSystem", result => assert.equal(result, false), {...selected, isMainFrame: true, requestingUrl: "https://example.invalid/"});
  contents.session.permissionRequest(null, "camera", result => assert.equal(result, false));
  assert.equal(contents.session.devicePermission(), false);
  contents.session.displayMedia({}, result => assert.deepEqual(result, {}));

  let cancelled = 0;
  const preventDefault = () => { cancelled += 1; };
  events.get("will-navigate")({ url: origin + "/", preventDefault });
  assert.equal(cancelled, 0);
  events.get("will-navigate")({ url: "https://example.invalid/", preventDefault });
  events.get("will-frame-navigate")({ url: origin + "/", isMainFrame: false, preventDefault });
  events.get("will-redirect")({ preventDefault });
  events.get("will-attach-webview")({ preventDefault });
  assert.equal(cancelled, 4);
  assert.equal(trustedNavigation(origin + "/api/items", origin), false);
  assert.equal(trustedRequest("blob:" + origin + "/download", origin), true);
  for (const url of ["https://example.invalid", "file:///fixture", "http://guest@127.0.0.1:38179/"]) {
    contents.session.webRequest.beforeRequest({ url }, result => assert.deepEqual(result, { cancel: true }));
  }
  contents.session.webRequest.beforeRequest(
    { url: origin + "/app.js" }, result => assert.deepEqual(result, { cancel: false }),
  );
});

const childFixture = [
  'const fs = require("node:fs");',
  'const crypto = require("node:crypto");',
  'const args = process.argv;',
  'const dir = args[args.indexOf("--data-dir") + 1];',
  'const descriptor = args[args.indexOf("--launch-file") + 1];',
  'const mode = args[1];',
  'fs.writeFileSync(require("node:path").join(dir, "fixture.pid"), String(process.pid));',
  'if (mode !== "timeout") {',
  '  const url = mode === "invalid" ? "https://example.invalid/" : "http://127.0.0.1:38179/";',
  '  fs.writeFileSync(descriptor + ".part", JSON.stringify({ url, token: crypto.randomBytes(32).toString("base64url") }));',
  '  fs.renameSync(descriptor + ".part", descriptor);',
  '}',
  'process.stdin.resume();',
  'if (mode !== "timeout") process.stdin.on("end", () => process.exit(0));',
  'setInterval(() => {}, 1000);',
].join("\n");

async function lifecycleFixture(mode, operation) {
  const directory = await fs.mkdtemp(path.join(os.tmpdir(), "universal-inbox-node-test-"));
  const pidFile = path.join(directory, "fixture.pid");
  try {
    await operation({
      command: { file: process.execPath, args: ["-e", childFixture, "--", mode], cwd: directory },
      timeoutMs: mode === "timeout" ? 750 : 2500,
      graceMs: 100,
      dataDirectory: directory,
    });
    const pid = Number(await fs.readFile(pidFile, "utf8"));
    assert.throws(() => process.kill(pid, 0), { code: "ESRCH" });
  } finally {
    await fs.unlink(pidFile).catch(error => {
      if (error.code !== "ENOENT") throw error;
    });
    await fs.rmdir(directory);
  }
}

test("desktop closes and reaps its child on normal shutdown", async () => {
  await lifecycleFixture("ready", async options => {
    const backend = await startBackend(options);
    assert.equal(backend.origin, origin);
    await backend.stop();
    await backend.stop();
    await backend.closed;
  });
});

test("desktop stops failed and timed out children", async () => {
  await lifecycleFixture("invalid", options => assert.rejects(startBackend(options), /INVALID_BACKEND_DESCRIPTOR/));
  await lifecycleFixture("timeout", options => assert.rejects(startBackend(options), /BACKEND_START_TIMEOUT/));
});

test("desktop reaps the backend before showing a blocking load-failure dialog", async () => {
  const events = [];
  const app = new EventEmitter();
  const exited = new Promise(resolve => {
    app.exit = code => {
      events.push("exit");
      resolve(code);
    };
  });
  app.whenReady = async () => {};
  app.requestSingleInstanceLock = () => true;
  app.quit = () => app.emit("before-quit", { preventDefault() {} });
  const contents = new EventEmitter();
  contents.setWindowOpenHandler = () => {};
  contents.session = {
    setPermissionCheckHandler() {},
    setPermissionRequestHandler() {},
    setDevicePermissionHandler() {},
    setDisplayMediaRequestHandler() {},
    webRequest: { onBeforeRequest() {} },
    async setProxy() {},
  };
  class FailingWindow extends EventEmitter {
    webContents = contents;
    isDestroyed() { return false; }
    async loadURL() { throw new Error("TEST_WINDOW_LOAD_FAILED"); }
  }
  runDesktop({
    app,
    BrowserWindow: FailingWindow,
    dialog: { showErrorBox() { events.push("dialog"); } },
    Menu: { setApplicationMenu() {}, buildFromTemplate() {} },
  }, async () => ({
    origin, url: origin + "/", closed: new Promise(() => {}),
    async stop() {
      await delay(10);
      events.push("stop");
    },
  }));
  assert.equal(await exited, 1);
  assert.deepEqual(events, ["stop", "dialog", "exit"]);
});

const pausedWriter = [
  "from pathlib import Path",
  "import os, sys",
  "from time import monotonic, sleep",
  "from universal_inbox import __main__, store",
  "fixture = Path(sys.argv.pop(1))",
  "def delayed(_source, _target):",
  '    (fixture / "writer.pid").write_text(str(os.getpid()), encoding="ascii")',
  "    deadline = monotonic() + 12",
  '    while monotonic() < deadline and not (fixture / "writer.release").exists():',
  "        sleep(0.05)",
  "    raise TimeoutError()",
  "store._promote = delayed",
  "raise SystemExit(__main__.main())",
].join("\n");

async function findWriter(directory) {
  const until = performance.now() + 5000;
  while (performance.now() < until) {
    try {
      const pid = Number(await fs.readFile(path.join(directory, "writer.pid"), "ascii"));
      if (pid > 0) return pid;
    } catch (error) {
      if (error.code !== "ENOENT") throw error;
    }
    await delay(30);
  }
  throw new Error("TEST_WRITER_NOT_REACHED");
}

function authorization(backend) {
  const token = new URLSearchParams(new URL(backend.url).hash.slice(1)).get("token");
  return { Authorization: "Bearer " + token };
}

test("forced Windows shutdown reaps the actual venv writer and permits recovery", {
  skip: process.platform !== "win32",
  timeout: 35000,
}, async () => {
  const parent = await fs.realpath(os.tmpdir());
  const prefix = "universal-inbox-writer-test-";
  const directory = await fs.mkdtemp(path.join(parent, prefix));
  const project = path.resolve(__dirname, "..");
  const command = backendCommand({ project, packaged: false });
  const options = { project, packaged: false, dataDirectory: path.join(directory, "data") };
  let backend;
  let recovered;
  let upload;
  const original = "forced-shutdown fixture";
  try {
    backend = await startBackend({
      ...options, graceMs: 200,
      command: { ...command, args: ["-I", "-c", pausedWriter, directory] },
    });
    upload = fetch(backend.origin + "/api/items?filename=fixture.txt", {
      method: "POST", body: original, headers: authorization(backend),
      signal: AbortSignal.timeout(20000),
    }).catch(() => null);
    const writer = await findWriter(directory);
    await backend.stop();
    assert.throws(() => process.kill(writer, 0), { code: "ESRCH" });
    await upload;

    recovered = await startBackend(options);
    const headers = authorization(recovered);
    const listed = await fetch(recovered.origin + "/api/items", { headers, signal: AbortSignal.timeout(5000) });
    const { items, total } = await listed.json();
    assert.equal(total, 1);
    const download = await fetch(recovered.origin + "/api/items/" + items[0].id + "/download", {
      headers, signal: AbortSignal.timeout(5000),
    });
    assert.equal(download.status, 200);
    assert.equal(await download.text(), original);
  } finally {
    await fs.writeFile(path.join(directory, "writer.release"), "");
    await Promise.allSettled([backend?.stop(), recovered?.stop(), backend?.closed, recovered?.closed, upload]);
    const resolved = await fs.realpath(directory);
    if (path.dirname(resolved) !== parent || !path.basename(resolved).startsWith(prefix)) {
      throw new Error("TEST_CLEANUP_PATH_INVALID");
    }
    await fs.rm(resolved, { recursive: true, force: true, maxRetries: 5 });
  }
});

test("desktop accepts a bounded private session stream without starting a child", async () => {
  const { Readable } = require("node:stream");
  const { attachBackend } = require("../desktop/backend.cjs");
  const token = randomBytes(32).toString("base64url");
  const controller = new AbortController();
  const backend = await attachBackend(Readable.from([JSON.stringify({ url: origin + "/", token })]), controller.signal);
  assert.equal(backend.origin, origin);
  await backend.stop();
  await assert.rejects(attachBackend(Readable.from(["x".repeat(513)]), controller.signal), /INVALID_BACKEND_DESCRIPTOR/);
});

test("recycle requires current cloud proof and the same file immediately before the shell call", async () => {
  const { createHash } = require("node:crypto");
  const { createSourceRecycler } = require("../desktop/source-recycle.cjs");
  const directory = await fs.mkdtemp(path.join(await fs.realpath(os.tmpdir()), "universal-inbox-proof-"));
  const filename = path.join(directory, "source.txt");
  const source = "test fixture";
  const itemId = "a".repeat(32);
  const item = { id: itemId, size_bytes: source.length, sha256: createHash("sha256").update(source).digest("hex") };
  let verified = false;
  let modifyOnProof = false;
  let calls = 0;
  const recycler = createSourceRecycler({
    origin, token: "synthetic", protectedRoots: [],
    trashItem: async checked => { assert.equal(checked, filename); calls++; },
    request: async url => {
      if (url.endsWith("/nextcloud/verify")) {
        if (modifyOnProof) await fs.writeFile(filename, "changed fixture");
        return Response.json({ verified });
      }
      return Response.json({ item });
    },
  });
  async function remember() {
    const info = await fs.stat(filename, { bigint: true });
    const id = await recycler.remember(filename, Number(info.size), Number(info.mtimeNs / 1000000n));
    assert.ok(id);
    return id;
  }
  try {
    await fs.writeFile(filename, source);
    assert.equal(await recycler.finish(await remember(), itemId), "kept");
    verified = true;
    const grant = await remember();
    assert.equal(await recycler.finish(grant, itemId), "recycled");
    assert.equal(await recycler.finish(grant, itemId), "kept");
    modifyOnProof = true;
    assert.equal(await recycler.finish(await remember(), itemId), "kept");
    assert.equal(await fs.readFile(filename, "utf8"), "changed fixture");
    assert.equal(calls, 1);
  } finally {
    recycler.close();
    await fs.unlink(filename);
    await fs.rmdir(directory);
  }
});


test("Paperless personal login supports approved custom loopback and HTTPS addresses", async () => {
  for (const target of ["http://127.0.0.1:18888/", "https://archive.example.test/paperless/"]) {
    const opened = [];
    const session = {fetch: async () => ({ok: true, json: async () => ({connections: {paperless: {login_url: target}}})})};
    for (const requested of [target, target + "other", "http://localhost:18888/", "http://127.1:18888/",
      "https://archive.example.test/?", "https://user@archive.example.test/", "javascript:alert(1)",
      "https://archive.example.test/#", "http://198.51.100.23:18888/", "http://127.0.0.1:0/", "https://archive.example.test/%0a"]) {
      await openProviderLogin(session, origin, "fixture-owner", requested, async url => opened.push(url));
    }
    assert.deepEqual(opened, [target]);
  }
});

test("service login never opens if the authenticated backend rejects the lookup", async () => {
  const opened = [];
  await openProviderLogin({fetch: async () => ({ok: false})}, origin, "fixture-owner",
    "https://archive.example.test/", async url => opened.push(url));
  assert.deepEqual(opened, []);
});
