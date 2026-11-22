"use strict";

const assert = require("node:assert/strict");
const {spawn} = require("node:child_process");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const {setTimeout: delay} = require("node:timers/promises");
const {chromium, firefox, webkit} = require("playwright");

const root = path.resolve(__dirname, "..");
const tempRoot = fs.realpathSync(os.tmpdir());
const prefix = "universal-inbox-nextcloud-review-";
const engine = process.argv.find(arg => arg.startsWith("--browser="))?.slice(10) || "chromium";
const capture = engine === "chromium" && !process.argv.includes("--skip-screenshots");
const password = "fixture-app-password";
const wrongPassword = "fixture-invalid-password";
const account = "fixture-user";
const otherAccount = "fixture-other";
const first = /(?:^|\/)0001\.txt$/;
const nextPageFirst = /(?:^|\/)0201\.txt$/;
const draft = "Vormerkungen/Erste.txt";
const errors = [];
let step = "Backend-Start";

function fixture(temp, suffix) {
  const executable = process.platform === "win32" ? ".venv/Scripts/python.exe" : ".venv/bin/python";
  const profile = path.join(temp, "profile");
  const launchFile = path.join(temp, suffix + ".json");
  const metricsFile = path.join(temp, suffix + "-metrics.json");
  const child = spawn(path.join(root, executable), [
    "-I", "tests/nextcloud_review_fixture.py", "--data-dir", profile,
    "--launch-file", launchFile, "--metrics-file", metricsFile, "--no-browser", "--parent-pipe"
  ], {cwd: root, stdio: ["pipe", "ignore", "ignore"], windowsHide: true});
  child.once("error", () => { child.launchFailed = true; });
  child.stdin.on("error", () => {});
  return {child, profile, launchFile, metricsFile};
}

async function launchDescriptor({child, launchFile}) {
  for (let tries = 0; tries < 150; tries++) {
    if (child.exitCode !== null || child.launchFailed) throw new Error("fixture_unavailable");
    let result;
    try {
      result = JSON.parse(fs.readFileSync(launchFile, "utf8"));
    } catch {
      await delay(100);
      continue;
    }
    const url = new URL(result.url);
    assert.equal(url.origin, "http://127.0.0.1:" + url.port);
    assert.ok(Number(url.port) > 0);
    assert.equal(url.href, url.origin + "/");
    assert.match(result.token, /^[A-Za-z0-9_-]{43}$/);
    return result;
  }
  throw new Error("fixture_timeout");
}

async function stop({child}) {
  if (child.exitCode !== null || child.signalCode !== null || child.launchFailed) return;
  const closed = new Promise(resolve => child.once("close", resolve));
  child.stdin.end();
  if (await Promise.race([closed.then(() => true), delay(7000, false, {ref: false})])) return;
  if (process.platform === "win32") {
    const cleanup = spawn("taskkill.exe", ["/PID", String(child.pid), "/T", "/F"], {windowsHide: true, stdio: "ignore"});
    cleanup.once("error", () => child.kill());
  } else child.kill("SIGKILL");
  assert.equal(await Promise.race([closed.then(() => true), delay(2000, false, {ref: false})]), true);
}

function permittedRequest(request, origin) {
  const url = new URL(request.url());
  if (request.method() === "GET") {
    return url.protocol === "data:" || (url.origin === origin && ["http:", "blob:"].includes(url.protocol));
  }
  return request.method() === "POST" && url.protocol === "http:" && url.origin === origin
    && /^\/api\/import\/(?:nextcloud\/(?:connect|disconnect|review)|decisions)$/.test(url.pathname);
}

async function open(browser, launch, options = {}) {
  const context = await browser.newContext({...options, serviceWorkers: "block"});
  context.setDefaultTimeout(10000);
  context.setDefaultNavigationTimeout(15000);
  try {
    const origin = new URL(launch.url).origin;
    let otherTraffic = 0;
    context.on("request", request => {
      if (!permittedRequest(request, origin)) otherTraffic++;
    });
    await context.route("**/*", route => permittedRequest(route.request(), origin)
      ? route.continue()
      : route.abort("blockedbyclient"));
    // Use the exact static owner page because a host traffic filter can rewrite HTTP markup.
    const ownerMarkup = fs.readFileSync(path.join(root, "src", "universal_inbox", "web", "index.html"));
    await context.route(launch.url, async route => {
      const request = route.request();
      if (!request.isNavigationRequest() || request.method() !== "GET") return route.fallback();
      const response = await route.fetch({maxRedirects: 0});
      if (response.status() !== 200 || response.url() !== launch.url) return route.abort("failed");
      const headers = response.headers();
      for (const name of ["content-length", "content-encoding", "transfer-encoding"]) delete headers[name];
      await route.fulfill({response, headers, body: ownerMarkup});
    });
    const page = await context.newPage();
    page.on("pageerror", () => errors.push("pageerror"));
    await page.goto(launch.url + "#token=" + launch.token);
    await page.waitForFunction(() => !location.hash);
    await importTab(page).click();
    await panel(page).getByText("https://archive.example.test", {exact: true}).waitFor();
    return {context, page, assertNoOtherTraffic: () => assert.equal(otherTraffic, 0)};
  } catch (error) {
    await context.close();
    throw error;
  }
}

