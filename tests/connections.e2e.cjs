"use strict";

const assert = require("node:assert/strict");
const {spawn} = require("node:child_process");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const {setTimeout: delay} = require("node:timers/promises");
const {chromium} = require("playwright");

const root = path.resolve(__dirname, "..");
const temporary = fs.mkdtempSync(path.join(fs.realpathSync(os.tmpdir()), "inbox-connections-"));
const python = path.join(root, process.platform === "win32" ? ".venv/Scripts/python.exe" : ".venv/bin/python");
const children = [];
let phase = "fixture_start";

function start(args, stdout = "ignore") {
  const child = spawn(python, args, {cwd: root, stdio: ["pipe", stdout, "ignore"], windowsHide: true});
  children.push(child);
  child.stdin.on("error", () => {});
  child.once("error", () => { child.failed = true; });
  return child;
}
async function waitFor(read, timeout = 16000) {
  const deadline = Date.now() + timeout;
  do {
    const result = await read();
    if (result) return result;
    await delay(80);
  } while (Date.now() < deadline);
  throw new Error("timed_out");
}
const button = (scope, name) => scope.getByRole("button", {name, exact: true});
const text = (scope, selector, content) => scope.locator(selector).filter({hasText: content}).waitFor();
async function connectionPage(browser, desc, viewport) {
  const page = await browser.newPage({viewport});
  page.setDefaultTimeout(10000);
  await page.goto(desc.url + "#token=" + desc.token);
  await button(page, "Verbindungen").click();
  return page;
}

