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
const prefix = "universal-inbox-import-review-";
const engine = process.argv.find(arg => arg.startsWith("--browser="))?.slice(10) || "chromium";
const capture = !process.argv.includes("--skip-screenshots") && engine === "chromium";
const errors = [];
const demoPdf = "Belege/Musterbeleg.pdf";
let step = "Backend-Start";

async function launchBrowser() {
  const browserType = {chromium, firefox, webkit}[engine];
  assert.ok(browserType);
  try {
    return await browserType.launch({headless: true});
  } catch (error) {
    if (engine !== "chromium" || process.platform !== "win32") throw error;
    return chromium.launch({headless: true, channel: "msedge"});
  }
}

function launchBackend(temporary, profile, ...options) {
  const python = process.platform === "win32" ? ".venv/Scripts/python.exe" : ".venv/bin/python";
  const launchFile = path.join(temporary, profile + ".json");
  const child = spawn(path.join(root, python), [
    "-I", "-m", "universal_inbox", "--data-dir", path.join(temporary, profile),
    "--launch-file", launchFile, "--no-browser", "--parent-pipe", ...options
  ], {cwd: root, stdio: ["pipe", "ignore", "ignore"], windowsHide: true});
  child.stdin.on("error", () => {});
  child.once("error", () => { child.launchFailed = true; });
  return {child, launchFile};
}

async function descriptor({child, launchFile}) {
  for (let attempt = 0; attempt < 150; attempt++) {
    if (child.exitCode !== null || child.launchFailed) throw new Error("backend_unavailable");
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
  throw new Error("backend_timeout");
}

async function stopBackend(child) {
  if (child.exitCode !== null || child.signalCode !== null || child.launchFailed) return;
  const close = new Promise(resolve => child.once("close", resolve));
  child.stdin.end();
  if (await Promise.race([close.then(() => true), delay(7000, false, {ref: false})])) return;
  if (process.platform === "win32") {
    const cleanup = spawn("taskkill.exe", ["/PID", String(child.pid), "/T", "/F"], {windowsHide: true, stdio: "ignore"});
    cleanup.once("error", () => child.kill());
  } else {
    child.kill("SIGKILL");
  }
  assert.equal(await Promise.race([close.then(() => true), delay(2000, false, {ref: false})]), true);
}

async function open(browser, launch, options = {}) {
  const page = await browser.newPage(options);
  page.setDefaultTimeout(10000);
  page.setDefaultNavigationTimeout(15000);
  page.on("pageerror", () => errors.push("pageerror"));
  await page.goto(launch.url + "#token=" + launch.token);
  await page.waitForFunction(() => !location.hash);
  return page;
}

function review(page) {
  return page.locator("#import-review");
}

function importTab(page) {
  return page.getByRole("button", {name: "Import", exact: true});
}

function file(page, relative) {
  return review(page).getByRole("button", {name: relative, exact: true});
}

function status(page, message) {
  return page.locator(".import-status").filter({hasText: message}).waitFor();
}

function row(page, relative) {
  return review(page).locator(".import-row").filter({
    has: page.getByRole("button", {name: relative, exact: true})
  });
}

function overflow(page) {
  // Match the existing browser matrix: WinCairo may round a boundary by one CSS pixel.
  return page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth > 1);
}

