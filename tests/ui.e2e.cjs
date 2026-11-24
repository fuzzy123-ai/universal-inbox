"use strict";

const assert = require("node:assert/strict");
const {spawn} = require("node:child_process");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const {setTimeout: delay} = require("node:timers/promises");
const {chromium} = require("playwright");

const root = path.resolve(__dirname, "..");
const tempRoot = fs.realpathSync(os.tmpdir());
const temporary = fs.mkdtempSync(path.join(tempRoot, "universal-inbox-ui-"));
const descriptorPath = path.join(temporary, "launch.json");
const browserErrors = [];
const takeScreenshots = !process.argv.includes("--skip-screenshots");
let step = "Backend-Start";

async function startupDescriptor(child) {
  for (let attempt = 0; attempt < 120; attempt++) {
    if (child.exitCode !== null || child.launchFailed) throw new Error("Backend unavailable");
    let descriptor;
    try {
      descriptor = JSON.parse(fs.readFileSync(descriptorPath, "utf8"));
    } catch {
      await delay(100);
      continue;
    }
    assert.match(descriptor.url, /^http:\/\/127\.0\.0\.1:\d+\/$/);
    assert.match(descriptor.token, /^[A-Za-z0-9_-]{43}$/);
    for (let retry = 0; retry < 12; retry++) {
      try {
        fs.unlinkSync(descriptorPath);
        break;
      } catch (error) {
        if (error.code === "ENOENT") break;
        if (!["EPERM", "EBUSY"].includes(error.code) || retry === 11) throw error;
        await delay(50);
      }
    }
    return descriptor;
  }
  throw new Error("Backend startup timed out");
}

async function startBrowser() {
  try {
    return await chromium.launch({headless: true});
  } catch {
    return chromium.launch({channel: "msedge", headless: true});
  }
}

function filePayload(name, bytes) {
  return {name, mimeType: "application/octet-stream", buffer: Buffer.from(bytes)};
}

function fileButton(page, filename) {
  return page.getByRole("button", {name: filename, exact: true});
}

async function launchPage(page, descriptor) {
  page.on("pageerror", () => browserErrors.push("pageerror"));
  await page.goto(descriptor.url + "#token=" + descriptor.token);
  await page.waitForFunction(() => location.hash === "");
  assert.equal(await page.locator("body").evaluate((element, value) => element.innerHTML.includes(value), descriptor.token), false);
}

async function expectText(locator, text) {
  await locator.filter({hasText: text}).waitFor({state: "visible"});
}

async function noHorizontalOverflow(page) {
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth), true);
}

async function analyse(page, filename) {
  await fileButton(page, filename).click();
  await page.getByRole("tab", {name: "Details"}).click();
  await page.getByRole("button", {name: "Datei lokal prüfen"}).click();
  await page.getByRole("tab", {name: "Vorschau"}).click();
}

async function captureInbox(page, browser, descriptor) {
  step = "Ansichten mit gespeicherten Beispieldateien";
  const filename = "Rechnung_November.txt";
  const documentText = [
    "BEISPIELRECHNUNG", "", "Büromaterial", "November 2026", "",
    "Sehr geehrte Damen und Herren,", "",
    "vielen Dank für Ihre Bestellung. Wir stellen Ihnen die gelieferten Büromaterialien in Rechnung.",
    "", "Gesamtbetrag 48,90 €", "", "Dies ist eine fiktive Beispielrechnung."
  ].join("\n");
  await page.locator("#file-picker").setInputFiles([
    filePayload("IMG_2048.heic", "Synthetischer Bildtest"),
    filePayload("Notizen.md", "Synthetische Notizen"),
    filePayload("Meeting.m4a", "Synthetischer Audiotest"),
    filePayload("Bauteil.blend", "Synthetischer Projekttest"),
    filePayload("Tabelle.xlsx", "Synthetischer Tabellentest"),
    filePayload(filename, documentText)
  ]);
  for (const sample of ["IMG_2048.heic", "Meeting.m4a", "Tabelle.xlsx", "Notizen.md", filename]) {
    await analyse(page, sample);
    await page.locator("#file-rows tr").filter({has: fileButton(page, sample)}).getByRole("button", {
      name: sample.endsWith(".txt") || sample.endsWith(".md") ? "Bereit" : "Prüfen", exact: true,
    }).waitFor();
  }
  await expectText(page.locator("#preview-text"), "BEISPIELRECHNUNG");
  await expectText(page.locator("#inbox-count"), "6");
  await noHorizontalOverflow(page);

  const review = path.join(root, ".impeccable", "review");
  if (takeScreenshots) fs.mkdirSync(review, {recursive: true});
  const archive = "Urlaub_Clips.zip";
  const archiveUpload = (url) => url.pathname === "/api/items" && url.searchParams.get("filename") === archive;
  let uploadArrived;
  const pending = new Promise((resolve) => { uploadArrived = resolve; });
  await page.route(archiveUpload, uploadArrived, {times: 1});
  await page.locator("#file-picker").setInputFiles(filePayload(archive, "Synthetisches Archivbeispiel"));
  const route = await Promise.race([pending, delay(5000, undefined, {ref: false}).then(() => { throw new Error("Upload not started"); })]);
  await expectText(page.locator("#transfer-list"), archive);
  await page.locator("#transfer-list .transfer").filter({hasText: archive}).locator("progress").waitFor();
  if (takeScreenshots) {
    await page.screenshot({path: path.join(review, "hero-repro.png"), animations: "disabled"});
  }
  await testMobile(browser, descriptor, filename, review);
  await route.continue();
  await fileButton(page, archive).waitFor({state: "visible"});
}