async function main() {
  let browser;
  try {
    const providers = start(["-I", path.join(__dirname, "connections_server.py"), temporary], "pipe");
    let output = "";
    providers.stdout.on("data", bytes => { if (output.length <= 100) output += bytes.toString("utf8"); });
    const ports = await waitFor(() => output.endsWith("\n") && JSON.parse(output));
    for (const port of [ports.dav, ports.paperless]) assert.ok(Number.isInteger(port) && port > 0 && port <= 65535);
    const launchFile = path.join(temporary, "session.json");
    const backend = start(["-I", "-m", "universal_inbox", "--no-browser", "--parent-pipe",
      "--data-dir", path.join(temporary, "data"), "--launch-file", launchFile,
      "--local-nextcloud-port", String(ports.dav), "--local-paperless-port", String(ports.paperless)]);
    const descriptor = await waitFor(() => {
      assert.equal(backend.exitCode, null);
      assert.ok(!backend.failed);
      return fs.existsSync(launchFile) && JSON.parse(fs.readFileSync(launchFile, "utf8"));
    });
    assert.match(descriptor.url, /^http:\/\/127\.0\.0\.1:\d+\/$/);
    assert.match(descriptor.token, /^[A-Za-z0-9_-]{43}$/);
    async function api(route) {
      try {
        const response = await fetch(new URL("api/" + route, descriptor.url),
          {headers: {Authorization: "Bearer " + descriptor.token}, signal: AbortSignal.timeout(8000)});
        assert.equal(response.ok, true);
        return response;
      } catch (error) {
        const pathKind = route.startsWith("items/") ? route.split("/").slice(2).join("-") : route.split("?")[0];
        error.testOperation = pathKind;
        throw error;
      }
    }
    try { browser = await chromium.launch({headless: true}); }
    catch { browser = await chromium.launch({channel: "msedge", headless: true}); }
    const page = await connectionPage(browser, descriptor, {width: 1440, height: 980});
    const errors = [];
    page.on("pageerror", () => errors.push("pageerror"));

    phase = "nextcloud_setup";
    const nc = page.getByRole("region", {name: "Nextcloud", exact: true});
    await button(nc, "Nextcloud einrichten").click();
    assert.equal(await button(page, "Paperless einrichten").isDisabled(), true);
    await nc.getByLabel("Nextcloud-Dienstkonto").fill("inbox-test");
    await nc.getByLabel("App-Passwort").fill("synthetic-wrong-password");
    assert.equal(await button(nc, "Speichern").isDisabled(), true);
    await button(nc, "Verbindung testen").click();
    await text(nc, ".service-feedback", "Zugriff verweigert");
    assert.equal(await button(nc, "Verbindung testen").evaluate(el => el === document.activeElement), true);
    await nc.getByLabel("App-Passwort").fill("synthetic-dav-password");
    await button(nc, "Verbindung testen").click();
    await text(nc, ".service-feedback", "Verbindung geprüft");
    await page.keyboard.press("Tab");
    assert.equal(await button(nc, "Speichern").evaluate(el => el === document.activeElement), true);
    assert.equal((await (await api("connections")).json()).connections.nextcloud.state, "unconfigured");
    await nc.getByText("Optional: Schreibrecht prüfen").click();
    await button(nc, "Testdatei anlegen").click();
    await text(nc, ".service-feedback", "Testdatei angelegt und bytegleich gelesen");
    await button(nc, "Speichern").click();
    await text(nc, ".service-state", /^Verbunden$/);
    assert.equal(await nc.getByLabel("App-Passwort").count(), 0);
    assert.equal(await button(page, "Paperless einrichten").isEnabled(), true);

    phase = "paperless_setup";
    const pl = page.getByRole("region", {name: "Paperless", exact: true});
    await button(pl, "Paperless einrichten").click();
    await pl.getByLabel("Paperless-API-Token").fill("f".repeat(40));
    await button(pl, "Verbindung testen").click();
    await text(pl, ".service-feedback", "Zugriff verweigert");
    await pl.getByLabel("Paperless-API-Token").fill("e".repeat(40));
    await pl.getByLabel("Archivierung").selectOption("automatic");
    await button(pl, "Verbindung testen").click();
    await text(pl, ".service-feedback", "Verbindung geprüft");
    await button(pl, "Speichern").click();
    await text(pl, ".service-state", /^Verbunden$/);
    await text(pl, ".service-facts", "Automatisch");
    assert.equal((await (await api("capabilities")).json()).paperless_policy.mode, "automatic");

    phase = "responsive_view";
    await button(pl, "Paperless bearbeiten").click();
    assert.equal(await pl.getByLabel("Paperless-API-Token").inputValue(), "");
    const narrow = await connectionPage(browser, descriptor, {width: 390, height: 844});
    const mobileNextcloud = narrow.getByRole("region", {name: "Nextcloud", exact: true});
    await button(mobileNextcloud, "Nextcloud bearbeiten").click();
    assert.equal(await mobileNextcloud.getByLabel("App-Passwort").inputValue(), "");
    for (const view of [page, narrow]) {
      assert.equal(await view.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
      assert.equal(await view.getByRole("heading", {name: "Verbindungen", exact: true}).count(), 1);
    }
    if (process.argv.includes("--screenshots")) {
      const review = path.join(root, ".impeccable", "review");
      await page.screenshot({path: path.join(review, "connections-desktop.png"), fullPage: true, animations: "disabled"});
      await narrow.screenshot({path: path.join(review, "connections-mobile.png"), fullPage: true, animations: "disabled"});
      await button(mobileNextcloud, "Verbindung testen").click();
      await text(mobileNextcloud, ".service-feedback", "Verbindung geprüft");
      await narrow.keyboard.press("Tab");
      assert.equal(await button(mobileNextcloud, "Speichern").evaluate(el => el === document.activeElement), true);
      await narrow.screenshot({path: path.join(review, "connections-mobile-feedback.png"), fullPage: true, animations: "disabled"});
    }
    await narrow.close();

    phase = "server_managed_view";
    for (const width of [1440, 390]) {
      const managed = await browser.newPage({viewport: {width, height: 900}, colorScheme: width === 1440 ? "dark" : "light"});
      const folder = "C:\\Testordner\\Eingang";
      const secondFolder = "C:\\Testordner\\Pausiert";
      await managed.addInitScript(({folder, secondFolder}) => {
        window.watchdogCalls = [];
        window.openedServices = [];
        window.open = url => { window.openedServices.push(url); };
        window.inboxWatchdog = {
          list: async () => ({status: "ok", moveAllowed: false, folders: [
            {id: "test-inbox", path: folder, action: "copy", recursive: false, enabled: true, status: "watching"},
            {id: "test-paused", path: secondFolder, action: "copy", recursive: true, enabled: false, status: "off"},
          ]}),
          choose: async () => { window.watchdogCalls.push("choose"); return {status: "cancelled"}; },
          history: async id => {
            window.watchdogCalls.push(id);
            if (id === "test-paused") return {status: "ok", entries: []};
            const copies = window.watchdogCalls.filter(entry => entry === id).length;
            if (copies === 2) return {status: "unavailable"};
            const at = "2026-11-16T19:02:00Z";
            return {status: "ok", entries: [
              {name: "Rechnung_November.pdf", state: "copied", at},
              {name: "Download.tmp", state: "skipped", reason: "partial", at},
              {name: "Scan.pdf", state: "error", reason: "unreadable", at},
            ]};
          },
        };
      }, {folder, secondFolder});
      let backendStatus = 200;
      await managed.route("**/api/capabilities", async route => {
        if (backendStatus !== 200) return route.fulfill({status: backendStatus, json: {}});
        const response = await route.fetch();
        await route.fulfill({response, json: {...await response.json(), android_web_app: true}});
      });
      await managed.route("**/api/android/owner", route => route.fulfill({json: {
        managed_by: "cloudflare", paired: false, code_active: false,
      }}));
      await managed.route(url => url.pathname === "/api/connections", route => route.fulfill({json: {connections: {
        nextcloud: {state: "server_managed", folder: "Universal Inbox", login_url: "https://cloud.example.test/"},
        paperless: {state: "server_managed", mode: "automatic", login_url: "http://127.0.0.1:18766/",
          last_success: "2026-11-16T19:02:00Z", activity: {confirmed: 20}}
      }}}));
      await managed.route("**/api/connections/*/reachability", route => route.fulfill({json: {
        status: route.request().url().includes("/nextcloud/") ? "ok" : "access_denied",
      }}));
      await managed.route("**/api/connections/*/test", route => {
        assert.deepEqual(route.request().postDataJSON(), {});
        return route.request().url().includes("/nextcloud/")
          ? route.fulfill({json: {verified: true}})
          : route.fulfill({status: 422, json: {error: {code: "access_denied"}}});
      });
      await managed.goto(descriptor.url + "#token=" + descriptor.token);
      const ownerStatus = managed.waitForResponse("**/api/android/owner");
      await button(managed, "Einstellungen").click();
      await ownerStatus;
      const cloud = managed.getByRole("region", {name: "Nextcloud", exact: true});
      const archive = managed.getByRole("region", {name: "Paperless", exact: true});
      await text(cloud, ".service-facts", "Universal Inbox");
      await text(archive, ".service-facts", "Automatisch");
      assert.equal(await cloud.getByRole("link", {name: "Bei Nextcloud anmelden"}).getAttribute("href"), "https://cloud.example.test/");
      assert.equal(await archive.getByRole("link", {name: "Bei Paperless anmelden"}).getAttribute("href"), "http://127.0.0.1:18766/");
      await managed.locator("#connection-indicators [data-service=Nextcloud]").click();
      await managed.locator("#connection-indicators [data-service=Paperless]").click();
      const backendDot = managed.locator("#backend-connection");
      const nextcloudDot = managed.locator("[data-service=Nextcloud]");
      const paperlessDot = managed.locator("[data-service=Paperless]");
      await backendDot.locator('[data-tone="ok"]').waitFor();
      await nextcloudDot.locator('[data-tone="ok"]').waitFor();
      await paperlessDot.locator('[data-tone="error"]').waitFor();
      assert.match(await paperlessDot.getAttribute("title"), /Dienstzugang verweigert/);
      const dotPosition = await backendDot.boundingBox();
      assert.ok(dotPosition.x + dotPosition.width >= width - 10 && dotPosition.y + dotPosition.height >= 890);
      await backendDot.hover();
      await managed.waitForFunction(() => getComputedStyle(document.querySelector("#backend-connection-label")).opacity === "1");
      if (process.argv.includes("--screenshots")) {
        await managed.screenshot({path: path.join(root, ".impeccable", "review", `backend-status-${width}.png`),
          animations: "disabled"});
      }
      backendStatus = 503;
      await managed.evaluate(() => window.dispatchEvent(new Event("offline")));
      await backendDot.locator('[data-tone="error"]').waitFor();
      await nextcloudDot.locator('[data-tone="busy"]').waitFor();
      backendStatus = 200;
      await managed.evaluate(() => window.dispatchEvent(new Event("online")));
      await nextcloudDot.locator('[data-tone="ok"]').waitFor();
      await backendDot.locator('[data-tone="ok"]').waitFor();
      assert.deepEqual(await managed.evaluate(() => window.openedServices), ["https://cloud.example.test/", "http://127.0.0.1:18766/"]);
      assert.equal(await managed.locator("input[type=password]").count(), 0);
      await button(cloud, "Nextcloud Dienstzugang prüfen").click();
      await text(cloud, '[role="status"]', "Der Zielordner ist lesbar.");
      await button(archive, "Paperless Dienstzugang prüfen").click();
      await text(archive, '[role="status"]', "Zugriff verweigert.");
      const watch = managed.getByRole("region", {name: "Watchdog", exact: true});
      const choose = button(watch, "Ordner auswählen");
      await choose.waitFor();
      assert.ok(await watch.locator(".service-header > .icon use").getAttribute("href") === "#i-folder");
      const locations = await managed.locator(".service-header .service-label h2:visible").evaluateAll(headings =>
        headings.map(heading => ({name: heading.textContent, x: heading.getBoundingClientRect().x})));
      assert.deepEqual(locations.map(item => item.name), ["Nextcloud", "Paperless", "Watchdog"]);
      assert.ok(locations.every(item => item.x === locations[0].x));
      assert.ok((await choose.boundingBox()).y < (await watch.getByRole("list", {name: "Eingerichtete Ordner"}).boundingBox()).y);
      assert.deepEqual(await managed.evaluate(() => window.watchdogCalls), []);
      await choose.click();
      await managed.waitForFunction(() => window.watchdogCalls.includes("choose"));
      assert.equal(await managed.getByRole("region", {name: "Mobilgeräte"}).count(), 0);
      const history = button(watch, "Verlauf ansehen für " + folder);
      const dialog = managed.getByRole("dialog", {name: "Watchdog-Verlauf"});
      if (process.argv.includes("--screenshots")) {
        const review = path.join(root, ".impeccable", "review");
        await managed.screenshot({path: path.join(review, `watchdog-connections-${width}.png`), fullPage: true, animations: "disabled"});
      }
      await history.click();
      await text(dialog, "#watchdog-history-folder", folder);
      await text(dialog, "#watchdog-history-summary", "1 kopiert · 1 übersprungen · 1 nicht verarbeitet");
      assert.equal(await dialog.locator(".watchdog-record").count(), 3);
      assert.equal(await button(dialog, "Schließen").evaluate(el => el === document.activeElement), true);
      if (process.argv.includes("--screenshots")) {
        await managed.screenshot({path: path.join(root, ".impeccable", "review", `watchdog-history-${width}.png`), animations: "disabled"});
      }
      const refresh = button(dialog, "Verlauf aktualisieren");
      await refresh.click();
      await text(dialog, "#watchdog-history-summary", "konnte nicht geladen werden");
      await refresh.click();
      await text(dialog, "#watchdog-history-summary", "1 kopiert");
      await managed.keyboard.press("Escape");
      await dialog.waitFor({state: "hidden"});
      assert.equal(await history.evaluate(el => el === document.activeElement), true);
      await button(watch, "Verlauf ansehen für " + secondFolder).click();
      await text(dialog, "#watchdog-history-summary", "keine neuen Einträge");
      assert.equal(await dialog.locator(".watchdog-record").count(), 0);
      await button(dialog, "Schließen").click();
      assert.equal(await managed.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
      backendStatus = 401;
      await managed.evaluate(() => window.dispatchEvent(new Event("online")));
      await text(managed, "#backend-connection-label", "Keine aktive Inbox-Sitzung");
      await backendDot.locator('[data-tone="busy"]').waitFor();
      await managed.close();
    }

    phase = "delivery";
    await page.getByRole("button", {name: /^Eingang/}).click();
    await page.locator("#file-picker").setInputFiles(["synthetic.pdf", "synthetic.docx"].map(name => path.join(temporary, name)));
    const ids = [];
    for (const filename of ["synthetic.pdf", "synthetic.docx"]) {
      await button(page, filename).waitFor();
      const listing = await (await api("items?q=" + filename)).json();
      const item = listing.items.find(row => row.filename === filename);
      assert.match(item.id, /^[a-f0-9]{32}$/);
      const itemPath = "items/" + item.id;
      const archived = await waitFor(async () => {
        const entry = await (await api(itemPath + "/paperless")).json();
        return entry.automatic && entry.job?.state === "archived" && entry.job;
      });
      ids.push(archived.document_id);
      const nextcloudVerified = await waitFor(async () =>
        (await (await api(itemPath + "/nextcloud")).json()).transfer?.state === "verified");
      assert.equal(nextcloudVerified, true);
      assert.equal((await (await api(itemPath + "/nextcloud/verify")).json()).verified, true);
      const original = Buffer.from(await (await api(itemPath + "/download")).arrayBuffer());
      assert.ok(original.equals(fs.readFileSync(path.join(temporary, filename))));
    }
    assert.equal(new Set(ids).size, 2);

    phase = "controls";
    await button(page, "Verbindungen").click();
    await button(pl, "Paperless pausieren").click();
    await text(pl, ".service-state", "Pausiert");
    await button(pl, "Paperless fortsetzen").click();
    await text(pl, ".service-state", /^Verbunden$/);
    await button(pl, "Paperless bearbeiten").click();
    await pl.getByText("Verbindung trennen", {exact: true}).click();
    await button(pl, "Zugang entfernen").click();
    await text(pl, ".service-state", "Getrennt");
    await text(nc, ".service-state", /^Verbunden$/);
    assert.equal(errors.length, 0);
    console.log("PASS: Nextcloud and Paperless settings, error recovery, desktop/mobile layout, PDF and DOCX delivery, pause/resume/disconnect");
  } finally {
    if (browser) await browser.close();
    for (const child of children.reverse()) {
      if (child.exitCode !== null || child.signalCode !== null || child.failed) continue;
      child.stdin.end();
      let closed = await Promise.race([new Promise(resolve => child.once("close", () => resolve(true))),
        delay(6500, false, {ref: false})]);
      if (!closed) {
        child.kill();
        closed = await Promise.race([new Promise(resolve => child.once("close", () => resolve(true))),
          delay(1500, false, {ref: false})]);
      }
      if (!closed) throw new Error("cleanup_timeout");
    }
    const resolved = fs.realpathSync(temporary);
    assert.equal(path.dirname(resolved), fs.realpathSync(os.tmpdir()));
    assert.ok(path.basename(resolved).startsWith("inbox-connections-"));
    fs.rmSync(resolved, {recursive: true, force: true});
  }
}

main().catch(error => {
  const line = /connections\.e2e\.cjs:(\d+):/.exec(error.stack || "")?.[1] || "?";
  console.error("FAIL: " + phase + (error.testOperation ? "/" + error.testOperation : "") + " (" + error.name + ", line " + line + ")");
  process.exitCode = 1;
});
