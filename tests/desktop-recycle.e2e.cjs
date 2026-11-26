"use strict";

const assert = require("node:assert/strict");
const { spawn } = require("node:child_process");
const { randomUUID } = require("node:crypto");
const { once } = require("node:events");
const fs = require("node:fs/promises");
const os = require("node:os");
const { createServer } = require("node:net");
const path = require("node:path");
const { setTimeout: delay } = require("node:timers/promises");
const { chromium } = require("playwright");

const root = path.resolve(__dirname, "..");
const prefix = "universal-inbox-recycle-e2e-";
const python = [
  "from pathlib import Path",
  "import logging, secrets, socket, sys",
  "import httpx, uvicorn",
  "from universal_inbox.app import create_app",
  "from universal_inbox.__main__ import LocalServer, write_launch_file, watch_parent",
  "from universal_inbox.nextcloud import Nextcloud",
  "from universal_inbox.store import Store",
  "from threading import Thread",
  "logging.disable(logging.CRITICAL)",
  "root = Path(sys.argv[1])",
  "copies = {}",
  "def dav(request):",
  "    key = request.url.path",
  "    if not (root / 'enable-nextcloud').exists():",
  "        return httpx.Response(503)",
  "    if request.method == 'PUT':",
  "        copies[key] = request.read()",
  "        return httpx.Response(201)",
  "    if key not in copies or (root / 'remote-missing').exists():",
  "        return httpx.Response(404)",
  "    return httpx.Response(200, content=copies[key])",
  "with Store(root / 'store') as store, socket.socket() as listener:",
  "    listener.bind(('127.0.0.1', 0))",
  "    port = listener.getsockname()[1]",
  "    token = secrets.token_urlsafe(32)",
  "    url = f'http://127.0.0.1:{port}/'",
  "    cloud = Nextcloud('synthetic-user', 'synthetic-test-token', transport=httpx.MockTransport(dav))",
  "    close = cloud.start(store)",
  "    try:",
  "        config = uvicorn.Config(create_app(store, port, token, nextcloud=cloud), host='127.0.0.1', port=port, access_log=False, log_config=None)",
  "        server = LocalServer(config, lambda: write_launch_file(root / 'session.json', url, token))",
  "        Thread(target=watch_parent, args=(server,), daemon=True).start()",
  "        server.run(sockets=[listener])",
  "    finally:",
  "        close()",
].join("\n");

async function waitFor(operation) {
  const until = performance.now() + 20000;
  while (performance.now() < until) {
    const result = await operation();
    if (result) return result;
    await delay(100);
  }
  throw new Error("FIXTURE_TIMEOUT");
}

async function readWhenReady(filename) {
  return waitFor(() => fs.readFile(filename, "utf8").catch(error => {
    if (error.code !== "ENOENT" && error.code !== "EBUSY") throw error;
    return null;
  }));
}

async function drop(session, page, file) {
  // The header sits outside the intake even as the intake grows during a drag.
  const box = await page.locator(".topbar .brand").boundingBox();
  assert.ok(box);
  const data = { items: [], files: [file], dragOperationsMask: 1 };
  for (const type of ["dragEnter", "dragOver", "drop"]) {
    await session.send("Input.dispatchDragEvent", { type, x: box.x + 10, y: box.y + 10, data });
  }
}

async function exists(filename) {
  return fs.stat(filename).then(() => true, error => {
    if (error.code !== "ENOENT") throw error;
    return false;
  });
}

async function checkRecycleBin(basename) {
  // Project only whether the unique synthetic filename is present.
  assert.match(basename, /^inbox-recycle-[a-f0-9-]+\.txt$/);
  const cmd = [
    "$items=(New-Object -ComObject Shell.Application).NameSpace(10).Items()",
    "$match=$false",
    "foreach ($item in $items) { if ($item.Name -eq '" + basename + "' -or $item.Name -eq '" +
      basename.slice(0, -4) + "') { $match=$true; $item.InvokeVerb('undelete'); break } }",
    "if (-not $match) { exit 1 }",
  ].join("\n");
  const child = spawn("powershell.exe", ["-NoProfile", "-NonInteractive", "-Command", cmd], {
    windowsHide: true, stdio: "ignore",
  });
  return (await once(child, "exit"))[0] === 0;
}