const review = page => page.locator("#import-review");
const panel = page => review(page).getByRole("region", {name: "Nextcloud", exact: true});
const importTab = page => page.getByRole("button", {name: "Import", exact: true});
const button = (scope, name) => scope.getByRole("button", {name, exact: true});
const list = page => review(page).getByRole("region", {name: "Dateiliste zur Sichtung"});
const file = (page, pattern) => list(page).getByRole("button", {name: pattern});
const row = (page, pattern) => list(page).locator(".import-row").filter({
  has: page.getByRole("button", {name: pattern})
});
const source = page => review(page).getByLabel("Quelle", {exact: true});
const batch = page => list(page).getByRole("group", {name: "Entscheidung für die Auswahl"});
const details = page => review(page).getByRole("group", {name: "Entscheidung für diese Datei"});
const target = page => review(page).getByLabel("Zielpfad", {exact: true});
const status = (page, message) => review(page).locator(":scope > .import-status").filter({hasText: message}).waitFor();
const nextcloudStatus = (page, message) => panel(page).locator(".import-status").filter({hasText: message}).waitFor();

async function login(page, username, secret = password) {
  const connection = panel(page);
  const field = connection.getByLabel("App-Passwort", {exact: true});
  assert.equal(await field.getAttribute("type"), "password");
  await connection.getByLabel("Nextcloud-Anmeldename", {exact: true}).fill(username);
  await field.fill(secret);
  // Check during the submit handler's task, before the network reply can arrive.
  const cleared = await connection.locator("form").evaluate(form => {
    form.requestSubmit();
    return form.querySelector("input[type=password]").value === "";
  });
  assert.equal(cleared, true);
  if (secret === password) {
    await button(connection, "Ordner öffnen").waitFor();
    await page.locator(".import-nextcloud:not([inert])").waitFor();
  } else {
    await nextcloudStatus(page, /Zugriff abgelehnt|Anmeldung ist fehlgeschlagen/);
    assert.equal(await field.inputValue(), "");
  }
}

async function noBrowserCredentials(page) {
  assert.equal(await page.evaluate(values => {
    const serialized = JSON.stringify({
      local: {...localStorage}, session: {...sessionStorage}, cookie: document.cookie,
      markup: document.documentElement.innerHTML, href: location.href
    });
    return values.every(value => !serialized.includes(value));
  }, [account, otherAccount, password, wrongPassword]), true);
}

function readMetrics(file) {
  return JSON.parse(fs.readFileSync(file, "utf8"));
}

function noStoredCredentials(directory) {
  for (const entry of fs.readdirSync(directory, {withFileTypes: true})) {
    const filename = path.join(directory, entry.name);
    if (entry.isDirectory()) noStoredCredentials(filename);
    else if (entry.isFile()) {
      const content = fs.readFileSync(filename);
      for (const value of [account, otherAccount, password, wrongPassword]) {
        assert.equal(content.includes(value), false);
      }
    }
  }
}

function backToRoot(page) {
  const trail = panel(page).getByRole("navigation", {name: "Nextcloud-Ordnerpfad"});
  return trail.getByRole("button").first().click();
}

async function openArchive(page) {
  const connection = panel(page);
  await button(connection, "Ordner öffnen").click();
  await button(connection, "Archiv").click();
  await connection.getByText(/1602 Dateien direkt/).waitFor();
  await button(connection, "Dateien dieses Ordners sichten").click();
  await file(page, first).waitFor();
}

async function previewText(page) {
  await file(page, first).click();
  await review(page).locator(".import-preview pre").filter({hasText: "Synthetischer Nextcloud-Text 0001."}).waitFor();
}

