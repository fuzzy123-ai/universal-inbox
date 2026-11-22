"use strict";

const assert = require("node:assert/strict");
const {spawn} = require("node:child_process");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const {setTimeout: delay} = require("node:timers/promises");

const root = path.resolve(__dirname, "..");
const prefix = "universal-inbox-filesystem-review-";
const engine = process.argv.find(arg => arg.startsWith("--browser="))?.slice(10) || "chromium";
const capture = engine === "chromium" && !process.argv.includes("--skip-screenshots");
const rootLabel = "Lokale Nextcloud";
const first = /(?:^|\/)Datei 0001\.txt$/;
const draft = "Vormerkungen/Erste.txt";
const errors = [];
let step = "Backend-Start";

function fixture(temp, suffix) {
  const executable = process.platform === "win32" ? ".venv/Scripts/python.exe" : ".venv/bin/python";
  const profile = path.join(temp, "profile");
  const sourceDir = path.join(temp, rootLabel);
  const launchFile = path.join(temp, suffix + ".json");
  const metricsFile = path.join(temp, suffix + "-metrics.json");
  const child = spawn(path.join(root, executable), [
    "-I", "tests/filesystem_review_fixture.py", "--data-dir", profile, "--source-dir", sourceDir,
    "--launch-file", launchFile, "--metrics-file", metricsFile, "--no-browser", "--parent-pipe"
  ], {cwd: root, stdio: ["pipe", "ignore", "ignore"], windowsHide: true});
  child.once("error", () => { child.launchFailed = true; });
  child.stdin.on("error", () => {});
  return {child, profile, sourceDir, launchFile, metricsFile};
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
    && /^\/api\/import\/(?:filesystem\/review|decisions)$/.test(url.pathname);
}

async function open(browser, launch, options = {}) {
  const context = await browser.newContext({...options, serviceWorkers: "block"});
  context.setDefaultTimeout(10000);
  context.setDefaultNavigationTimeout(15000);
  try {
    const origin = new URL(launch.url).origin;
    let otherTraffic = 0;
    const folderRequests = [];
    context.on("request", request => {
      if (!permittedRequest(request, origin)) {
        otherTraffic++;
        return;
      }
      const url = new URL(request.url());
      if (url.pathname === "/api/import/filesystem/folder") folderRequests.push(url.searchParams);
    });
    await context.route("**/*", route => permittedRequest(route.request(), origin)
      ? route.continue() : route.abort("blockedbyclient"));
    // Replay the checked-in owner HTML when a host traffic filter rewrites HTTP markup.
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
    await panel(page).getByText(rootLabel, {exact: true}).waitFor();
    return {context, page, folderRequests, assertNoOtherTraffic: () => assert.equal(otherTraffic, 0)};
  } catch (error) {
    await context.close();
    throw error;
  }
}

const review = page => page.locator("#import-review");
const panel = page => review(page).getByRole("region", {name: "Lokaler Ordner", exact: true});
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
const previewContent = page => review(page).locator(".import-preview pre");
const ready = page => file(page, first).and(list(page).locator(".import-row-name:enabled")).waitFor();

function metrics(backend) {
  return JSON.parse(fs.readFileSync(backend.metricsFile, "utf8"));
}

function backToRoot(page) {
  const trail = panel(page).getByRole("navigation", {name: "Lokaler Ordnerpfad"});
  return button(trail, rootLabel).click();
}

async function openArchive(page) {
  await button(panel(page), "Ordner öffnen").click();
  await button(panel(page), "Archiv").click();
  await panel(page).getByText(/^1602 Dateien direkt/).waitFor();
  await button(panel(page), "Dateien dieses Ordners sichten").click();
  await ready(page);
}

async function assertPage(page, number, count = 200) {
  const pagination = list(page).getByRole("navigation", {name: "Lokale Dateiseiten"});
  await pagination.getByText("Seite " + number + " von 9", {exact: true}).waitFor();
  assert.equal(await list(page).locator(".import-row").count(), count);
}