async function testDesktop(browser, descriptor) {
  const page = await browser.newPage({viewport: {width: 1586, height: 992}, acceptDownloads: true});
  await launchPage(page, descriptor);

  step = "Leerer Eingang";
  await expectText(page.locator("#list-message"), "Noch keine Dateien");
  await expectText(page.locator("#storage-limit"), "2 GiB");
  assert.equal(await page.locator("#file-rows tr").count(), 0);
  await captureInbox(page, browser, descriptor);

  step = "Upload und Dateiname";
  const hostileName = "<img onerror=alert(1)>.mystery";
  const unknown = Buffer.from([1, 0, 255, 16, 42, 7, 0, 11]);
  await page.locator("#file-picker").setInputFiles(filePayload(hostileName, unknown));
  const hostileFile = fileButton(page, hostileName);
  await hostileFile.waitFor({state: "visible"});
  const hostileLabel = hostileFile.locator("bdi");
  assert.equal(await hostileLabel.textContent(), hostileName);
  assert.equal(await hostileLabel.locator("*").count(), 0);
  assert.equal(await page.locator("#file-rows img:not(.file-type-icon), #file-rows [onerror]").count(), 0);
  await page.locator("#file-rows tr").filter({has: fileButton(page, hostileName)}).getByRole("button", {name: "Gespeichert", exact: true}).waitFor();

  step = "Original-Download";
  await fileButton(page, hostileName).click();
  await expectText(page.locator("#preview-message"), "Keine Vorschau verfügbar");
  const [download] = await Promise.all([
    page.waitForEvent("download"),
    page.getByRole("button", {name: "Original herunterladen"}).click()
  ]);
  assert.deepEqual(fs.readFileSync(await download.path()), unknown);

  step = "Unbekanntes Format prüfen";
  await analyse(page, hostileName);
  await page.locator("#file-rows tr").filter({has: fileButton(page, hostileName)}).getByRole("button", {name: "Prüfen", exact: true}).waitFor();
  await expectText(page.locator("#preview-reason"), "Für dieses Format ist die lokale Inhaltsanalyse nicht verfügbar");
  await page.getByRole("button", {name: /^Prüfen/}).first().click();
  await fileButton(page, hostileName).waitFor({state: "visible"});

  step = "Upload-Abbruch und Wiederholung";
  await page.getByRole("button", {name: /^Eingang/}).click();
  const cancelFile = "Abbruch-Versuch.txt";
  let interrupted;
  const requestSeen = new Promise((resolve) => { interrupted = resolve; });
  const abortPattern = (url) => url.pathname === "/api/items" && url.searchParams.get("filename") === cancelFile;
  let cancelRoute;
  await page.route(abortPattern, (route) => { cancelRoute = route; interrupted(); });
  await page.locator("#file-picker").setInputFiles(filePayload(cancelFile, "Abgebrochener Testtransfer"));
  await Promise.race([requestSeen, delay(5000, undefined, {ref: false}).then(() => { throw new Error("Upload not started"); })]);
  await page.getByRole("button", {name: "Übertragung abbrechen für " + cancelFile}).click();
  await expectText(page.locator("#transfer-list"), "Übertragung abgebrochen");
  await cancelRoute.abort().catch(() => {});
  await page.unroute(abortPattern);
  await page.getByRole("button", {name: "Wiederholen", exact: true}).click();
  await fileButton(page, cancelFile).waitFor({state: "visible"});

  step = "Unterbrochener Upload und Wiederholung";
  const retryFile = "Verbindungs-Test.txt";
  const retryPattern = (url) => url.pathname === "/api/items" && url.searchParams.get("filename") === retryFile;
  await page.route(retryPattern, (route) => route.abort(), {times: 1});
  await page.locator("#file-picker").setInputFiles(filePayload(retryFile, "Synthetischer Wiederholungstest"));
  await expectText(page.locator("#transfer-list"), "Verbindung unterbrochen");
  assert.equal(await page.locator("#completed-transfers").evaluate(details => details.open), false);
  assert.equal(await page.locator("#completed-transfer-list li").first().isVisible(), false);
  await page.getByRole("button", {name: "Wiederholen", exact: true}).click();
  await fileButton(page, retryFile).waitFor({state: "visible"});

  step = "Fensterweiter Dateieinwurf";
  const dropZone = page.locator("#drop-zone");
  const restingHeight = (await dropZone.boundingBox()).height;
  const fileDrag = await page.evaluateHandle(() => {
    const transfer = new DataTransfer();
    transfer.items.add(new File(["Testinhalt"], "Abgelegt.md", {type: "text/plain"}));
    return transfer;
  });
  const drag = {dataTransfer: fileDrag, bubbles: true, cancelable: true, clientX: 480, clientY: 380};
  const inspector = page.locator(".inspector");
  await page.evaluate(() => window.scrollTo(0, 500));
  await page.waitForFunction(() => scrollY > 200);
  await inspector.dispatchEvent("dragenter", drag);
  await inspector.dispatchEvent("dragover", drag);
  await page.waitForFunction(height => document.querySelector("#drop-zone").getBoundingClientRect().height > height + 25, restingHeight);
  assert.ok(await page.locator("#drop-zone.is-dragging").isVisible());
  await page.waitForFunction(() => {
    const box = document.querySelector("#drop-zone").getBoundingClientRect();
    return box.top >= 0 && box.bottom <= innerHeight;
  });
  if (takeScreenshots) {
    await page.screenshot({path: path.join(root, ".impeccable", "review", "desktop-window-drop.png"), animations: "disabled"});
  }
  await inspector.dispatchEvent("dragleave", {...drag, clientX: 0});
  assert.equal(await page.locator("#drop-zone.is-dragging").count(), 0);
  assert.ok(await inspector.evaluate(element => {
    const text = new DataTransfer();
    text.setData("text/plain", "Test");
    const event = new DragEvent("dragover", {dataTransfer: text, bubbles: true, cancelable: true});
    return element.dispatchEvent(event);
  }));
  assert.ok(await inspector.evaluate((element, dataTransfer) => {
    const event = new DragEvent("drop", {dataTransfer, bubbles: true, cancelable: true});
    return !element.dispatchEvent(event);
  }, fileDrag), "browser default prevented over the inspector");
  await fileDrag.dispose();
  await fileButton(page, "Abgelegt.md").waitFor({state: "visible"});
  await fileButton(page, "Abgelegt.md").click();
  const [droppedDownload] = await Promise.all([
    page.waitForEvent("download"),
    page.getByRole("button", {name: "Original herunterladen"}).click(),
  ]);
  assert.equal(fs.readFileSync(await droppedDownload.path(), "utf8"), "Testinhalt");

  step = "Dateieinwurf aus einer anderen Ansicht";
  await page.getByRole("button", {name: "Alle Dateien", exact: true}).click();
  await dropZone.waitFor({state: "hidden"});
  const secondDrag = await page.evaluateHandle(() => {
    const transfer = new DataTransfer();
    transfer.items.add(new File(["Zweiter Inhalt"], "Dateiliste-Drop.txt", {type: "text/plain"}));
    return transfer;
  });
  await page.locator("#library").dispatchEvent("dragenter", {...drag, dataTransfer: secondDrag});
  assert.ok(await page.locator("#drop-zone.is-dragging").isVisible());
  await inspector.dispatchEvent("drop", {...drag, dataTransfer: secondDrag});
  await secondDrag.dispose();
  await fileButton(page, "Dateiliste-Drop.txt").waitFor({state: "visible"});
  await dropZone.waitFor({state: "hidden"});

  step = "Ordnerauswahl";
  await page.getByRole("button", {name: /^Eingang/}).click();
  const folder = path.join(temporary, "Ordner");
  const nested = path.join(folder, "Unterordner");
  fs.mkdirSync(nested, {recursive: true});
  fs.writeFileSync(path.join(nested, "Auswahl.txt"), "Synthetischer Ordnertest");
  await page.locator("#folder-picker").setInputFiles(folder);
  await page.getByRole("heading", {name: "Import", exact: true}).waitFor();
  await page.locator("#import-review").getByRole("button", {name: "Ordner/Unterordner/Auswahl.txt", exact: true}).click();
  await expectText(page.locator(".import-preview pre"), "Synthetischer Ordnertest");
  await page.getByRole("button", {name: /^Eingang/}).click();
  assert.equal(await fileButton(page, "Auswahl.txt").count(), 0);

  step = "Textanalyse und Suche";
  const filename = "Sichere-Vorschau.md";
  const documentText = "<img onerror=alert(1)>\nSynthese-Suchbegriff";
  await page.locator("#file-picker").setInputFiles(filePayload(filename, documentText));
  await analyse(page, filename);
  await expectText(page.locator("#preview-text"), "Synthese-Suchbegriff");
  assert.equal(await page.locator("#preview-text").textContent(), documentText);
  assert.equal(await page.locator("#preview-panel img").count(), 0);
  const search = page.getByRole("searchbox", {name: "Dateien durchsuchen"});
  await page.getByRole("button", {name: "Regeln", exact: true}).click();
  await search.fill("Synthese-Suchbegriff");
  await expectText(page.locator("#global-search-message"), "1 Treffer");
  await page.getByRole("heading", {name: "Regeln", exact: true}).waitFor();
  await search.press("ArrowDown");
  await page.locator(".search-hit:focus").press("Enter");
  await expectText(page.locator("#preview-text"), "Synthese-Suchbegriff");
  await search.fill("Keine-Treffer-1234");
  await expectText(page.locator("#global-search-message"), "Keine Treffer in der Inbox");
  await search.press("Escape");
  await page.locator("#global-search-results").waitFor({state: "hidden"});

  step = "Wiederladen und Serverfehler";
  const listing = (url) => url.pathname === "/api/items" && url.searchParams.get("limit") === "60";
  await page.route(listing, (route) => route.abort(), {times: 1});
  await page.reload();
  await expectText(page.locator("#list-message"), "Dateien konnten nicht geladen werden");
  await page.getByRole("button", {name: "Erneut laden", exact: true}).click();
  await fileButton(page, filename).waitFor({state: "visible"});
  await expectText(page.locator("#inbox-count"), "13");
  await page.getByRole("button", {name: "Bilder", exact: true}).click();
  await fileButton(page, "IMG_2048.heic").waitFor({state: "visible"});
  assert.equal(await page.locator("#file-rows tr").count(), 1);
  await page.getByRole("button", {name: "Alle", exact: true}).click();
  await page.getByRole("button", {name: "Verbindungen", exact: true}).click();
  await expectText(page.locator("#connection-settings .connection").first(), "Nicht verbunden");
  await page.getByRole("button", {name: "Regeln", exact: true}).click();
  await expectText(page.locator("#rule-values"), ".txt");
  await noHorizontalOverflow(page);
  await page.close();
}