async function assertPage(page, index) {
  const pagination = list(page).getByRole("navigation", {name: "Nextcloud-Dateiseiten"});
  await pagination.getByText("Seite " + index + " von 9", {exact: true}).waitFor();
  assert.equal(await list(page).locator(".import-row").count(), 200);
}

async function browse(page, backend) {
  step = "Private Anmeldung";
  const connection = panel(page);
  await login(page, account, wrongPassword);
  await login(page, account);
  await noBrowserCredentials(page);
  assert.equal(await source(page).locator("option").count(), 1);
  await button(connection, "Ordner öffnen").click();
  await connection.getByText(/1 Datei direkt/).waitFor();

  step = "Ordnerseiten und Zugriffszustände";
  await button(connection, "Ordnerliste").click();
  const folders = connection.getByRole("list", {name: "Nextcloud-Unterordner"});
  await button(folders, "Ordner 0001").waitFor();
  assert.equal(await folders.getByRole("listitem").count(), 200);
  const initial = readMetrics(backend.metricsFile).folderlist_propfind;
  const pagination = connection.getByRole("navigation", {name: "Nextcloud-Ordnerseiten"});
  await button(pagination, "Nächste Ordnerseite").click();
  await button(folders, "Ordner 0201").waitFor();
  assert.equal(await folders.getByRole("listitem").count(), 1);
  assert.equal(readMetrics(backend.metricsFile).folderlist_propfind, initial);
  await button(pagination, "Vorherige Ordnerseite").click();
  await button(folders, "Ordner 0001").waitFor();
  assert.equal(readMetrics(backend.metricsFile).folderlist_propfind, initial);
  await backToRoot(page);
  await button(connection, "Ohne Zugriff").click();
  await nextcloudStatus(page, "Auf diesen Ordner kann nicht zugegriffen werden.");
  assert.equal(await button(connection, "Dateien dieses Ordners sichten").isVisible(), false);
  await backToRoot(page);
  await button(connection, "Leer").click();
  await connection.getByText(/0 Dateien direkt/).waitFor();
  await connection.getByText("Dieser Ordner enthält keine Unterordner.").waitFor();
  assert.equal(await source(page).locator("option").count(), 1);
  await backToRoot(page);

  step = "Nur direkte Dateien katalogisieren";
  await button(connection, "Archiv").click();
  await button(connection, "Unterordner").waitFor();
  await connection.getByText(/1602 Dateien direkt/).waitFor();
  await button(connection, "Dateien dieses Ordners sichten").click();
  await file(page, first).waitFor();
  await assertPage(page, 1);
  await review(page).locator(".import-summary").filter({hasText: /^1602 Dateien/}).waitFor();
  assert.equal(await button(list(page), "Ordner auswählen").isVisible(), false);
  assert.equal(await review(page).locator(".import-preview pre").count(), 0);
  const counts = readMetrics(backend.metricsFile);
  assert.equal(counts.preview_get, 0);
  assert.equal(counts.nested_folder_propfind, 0);
}