async function previewText(page) {
  await file(page, first).click();
  await previewContent(page).filter({hasText: "Synthetischer lokaler Text 0001."}).waitFor();
}

async function browse({page, folderRequests}, backend) {
  const local = panel(page);
  step = "Quelle ohne Anmeldung und Vorabscan";
  assert.equal(await local.locator("form, input").count(), 0);
  assert.equal(await source(page).locator("option").count(), 1);
  assert.equal(folderRequests.length, 0);
  assert.equal(metrics(backend).list, 0);

  step = "Ordnerlimit mit konkretem Hinweis";
  const folderUrl = new URL("/api/import/filesystem/folder", page.url()).href;
  const rootFolder = {id: "0123456789abcdef0123456789abcdef", name: rootLabel};
  await page.route(folderUrl, route => route.fulfill({json: {
    folder: rootFolder, breadcrumbs: [rootFolder], folders: [], file_count: 0,
    status: "incomplete", error_code: "import_filesystem_limit",
    page: {index: 0, count: 1, total: 0, size: 200},
    excluded: {links: 0, sync_metadata: 0, unsupported: 0}
  }}), {times: 1});
  await button(local, "Ordner öffnen").click();
  await local.getByRole("status").filter({
    hasText: "Dieser Ordner überschreitet das Limit für die Sichtung. Wähle beim Start einen kleineren Ausgangsordner."
  }).waitFor();
  assert.equal(await button(local, "Dateien dieses Ordners sichten").isVisible(), false);
  assert.equal(await local.getByRole("list", {name: "Lokale Unterordner"}).isVisible(), false);
  assert.equal(metrics(backend).list, 0);

  step = "Ausgangsordner und Ausnahmen";
  await button(local, "Ordner erneut laden").click();
  await local.getByText(/^1 Datei direkt/).waitFor();
  assert.equal(folderRequests.at(-1).size, 0);
  await local.getByText(/2 Sync-Metadaten/).waitFor();
  assert.equal(await review(page).getByText(/\.sync_fixture\.db/).count(), 0);
  assert.equal(metrics(backend).list, 1);
  assert.equal(metrics(backend).content_open, 0);

  step = "Ordnerseiten aus der geöffneten Liste";
  await button(local, "Ordnerliste").click();
  const folders = local.getByRole("list", {name: "Lokale Unterordner"});
  await button(folders, "Ordner 0001").waitFor();
  assert.equal(await folders.getByRole("listitem").count(), 200);
  const observed = metrics(backend).list;
  const pager = local.getByRole("navigation", {name: "Lokale Ordnerseiten"});
  await button(pager, "Nächste Ordnerseite").click();
  await button(folders, "Ordner 0201").waitFor();
  assert.equal(await folders.getByRole("listitem").count(), 1);
  await button(pager, "Vorherige Ordnerseite").click();
  await button(folders, "Ordner 0001").waitFor();
  assert.equal(metrics(backend).list, observed);
  assert.equal(folderRequests.at(-2).get("page"), "1");
  assert.equal(folderRequests.at(-1).get("page"), "0");
  assert.match(folderRequests.at(-1).get("folder"), /^[0-9a-f]{32}$/);

  step = "Teilweise lesbarer Ordner bleibt durchsuchbar";
  await backToRoot(page);
  await button(local, "Teilweise lesbar").click();
  await local.getByRole("status").filter({
    hasText: "1 Eintrag konnte nicht gelesen werden. Verfügbare Unterordner lassen sich öffnen."
  }).waitFor();
  await button(folders, "Teilordner 0001").waitFor();
  await pager.getByText("Seite 1 von 2 · 201 erfasste Unterordner", {exact: true}).waitFor();
  await local.getByText("Bekannte Ausnahmen · 1 Sync-Metadaten", {exact: true}).waitFor();
  assert.equal(await folders.getByRole("listitem").count(), 200);
  assert.equal(await button(local, "Dateien dieses Ordners sichten").isVisible(), false);
  assert.equal(await local.getByText(/Datei(?:en)? direkt in diesem Ordner/).isVisible(), false);
  assert.equal(await source(page).locator("option").count(), 1);
  const partialObserved = metrics(backend).list;
  await button(pager, "Nächste Ordnerseite").click();
  await button(folders, "Teilordner 0201").waitFor();
  assert.equal(await folders.getByRole("listitem").count(), 1);
  await button(pager, "Vorherige Ordnerseite").click();
  await button(folders, "Teilordner 0001").waitFor();
  await button(pager, "Nächste Ordnerseite").click();
  await button(folders, "Teilordner 0201").waitFor();
  assert.equal(metrics(backend).list, partialObserved);
  await button(folders, "Teilordner 0201").click();
  await local.getByText(/^1 Datei direkt/).waitFor();
  assert.equal(metrics(backend).nested_list, 1);
  assert.equal(await button(local, "Dateien dieses Ordners sichten").isEnabled(), true);
  assert.equal(metrics(backend).content_open, 0);

  step = "Zugriffsfehler und leerer Ordner";
  await backToRoot(page);
  await button(local, "Ohne Zugriff").click();
  await local.getByRole("status").filter({hasText: "Auf diesen Ordner kann nicht zugegriffen werden."}).waitFor();
  assert.equal(await button(local, "Dateien dieses Ordners sichten").isVisible(), false);
  await backToRoot(page);
  await button(local, "Leer").click();
  await local.getByText("Keine Dateien direkt in diesem Ordner.").waitFor();
  await local.getByText("Dieser Ordner enthält keine Unterordner.").waitFor();
  assert.equal(await source(page).locator("option").count(), 1);
  await backToRoot(page);

  step = "Sichtung nur direkter Dateien ohne Vorschau";
  await button(local, "Archiv").click();
  await button(local, "Unterordner").waitFor();
  await local.getByText(/^1602 Dateien direkt/).waitFor();
  await button(local, "Dateien dieses Ordners sichten").click();
  await ready(page);
  await assertPage(page, 1);
  await review(page).locator(".import-summary").filter({hasText: /^1602 Dateien/}).waitFor();
  assert.equal(await button(list(page), "Ordner auswählen").isVisible(), false);
  assert.equal(await previewContent(page).count(), 0);
  const counts = metrics(backend);
  assert.equal(counts.preview, 0);
  assert.equal(counts.content_open, 0);
  assert.equal(counts.nested_list, 1); // Only the explicitly opened verified child.
}