async function testMobile(browser, descriptor, filename, review) {
  step = "Mobile Dateiliste und Inspektor";
  const page = await browser.newPage({viewport: {width: 390, height: 844}, isMobile: true, hasTouch: true});
  await launchPage(page, descriptor);
  const file = fileButton(page, filename);
  await file.waitFor({state: "visible"});
  await noHorizontalOverflow(page);
  if (takeScreenshots) await page.screenshot({path: path.join(review, "mobile.png"), animations: "disabled"});
  await file.click();
  await expectText(page.locator("#preview-text"), "BEISPIELRECHNUNG");
  assert.equal(await page.locator("#detail-filename").evaluate((element) => document.activeElement === element), true);
  await page.getByRole("tab", {name: "Vorschau"}).focus();
  await page.keyboard.press("ArrowRight");
  assert.equal(await page.getByRole("tab", {name: "Details"}).getAttribute("aria-selected"), "true");
  await page.getByRole("tab", {name: "Vorschau"}).click();
  await page.getByRole("button", {name: "Vorschau vergrößern"}).click();
  await expectText(page.locator("#preview-overlay-content"), "BEISPIELRECHNUNG");
  await page.locator("#preview-overlay-close").click();
  await noHorizontalOverflow(page);
  if (takeScreenshots) await page.screenshot({path: path.join(review, "mobile-details.png"), animations: "disabled"});
  await page.getByRole("button", {name: "Zur Dateiliste"}).click();
  assert.equal(await file.evaluate((element) => document.activeElement === element), true);
  await page.close();
}

