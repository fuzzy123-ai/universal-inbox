"use strict";
const assert = require("node:assert/strict");
const {spawn} = require("node:child_process");
const fs = require("node:fs"), os = require("node:os"), path = require("node:path");
const {setTimeout: delay} = require("node:timers/promises");
const engines = require("playwright");
const engine = process.argv.find(x => x.startsWith("--browser="))?.slice(10) || "chromium";
const root = path.resolve(__dirname, ".."), temporary = fs.mkdtempSync(path.join(os.tmpdir(), "inbox-local-folder-"));
const launch = path.join(temporary, "launch.json");
const backend = spawn(path.join(root, process.platform === "win32" ? ".venv/Scripts/python.exe" : ".venv/bin/python"),
  ["-I", "-m", "universal_inbox", "--data-dir", path.join(temporary, "data"), "--launch-file", launch, "--no-browser", "--parent-pipe", "--import-review"],
  {cwd: root, stdio: ["pipe", "ignore", "ignore"], windowsHide: true});
backend.stdin.on("error", () => {});
let browser;
(async () => {
  try {
    for (let i = 0; !fs.existsSync(launch) && i < 150; i++) await delay(100);
    const descriptor = JSON.parse(fs.readFileSync(launch, "utf8"));
    browser = await engines[engine].launch({headless: true});
    const page = await browser.newPage({viewport: {width: 1440, height: 1000}}), errors = [], writes = [];
    page.on("pageerror", e => errors.push(e.name));
    page.on("request", req => { if (req.method() === "POST" && /\/api\/(items|import\/folders)$/.test(new URL(req.url()).pathname)) writes.push(req); });
    await page.route("**/api/connections**", route => route.fulfill({json: route.request().url().includes("reachability") ? {status: "ok"} : {connections: {
      nextcloud: {state: "server_managed", username: "fixture-cloud", folder: "Fixture Inbox"},
      paperless: {state: "server_managed", username: "fixture-archive", mode: "automatic"}
    }}}));
    await page.addInitScript(() => {
      window.localProbe = {visited: 0, opened: 0, descended: 0};
      window.showDirectoryPicker = async () => ({kind: "directory", name: "Synthetic archive", async *values() {
        for (let i = 0; i < 55000; i++) {
          window.localProbe.visited++;
          yield {kind: "file", name: `File-${i}.txt`, async getFile() {
            window.localProbe.opened++; return new File(["Synthetic content"], `File-${i}.txt`, {lastModified: 1000});
          }};
        }
      }});
    });
    await page.goto(descriptor.url + "#token=" + descriptor.token);
    await page.locator("#add-folder:not([disabled])").waitFor();
    await page.locator(".indicator-button[data-service='Nextcloud']").hover();
    await page.locator(".indicator-detail:visible").filter({hasText: "Dienstkonto: fixture-cloud"}).waitFor();
    await page.locator("#add-folder").click();
    const dialog = page.locator(".local-folder-dialog");
    await dialog.locator("li").nth(99).waitFor();
    assert.equal(await dialog.locator("li").count(), 100);
    assert.deepEqual(await page.evaluate(() => window.localProbe), {visited: 100, opened: 0, descended: 0});
    assert.equal(writes.length, 0);
    await dialog.getByRole("button", {name: "Weitere 100 Einträge"}).click();
    await dialog.getByText("File-199.txt", {exact: true}).waitFor();
    assert.equal(await dialog.locator("li").count(), 100);
    assert.equal((await page.evaluate(() => window.localProbe)).visited, 200);
    await dialog.locator("input").nth(0).check(); await dialog.locator("input").nth(1).check();
    const output = process.env.INBOX_TEST_OUTPUT || temporary;
    fs.mkdirSync(output, {recursive: true});
    if (engine === "chromium") {
      await page.screenshot({path: path.join(output, "local-folder-desktop.png")});
      await page.setViewportSize({width: 390, height: 844});
      assert.ok(await dialog.evaluate(n => n.getBoundingClientRect().right <= innerWidth));
      await page.screenshot({path: path.join(output, "local-folder-mobile.png")});
      await page.setViewportSize({width: 1440, height: 1000});
    }
    await dialog.getByRole("button", {name: "2 Dateien sichten"}).click();
    await page.locator(".import-row").first().waitFor();
    assert.equal(writes.length, 1);
    assert.equal(new URL(writes[0].url()).pathname, "/api/import/folders");
    assert.equal(writes[0].postDataJSON().files.length, 2);
    assert.equal((await page.evaluate(() => window.localProbe)).opened, 2);
    const sourceId = await page.locator("#import-review").getByLabel("Quelle", {exact: true}).inputValue();
    await page.locator(".import-row button").first().click();
    await page.getByRole("group", {name: "Entscheidung für diese Datei", exact: true}).getByRole("button", {name: "Später", exact: true}).click();
    await page.locator(".import-status").filter({hasText: "Entscheidung gespeichert"}).waitFor();
    await page.reload();
    await page.getByRole("button", {name: "Import", exact: true}).click();
    await page.locator("#import-review").getByLabel("Quelle", {exact: true}).selectOption(sourceId);
    await page.locator(".import-row").nth(1).waitFor();
    await page.locator("#import-review").getByRole("button", {name: "Ordner erneut wählen", exact: true}).click();
    await page.locator(".local-folder-dialog li").nth(99).waitFor();
    await page.locator(".local-folder-dialog").getByRole("button", {name: "Weitere 100 Einträge"}).click();
    await page.locator(".local-folder-dialog").getByText("File-100.txt", {exact: true}).waitFor();
    await page.locator(".local-folder-dialog input").first().check();
    await page.locator(".local-folder-dialog").getByRole("button", {name: "1 Datei sichten"}).click();
    await page.locator(".import-status").filter({hasText: "lokale Vorschauen verbunden"}).waitFor();
    assert.equal(writes.length, 1); // Preview reattachment must not republish a subset.
    assert.equal(await page.locator(".import-row").count(), 2);
    await page.locator(".import-row").getByText("Später", {exact: true}).waitFor();
    await page.getByRole("button", {name: "Verbindungen", exact: true}).click();
    await page.locator("#connection-settings").getByText("fixture-cloud", {exact: true}).waitFor();
    await page.locator("#connection-settings").getByText("fixture-archive", {exact: true}).waitFor();
    assert.deepEqual(errors, []);
    console.log(`PASS ${engine}: synthetic 55k, 100 DOM rows, zero uploads, selected metadata, preview reattachment preserves decisions, both service identities`);
  } catch (e) { console.error(`FAIL ${engine}: ${e.name}: ${String(e.message).slice(0, 240)}`); process.exitCode = 1; }
  finally { await browser?.close(); backend.stdin.end(); await delay(300); if (backend.exitCode === null) backend.kill(); }
})();