async function drop(page, target, {folder, loose = [], incomplete = false, empty = false, ambiguous = false, unreadable = false} = {}) {
  const result = await page.locator(target).evaluate((element, {folder, loose, incomplete, empty, ambiguous, unreadable}) => {
    const transfer = new DataTransfer();
    if (folder) {
      transfer.items.add(new File([], folder));
      const entry = {
        isDirectory: true, name: folder,
        createReader() {
          let first = true;
          return {readEntries(resolve, reject) {
            if (first && !empty) {
              first = false;
              const synthetic = new File(["Text aus dem Ordner"], "Ordnerdatei.txt", {lastModified: 1000, type: "text/plain"});
              resolve([{isFile: true, name: synthetic.name, file: ready => ready(synthetic)}]);
            } else if (incomplete) reject(new Error("unreadable"));
            else resolve([]);
          }};
        }
      };
      const items = [{
        kind: "file",
        webkitGetAsEntry() { return entry; },
        getAsFile() { return null; }
      }];
      for (const name of loose) {
        const synthetic = new File(["Lose Datei: ", name], name, {lastModified: 1000, type: "text/plain"});
        transfer.items.add(synthetic);
        items.push({kind: "file", getAsFile() { return synthetic; }});
      }
      Object.defineProperty(transfer, "items", {value: items});
    } else if (ambiguous) {
      const phantom = new File([], "Nicht-erkannter-Ordner");
      transfer.items.add(phantom);
      Object.defineProperty(transfer, "items", {value: [{kind: "file", getAsFile: () => phantom}]});
    } else {
      for (const name of loose) transfer.items.add(new File(["Lose Datei: ", name], name, {type: "text/plain"}));
      if (unreadable) Object.defineProperty(transfer, "items", {
        value: [...transfer.items, {kind: "file", getAsFile: () => null}]
      });
    }
    const start = new DragEvent("dragenter", {dataTransfer: transfer, bubbles: true, cancelable: true});
    element.dispatchEvent(start);
    const active = document.body.classList.contains("dragging-files");
    const event = new DragEvent("drop", {dataTransfer: transfer, bubbles: true, cancelable: true});
    return {active, prevented: !element.dispatchEvent(event), finished: !document.body.classList.contains("dragging-files")};
  }, {folder, loose, incomplete, empty, ambiguous, unreadable});
  assert.deepEqual(result, {active: true, prevented: true, finished: true});
}

function watchWrites(page) {
  const writes = {uploads: 0, folders: []};
  page.on("request", request => {
    if (request.method() !== "POST") return;
    const endpoint = new URL(request.url()).pathname;
    if (endpoint === "/api/items") writes.uploads++;
    if (endpoint === "/api/import/folders") writes.folders.push(request.postDataJSON());
  });
  return writes;
}

async function disabledFlow(browser, launch, localFolder) {
  step = "Deaktivierte Ordnersichtung";
  const page = await open(browser, launch);
  try {
    await page.locator("#storage-limit").filter({hasText: "2 GiB"}).waitFor();
    assert.equal(await importTab(page).count(), 0);
    const writes = watchWrites(page);
    await drop(page, "#library", {folder: "Deaktiviert", loose: ["Nicht-einwerfen.txt"]});
    await page.locator("#feedback").filter({hasText: "Ordnersichtung ist in dieser Inbox deaktiviert"}).waitFor();
    await page.locator("#folder-picker").setInputFiles(localFolder);
    await page.locator("#feedback").filter({hasText: "Ordnersichtung ist in dieser Inbox deaktiviert"}).waitFor();
    assert.deepEqual(writes, {uploads: 0, folders: []});
  } finally {
    await page.close();
  }
}

async function openDemo(page, label) {
  await importTab(page).click();
  const source = review(page).getByLabel("Quelle", {exact: true});
  const option = source.locator("option").filter({hasText: label});
  await option.waitFor({state: "attached"});
  const value = await option.getAttribute("value");
  if (await source.inputValue() !== value) await source.selectOption(value);
}

async function fixturePreviews(page) {
  await openDemo(page, "Testdateien");
  await file(page, "Projekt/Notizen/Lesen.txt").click();
  await page.locator(".import-preview pre").waitFor();
  assert.ok((await page.locator(".import-preview pre").textContent()).trim().length > 0);
  await file(page, "Projekt/Bilder/Monatsuebersicht.png").click();
  await page.waitForFunction(() => document.querySelector(".import-preview img")?.naturalWidth > 0);
  await openDemo(page, "Testdokumente");
  await file(page, demoPdf).click();
  await waitForPaintedPdf(page);
}