async function decide(page, backend) {
  step = "Auswahl und Rückgängig über Seitengrenzen";
  const next = () => button(list(page), "Nächste Dateiseite").click();
  const previous = () => button(list(page), "Vorherige Dateiseite").click();
  await button(list(page), "Sichtbare Dateien auswählen").click();
  await list(page).getByText(/^200 ausgewählt/).waitFor();
  await button(batch(page), "Später").click();
  await status(page, "Entscheidung gespeichert.");
  await row(page, first).getByText("Später", {exact: true}).waitFor();
  await next();
  await assertPage(page, 2);
  await row(page, nextPageFirst).getByText("Offen", {exact: true}).waitFor();
  await list(page).getByText("Keine Dateien ausgewählt.", {exact: true}).waitFor();
  await button(batch(page), "Rückgängig").click();
  await status(page, "Letzte Entscheidung rückgängig gemacht.");
  await assertPage(page, 2);
  await previous();
  await assertPage(page, 1);
  await row(page, first).getByText("Offen", {exact: true}).waitFor();

  step = "Explizite Vorschau und seitengebundener Entwurf";
  await previewText(page);
  assert.equal(readMetrics(backend.metricsFile).preview_get, 1);
  await target(page).fill(draft);
  await next();
  await assertPage(page, 2);
  assert.equal(await review(page).locator(".import-preview pre").count(), 0);
  assert.equal(await target(page).isVisible(), false);
  await previous();
  await assertPage(page, 1);
  assert.equal(readMetrics(backend.metricsFile).preview_get, 1);
  await previewText(page);
  assert.equal(await target(page).inputValue(), draft);

  step = "Konflikt blockiert weitere Änderungen";
  await row(page, first).getByRole("checkbox").check();
  assert.equal(await button(batch(page), "Später").isEnabled(), true);
  const decisionUrl = new URL("/api/import/decisions", page.url()).href;
  await page.route(decisionUrl, route => route.fulfill({
    status: 409, json: {error: {code: "import_conflict", message: "fixture conflict"}}
  }), {times: 1});
  await button(details(page), "Übernehmen").click();
  await status(page, "Lade die Quelle neu.");
  assert.equal(await button(batch(page), "Später").isDisabled(), true);
  await button(review(page), "Neu laden").click();
  await file(page, first).and(list(page).locator(".import-row-name:enabled")).waitFor();
  await assertPage(page, 1);
  await previewText(page);
  assert.equal(await target(page).inputValue(), draft);

  step = "Vormerkung bleibt lokal gespeichert";
  await button(details(page), "Übernehmen").click();
  await status(page, "Entscheidung gespeichert.");
  await row(page, first).getByText("Ziel: " + draft, {exact: true}).waitFor();
  const id = await source(page).inputValue();
  await page.reload();
  await importTab(page).click();
  await row(page, first).getByText("Ziel: " + draft, {exact: true}).waitFor();
  assert.equal(await review(page).locator(".import-preview pre").count(), 0);
  assert.equal(await source(page).inputValue(), id);
  await noBrowserCredentials(page);
  return id;
}

async function verifyRemoteInvalidation(page, backend) {
  step = "Ordnerwechsel prüft die aktive Sichtung";
  const connection = panel(page);
  await previewText(page);
  const before = readMetrics(backend.metricsFile).preview_get;
  await button(connection, "Ordner öffnen").click();
  await connection.getByText(/1 Datei direkt/).waitFor();
  await file(page, first).and(list(page).locator(".import-row-name:enabled")).waitFor();
  assert.equal(await review(page).locator(".import-preview pre").isVisible(), true);
  assert.equal(readMetrics(backend.metricsFile).preview_get, before);

  const origin = new URL(page.url()).origin;
  await page.route(url => url.origin === origin && url.pathname === "/api/import/catalog", async route => {
    const response = await route.fetch({maxRedirects: 0});
    const actual = await response.json();
    await route.fulfill({response, json: {
      ...actual, source: {...actual.source, status: "unavailable", count: 0}, items: [], publication: null
    }});
  }, {times: 1});
  await button(connection, "Archiv").click();
  await status(page, "Diese Quelle ist nicht verfügbar.");
  assert.equal(await review(page).locator(".import-preview pre").count(), 0);
  assert.equal(await list(page).isVisible(), false);

  step = "Fehlgeschlagene Vorschau sperrt die Sichtung";
  await button(review(page), "Neu laden").click();
  await file(page, first).and(list(page).locator(".import-row-name:enabled")).waitFor();
  for (const code of ["import_nextcloud_unavailable", "import_nextcloud_incomplete"]) {
    await row(page, first).getByRole("checkbox").check();
    assert.equal(await button(batch(page), "Später").isEnabled(), true);
    await page.route(url => url.origin === origin && url.pathname === "/api/import/preview", route => route.fulfill({
      status: 502, json: {error: {code, message: "fixture preview unavailable"}}
    }), {times: 1});
    await file(page, first).click();
    await review(page).locator(".import-preview").getByText(/Öffne den Ordner erneut zur Sichtung/).waitFor();
    assert.equal(await review(page).locator(".import-preview pre").count(), 0);
    assert.equal(await button(details(page), "Übernehmen").isDisabled(), true);
    assert.equal(await button(batch(page), "Später").isDisabled(), true);
    await button(connection, "Ordner erneut laden").click();
    await button(connection, "Dateien dieses Ordners sichten").click();
    await file(page, first).and(list(page).locator(".import-row-name:enabled")).waitFor();
  }
}

