"use strict";

const assert = require("node:assert/strict");
const {spawn} = require("node:child_process");
const {createHash, X509Certificate} = require("node:crypto");
const {existsSync, readFileSync, writeFileSync} = require("node:fs");
const path = require("node:path");
const {createInterface} = require("node:readline");
const {chromium, firefox, webkit, devices} = require("playwright");

const root = path.resolve(__dirname, "..");
const python = path.join(root, process.platform === "win32" ? ".venv/Scripts/python.exe" : ".venv/bin/python");
const profiles = {
  "desktop-chromium": [chromium, "Desktop Chrome"],
  "desktop-firefox": [firefox, "Desktop Firefox"],
  "desktop-webkit": [webkit, "Desktop Safari"],
  "pixel7-chromium": [chromium, "Pixel 7", true],
  "pixel7-firefox": [firefox, "Pixel 7"],
  "galaxy-chromium": [chromium, "Galaxy S24", true],
  "iphone-webkit": [webkit, "iPhone 15"],
  "ipad-webkit": [webkit, "iPad (gen 11)"],
};
const password = "synthetic-browser-matrix-password";
const button = (page, name) => page.getByRole("button", {name, exact: true});

function deviceOptions(engine, name) {
  const {defaultBrowserType, ...options} = devices[name];
  if (engine === firefox) {
    delete options.isMobile; // Firefox does not emulate the mobile viewport meta tag.
    if (name === "Pixel 7") {
      options.userAgent = options.userAgent
        .replace(/AppleWebKit.*$/, "Gecko/151.0 Firefox/151.0")
        .replace(/; K\)/, "; Mobile; rv:151.0)");
    }
  }
  // WinCairo mobile viewport emulation scrolls horizontally even on an empty page.
  // Keep the device's viewport, user agent, and touch settings on Windows.
  if (engine === webkit && process.platform === "win32") delete options.isMobile;
  return options;
}

async function fixture() {
  const child = spawn(python, ["-I", "-B", "tests/browser_matrix_fixture.py"],
    {cwd: root, stdio: ["pipe", "pipe", "ignore"], windowsHide: true});
  const lines = createInterface({input: child.stdout});
  const exited = new Promise(resolve => child.once("close", resolve));
  child.stdin.on("error", () => {});
  const stop = async () => {
    child.stdin.end();
    let timer;
    try {
      if (!await Promise.race([exited.then(() => true), new Promise(resolve => { timer = setTimeout(() => resolve(false), 12000); })])) {
        child.kill();
        await exited;
        throw new Error("fixture_shutdown");
      }
    } finally {
      clearTimeout(timer);
      lines.close();
    }
  };
  let timeout;
  try {
    const data = await new Promise((resolve, reject) => {
      timeout = setTimeout(() => reject(new Error("fixture_timeout")), 30000);
      child.once("error", () => reject(new Error("fixture_spawn")));
      child.once("close", () => reject(new Error("fixture_exit")));
      lines.once("line", line => {
        try { resolve(JSON.parse(line)); } catch { reject(new Error("fixture_descriptor")); }
      });
    });
    assert.match(data.owner, /^http:\/\/127\.0\.0\.1:\d+$/);
    assert.match(data.mobile, /^https:\/\/127\.0\.0\.1:\d+$/);
    assert.match(data.token, /^[A-Za-z0-9_-]{43}$/);
    return {...data, stop};
  } catch (error) {
    try { await stop(); } catch { /* Preserve the startup failure. */ }
    throw error;
  } finally {
    clearTimeout(timeout);
  }
}

async function noOverflow(page) {
  const overflow = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
  assert.ok(overflow <= 1, "layout overflow: " + overflow);
}

async function ownerApi(server, route, options = {}) {
  const {headers, ...request} = options;
  const response = await fetch(server.owner + "/api/" + route, {
    ...request,
    headers: {...headers, Authorization: "Bearer " + server.token},
    signal: AbortSignal.timeout(6000),
  });
  assert.ok(response.ok);
  return response;
}