async function testUnauthorized(browser, descriptor) {
  step = "Ungültige Sitzung";
  const page = await browser.newPage();
  const invalidToken = (descriptor.token.startsWith("a") ? "b" : "a") + descriptor.token.slice(1);
  await launchPage(page, {url: descriptor.url, token: invalidToken});
  await expectText(page.locator("#session-message"), "Starte Universal Inbox erneut");
  assert.equal(await page.locator("#file-rows tr").count(), 0);
  await page.close();
}

async function seedPaginationFile(descriptor, filename) {
  const url = new URL("api/items", descriptor.url);
  url.searchParams.set("filename", filename);
  const response = await fetch(url, {
    method: "POST", body: filename,
    headers: {Authorization: "Bearer " + descriptor.token, "Content-Type": "application/octet-stream"}
  });
  assert.equal(response.ok, true);
  await response.arrayBuffer();
}

async function testPaginationDrift(browser, descriptor) {
  step = "Seitennavigation bei neuem Eingang";
  const names = Array.from({length: 61}, (_, index) => "Seitenprobe-" + index + ".txt");
  for (let index = 0; index < names.length; index += 2) {
    await Promise.all(names.slice(index, index + 2).map((name) => seedPaginationFile(descriptor, name)));
  }
  const page = await browser.newPage();
  await launchPage(page, descriptor);
  const listing = await fetch(descriptor.url + "api/items?limit=1", {headers: {Authorization: "Bearer " + descriptor.token}});
  const {total} = await listing.json();
  await expectText(page.locator("#list-count"), `60 von ${total} Dateien`);
  const search = page.getByRole("searchbox");
  await search.fill("Seitenprobe-");
  await expectText(page.locator("#global-search-message"), "61 Treffer");
  assert.equal(await page.locator(".search-hit").count(), 12);
  await page.getByRole("button", {name: "Weitere Treffer"}).click();
  await page.locator(".search-hit").nth(23).waitFor();
  await search.press("Escape");

  const newest = "Seitenprobe-Neu.txt";
  await seedPaginationFile(descriptor, newest);
  const more = page.getByRole("button", {name: "Mehr Dateien laden"});
  await more.click();
  await expectText(page.locator("#list-count"), `60 von ${total + 1} Dateien`);
  await fileButton(page, newest).waitFor({state: "visible"});
  await more.click();
  await expectText(page.locator("#list-count"), `${total + 1} von ${total + 1} Dateien`);
  const rows = await page.locator("#file-rows tr").evaluateAll((entries) => entries.map((row) => ({
    id: row.dataset.itemId, name: row.querySelector("bdi").textContent
  })));
  assert.equal(new Set(rows.map((row) => row.id)).size, total + 1);
  assert.deepEqual(rows.map((row) => row.name).filter(name => name.startsWith("Seitenprobe-")).sort(), [...names, newest].sort());
  assert.equal(await more.isVisible(), false);
  await page.close();
}