async function restore(page, shelf) {
  step = "Neuanmeldung nach Backend-Neustart";
  await panel(page).getByText(/neue Anmeldung nötig/).waitFor();
  await status(page, "Verbinde Nextcloud erneut");
  await login(page, account);
  await openArchive(page);
  assert.equal(await source(page).inputValue(), shelf);
  await row(page, first).getByText("Ziel: " + draft, {exact: true}).waitFor();

  step = "Andere Konten haben eigene Sichtungen";
  await button(panel(page), "Verbindung trennen").click();
  await nextcloudStatus(page, "Nextcloud-Verbindung getrennt.");
  await status(page, "Verbinde Nextcloud erneut");
  assert.equal(await file(page, first).count(), 0);
  await login(page, otherAccount);
  await openArchive(page);
  assert.notEqual(await source(page).inputValue(), shelf);
  await row(page, first).getByText("Offen", {exact: true}).waitFor();
  assert.equal(await row(page, first).getByText("Ziel: " + draft, {exact: true}).count(), 0);
  await noBrowserCredentials(page);
}

async function captures(browser, launch) {
  const dir = path.join(root, ".impeccable", "review");
  if (capture) fs.mkdirSync(dir, {recursive: true});
  for (const [device, viewport] of [["desktop", {width: 1440, height: 920}], ["mobile", {width: 390, height: 844}]]) {
    for (const colorScheme of ["light", "dark"]) {
      step = "Layout " + device + " " + colorScheme;
      const {context, page, assertNoOtherTraffic} = await open(browser, launch, {
        viewport, colorScheme, hasTouch: device === "mobile"
      });
      try {
        await openArchive(page);
        await previewText(page);
        await page.evaluate(async () => {
          await document.fonts.ready;
          await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
          window.scrollTo(0, 0);
        });
        assert.equal(await page.evaluate(() =>
          document.documentElement.scrollWidth - document.documentElement.clientWidth > 1), false);
        if (capture) await page.screenshot({
          path: path.join(dir, "nextcloud-" + device + "-" + colorScheme + ".png"),
          fullPage: true, animations: "disabled"
        });
        assertNoOtherTraffic();
      } finally {
        await context.close();
      }
    }
  }
}

async function main() {
  const temp = fs.mkdtempSync(path.join(tempRoot, prefix));
  const fixtures = [];
  let browser;
  try {
    const type = {chromium, firefox, webkit}[engine];
    assert.ok(type);
    const firstRun = fixture(temp, "first");
    fixtures.push(firstRun);
    const initial = await launchDescriptor(firstRun);
    step = "Headless-Browser-Start";
    browser = await type.launch({headless: true});
    const started = await open(browser, initial);
    let shelf;
    try {
      await browse(started.page, firstRun);
      shelf = await decide(started.page, firstRun);
      await verifyRemoteInvalidation(started.page, firstRun);
      started.assertNoOtherTraffic();
      const metrics = readMetrics(firstRun.metricsFile);
      assert.equal(metrics.non_read, 0);
      assert.equal(metrics.nested_folder_propfind, 0);
    } finally {
      await started.context.close();
      await stop(firstRun);
    }

    step = "Reiner Metadatenbestand ohne Zugangsdaten";
    assert.deepEqual(fs.readdirSync(path.join(firstRun.profile, "originals")), []);
    noStoredCredentials(firstRun.profile);
    const secondRun = fixture(temp, "second");
    fixtures.push(secondRun);
    const restarted = await launchDescriptor(secondRun);
    const resumed = await open(browser, restarted);
    try {
      await restore(resumed.page, shelf);
      resumed.assertNoOtherTraffic();
    } finally {
      await resumed.context.close();
    }
    await captures(browser, restarted);
    step = "Keine Hintergrundübertragungen oder Browserfehler";
    assert.equal(readMetrics(secondRun.metricsFile).non_read, 0);
    assert.deepEqual(fs.readdirSync(path.join(secondRun.profile, "originals")), []);
    assert.equal(errors.length, 0);
  } catch (error) {
    const name = ["AssertionError", "Error", "TimeoutError", "TypeError"].includes(error?.name) ? error.name : "Error";
    console.error("FAIL Nextcloud review E2E (" + step + ", " + name + ")");
    process.exitCode = 1;
  } finally {
    try {
      await browser?.close();
      await Promise.all(fixtures.map(stop));
      const owned = fs.realpathSync(temp);
      if (path.dirname(owned) !== tempRoot || !path.basename(owned).startsWith(prefix)) throw new Error("unsafe_cleanup");
      fs.rmSync(owned, {recursive: true, force: true, maxRetries: 4, retryDelay: 100});
    } catch {
      console.error("FAIL Nextcloud review E2E (cleanup)");
      process.exitCode = 1;
    }
  }
  if (!process.exitCode) console.log("PASS Nextcloud review E2E (" + engine + ")");
}

void main();