async function waitForPaintedPdf(page) {
  await page.locator(".import-preview canvas[role=img]:visible").waitFor();
  await page.waitForFunction(() => {
    const canvas = document.querySelector(".import-preview canvas");
    return canvas?.width > 0 && canvas.getContext("2d").getImageData(0, 0, 1, 1).data[3] > 0;
  });
}

async function remoteSourceStates(page) {
  const previewCatalog = url => url.pathname === "/api/import/catalog";
  const reload = () => review(page).getByRole("button", {name: "Neu laden", exact: true}).click();
  const zero = {files: 0, total_bytes: 0, selected: 0, selected_bytes: 0, undecided: 0, later: 0, skipped: 0, conflicts: 0};
  for (const state of ["unavailable", "available"]) {
    await page.route(previewCatalog, async route => {
      const response = await route.fetch();
      const actual = await response.json();
      await route.fulfill({response, json: {
        ...actual, source: {...actual.source, status: state, count: 0},
        items: [], summary: zero, stale_decisions: []
      }});
    }, {times: 1});
    await reload();
    if (state === "unavailable") {
      await status(page, "Diese Quelle ist nicht verfügbar.");
      assert.equal(await page.getByText("Diese Quelle enthält keine Dateien.").isVisible(), false);
    } else {
      await page.getByText("Diese Quelle enthält keine Dateien.").waitFor();
    }
  }
  await reload();
  await page.locator(".import-row").first().waitFor();
}