async function decide(page, backend) {
  step = "Sammelauswahl und Rückgängig über Seitengrenzen";
  const next = () => button(list(page), "Nächste Dateiseite").click();
  const previous = () => button(list(page), "Vorherige Dateiseite").click();
  await list(page).getByLabel("Dateien filtern").fill("0201");
  await list(page).getByText("Keine Dateien für diesen Filter.").waitFor();
  await list(page).getByLabel("Dateien filtern").clear();
  await button(list(page), "Sichtbare Dateien auswählen").click();
  await list(page).getByText(/^200 ausgewählt/).waitFor();
  await button(batch(page), "Später").click();
  await status(page, "Entscheidung gespeichert.");
  await row(page, first).getByText("Später", {exact: true}).waitFor();
  await review(page).locator(".import-summary").filter({hasText: /1402 offen.*200 später/}).waitFor();
  await next();
  await assertPage(page, 2);
  await row(page, /Datei 0201\.txt$/).getByText("Offen", {exact: true}).waitFor();
  await list(page).getByText("Keine Dateien ausgewählt.", {exact: true}).waitFor();
  await button(batch(page), "Rückgängig").click();
  await status(page, "Letzte Entscheidung rückgängig gemacht.");
  await assertPage(page, 2);
  await previous();
  await assertPage(page, 1);
  await row(page, first).getByText("Offen", {exact: true}).waitFor();

  step = "Explizite Vorschau und stabiler Entwurf";
  await previewText(page);
  let before = metrics(backend).content_open;
  assert.equal(before, 1);
  await target(page).fill(draft);
  await next();
  await assertPage(page, 2);
  assert.equal(await previewContent(page).count(), 0);
  assert.equal(await target(page).isVisible(), false);
  for (let number = 3; number <= 9; number++) {
    await next();
    await assertPage(page, number, number === 9 ? 2 : 200);
  }
  await file(page, /Datei 1601\.txt$/).waitFor();
  await file(page, /Vorschau\.pdf$/).waitFor();
  assert.equal(metrics(backend).content_open, before);
  await button(panel(page), "Dateien dieses Ordners sichten").click();
  await assertPage(page, 1);
  await previewText(page);
  assert.equal(await target(page).inputValue(), draft);

  step = "Beobachteter Ordnerwechsel prüft nur den Katalog";
  before = metrics(backend).content_open;
  await backToRoot(page);
  await panel(page).getByText(/^1 Datei direkt/).waitFor();
  await ready(page);
  assert.equal(await previewContent(page).isVisible(), true);
  assert.equal(metrics(backend).content_open, before);

  step = "Vormerkung und Reload";
  await button(details(page), "Übernehmen").click();
  await status(page, "Entscheidung gespeichert.");
  await row(page, first).getByText("Ziel: " + draft, {exact: true}).waitFor();
  const id = await source(page).inputValue();
  await page.reload();
  await importTab(page).click();
  await row(page, first).getByText("Ziel: " + draft, {exact: true}).waitFor();
  assert.equal(await previewContent(page).count(), 0);
  assert.equal(await source(page).inputValue(), id);
  assert.equal(metrics(backend).nested_list, 1);
  return id;
}