async function testReceiptWarnings(browser, descriptor) {
  step = "Kompakter Status und Ablagewarnungen";
  const page = await browser.newPage({viewport: {width: 1440, height: 900}, colorScheme: "dark"});
  const prepared = ["Beleg-Archiviert.pdf", "Beleg-Ohne-Auftrag.pdf", "Beleg-Abgelehnt.pdf"];
  for (const filename of prepared) await seedPaginationFile(descriptor, filename);
  await page.route(url => url.pathname === "/api/items", async route => {
    if (route.request().method() !== "GET") return route.continue();
    const response = await route.fetch();
    const payload = await response.json();
    for (const item of payload.items) {
      const index = prepared.indexOf(item.filename);
      if (index === -1) continue;
      const at = item.created_at;
      item.receipt = {inbox: {state: "confirmed", at}, nextcloud: {state: "verified", at},
        paperless: {state: ["archived", "not_scheduled", "failed"][index], at: index === 0 ? at : null}};
      if (index === 2) item.provider_status = {reasons: {paperless: "upload_rejected"}};
    }
    await route.fulfill({response, json: payload});
  });
  await page.route("**/api/capabilities", async route => {
    const response = await route.fetch();
    const payload = await response.json();
    payload.paperless_policy.mode = "automatic";
    await route.fulfill({response, json: payload});
  });
  await page.route("**/api/provider-status?*", route => route.fulfill({json: {receipts: {}, statuses: {}}}));
  await launchPage(page, descriptor);
  const row = name => page.locator("#file-rows tr").filter({has: fileButton(page, name)});
  const done = row(prepared[0]);
  const check = done.getByRole("button", {name: "Abgelegt", exact: true});
  await check.hover();
  assert.equal(await check.innerText(), "");
  await expectText(done.getByRole("tooltip"), "Nextcloud · Kopie bestätigt");
  await expectText(done.getByRole("tooltip"), "Paperless · Archiviert");
  await row(prepared[1]).getByRole("button", {name: "Ablage prüfen", exact: true}).click();
  await expectText(page.locator(".delivery-alert.warning"), "kein automatischer Auftrag gespeichert");
  if (takeScreenshots) await page.screenshot({path: path.join(root, ".impeccable", "review", "file-warning.png"), animations: "disabled"});
  await row(prepared[2]).getByRole("button", {name: "Ablageproblem", exact: true}).click();
  await expectText(page.locator(".delivery-alert.attention"), "Datei von Paperless abgelehnt");
  await page.close();
}

function pendingRoute(page, match, capture) {
  let arrived;
  const pending = new Promise((resolve) => { arrived = resolve; });
  return page.route(match, async (route) => {
    try {
      arrived({route, response: capture ? await route.fetch({timeout: 5000}) : null});
    } catch {
      arrived(null);
    }
  }, {times: 1}).then(() => () => Promise.race([
    pending,
    delay(6000, null, {ref: false})
  ]));
}