async function localFlow(page, localFolder, writes) {
  step = "Ordnerauswahl, Baum und Filter";
  const first = "Ordner-Probe/Unterordner/Erste.txt";
  const second = "Ordner-Probe/Unterordner/Zweite.txt";
  const outside = "Ordner-Probe/Separat.txt";
  await page.locator("#folder-picker").setInputFiles(localFolder);
  await status(page, "Ordnerliste gespeichert.");
  assert.equal(writes.uploads, 0);
  assert.deepEqual(writes.folders[0].files.map(entry => entry.path).sort(), [first, outside, second].sort());
  assert.ok(writes.folders[0].files.every(entry =>
    JSON.stringify(Object.keys(entry).sort()) === JSON.stringify(["last_modified", "path", "size_bytes"])
  ));
  await review(page).getByRole("button", {name: "Unterordner von Ordner-Probe", exact: true}).click();
  await review(page).getByRole("button", {name: "Unterordner", exact: true}).click();
  assert.equal(await file(page, outside).count(), 0);
  await review(page).getByLabel("Dateien filtern").fill("Erste");
  assert.equal(await file(page, second).count(), 0);
  await file(page, first).click();
  const text = page.locator(".import-preview pre");
  await text.filter({hasText: "<img onerror=alert(1)>"}).waitFor();
  assert.equal(await page.locator(".import-preview img").count(), 0);

  step = "Ordner für Stapelentscheidung auswählen";
  await review(page).getByRole("button", {name: "Ordner auswählen", exact: true}).click();
  await page.locator(".import-listing").getByText("2 ausgewählt", {exact: false}).waitFor();
  const batch = review(page).getByRole("group", {name: "Entscheidung für die Auswahl", exact: true});
  const detail = review(page).getByRole("group", {name: "Entscheidung für diese Datei", exact: true});
  step = "Stapelentscheidung speichern und Zeilen prüfen";
  await batch.getByRole("button", {name: "Später", exact: true}).click();
  await status(page, "Entscheidung gespeichert.");
  await row(page, first).getByText("Später", {exact: true}).waitFor();
  await review(page).getByLabel("Dateien filtern").fill("");
  await row(page, second).getByText("Später", {exact: true}).waitFor();

  step = "Abgelehnten Zielpfad korrigieren";
  const target = review(page).getByLabel("Zielpfad", {exact: true});
  await target.fill("../Erste.txt");
  await detail.getByRole("button", {name: "Übernehmen", exact: true}).click();
  await status(page, "Zielpfad wurden abgelehnt");
  assert.equal(await target.inputValue(), "../Erste.txt");
  await file(page, second).click();
  assert.equal(await target.inputValue(), second);
  await file(page, first).click();
  assert.equal(await target.inputValue(), "../Erste.txt");
  await target.fill("Ziel/Erste.txt");
  await detail.getByRole("button", {name: "Übernehmen", exact: true}).click();
  await row(page, first).getByText("Ziel: Ziel/Erste.txt", {exact: true}).waitFor();
  step = "Letzte Einzelentscheidung rückgängig machen";
  await batch.getByRole("button", {name: "Rückgängig", exact: true}).click();
  await status(page, "Letzte Entscheidung rückgängig gemacht.");
  await row(page, first).getByText("Später", {exact: true}).waitFor();
  assert.equal(await batch.getByRole("button", {name: "Rückgängig", exact: true}).isDisabled(), true);
  await target.fill("Ziel/Erste.txt");
  await detail.getByRole("button", {name: "Übernehmen", exact: true}).click();
  await row(page, first).getByText("Ziel: Ziel/Erste.txt", {exact: true}).waitFor();

  step = "Tabwechsel, Laden und lokale Vorschau erneut öffnen";
  await page.getByRole("button", {name: /^Eingang/}).click();
  assert.equal(await page.locator(".import-preview pre").count(), 0);
  await importTab(page).click();
  assert.equal(await file(page, first).getAttribute("aria-pressed"), "true");
  assert.equal(await review(page).getByRole("checkbox", {name: "Auswählen " + second, exact: true}).isChecked(), true);
  await page.reload();
  await importTab(page).click();
  await review(page).getByLabel("Quelle", {exact: true}).selectOption({label: "Ordner-Probe"});
  await row(page, first).getByText("Ziel: Ziel/Erste.txt", {exact: true}).waitFor();
  await file(page, first).click();
  await page.locator(".import-preview").getByText("Wähle den Ordner erneut", {exact: false}).waitFor();
  // Exercise the small-folder fallback here; the paged directory API has its own 55k suite.
  await page.evaluate(() => { window.showDirectoryPicker = undefined; });
  page.once("dialog", dialog => dialog.accept());
  const choose = page.waitForEvent("filechooser");
  await review(page).getByRole("button", {name: "Ordner erneut wählen", exact: true}).click();
  await (await choose).setFiles(localFolder);
  await text.waitFor();
  assert.equal(writes.folders.length, 1); // Reattachment must not republish decisions.
  await row(page, first).getByText("Ziel: Ziel/Erste.txt", {exact: true}).waitFor();

  step = "Konkurrierende Entscheidung";
  await page.route("**/api/import/decisions", route => route.fulfill({
    status: 409, json: {error: {code: "import_conflict", message: "stale"}}
  }), {times: 1});
  const take = detail.getByRole("button", {name: "Übernehmen", exact: true});
  await target.fill("Konflikt/Entwurf.txt");
  await take.click();
  await status(page, "Lade die Quelle neu.");
  assert.equal(await target.inputValue(), "Konflikt/Entwurf.txt");
  assert.equal(await take.isDisabled(), true);
  await row(page, first).getByText("Ziel: Ziel/Erste.txt", {exact: true}).waitFor();
  await review(page).getByRole("button", {name: "Neu laden", exact: true}).click();
  await page.waitForFunction(() => document.querySelector(".import-detail .button.primary")?.disabled === false);
  assert.equal(await target.inputValue(), "Konflikt/Entwurf.txt");
  assert.equal(await take.isEnabled(), true);
  await row(page, first).getByText("Ziel: Ziel/Erste.txt", {exact: true}).waitFor();
}