async function verifyReloadGuard(page, backend, id) {
  step = "Fehlgeschlagenes Neuladen sperrt die aktive Sichtung";
  const origin = new URL(page.url()).origin;
  const reload = button(review(page), "Neu laden");
  const checkbox = row(page, first).getByRole("checkbox");
  for (const endpoint of ["sources", "catalog"]) {
    await previewText(page);
    await checkbox.check();
    assert.equal(await button(batch(page), "Später").isEnabled(), true);
    const before = metrics(backend).content_open;
    await page.route(url => url.origin === origin && url.pathname === "/api/import/" + endpoint
      && (endpoint === "sources" || url.searchParams.get("source") === id), route => route.fulfill({
      status: 500, json: {error: {code: "fixture_reload_failure"}}
    }), {times: 1});
    await reload.click();
    await status(page, "Quellen konnten nicht geladen werden. Versuche es erneut.");
    assert.equal(await checkbox.isDisabled(), true);
    assert.equal(await button(batch(page), "Später").isDisabled(), true);
    assert.equal(await target(page).isVisible(), false);
    assert.equal(await previewContent(page).count(), 0);

    await reload.click();
    await ready(page);
    assert.equal(await checkbox.isEnabled(), true);
    assert.equal(await source(page).inputValue(), id);
    await row(page, first).getByText("Ziel: " + draft, {exact: true}).waitFor();
    assert.equal(await previewContent(page).count(), 0);
    assert.equal(metrics(backend).content_open, before);
  }
}

async function restore(page, backend, id) {
  step = "Explizites Wiederöffnen nach Neustart";
  assert.equal(metrics(backend).list, 0);
  assert.equal(await list(page).isVisible(), false);
  await openArchive(page);
  assert.equal(await source(page).inputValue(), id);
  await row(page, first).getByText("Ziel: " + draft, {exact: true}).waitFor();
  assert.equal(metrics(backend).content_open, 0);
}