async function testSessionExpiry(browser, descriptor) {
  step = "Sitzungsablauf während Übertragung";
  const page = await browser.newPage({viewport: {width: 1440, height: 900}, acceptDownloads: true});
  await launchPage(page, descriptor);
  const filename = "Sichere-Vorschau.md";
  await page.getByRole("searchbox").fill(filename);
  await page.locator(".search-hit").filter({hasText: filename}).click();
  await expectText(page.locator("#preview-text"), "Synthese-Suchbegriff");

  const uploadName = "Sitzung-Privater-Transfer.txt";
  const uploadMatch = (url) => url.pathname === "/api/items" && url.searchParams.get("filename") === uploadName;
  const downloadMatch = (url) => /^\/api\/items\/[^/]+\/download$/.test(url.pathname);
  const uploadPending = await pendingRoute(page, uploadMatch);
  const downloadPending = await pendingRoute(page, downloadMatch, true);
  await page.locator("#file-picker").setInputFiles(filePayload(uploadName, "Synthetische private Übertragung"));
  await expectText(page.locator("#transfer-list"), uploadName);
  await page.getByRole("button", {name: "Original herunterladen"}).click();
  const [upload, download] = await Promise.all([uploadPending(), downloadPending()]);
  assert.ok(upload);
  assert.equal(download?.response?.ok(), true);

  const query = "Sitzung-private-Suche";
  await page.route((url) => url.pathname === "/api/items" && url.searchParams.get("q") === query,
    (route) => route.fulfill({status: 401, json: {error: {code: "unauthorized"}}}), {times: 1});
  const aborts = [uploadMatch, downloadMatch].map((match) => page.waitForEvent("requestfailed", {
    predicate: (request) => match(new URL(request.url())),
    timeout: 6000
  }).then(() => true, () => false));
  let downloadEvents = 0;
  page.on("download", () => { downloadEvents++; });
  await page.getByRole("searchbox").fill(query);
  await expectText(page.locator("#session-message"), "Starte Universal Inbox erneut");
  await Promise.allSettled([
    upload.route.fulfill({json: {item: {filename: uploadName}, duplicate: false}}),
    download.route.fulfill({response: download.response})
  ]);
  assert.deepEqual(await Promise.all(aborts), [true, true]);
  assert.equal(downloadEvents, 0);
  assert.equal(await page.locator("#file-rows tr, #transfer-list li, #detail-values > div").count(), 0);
  assert.equal(await page.locator("#detail-filename").textContent(), "");
  assert.equal(await page.locator("#preview-text").textContent(), "");
  assert.equal(await page.locator("#feedback").textContent(), "");
  assert.equal(await page.getByRole("searchbox").inputValue(), "");
  assert.equal(await page.evaluate(() => sessionStorage.getItem("universal-inbox.launch-token") === null), true);
  assert.equal(await page.locator("body").evaluate((body, names) =>
    names.some((name) => body.innerHTML.includes(name)), [filename, uploadName, query]), false);
  await page.close();
}

function twoPagePdf() {
  const body = (command) => "<< /Length " + Buffer.byteLength(command) + " >>\nstream\n" + command + "\nendstream";
  const objects = [
    "<< /Type /Catalog /Pages 2 0 R >>",
    "<< /Type /Pages /Count 2 /Kids [3 0 R 5 0 R] >>",
    "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 240] /Resources << >> /Contents 4 0 R >>",
    body("0.1 0.3 0.8 rg 20 30 240 170 re f"),
    "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 240] /Resources << >> /Contents 6 0 R >>",
    body("0.8 0.2 0.1 rg 20 30 240 170 re f"),
  ];
  let pdf = "%PDF-1.4\n";
  const offsets = [0];
  for (const [i, object] of objects.entries()) {
    offsets.push(Buffer.byteLength(pdf));
    pdf += (i + 1) + " 0 obj\n" + object + "\nendobj\n";
  }
  const start = Buffer.byteLength(pdf);
  pdf += "xref\n0 " + offsets.length + "\n0000000000 65535 f \n";
  pdf += offsets.slice(1).map(x => String(x).padStart(10, "0") + " 00000 n \n").join("");
  return Buffer.from(pdf + "trailer\n<< /Size " + offsets.length + " /Root 1 0 R >>\nstartxref\n" + start + "\n%%EOF\n");
}

function docxTextFixture() {
  const name = Buffer.from("word/document.xml");
  const value = Buffer.from('<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>Office-Inhalt für die Vorschau</w:t></w:r></w:p></w:body></w:document>');
  const local = Buffer.alloc(30), central = Buffer.alloc(46), end = Buffer.alloc(22);
  local.writeUInt32LE(0x04034b50);
  local.writeUInt32LE(value.length, 18);
  local.writeUInt32LE(value.length, 22);
  local.writeUInt16LE(name.length, 26);
  central.writeUInt32LE(0x02014b50);
  central.writeUInt32LE(value.length, 20);
  central.writeUInt32LE(value.length, 24);
  central.writeUInt16LE(name.length, 28);
  end.writeUInt32LE(0x06054b50);
  end.writeUInt16LE(1, 8);
  end.writeUInt16LE(1, 10);
  end.writeUInt32LE(central.length + name.length, 12);
  end.writeUInt32LE(local.length + name.length + value.length, 16);
  return Buffer.concat([local, name, value, central, name, end]);
}

