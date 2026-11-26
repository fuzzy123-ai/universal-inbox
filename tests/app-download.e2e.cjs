"use strict";

const assert = require("node:assert/strict");
const {spawn, spawnSync} = require("node:child_process");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const {setTimeout: delay} = require("node:timers/promises");
const {chromium, devices} = require("playwright");

const root = path.resolve(__dirname, "..");
const python = process.env.UNIVERSAL_INBOX_DOWNLOAD_TEST_PYTHON || path.join(root,
  process.platform === "win32" ? ".venv/Scripts/python.exe" : ".venv/bin/python");
const version = "1.2.3";
const filename = `Universal-Inbox-${version}-win-x64-portable.exe`;
const latestPath = "/downloads/latest.json";
const versionedPath = `/downloads/versions/${version}/${filename}`;
const fallback = "Download derzeit nicht verfügbar.";
let phase = "fixture";

async function launchDescriptor(child, descriptor) {
  const deadline = Date.now() + 30000;
  let failed = false;
  child.once("error", () => { failed = true; });
  while (Date.now() < deadline) {
    assert.ok(!failed && child.exitCode === null, "synthetic backend exited");
    if (fs.existsSync(descriptor)) return JSON.parse(fs.readFileSync(descriptor, "utf8"));
    await delay(100);
  }
  throw new Error("synthetic backend did not become ready");
}

async function noHorizontalOverflow(page, panel) {
  const box = await panel.boundingBox();
  assert.ok(box && box.x >= 0 && box.x + box.width <= page.viewportSize().width);
  assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
}

async function desktop(browser, base) {
  phase = "desktop-keyboard";
  const page = await browser.newPage({viewport: {width: 1360, height: 900}});
  try {
    await page.goto(base);
    const trigger = page.locator(".app-download > summary");
    const panel = page.locator(".app-download-options");
    const windows = panel.getByRole("link", {name: "Windows x64 herunterladen"});
    const request = page.waitForResponse(response => new URL(response.url()).pathname === latestPath);
    await trigger.focus();
    await page.keyboard.press("Enter");
    assert.equal((await request).status(), 200);
    await panel.getByText(`Version ${version}`, {exact: true}).waitFor();
    assert.equal(await windows.getAttribute("href"), versionedPath);
    await noHorizontalOverflow(page, panel);
    await panel.getByText(/Öffne die Inbox auf deinem Android-Gerät/).waitFor();
    await page.keyboard.press("Tab");
    assert.ok(await windows.evaluate(link => document.activeElement === link));
    const download = page.waitForEvent("download");
    await page.keyboard.press("Enter");
    const artifact = await download;
    assert.equal(artifact.suggestedFilename(), filename);
    assert.equal(fs.readFileSync(await artifact.path(), "utf8"), "synthetic Windows download\n");
    await page.keyboard.press("Escape");
    await panel.waitFor({state: "hidden"});
    assert.ok(await trigger.evaluate(summary => document.activeElement === summary));

    phase = "desktop-invalid-catalogue";
    await page.route("**" + latestPath, route => route.fulfill({json: {
      schema_version: 1, version, artifacts: [{name: filename, url: "https://example.org/fixture.exe"}],
    }}));
    await trigger.press("Enter");
    await panel.getByText(fallback, {exact: true}).waitFor();
    assert.equal(await windows.count(), 0);
    assert.equal(await panel.locator("[data-windows-download]").getAttribute("href"), null);
  } finally {
    await page.close();
  }
}

