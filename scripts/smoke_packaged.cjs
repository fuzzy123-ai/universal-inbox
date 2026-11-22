"use strict";

// Synthetic acceptance of the packaged app, without the source Python runtime.
const assert = require("node:assert/strict");
const fs = require("node:fs/promises");
const os = require("node:os");
const path = require("node:path");
const { setTimeout: delay } = require("node:timers/promises");
const { _electron } = require("playwright");
const { startBackend } = require("../desktop/backend.cjs");

async function main() {
  const root = path.resolve(__dirname, "..");
  const bundle = path.join(root, "dist", "win-unpacked");
  const temporary = await fs.mkdtemp(path.join(os.tmpdir(), "inbox-packaged-smoke-"));
  const data = path.join(temporary, "data");
  const report = { schema_version: 1, status: "failed", stage: "launch", checks: [] };
  let application;
  let restarted;
  let origin;
  let pageErrors = 0;
  try {
    application = await _electron.launch({
      executablePath: path.join(bundle, "Universal Inbox.exe"),
      args: ["--data-dir", data, "--user-data-dir=" + path.join(temporary, "profile")],
      cwd: temporary, timeout: 30_000,
    });
    const page = await application.firstWindow();
    page.on("pageerror", () => { pageErrors += 1; });
    page.setDefaultTimeout(15_000);
    await page.waitForFunction(() => document.querySelector("#add-files")?.disabled === false);
    origin = new URL(page.url()).origin;
    const isolation = await application.evaluate(({ app, BrowserWindow }) => {
      const preferences = BrowserWindow.getAllWindows()[0].webContents.getLastWebPreferences();
      return { packaged: app.isPackaged, sandbox: preferences.sandbox,
        isolation: preferences.contextIsolation, node: preferences.nodeIntegration };
    });
    assert.deepEqual(isolation, { packaged: true, sandbox: true, isolation: true, node: false });
    assert.equal(await page.evaluate(() => typeof window.require), "undefined");
    assert.equal(new URL(page.url()).hash, "");
    assert.equal((await fetch(origin + "/api/items")).status, 401);
    report.checks.push("packaged_runtime", "renderer_isolation", "session_fragment_removed", "unauthenticated_denied");

    report.stage = "intake";
    const filename = "Abnahme-Notiz.txt";
    const bytes = Buffer.from("Paketprüfung Universal Inbox\nEin Original bleibt unverändert.\n<script>window.uploadExecuted = true</script>\n", "utf8");
    await page.locator("#file-picker").setInputFiles({ name: filename, mimeType: "text/plain", buffer: bytes });
    const row = page.locator("#file-rows tr").filter({ hasText: filename });
    await row.waitFor();
    await row.getByText(filename, { exact: true }).click();
    await page.getByRole("tab", { name: "Details" }).click();
    await page.locator("#analyse").click();
    await page.getByRole("tab", { name: "Vorschau" }).click();
    await page.waitForFunction(() => document.querySelector("#preview-text")?.textContent.includes("Paketprüfung"));
    assert.equal(await page.evaluate(() => window.uploadExecuted === true), false);
    assert.equal(await page.locator("#preview-text").textContent(), bytes.toString("utf8"));
    report.checks.push("file_upload", "bounded_text_preview", "inert_uploaded_markup");

    report.stage = "download";
    const saved = path.join(temporary, "roundtrip.bin");
    // This app uses a private Electron partition, not Playwright's default
    // browser context. Observe its native download and choose a test-only path.
    await application.evaluate(({ BrowserWindow }, target) => {
      global.__inboxSmokeDownload = { observed: false, status: "waiting" };
      BrowserWindow.getAllWindows()[0].webContents.session.once("will-download", (_event, item) => {
        global.__inboxSmokeDownload.observed = true;
        item.setSavePath(target);
        item.once("done", (_doneEvent, status) => { global.__inboxSmokeDownload.status = status; });
      });
    }, saved);
    await page.getByRole("button", { name: "Original herunterladen" }).click();
    let downloadState;
    for (let attempt = 0; attempt < 150; attempt += 1) {
      downloadState = await application.evaluate(() => global.__inboxSmokeDownload);
      if (downloadState.status !== "waiting") break;
      await delay(100);
    }
    assert.deepEqual(downloadState, { observed: true, status: "completed" });
    assert.deepEqual(await fs.readFile(saved), bytes);
    report.checks.push("exact_original_download");

    const opaque = Buffer.from([0, 255, 17, 23, 80, 75, 0, 14]);
    await page.locator("#file-picker").setInputFiles({ name: "Sonderformat.unknown", mimeType: "application/octet-stream", buffer: opaque });
    await page.locator("#file-rows tr").filter({ hasText: "Sonderformat.unknown" }).waitFor();
    report.checks.push("unknown_format_preserved");
    assert.equal(pageErrors, 0);
    const review = path.join(root, ".impeccable", "review");
    await fs.mkdir(review, { recursive: true });
    await page.screenshot({ path: path.join(review, "packaged-desktop.png"), fullPage: true });

    report.stage = "shutdown";
    await application.close(); application = null;
    let stopped = false;
    for (let attempt = 0; attempt < 30; attempt += 1) {
      try { await fetch(origin + "/api/health", { signal: AbortSignal.timeout(500) }); }
      catch { stopped = true; break; }
      await delay(100);
    }
    assert.equal(stopped, true);
    report.checks.push("window_close_stops_backend");

    report.stage = "restart";
    restarted = await startBackend({ packaged: true, resources: path.join(bundle, "resources"), dataDirectory: data });
    const endpoint = new URL(restarted.url);
    const token = new URLSearchParams(endpoint.hash.slice(1)).get("token");
    const response = await fetch(endpoint.origin + "/api/items", { headers: { Authorization: "Bearer " + token } });
    assert.equal(response.status, 200);
    const catalogue = await response.json();
    assert.equal(catalogue.total, 2);
    assert.equal(catalogue.items.find(item => item.filename === filename)?.status, "ready");
    const other = catalogue.items.find(item => item.filename === "Sonderformat.unknown");
    assert.ok(other);
    const original = await fetch(endpoint.origin + "/api/items/" + other.id + "/download", { headers: { Authorization: "Bearer " + token } });
    assert.deepEqual(Buffer.from(await original.arrayBuffer()), opaque);
    report.checks.push("packaged_restart", "catalogue_persistence", "unknown_original_roundtrip");
    await restarted.stop(); restarted = null;
    report.status = "passed";
    report.stage = "complete";
  } catch {
    // Errors can embed the private launch URL. Emit only the bounded stage.
    process.exitCode = 1;
  } finally {
    if (application) await application.close().catch(() => {});
    if (restarted) await restarted.stop().catch(() => {});
    report.page_errors = pageErrors;
    const review = path.join(root, ".impeccable", "review");
    await fs.mkdir(review, { recursive: true });
    await fs.writeFile(path.join(review, "packaged-smoke.json"), JSON.stringify(report, null, 2) + "\n");
    // Deliberately retain the synthetic temporary directory when a check fails.
    if (report.status === "passed" && path.dirname(path.resolve(temporary)) === path.resolve(os.tmpdir())
      && path.basename(temporary).startsWith("inbox-packaged-smoke-")) {
      await fs.rm(temporary, { recursive: true });
    }
    console.log(JSON.stringify(report));
  }
}

main().catch(() => { console.log('{"status":"failed","stage":"harness"}'); process.exitCode = 1; });