async function checkUntrustedTls(browser, mobile) {
  const context = await browser.newContext();
  try {
    const page = await context.newPage();
    let refused = false;
    try {
      const response = await page.goto(mobile, {timeout: 6000});
      // Some Firefox builds display a browser error document instead of rejecting navigation.
      refused = response === null && !page.url().startsWith(mobile);
    } catch (error) {
      if (error.name === "TimeoutError") throw error;
      refused = true;
    }
    assert.ok(refused);
  } finally {
    await context.close();
  }
}

async function manifestFromChromium(context, page) {
  const session = await context.newCDPSession(page);
  try {
    const manifest = await session.send("Page.getAppManifest");
    assert.equal(manifest.errors.filter(error => error.critical).length, 0);
    return JSON.parse(manifest.data);
  } finally {
    await session.detach();
  }
}

async function checkManifest(context, page, engine, mobile) {
  const link = page.locator('link[rel="manifest"]');
  assert.equal(await link.getAttribute("href"), "/manifest.webmanifest");
  assert.equal(await link.getAttribute("crossorigin"), "use-credentials");
  const manifest = engine === chromium
    ? await manifestFromChromium(context, page)
    : await page.evaluate(async () => {
      const link = document.querySelector('link[rel="manifest"]');
      const response = await fetch(link.href, {credentials: "include"});
      if (!response.ok || !response.headers.get("content-type").includes("application/manifest+json")) {
        throw new Error("manifest_unavailable");
      }
      return response.json();
    });
  assert.equal(new URL(manifest.start_url, mobile).href, mobile + "/");
  assert.equal(new URL(manifest.scope, mobile).href, mobile + "/");
  assert.equal(manifest.display, "standalone");
  assert.equal(manifest.share_target.action, "/android/share");
  assert.equal(manifest.share_target.method, "POST");
  assert.equal(manifest.share_target.params.files[0].name, "files");
  for (const size of [192, 512]) {
    const icon = manifest.icons.find(entry => entry.sizes === size + "x" + size);
    assert.ok(icon?.src.startsWith("data:image/png;base64,"));
    const png = Buffer.from(icon.src.split(",")[1], "base64");
    assert.equal(png.readUInt32BE(16), size);
    assert.equal(png.readUInt32BE(20), size);
  }
}

