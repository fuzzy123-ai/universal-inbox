"use strict";

// Run the final portable wrapper only on the isolated hosted Windows runner.
const assert = require("node:assert/strict");
const { spawn, spawnSync } = require("node:child_process");
const { createHash } = require("node:crypto");
const fs = require("node:fs/promises");
const os = require("node:os");
const path = require("node:path");
const { setTimeout: delay } = require("node:timers/promises");

function hostedRunner() {
  return process.platform === "win32" && process.env.CI === "true"
    && process.env.GITHUB_ACTIONS === "true"
    && process.env.RUNNER_OS === "Windows"
    && process.env.RUNNER_ENVIRONMENT === "github-hosted"
    && process.env.UNIVERSAL_INBOX_RELEASE_CI === "1";
}

function artifactName(version) {
  if (typeof version !== "string" || !/^(?:0|[1-9][0-9]{0,8})(?:\.(?:0|[1-9][0-9]{0,8})){2}$/.test(version)) {
    throw new Error("INVALID_VERSION");
  }
  return `Universal-Inbox-${version}-win-x64-portable.exe`;
}

function devtoolsEndpoint(raw) {
  assert.equal(typeof raw, "string");
  assert.ok(Buffer.byteLength(raw, "utf8") <= 4096);
  const lines = raw.replace(/\r?\n$/, "").split(/\r?\n/);
  assert.equal(lines.length, 2);
  assert.match(lines[0], /^[1-9][0-9]{0,4}$/);
  const port = Number(lines[0]);
  assert.ok(port <= 65535);
  assert.match(lines[1], /^\/devtools\/browser\/[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}$/i);
  return `ws://127.0.0.1:${port}${lines[1]}`;
}

function refusedLoopback(error) {
  return error?.cause?.code === "ECONNREFUSED";
}

function exactTemporary(original, resolved, before, current) {
  return original === resolved && current.isDirectory() && !current.isSymbolicLink()
    && before.dev === current.dev && before.ino === current.ino;
}

function hasExited(child) {
  return child.exitCode !== null || child.signalCode != null;
}

async function stopChild(child, kill = spawnSync) {
  if (!child || hasExited(child)) return true;
  if (!Number.isInteger(child.pid) || child.pid <= 0) return false;
  const systemRoot = process.env.SystemRoot || "C:\\Windows";
  if (!path.win32.isAbsolute(systemRoot) || systemRoot.startsWith("\\\\")) return false;
  let result;
  try {
    result = kill(path.join(systemRoot, "System32", "taskkill.exe"),
      ["/PID", String(child.pid), "/T", "/F"], { stdio: "ignore", windowsHide: true, timeout: 8_000 });
    if (result.error || result.signal || result.status !== 0) return false;
    await until(() => hasExited(child), 3000);
    return true;
  } catch { return false; }
}

async function bounded(action, milliseconds) {
  let timer;
  try {
    return await Promise.race([action, new Promise((_, reject) => {
      timer = setTimeout(() => reject(new Error("ACCEPTANCE_TIMEOUT")), milliseconds);
    })]);
  } finally { clearTimeout(timer); }
}

async function until(action, timeout) {
  const deadline = Date.now() + timeout;
  while (Date.now() < deadline) {
    const result = await action();
    if (result) return result;
    await delay(150);
  }
  throw new Error("ACCEPTANCE_TIMEOUT");
}

async function analyseForPreview(page, row, origin) {
  const itemId = await row.getAttribute("data-item-id");
  assert.match(itemId ?? "", /^[a-f0-9]{32}$/);
  const target = origin + "/api/items/" + itemId + "/analyse";
  const [response] = await Promise.all([
    page.waitForResponse(reply => reply.request().method() === "POST" && reply.url() === target),
    page.locator("#analyse").click(),
  ]);
  assert.equal(response.ok(), true);
  const { item } = await response.json();
  assert.equal(item?.id, itemId);
  assert.equal(item?.status, "ready");
  // The analysis handler refreshes the preview before it clears pending state.
  await page.waitForFunction(() => document.querySelector("#analysis-action")?.hidden === true
    && document.querySelector("#analyse")?.disabled === false);
}

async function waitForExactPreview(page, expected) {
  await page.waitForFunction(text => {
    const preview = document.querySelector("#preview-text");
    return preview?.hidden === false && preview.textContent === text;
  }, expected);
}