async function dropFlow(page, writes) {
  step = "Gemischter Ordnerdrop auf Dateiliste";
  await page.getByRole("button", {name: "Alle Dateien", exact: true}).click();
  await drop(page, "#library", {folder: "Gemischt", loose: ["Mit-Ordner.txt"]});
  await page.locator("#feedback").filter({hasText: "einen einzelnen Ordner"}).waitFor();
  await drop(page, "#library", {folder: "Gemischt"});
  await page.locator(".local-folder-dialog input").check();
  await page.locator(".local-folder-dialog").getByRole("button", {name: "1 Datei sichten"}).click();
  await status(page, "Ordnerliste gespeichert.");
  await file(page, "Gemischt/Ordnerdatei.txt").click();
  await page.locator(".import-preview pre").filter({hasText: "Text aus dem Ordner"}).waitFor();
  assert.equal(await file(page, "Mit-Ordner.txt").count(), 0);
  assert.equal(writes.uploads, 0);
  assert.equal(writes.folders.at(-1).source, undefined);

  step = "Ordnerdrop auf Vorschau";
  await drop(page, ".import-preview", {folder: "Vorschau-Drop"});
  await page.locator(".local-folder-dialog input").check();
  await page.locator(".local-folder-dialog").getByRole("button", {name: "1 Datei sichten"}).click();
  await status(page, "Ordnerliste gespeichert.");
  await file(page, "Vorschau-Drop/Ordnerdatei.txt").click();
  await page.locator(".import-preview pre").waitFor();
  assert.equal(await file(page, "Mit-Ordner.txt").count(), 0);

  step = "Unvollständige und leere Ordner";
  const folderWrites = writes.folders.length;
  await drop(page, ".import-preview", {folder: "Defekt", loose: ["Kein-Fallback.txt"], incomplete: true});
  await page.locator("#feedback").filter({hasText: "einen einzelnen Ordner"}).waitFor();
  await drop(page, ".import-preview", {folder: "Defekt", incomplete: true});
  await page.locator(".local-folder-dialog [role='status']").filter({hasText: "konnte nicht gelesen"}).waitFor();
  await page.locator(".local-folder-dialog").getByRole("button", {name: "Abbrechen"}).click();
  await drop(page, ".import-preview", {folder: "Leer", empty: true});
  await page.locator(".local-folder-dialog [role='status']").filter({hasText: "Keine weiteren Einträge"}).waitFor();
  assert.equal(await page.locator(".local-folder-dialog").getByRole("button", {name: "Auswahl sichten"}).isDisabled(), true);
  await page.locator(".local-folder-dialog").getByRole("button", {name: "Abbrechen"}).click();
  assert.equal(writes.folders.length, folderWrites);
  assert.equal(writes.uploads, 0);

  step = "Ordnerähnlicher Drop ohne lesbaren Eintrag";
  await drop(page, ".import-preview", {ambiguous: true});
  await page.locator("#feedback").filter({hasText: "Die Dateiauswahl konnte nicht vollständig erkannt werden."}).waitFor();
  assert.equal(writes.folders.length, folderWrites);
  assert.equal(writes.uploads, 0);

  step = "Unerkannter Eintrag mit loser Datei";
  await drop(page, ".import-preview", {loose: ["Nicht-aus-Teilauswahl.txt"], unreadable: true});
  await page.locator("#feedback").filter({hasText: "Die Dateiauswahl konnte nicht vollständig erkannt werden."}).waitFor();
  assert.equal(writes.folders.length, folderWrites);
  assert.equal(writes.uploads, 0);

  step = "Lose Dateien bleiben Eingänge";
  await drop(page, ".import-preview", {loose: ["Lose-A.txt", "Lose-B.txt"]});
  await page.getByRole("button", {name: /^Eingang/}).click();
  for (const filename of ["Lose-A.txt", "Lose-B.txt"]) {
    await page.locator("#library").getByRole("button", {name: filename, exact: true}).waitFor();
  }
  assert.equal(writes.uploads, 2);
  assert.equal(writes.folders.length, folderWrites);
}