async function android(browser, base) {
  phase = "android-fallback";
  const context = await browser.newContext({...devices["Pixel 5"], viewport: {width: 320, height: 760}});
  try {
    await context.addInitScript(() => {
      window.addEventListener("beforeinstallprompt", event => {
        if (!event.isTrusted) return;
        event.preventDefault();
        event.stopImmediatePropagation();
      }, {capture: true});
    });
    const page = await context.newPage();
    await page.goto(new URL("/android/", base).href);
    await page.waitForFunction(() => Boolean(navigator.serviceWorker.controller));
    const trigger = page.locator(".app-download > summary");
    const panel = page.locator(".app-download-options");
    const install = panel.getByRole("button", {name: "Android-App installieren"});
    const latest = page.waitForResponse(response => new URL(response.url()).pathname === latestPath);
    const target = await trigger.boundingBox();
    assert.ok(target.width >= 44 && target.height >= 44);
    await trigger.tap();
    const response = await latest;
    assert.equal(response.status(), 200);
    assert.equal(response.fromServiceWorker(), false);
    await panel.getByText(`Version ${version}`, {exact: true}).waitFor();
    await panel.getByText(/Öffne das Chrome-Menü/).waitFor();
    assert.equal(await install.isVisible(), false);
    await noHorizontalOverflow(page, panel);

    phase = "android-shared-prompt";
    await page.evaluate(() => {
      window.promptCount = 0;
      window.offerInstall = () => {
        const event = new Event("beforeinstallprompt", {cancelable: true});
        event.prompt = async () => { window.promptCount += 1; };
        window.dispatchEvent(event);
        return event.defaultPrevented;
      };
      return window.offerInstall();
    }).then(prevented => assert.equal(prevented, true));
    await install.tap();
    await panel.getByText(/Öffne das Chrome-Menü/).waitFor();
    assert.equal(await page.evaluate(() => window.promptCount), 1);
    await trigger.tap();
    assert.equal(await page.evaluate(() => window.offerInstall()), true);
    const legacyInstall = page.getByRole("button", {name: "App installieren", exact: true});
    await noHorizontalOverflow(page, legacyInstall);
    await legacyInstall.tap();
    assert.equal(await page.evaluate(() => window.promptCount), 2);
    await page.evaluate(() => window.dispatchEvent(new Event("appinstalled")));
    await trigger.tap();
    await panel.getByText("Die Inbox ist bereits installiert.", {exact: true}).waitFor();
    assert.equal(await install.isVisible(), false);
    assert.equal(await page.getByRole("button", {name: "App installieren", exact: true}).isVisible(), false);
  } finally {
    await context.close();
  }
}

async function main() {
  const tempRoot = fs.realpathSync(os.tmpdir());
  const temporary = fs.mkdtempSync(path.join(tempRoot, "inbox-app-download-"));
  let child, browser;
  try {
    const catalogue = path.join(temporary, "downloads");
    const fixture = spawnSync(python, ["-I", "tests/download_fixture.py", catalogue],
      {cwd: root, encoding: "utf8", stdio: ["ignore", "pipe", "ignore"], windowsHide: true, timeout: 10000});
    assert.equal(fixture.status, 0);
    const approval = fixture.stdout.trim();
    assert.ok(/^[0-9a-f]{64}$/.test(approval));
    const descriptor = path.join(temporary, "launch.json");
    child = spawn(python, ["-I", "-c",
      "import runpy, sys; sys.path.insert(0, sys.argv.pop(1)); runpy.run_module('universal_inbox', run_name='__main__')",
      path.join(root, "src"), "--android-web-app", "--no-browser", "--parent-pipe", "--data-dir",
      path.join(temporary, "data"), "--launch-file", descriptor, "--downloads-dir", catalogue,
      "--downloads-manifest-sha256", approval],
      {cwd: root, stdio: ["pipe", "ignore", "ignore"], windowsHide: true});
    child.stdin.on("error", () => {});
    const {url} = await launchDescriptor(child, descriptor);
    assert.ok(/^http:\/\/127\.0\.0\.1:\d+\/$/.test(url));
    phase = "headless-browser";
    browser = await chromium.launch({headless: true});
    await desktop(browser, url);
    await android(browser, url);
    console.log("PASS: desktop and Android app download controls");
  } finally {
    if (browser) await browser.close();
    if (child) {
      child.stdin.end();
      for (let count = 0; count < 40 && child.exitCode === null && child.pid; count++) await delay(100);
      if (child.exitCode === null && child.pid) child.kill();
    }
    assert.equal(path.dirname(fs.realpathSync(temporary)), tempRoot);
    fs.rmSync(temporary, {recursive: true, force: true, maxRetries: 6, retryDelay: 100});
  }
}

main().catch(() => {
  console.error(`FAIL: app download (${phase})`);
  process.exitCode = 1;
});