async function main() {
  const report = { schema_version: 1, status: "failed", stage: "guard", checks: [], portable_sha256: null, cleanup: "not_started" };
  if (!hostedRunner()) {
    console.log(JSON.stringify({ ...report, code: "hosted-windows-ci-required" }));
    process.exitCode = 1;
    return;
  }
  const root = path.resolve(__dirname, "..");
  const temporaryRoot = await fs.realpath(os.tmpdir());
  const temporary = await fs.mkdtemp(path.join(temporaryRoot, "inbox-portable-ci-"));
  const temporaryIdentity = await fs.lstat(temporary, { bigint: true });
  const profile = path.join(temporary, "profile");
  const data = path.join(temporary, "data");
  let browser;
  let child;
  let launchFailed = false;
  try {
    report.stage = "launch";
    const metadata = JSON.parse(await fs.readFile(path.join(root, "package.json"), "utf8"));
    const executable = path.join(root, "dist", artifactName(metadata.version));
    const executableStat = await fs.lstat(executable);
    assert.ok(executableStat.isFile() && !executableStat.isSymbolicLink() && executableStat.nlink === 1);
    assert.ok(executableStat.size >= 68 && executableStat.size <= 2 * 1024 ** 3);
    const executableBytes = await fs.readFile(executable);
    assert.equal(executableBytes.subarray(0, 2).toString("ascii"), "MZ");
    const peOffset = executableBytes.readUInt32LE(60);
    assert.ok(peOffset >= 64 && peOffset <= 1024 ** 2);
    assert.deepEqual(executableBytes.subarray(peOffset, peOffset + 4), Buffer.from([80, 69, 0, 0]));
    report.portable_sha256 = createHash("sha256").update(executableBytes).digest("hex");
    child = spawn(executable, [
      "--user-data-dir=" + profile, "--data-dir", data,
      "--remote-debugging-address=127.0.0.1", "--remote-debugging-port=0",
    ], { cwd: temporary, stdio: "ignore", windowsHide: true });
    child.once("error", () => { launchFailed = true; });
    const debuggerUrl = await until(async () => {
      assert.equal(launchFailed || hasExited(child), false);
      const location = path.join(profile, "DevToolsActivePort");
      const info = await fs.lstat(location).catch(() => null);
      if (!info) return null;
      assert.ok(info.isFile() && !info.isSymbolicLink() && info.nlink === 1 && info.size <= 4096);
      const raw = await fs.readFile(location, "utf8");
      try { return devtoolsEndpoint(raw); } catch { return null; }
    }, 60_000);
    const { chromium } = require("playwright");
    browser = await chromium.connectOverCDP(debuggerUrl, { timeout: 10_000 });
    const context = browser.contexts()[0];
    const page = context.pages()[0] || await context.waitForEvent("page", { timeout: 10_000 });
    page.setDefaultTimeout(15_000);
    await page.waitForFunction(() => document.querySelector("#add-files")?.disabled === false);
    const endpoint = new URL(page.url());
    assert.equal(endpoint.hostname, "127.0.0.1");
    assert.equal(endpoint.hash, "");
    assert.equal((await fetch(endpoint.origin + "/api/items", { redirect: "error", signal: AbortSignal.timeout(3000) })).status, 401);
    report.checks.push("portable_wrapper", "isolated_profile", "loopback_backend", "owner_api_protected");

    report.stage = "upload_preview";
    const filename = "Portable-Abnahme.txt";
    const bytes = Buffer.from("Universal Inbox portable acceptance\nSynthetic original only.\n", "utf8");
    await page.locator("#file-picker").setInputFiles({ name: filename, mimeType: "text/plain", buffer: bytes });
    const row = page.locator("#file-rows tr").filter({ hasText: filename });
    await row.waitFor();
    await row.getByText(filename, { exact: true }).click();
    await page.getByRole("tab", { name: "Details", exact: true }).click();
    await analyseForPreview(page, row, endpoint.origin);
    await page.getByRole("tab", { name: "Vorschau", exact: true }).click();
    await waitForExactPreview(page, bytes.toString("utf8"));
    const originals = await fs.readdir(path.join(data, "originals"));
    assert.equal(originals.length, 1);
    assert.match(originals[0], /^[a-f0-9]{32}$/);
    assert.deepEqual(await fs.readFile(path.join(data, "originals", originals[0])), bytes);
    report.checks.push("upload", "text_preview", "exact_stored_original");

    report.stage = "shutdown";
    const cdp = await bounded(browser.newBrowserCDPSession(), 3000);
    void cdp.send("Browser.close").catch(() => {});
    await until(() => hasExited(child), 18_000);
    assert.equal(child.exitCode, 0);
    await until(async () => {
      try {
        await fetch(endpoint.origin + "/api/health", { redirect: "error", signal: AbortSignal.timeout(500) });
        return false;
      } catch (error) { return refusedLoopback(error); }
    }, 6_000);
    report.checks.push("wrapper_exit", "backend_shutdown");
    report.status = "passed";
    report.stage = "complete";
  } catch {
    // Assertions and browser errors can contain a private launch URL.
    process.exitCode = 1;
  } finally {
    let cleanupPassed = await stopChild(child);
    if (browser) {
      try { await bounded(browser.close().catch(() => {}), 3000); }
      catch { cleanupPassed = false; }
    }
    report.cleanup = cleanupPassed ? "retained_on_failure" : "failed";
    if (report.status === "passed") {
      try {
        const resolved = await fs.realpath(temporary);
        const current = await fs.lstat(temporary, { bigint: true });
        assert.ok(cleanupPassed && exactTemporary(temporary, resolved, temporaryIdentity, current));
        assert.equal(path.dirname(resolved), temporaryRoot);
        assert.ok(path.basename(resolved).startsWith("inbox-portable-ci-"));
        await fs.rm(temporary, { recursive: true, maxRetries: 3 });
        report.cleanup = "passed";
      } catch {
        report.status = "failed";
        report.stage = "cleanup";
        report.cleanup = "failed";
        process.exitCode = 1;
      }
    }
    const review = path.join(root, ".impeccable", "review");
    await fs.mkdir(review, { recursive: true });
    await fs.writeFile(path.join(review, "portable-smoke.json"), JSON.stringify(report) + "\n");
    console.log(JSON.stringify(report));
  }
}

module.exports = { hostedRunner, artifactName, devtoolsEndpoint, refusedLoopback, exactTemporary, stopChild,
  analyseForPreview, waitForExactPreview };
if (require.main === module) {
  main().catch(() => {
    console.log('{"schema_version":1,"status":"failed","stage":"harness"}');
    process.exitCode = 1;
  });
}