async function testProfile(name, [engine, device, shareTarget]) {
  let browser, server;
  let phase = "start";
  try {
    server = await fixture();
    browser = await engine.launch({headless: true});
    phase = "untrusted-tls";
    await checkUntrustedTls(browser, server.mobile);
    if (engine === chromium) {
      await browser.close();
      const certificate = new X509Certificate(readFileSync(server.certificate));
      assert.ok(certificate.checkIP("127.0.0.1"));
      const pin = createHash("sha256").update(certificate.publicKey.export({type: "spki", format: "der"})).digest("base64");
      browser = await engine.launch({args: ["--ignore-certificate-errors-spki-list=" + pin]});
    }
    const context = await browser.newContext({...deviceOptions(engine, device), ignoreHTTPSErrors: true});
    const page = await context.newPage();
    page.setDefaultTimeout(12000);
    page.setDefaultNavigationTimeout(8000);
    let jsError = false;
    page.on("pageerror", () => { jsError = true; });

    phase = "login";
    assert.equal((await context.request.get(server.mobile + "/manifest.webmanifest")).status(), 403);
    assert.equal((await context.request.get(server.mobile + "/inbox-worker.js")).status(), 403);
    await context.addCookies([{name: "matrix_edge", value: "synthetic", url: server.mobile, secure: true}]);
    await page.goto(server.mobile);
    phase = "login-layout";
    await noOverflow(page);
    phase = "login";
    await page.getByLabel("Passwort").fill("wrong-matrix-password");
    await button(page, "Anmelden").click();
    await page.getByText("Das Passwort stimmt nicht.").waitFor();
    await page.getByLabel("Passwort").fill(password);
    await button(page, "Anmelden").click();
    await button(page, "App installieren").waitFor();
    await page.waitForURL(url => url.pathname === "/android/");
    phase = "mobile-entry-layout";
    await noOverflow(page);
    assert.equal(await page.locator(".android-brand").evaluate(header => {
      const rightEdge = header.getBoundingClientRect().right;
      return header.scrollWidth <= header.clientWidth + 1 && [...header.children].every(child =>
        child.hidden || child.getBoundingClientRect().right <= rightEdge + 0.5);
    }), true);
    assert.equal(await button(page, "Abmelden").isVisible(), false);
    await page.locator(".session-menu summary").click();
    await button(page, "Abmelden").waitFor();
    await page.keyboard.press("Escape");
    assert.equal(await button(page, "Abmelden").isVisible(), false);

    phase = "upload-page-manifest";
    await page.getByRole("heading", {name: "Handy verbinden"}).waitFor();
    await checkManifest(context, page, engine, server.mobile);
    assert.equal(await page.evaluate(() => isSecureContext), true);
    assert.equal((await context.request.get(server.mobile + "/inbox-worker.js")).status(), 200);
    if (engine === chromium) {
      phase = "worker-registration";
      await page.evaluate(async () => {
        await navigator.serviceWorker.register("/inbox-worker.js", {scope: "/"});
      });
      await page.waitForFunction(() => Boolean(navigator.serviceWorker.controller), null, {timeout: 15000});
    }
    await noOverflow(page);

    phase = "pairing";
    assert.equal((await context.request.get(server.mobile + "/api/items")).status(), 404);
    assert.equal((await context.request.get(server.mobile + "/api/android/session")).status(), 401);
    const response = await ownerApi(server, "android/pair-code", {
      method: "POST", body: "{}", headers: {Origin: server.owner, "Content-Type": "application/json"},
    });
    const {code} = await response.json();
    await page.getByLabel("Einmalcode").fill(code);
    await button(page, "Verbinden").click();
    await button(page, "Dateien auswählen").waitFor();

    phase = shareTarget ? "simulated-share-and-upload" : "file-picker-and-upload";
    const file = {name: "Browser-Test.pdf", mimeType: "application/pdf", buffer: Buffer.from("%PDF-1.4\n% fixture " + name)};
    if (shareTarget) {
      await page.goto(server.mobile + "/android/test-share");
      await page.getByLabel("Datei", {exact: true}).setInputFiles(file);
      await button(page, "Teilen").click();
      await page.waitForURL(url => url.pathname === "/android/");
    } else {
      const chooserEvent = page.waitForEvent("filechooser");
      await button(page, "Dateien auswählen").click();
      const chooser = await chooserEvent;
      const filePath = path.join(path.dirname(server.certificate), file.name);
      writeFileSync(filePath, file.buffer, {flag: "wx"});
      await chooser.setFiles(filePath);
    }
    try {
      await page.getByText(file.name, {exact: true}).waitFor();
    } catch (error) {
      const code = await page.locator("#status").evaluate(element => {
        const text = element.textContent;
        if (text.startsWith("Die Auswahl konnte lokal")) return "browser_storage";
        if (text.startsWith("Es wurden keine")) return "file_validation";
        if (text.startsWith("Es wartet bereits")) return "pending_draft";
        if (text.startsWith("Du kannst jetzt")) return "awaiting_selection";
        if (/datei|auswahl/i.test(text)) return "file_selection";
        return "no_status";
      });
      throw new Error(code);
    }
    phase = "draft-survives-reload";
    await page.reload();
    await page.getByText(file.name, {exact: true}).waitFor();
    await noOverflow(page);
    const before = await (await ownerApi(server, "items")).json();
    assert.equal(before.total, 0);
    if (name === "pixel7-chromium") {
      phase = "login-expiry-keeps-draft";
      const logout = await page.evaluate(async () => (await fetch("/auth/logout", {method:"POST"})).status);
      assert.equal(logout, 200);
      await button(page, "Dateien hochladen").click();
      await page.getByText(/^Deine Inbox-Anmeldung ist abgelaufen/).waitFor();
      await page.getByRole("link", {name: "Inbox erneut öffnen"}).click();
      await page.getByLabel("Passwort").fill(password);
      await button(page, "Anmelden").click();
      await page.getByText(file.name, {exact: true}).waitFor();
      assert.equal((await (await ownerApi(server, "items")).json()).total, 0);
      await page.locator("#send").filter({hasText:"Erneut versuchen"}).click();
    } else {
      await button(page, "Dateien hochladen").click();
    }
    await page.getByText("Original gespeichert.", {exact: true}).waitFor();

    phase = "original-and-revocation";
    const {total, items} = await (await ownerApi(server, "items")).json();
    assert.equal(total, 1);
    assert.equal(items[0].filename, file.name);
    const download = await ownerApi(server, "items/" + items[0].id + "/download");
    assert.ok(Buffer.from(await download.arrayBuffer()).equals(file.buffer));
    await ownerApi(server, "android/revoke", {
      method: "POST", body: "{}", headers: {Origin: server.owner, "Content-Type": "application/json"},
    });
    assert.equal((await context.request.get(server.mobile + "/api/android/session")).status(), 401);
    if (name === "desktop-chromium") {
      phase = "sign-out-from-session-menu";
      await page.locator(".session-menu summary").click();
      await button(page, "Abmelden").click();
      await page.getByLabel("Passwort").waitFor();
    }
    assert.equal(jsError, false);
    return true;
  } catch (error) {
    const location = /browser-matrix\.e2e\.cjs:(\d+)/.exec(error.stack || "")?.[1] || "?";
    const networkError = error.message.match(/(?:ERR_[A-Z_]+|SEC_ERROR_[A-Z_]+|SSL_ERROR_[A-Z_]+)/)?.[0];
    const overflow = /^layout overflow: ([-0-9]+)$/.exec(error.message)?.[1];
    const fixtureError = /^(fixture_[a-z]+|browser_storage|file_validation|pending_draft|awaiting_selection|file_selection|no_status)$/.test(error.message) ? ", " + error.message : "";
    const code = error.code === "ERR_ASSERTION" && Number.isInteger(error.actual) ? " actual=" + error.actual : "";
    console.error("FAIL " + name + " (" + phase + ": " + error.name + ", line " + location
      + (networkError ? ", " + networkError : "") + code + fixtureError + (overflow ? ", overflow=" + overflow : "") + ")");
    return false;
  } finally {
    try {
      if (browser) await browser.close();
    } finally {
      if (server) await server.stop();
    }
  }
}

