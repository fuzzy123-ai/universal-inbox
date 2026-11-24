"use strict";
const assert = require("node:assert/strict");
const {spawn} = require("node:child_process");
const fs = require("node:fs"), os = require("node:os"), path = require("node:path");
const {setTimeout: delay} = require("node:timers/promises");
const engines = require("playwright");
const engine = process.argv.find(x => x.startsWith("--browser="))?.slice(10) || "chromium";
const root = path.resolve(__dirname, ".."), temporary = fs.mkdtempSync(path.join(os.tmpdir(), "inbox-file-actions-"));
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
    const requests = [];
    page.on("request", request => { if (request.method() !== "GET") requests.push(request.method()); });
    for (const filename of ["Fixture.PDF", "Photo.jpg", "Unknown.unlisted"]) {
      const response = await page.request.post(new URL("/api/items?filename=" + encodeURIComponent(filename), descriptor.url).href,
        {headers: {Authorization: "Bearer " + descriptor.token}, data: Buffer.from("synthetic " + filename)});
      assert.equal(response.status(), 200);
    }
    requests.length = 0;
    await page.goto(descriptor.url + "#token=" + descriptor.token);
    const row = page.locator("#file-rows tr").filter({hasText: "Fixture.PDF"});
    await row.locator("img.file-type-icon").waitFor();
    assert.match(await row.locator("img").getAttribute("src"), /file-icons\/pdf.svg$/);
    assert.match(await page.locator("#file-rows tr").filter({hasText: "Unknown.unlisted"}).locator("img").getAttribute("src"), /file-icons\/blank.svg$/);
    const trigger = row.getByRole("button", {name: "Dateiaktionen f\u00fcr Fixture.PDF"});
    await trigger.click();
    const menu = page.getByRole("menu", {name: "Dateiaktionen"});
    await menu.waitFor();
    assert.equal(await trigger.getAttribute("aria-expanded"), "true");
    await page.keyboard.press("End");
    assert.equal(await page.evaluate(() => document.activeElement.textContent), "\u00dcberall l\u00f6schen \u2026");
    await page.keyboard.press("Escape");
    assert.equal(await menu.count(), 0);
    assert.equal(await trigger.evaluate(e => document.activeElement === e), true);
    await trigger.click();
    await page.getByRole("menuitem", {name: "\u00dcberall l\u00f6schen \u2026"}).click();
    const dialog = page.getByRole("dialog", {name: "\u00dcberall l\u00f6schen"});
    await dialog.getByText(/noch nicht freigeschaltet/).waitFor();
    assert.equal(await dialog.getByRole("button", {name: "F\u00fcr L\u00f6schung vormerken"}).isDisabled(), true);
    assert.equal(await dialog.locator("li").count(), 3);
    assert.equal(requests.length, 0);
    await page.evaluate(() => { const row = document.querySelector("#file-rows tr[data-item-id]"); row.replaceWith(row.cloneNode(true)); });
    assert.equal(await dialog.isVisible(), true);
    const output = process.env.INBOX_TEST_OUTPUT || path.join(root, "build", "file-actions-proof");
    fs.mkdirSync(output, {recursive: true});
    await page.screenshot({path: path.join(output, `file-actions-${engine}.png`)});
    await dialog.getByRole("button", {name: "Schlie\u00dfen"}).click();
    await trigger.click();
    await page.screenshot({path: path.join(output, `file-menu-${engine}.png`)});
    await page.keyboard.press("Escape");
    await page.emulateMedia({colorScheme: "dark"});
    await trigger.click();
    await page.screenshot({path: path.join(output, `file-menu-dark-${engine}.png`)});
    await page.keyboard.press("Escape");
    await page.setViewportSize({width: 960, height: 844});
    await trigger.click();
    const bounds = await menu.boundingBox();
    assert.ok(bounds.x >= 0 && bounds.x + bounds.width <= 960);
    await page.keyboard.press("Escape");
    await page.route("**/api/items/*/deletion", route => route.abort());
    await trigger.click();
    await page.getByRole("menuitem", {name: "\u00dcberall l\u00f6schen \u2026"}).click();
    await dialog.getByText(/konnten nicht gepr\u00fcft werden/).waitFor();
    assert.equal(await dialog.getByRole("button", {name: "F\u00fcr L\u00f6schung vormerken"}).isDisabled(), true);
    assert.deepEqual(errors, []);
    console.log(`PASS ${engine}: file icons, fallback, keyboard menu, bounded dialog, no deletion writes, responsive bounds, failed-read recovery`);
  } catch (e) { console.error(`FAIL ${engine}: ${e.name}: ${String(e.message).slice(0, 240)}`); process.exitCode = 1; }
  finally { await browser?.close(); backend.stdin.end(); await delay(300); if (backend.exitCode === null) backend.kill(); }
})();