async function enabledFlow(browser, launch, localFolder) {
  const page = await open(browser, launch, {viewport: {width: 1440, height: 920}});
  try {
    const writes = watchWrites(page);
    step = "Synthetische Text-, Bild- und PDF-Vorschau";
    await fixturePreviews(page);
    assert.equal(await overflow(page), false);
    step = "Nicht verfügbare und leere Quellen";
    await remoteSourceStates(page);
    await localFlow(page, localFolder, writes);
    await dropFlow(page, writes);
  } finally {
    await page.close();
  }
}

async function captureLayouts(browser, launch) {
  const directory = path.join(root, ".impeccable", "review");
  if (capture) fs.mkdirSync(directory, {recursive: true});
  for (const [device, viewport] of [["desktop", {width: 1440, height: 920}], ["mobile", {width: 390, height: 844}]]) {
    for (const colorScheme of ["light", "dark"]) {
      step = device + " " + colorScheme;
      const page = await open(browser, launch, {viewport, colorScheme, hasTouch: device === "mobile"});
      try {
        await openDemo(page, "Testdokumente");
        await file(page, demoPdf).click();
        await waitForPaintedPdf(page);
        assert.equal(await page.locator(".footer-import-note").isVisible(), true);
        assert.equal(await page.locator(".footer-inbox-note").isVisible(), false);
        assert.equal(await page.locator("#storage-limit").isVisible(), false);
        assert.equal(await page.locator("#backend-connection").isVisible(), true);
        assert.equal(await overflow(page), false);
        if (capture) await page.screenshot({
          path: path.join(directory, "import-" + device + "-" + colorScheme + ".png"),
          fullPage: true, animations: "disabled"
        });
      } finally {
        await page.close();
      }
    }
  }
}

async function main() {
  const temporary = fs.mkdtempSync(path.join(tempRoot, prefix));
  const localFolder = path.join(temporary, "Ordner-Probe");
  const nested = path.join(localFolder, "Unterordner");
  let browser;
  const children = [];
  try {
    fs.mkdirSync(nested, {recursive: true});
    fs.writeFileSync(path.join(nested, "Erste.txt"), "<img onerror=alert(1)>\nSynthetischer Vorschautext.");
    fs.writeFileSync(path.join(nested, "Zweite.txt"), "Zweite Testdatei.");
    fs.writeFileSync(path.join(localFolder, "Separat.txt"), "Außerhalb des Unterordners.");
    const disabled = launchBackend(temporary, "disabled");
    children.push(disabled.child);
    const disabledLaunch = await descriptor(disabled);
    step = "Headless-Browser-Start";
    browser = await launchBrowser();
    await disabledFlow(browser, disabledLaunch, localFolder);
    await stopBackend(disabled.child);

    step = "Backend-Start mit Testquellen";
    const enabled = launchBackend(temporary, "enabled", "--import-review", "--import-demo");
    children.push(enabled.child);
    const enabledLaunch = await descriptor(enabled);
    await enabledFlow(browser, enabledLaunch, localFolder);
    await captureLayouts(browser, enabledLaunch);
    step = "Browserfehler";
    assert.equal(errors.length, 0);
  } catch (error) {
    const name = ["AssertionError", "Error", "TimeoutError", "TypeError"].includes(error?.name) ? error.name : "Error";
    console.error("FAIL Import review E2E (" + step + ", " + name + ")");
    process.exitCode = 1;
  } finally {
    try {
      await browser?.close();
      await Promise.all(children.map(stopBackend));
      const checked = fs.realpathSync(temporary);
      if (path.dirname(checked) !== tempRoot || !path.basename(checked).startsWith(prefix)) throw new Error("unsafe_cleanup");
      fs.rmSync(checked, {recursive: true, force: true, maxRetries: 4, retryDelay: 100});
    } catch {
      console.error("FAIL Import review E2E (cleanup)");
      process.exitCode = 1;
    }
  }
  if (!process.exitCode) console.log("PASS Import review E2E (" + engine + ")");
}

void main();