async function replaceRoot(page, backend, temp) {
  // The layout runs publish the same catalog again in other contexts.
  step = "Aktive Sichtung nach Layoutprüfung neu laden";
  const catalogUrl = new URL("/api/import/catalog", page.url());
  catalogUrl.searchParams.set("source", await source(page).inputValue());
  await Promise.all([
    page.waitForResponse(response => response.url() === catalogUrl.href
      && response.request().method() === "GET" && response.ok()),
    button(review(page), "Neu laden").click()
  ]);
  await ready(page);
  step = "Vorschau vor Austausch des Ausgangsordners";
  await previewText(page);
  step = "Ausgetauschter Ausgangsordner sperrt die Sichtung";
  await row(page, first).getByRole("checkbox").check();
  assert.equal(await button(batch(page), "Später").isEnabled(), true);
  const original = fs.realpathSync(backend.sourceDir);
  const detached = path.join(temp, "detached-source");
  assert.equal(original, path.join(temp, rootLabel));
  assert.equal(path.dirname(detached), temp);
  assert.equal(fs.existsSync(detached), false);
  fs.renameSync(original, detached);
  fs.mkdirSync(original);
  const before = metrics(backend).content_open;
  await backToRoot(page);
  await panel(page).getByText(/^Dieser Ordner ist nicht verfügbar/).waitFor();
  await status(page, "Diese Quelle ist nicht verfügbar.");
  assert.equal(await list(page).isVisible(), false);
  assert.equal(await previewContent(page).count(), 0);
  assert.equal(await button(panel(page), "Dateien dieses Ordners sichten").isVisible(), false);
  assert.equal(metrics(backend).content_open, before);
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
          path: path.join(dir, "filesystem-" + device + "-" + colorScheme + ".png"),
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
  let tempRoot, temp, browser;
  const fixtures = [];
  try {
    const {chromium, firefox, webkit} = require("playwright");
    assert.ok(["chromium", "firefox", "webkit"].includes(engine));
    const type = {chromium, firefox, webkit}[engine];
    tempRoot = fs.realpathSync(os.tmpdir());
    temp = fs.mkdtempSync(path.join(tempRoot, prefix));
    const firstRun = fixture(temp, "first");
    fixtures.push(firstRun);
    const initial = await launchDescriptor(firstRun);
    step = "Headless-Browser-Start";
    browser = await type.launch({headless: true});
    const started = await open(browser, initial);
    let shelf;
    try {
      await browse(started, firstRun);
      shelf = await decide(started.page, firstRun);
      await verifyReloadGuard(started.page, firstRun, shelf);
      started.assertNoOtherTraffic();
    } finally {
      await started.context.close();
      await stop(firstRun);
    }

    step = "Neustart mit demselben synthetischen Ordner";
    assert.deepEqual(fs.readdirSync(path.join(firstRun.profile, "originals")), []);
    const secondRun = fixture(temp, "second");
    fixtures.push(secondRun);
    const restarted = await launchDescriptor(secondRun);
    const resumed = await open(browser, restarted);
    try {
      await restore(resumed.page, secondRun, shelf);
      await captures(browser, restarted);
      await replaceRoot(resumed.page, secondRun, temp);
      resumed.assertNoOtherTraffic();
    } finally {
      await resumed.context.close();
    }
    step = "Keine Hintergrundübertragungen oder Browserfehler";
    assert.equal(metrics(secondRun).nested_list, 0);
    assert.deepEqual(fs.readdirSync(path.join(secondRun.profile, "originals")), []);
    assert.equal(errors.length, 0);
  } catch (error) {
    const name = ["AssertionError", "Error", "TimeoutError", "TypeError"].includes(error?.name) ? error.name : "Error";
    console.error("FAIL filesystem review E2E (" + step + ", " + name + ")");
    process.exitCode = 1;
  } finally {
    try {
      const closed = await Promise.allSettled([browser?.close(), ...fixtures.map(stop)]);
      assert.equal(closed.every(result => result.status === "fulfilled"), true);
      if (temp) {
        const owned = fs.realpathSync(temp);
        assert.equal(path.dirname(owned), tempRoot);
        assert.ok(path.basename(owned).startsWith(prefix));
        fs.rmSync(owned, {recursive: true, force: true, maxRetries: 4, retryDelay: 100});
      }
    } catch {
      console.error("FAIL filesystem review E2E (cleanup)");
      process.exitCode = 1;
    }
  }
  if (!process.exitCode) console.log("PASS filesystem review E2E (" + engine + ")");
}

void main();