function gltfFixture(external = false) {
  const triangle = Buffer.alloc(36);
  [0, 0, 0, 0, 2, 0, 2, 0, 1].forEach((number, index) => triangle.writeFloatLE(number, index * 4));
  return JSON.stringify({
    asset: {version: "2.0"},
    buffers: [{byteLength: triangle.length, uri: external
      ? "https://example.invalid/never-request.bin" : "data:application/octet-stream;base64," + triangle.toString("base64")}],
    bufferViews: [{buffer: 0, byteLength: triangle.length}],
    accessors: [{bufferView: 0, componentType: 5126, count: 3, type: "VEC3"}],
    meshes: [{primitives: [{attributes: {POSITION: 0}}]}],
    nodes: [{mesh: 0, translation: [1, 2, 3]}],
    scenes: [{nodes: [0]}],
    scene: 0,
  });
}

async function testPreviewFormats(browser, descriptor) {
  step = "PDF, Bild, Office, 2D/3D und Upload-Quittung";
  const page = await browser.newPage({viewport: {width: 1360, height: 900}});
  await launchPage(page, descriptor);
  await page.locator("#file-picker").setInputFiles([
    filePayload("Zwei Seiten.pdf", twoPagePdf()),
    filePayload("Raster.png", Buffer.from("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAACklEQVR4nGNgAAAAAgABSK+kcQAAAABJRU5ErkJggg==", "base64")),
    filePayload("Testmodell.obj", "v 0 0 0\nv 0 2 0\nv 2 0 1\nf 1 2 3\n"),
    filePayload("Dreieck.stl", "solid test\nfacet normal 0 0 1\nouter loop\nvertex 0 0 0\nvertex 0 2 0\nvertex 2 0 1\nendloop\nendfacet\nendsolid test\n"),
    filePayload("Geometrie.gltf", gltfFixture()),
    filePayload("Extern.gltf", gltfFixture(true)),
    filePayload("Zeichnung.dxf", "0\nSECTION\n2\nENTITIES\n0\nLINE\n10\n0\n20\n0\n11\n100\n21\n100\n0\nENDSEC\n0\nEOF\n"),
    filePayload("Text.docx", docxTextFixture()),
  ]);
  const uploadedNames = ["Zwei Seiten.pdf", "Raster.png", "Testmodell.obj", "Dreieck.stl", "Geometrie.gltf", "Extern.gltf", "Zeichnung.dxf", "Text.docx"];
  for (const name of uploadedNames) {
    await fileButton(page, name).waitFor();
  }
  assert.equal(await page.locator("#transfer-list li").count(), 0);
  const completed = page.locator("#completed-transfers");
  assert.equal(await completed.evaluate(details => details.open), false);
  assert.equal(await page.locator("#completed-transfer-list li").first().isVisible(), false);
  const disclosure = page.locator("#completed-transfers-toggle");
  await disclosure.focus();
  await page.keyboard.press("Enter");
  for (const name of uploadedNames) {
    const row = page.locator("#completed-transfer-list .transfer").filter({hasText: name});
    await expectText(row, "Original gespeichert.");
  }
  await page.getByRole("button", {name: "Abgeschlossene ausblenden"}).click();
  assert.equal(await completed.isVisible(), false);
  assert.equal(await page.locator("#add-files").evaluate(button => button === document.activeElement), true);

  step = "PDF-Seiten und große Vorschau";
  await fileButton(page, "Zwei Seiten.pdf").click();
  await expectText(page.locator("#preview-content"), "Seite 1 von 2");
  const pixel = async (selector, red) => page.waitForFunction(({selector, red}) => {
    const canvas = document.querySelector(selector);
    if (!canvas || canvas.hidden) return false;
    const p = canvas.getContext("2d").getImageData(Math.floor(canvas.width / 2), Math.floor(canvas.height / 2), 1, 1).data;
    return p[3] > 0 && (red ? p[0] > p[2] + 30 : p[2] > p[0] + 30);
  }, {selector, red}, {timeout: 10000});
  await pixel("#preview-content canvas", false);
  await fileButton(page, "Zwei Seiten.pdf").dblclick();
  await page.locator("#preview-overlay[open]").waitFor();
  await pixel("#preview-overlay canvas", false);
  await page.locator("#preview-overlay").getByRole("button", {name: "Weiter"}).click();
  await expectText(page.locator("#preview-overlay-content"), "Seite 2 von 2");
  await pixel("#preview-overlay canvas", true);
  await page.keyboard.press("Escape");
  await page.locator("#preview-overlay").waitFor({state: "hidden"});

  step = "Bild, Office, 2D/3D und feste Regeln";
  await fileButton(page, "Raster.png").click();
  await page.waitForFunction(() => document.querySelector("#preview-content img")?.naturalWidth > 0, undefined, {timeout: 10000});
  await fileButton(page, "Testmodell.obj").click();
  await expectText(page.locator("#preview-content"), "Geometrie ohne Materialien");
  const canvas = page.locator("#preview-content canvas");
  const before = await canvas.evaluate(element => element.toDataURL());
  await page.locator("#preview-content").getByRole("button", {name: "Rechts drehen"}).click();
  assert.notEqual(await canvas.evaluate(element => element.toDataURL()), before);
  for (const name of ["Dreieck.stl", "Geometrie.gltf"]) {
    await fileButton(page, name).click();
    await page.locator("#preview-content canvas[aria-label='3D-Geometrie']").waitFor();
  }
  let externalRequests = 0;
  page.on("request", request => { if (request.url().startsWith("https://example.invalid/")) externalRequests++; });
  await fileButton(page, "Extern.gltf").click();
  await expectText(page.locator("#preview-reason"), "verweist auf externe Ressourcen");
  assert.equal(externalRequests, 0);
  await fileButton(page, "Zeichnung.dxf").click();
  await page.locator("#preview-content canvas[aria-label='2D-Zeichnung']").waitFor();
  await fileButton(page, "Text.docx").click();
  await expectText(page.locator("#preview-text"), "Office-Inhalt für die Vorschau");
  await page.getByRole("button", {name: "Regeln", exact: true}).click();
  await expectText(page.locator("#rule-values .is-fixed").first(), "Fest");
  await expectText(page.locator("#preview-rules"), "ASCII-DXF");
  await page.getByText("Routing-Vorlagen · Entwurf").click();
  await expectText(page.locator("#routing-values"), "Documents/Private/Invoices");
  await noHorizontalOverflow(page);
  await page.close();
}