async function main() {
  const args = process.argv.slice(2);
  if (args.length === 1 && args[0] === "--list") {
    console.log(Object.keys(profiles).join("\n"));
    return;
  }
  const selection = args.length ? [...new Set(args)] : Object.keys(profiles);
  if (selection.some(name => !Object.hasOwn(profiles, name))) {
    console.error("Unknown browser profile. Use npm run test:browser -- --list");
    process.exitCode = 2;
    return;
  }
  if (!existsSync(python)) {
    console.error("Missing repository .venv. See the browser test setup in README.md.");
    process.exitCode = 2;
    return;
  }
  const engines = new Set(selection.map(name => profiles[name][0]));
  if ([...engines].some(engine => !existsSync(engine.executablePath()))) {
    console.error("Browser binaries missing. Run npm run test:browser:install.");
    process.exitCode = 2;
    return;
  }

  let passed = 0;
  for (const name of selection) {
    try {
      if (await testProfile(name, profiles[name])) {
        passed++;
        console.log("PASS " + name);
      }
    } catch (error) {
      console.error("FAIL " + name + " (fixture cleanup: " + error.name + ")");
    }
  }
  console.log(passed + "/" + selection.length + " browser profiles passed.");
  if (passed !== selection.length) process.exitCode = 1;
}

main().catch(error => {
  console.error("Browser matrix failed: " + error.name);
  process.exitCode = 1;
});