async function main() {
  assert.equal(process.platform, "win32");
  const temp = await fs.realpath(os.tmpdir());
  const dir = await fs.mkdtemp(path.join(temp, prefix));
  const synced = path.join(dir, "protected-sync");
  const incoming = path.join(dir, "other-folder");
  const profile = path.join(dir, "profile");
  const filename = "inbox-recycle-" + randomUUID() + ".txt";
  const source = path.join(incoming, filename);
  const protectedSource = path.join(synced, "synced.txt");
  const original = "synthetic native drop " + filename;
  let backend, electron, browser, broker;
  let step = "fixture";
  try {
    await fs.mkdir(synced);
    await fs.mkdir(incoming);
    await fs.writeFile(source, original);
    await fs.writeFile(protectedSource, "synthetic protected original");
    backend = spawn(path.join(root, ".venv", "Scripts", "python.exe"), ["-I", "-c", python, dir], {
      windowsHide: true, stdio: ["pipe", "ignore", "ignore"], cwd: root,
    });
    const descriptor = JSON.parse(await readWhenReady(path.join(dir, "session.json")));
    const headers = { Authorization: "Bearer " + descriptor.token };
    const read = async endpoint => {
      const response = await fetch(descriptor.url + "api/" + endpoint, { headers, signal: AbortSignal.timeout(5000) });
      assert.equal(response.status, 200);
      return response;
    };
    step = "desktop attach";
    const fixtureMain = path.join(dir, "electron-fixture.cjs");
    await fs.writeFile(fixtureMain, [
      'const electron = require("electron");',
      'const fs = require("node:fs");',
      'const main = require(' + JSON.stringify(path.join(root, "desktop", "main.cjs")) + ');',
      'class TestWindow extends electron.BrowserWindow {',
      '  constructor(options) {',
      '    super({...options, webPreferences: {...options.webPreferences, devTools: true}});',
      '  }',
      '}',
      'main.runDesktop({app: electron.app, ipcMain: electron.ipcMain, Menu: electron.Menu, shell: electron.shell, BrowserWindow: TestWindow,',
      '  dialog: {showErrorBox(_title, message) { fs.writeFileSync(' + JSON.stringify(path.join(dir, "startup-failed")) + ', message); }},',
      '});',
    ].join("\n"));
    const pipe = "universal-inbox-session-" + randomUUID().replaceAll("-", "");
    broker = createServer(socket => socket.end(JSON.stringify(descriptor)));
    broker.listen("\\\\.\\pipe\\" + pipe);
    await once(broker, "listening");
    electron = spawn(require("electron"), [
      fixtureMain, "--user-data-dir=" + profile, "--remote-debugging-port=0",
      "--server-session-pipe", pipe, "--protect-sync-root", synced,
    ], { windowsHide: true, stdio: "ignore", cwd: root });
    step = "desktop debugging endpoint";
    const port = (await readWhenReady(path.join(profile, "DevToolsActivePort"))).split("\n")[0].trim();
    assert.match(port, /^\d+$/);
    step = "desktop debugging connection";
    browser = await waitFor(async () => {
      if (await exists(path.join(dir, "startup-failed"))) throw new Error("DESKTOP_START_FAILED");
      if (electron.exitCode !== null) throw new Error("DESKTOP_EXITED");
      try {
        return await chromium.connectOverCDP("http://127.0.0.1:" + port, { timeout: 3000 });
      } catch {
        return null;
      }
    });
    step = "desktop window";
    const context = browser.contexts()[0];
    const page = await waitFor(async () => {
      if (await exists(path.join(dir, "startup-failed"))) throw new Error("DESKTOP_START_FAILED");
      return context.pages()[0];
    });
    const session = await context.newCDPSession(page);
    const status = page.locator("#transfer-list");
    step = "desktop session and preload";
    await page.locator("#drop-zone").waitFor();
    await page.waitForFunction(() => Boolean(window.inboxDesktop) && state.capabilities?.connectors?.nextcloud === "configured");
    assert.equal(await page.evaluate(() => window.inboxDesktop.rememberDrop(new File(["fake"], "fake.txt"))), null);

    step = "pending copy keeps source";
    await drop(session, page, source);
    await status.getByText("Gespeichert · wartet auf Nextcloud").waitFor({ timeout: 15000 });
    assert.equal(await fs.readFile(source, "utf8"), original);
    await fs.writeFile(path.join(dir, "enable-nextcloud"), "");
    step = "verified copy recycles and restores exact source";
    await page.locator("#feedback").filter({hasText: "Nextcloud-Kopie geprüft · lokale Datei im Papierkorb."})
      .waitFor({ timeout: 22000 });
    assert.equal(await exists(source), false);
    const { items } = await (await read("items")).json();
    const item = items.find(entry => entry.filename === filename);
    assert.ok(item);
    assert.deepEqual(await (await read("items/" + item.id + "/nextcloud/verify")).json(), { verified: true });
    assert.equal(await (await read("items/" + item.id + "/download")).text(), original);
    assert.equal(await waitFor(() => checkRecycleBin(filename)), true);
    assert.equal(await waitFor(() => exists(source)), true);
    assert.equal(await fs.readFile(source, "utf8"), original);

    step = "historical receipt without current copy keeps source";
    await fs.writeFile(path.join(dir, "remote-missing"), "");
    await drop(session, page, source);
    await status.getByText("Gespeichert · lokale Datei bleibt erhalten.").waitFor({ timeout: 15000 });
    assert.equal(await fs.readFile(source, "utf8"), original);
    assert.deepEqual(await (await read("items/" + item.id + "/nextcloud/verify")).json(), { verified: false });
    await fs.unlink(path.join(dir, "remote-missing"));

    step = "protected sync file stays in place";
    await drop(session, page, protectedSource);
    await status.locator(".transfer").filter({hasText: path.basename(protectedSource)})
      .getByText("Gespeichert · lokale Datei bleibt erhalten.").waitFor({ timeout: 15000 });
    assert.equal(await exists(protectedSource), true);
    process.stdout.write("PASS: native drop, pending copy, byte verification, actual Windows Recycle Bin and restore, stale receipt, protected root, Inbox original.\n");
  } catch (error) {
    const code = ["DESKTOP_START_FAILED", "DESKTOP_EXITED", "FIXTURE_TIMEOUT"].includes(error.message)
      ? error.message : error.name === "TimeoutError" ? "WAIT_TIMEOUT" : "CHECK_FAILED";
    const startup = await fs.readFile(path.join(dir, "startup-failed"), "utf8").catch(() => "");
    const phase = startup.match(/Schritt: (Dienst|Startoptionen|Serversitzung|Lokaler Dienst|Fenster|Lokale Verbindung|Oberfläche)\.$/)?.[1];
    process.stderr.write("FAIL: " + step + " (" + code + (phase ? "/" + phase : "") + ")\n");
    process.exitCode = 1;
  } finally {
    await browser?.close().catch(() => {});
    electron?.kill();
    broker?.close();
    backend?.stdin.end();
    await Promise.allSettled([electron, backend].filter(child => child && child.exitCode === null)
      .map(child => Promise.race([once(child, "exit"), delay(3000)])));
    const resolved = await fs.realpath(dir);
    if (path.dirname(resolved) !== temp || !path.basename(resolved).startsWith(prefix)) {
      throw new Error("TEST_CLEANUP_PATH_INVALID");
    }
    await fs.rm(resolved, { recursive: true, force: true, maxRetries: 7 });
  }
}

main().catch(() => {
  process.stderr.write("FAIL: desktop recycle fixture error\n");
  process.exitCode = 1;
});