async function stopBackend(child) {
  if (!child || child.exitCode !== null || child.signalCode !== null || child.launchFailed) return;
  const closed = new Promise((resolve) => child.once("close", resolve));
  child.stdin.end();
  if (await Promise.race([closed.then(() => true), delay(7000, false, {ref: false})])) return;
  if (process.platform === "win32") {
    const cleanup = spawn("taskkill.exe", ["/PID", String(child.pid), "/T", "/F"], {windowsHide: true, stdio: "ignore"});
    cleanup.once("error", () => child.kill());
  } else {
    child.kill("SIGKILL");
  }
  if (!await Promise.race([closed.then(() => true), delay(2000, false, {ref: false})])) throw new Error("Backend teardown timed out");
}

async function main() {
  let browser;
  let child;
  try {
    const python = process.platform === "win32" ? ".venv/Scripts/python.exe" : ".venv/bin/python";
    child = spawn(path.join(root, python), [
      "-I", "-m", "universal_inbox", "--data-dir", path.join(temporary, "data"),
      "--launch-file", descriptorPath, "--no-browser", "--parent-pipe", "--import-review"
    ], {cwd: root, stdio: ["pipe", "ignore", "ignore"], windowsHide: true});
    child.stdin.on("error", () => {});
    child.once("error", () => { child.launchFailed = true; });
    const descriptor = await startupDescriptor(child);
    step = "Chromium-Start";
    browser = await startBrowser();
    await testDesktop(browser, descriptor);
    await testUnauthorized(browser, descriptor);
    await testPaginationDrift(browser, descriptor);
    await testReceiptWarnings(browser, descriptor);
    await testSessionExpiry(browser, descriptor);
    await testPreviewFormats(browser, descriptor);
    step = "Browserfehler";
    assert.equal(browserErrors.length, 0);
  } catch {
    console.error("FAIL Universal Inbox browser E2E (" + step + ")");
    process.exitCode = 1;
  } finally {
    try {
      await browser?.close();
      await stopBackend(child);
      const resolvedTemp = fs.realpathSync(temporary);
      if (path.dirname(resolvedTemp) !== tempRoot || !path.basename(resolvedTemp).startsWith("universal-inbox-ui-")) {
        throw new Error("Unexpected temporary directory");
      }
      fs.rmSync(resolvedTemp, {recursive: true, force: true, maxRetries: 4, retryDelay: 100});
    } catch {
      console.error("FAIL Universal Inbox browser E2E (cleanup)");
      process.exitCode = 1;
    }
  }
  if (!process.exitCode) console.log("PASS Universal Inbox browser E2E (desktop and mobile)");
}

void main();
