"use strict";
const assert = require("node:assert/strict");
const {spawn} = require("node:child_process");
const {createHash} = require("node:crypto");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const {setTimeout: delay} = require("node:timers/promises");
const {chromium} = require("playwright");

const root = path.resolve(__dirname, "..");
const temporary = fs.mkdtempSync(path.join(fs.realpathSync(os.tmpdir()), "inbox-android-"));
const python = path.join(root, process.platform === "win32" ? ".venv/Scripts/python.exe" : ".venv/bin/python");
const launch = path.join(temporary, "launch.json");
const files = [
  ["Mail-Anhang.pdf", Buffer.from("%PDF-1.4 synthetic mail attachment")],
  ["Foto.png", Buffer.from("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAACklEQVR4nGNgAAAAAgABSK+kcQAAAABJRU5ErkJggg==", "base64")],
  ["Datei-unbekannt.bin", Buffer.from([1, 2, 3, 0, 255, 35])]
];
let browser, child, phase = "startup";
async function wait(read, timeout = 15000) {
  const end = Date.now() + timeout;
  do {
    const result = await read();
    if (result) return result;
    await delay(90);
  } while (Date.now() < end);
  throw new Error("timed_out");
}
const button = (page, name) => page.getByRole("button", {name, exact: true});
const text = (page, selector, message) => page.locator(selector).filter({hasText: message}).waitFor();
const testForm = '<!doctype html><title>Synthetic system share</title><form method="POST" enctype="multipart/form-data" action="/android/share"><input name="files" type="file" multiple><button>Share fixture</button></form>';

async function openHistory(page) {
  const details = page.locator("#upload-history");
  if (await details.getAttribute("open") === null) await details.locator("summary").click();
}

async function scannerTest(page, owner, phone, ownerApi) {
  const photo = async (color, format = "png", bordered = false, angle = 0) => ({
    name: color + "." + format,
    mimeType: "image/" + format,
    buffer: Buffer.from(await page.evaluate(({color, format, bordered, angle}) => {
      const canvas = document.createElement("canvas");
      canvas.width = 240;
      canvas.height = 340;
      const drawing = canvas.getContext("2d");
      if (bordered) {
        drawing.fillStyle = "#3a3a3a";
        drawing.fillRect(0, 0, 240, 340);
      }
      if (angle) {
        drawing.translate(120, 170);
        drawing.rotate(angle * Math.PI / 180);
        drawing.scale(0.74, 0.74);
        drawing.translate(-120, -170);
      }
      drawing.fillStyle = "#fff";
      if (bordered) drawing.fillRect(17, 24, 206, 286);
      else drawing.fillRect(0, 0, 240, 340);
      drawing.fillStyle = "#181819";
      drawing.font = "bold 23px sans-serif";
      drawing.fillText("Musterbeleg", 20, 47);
      drawing.font = "12px sans-serif";
      drawing.fillText("Beispiel für die Seitenvorschau", 20, 70);
      drawing.fillStyle = ({red:"#aa5b4f", blue:"#416bb1", lime:"#4a8a5b", yellow:"#d1bc71"})[color];
      drawing.fillRect(20, 158, 200, 24);
      drawing.fillStyle = "#ddd";
      for (const y of [94, 112, 130, 215, 233, 251, 269]) drawing.fillRect(20, y, y === 269 ? 100 : 200, 2);
      return canvas.toDataURL("image/" + format).split(",")[1];
    }, {color, format, bordered, angle}), "base64"),
  });
  const total = (await (await ownerApi("items")).json()).total;
  phase = "scan-open-and-cancel";
  await page.locator("#files").setInputFiles({name: "Schon-vorgemerkt.txt", mimeType: "text/plain", buffer: Buffer.from("Keep me")});
  await text(page, "#entries", "Schon-vorgemerkt.txt");
  phase = "scan-capture-reorder-and-rotate";
  await button(page, "Dokument scannen").click();
  const scanner = page.getByRole("dialog", {name: "Dokument scannen"});
  await scanner.waitFor();
  assert.equal(await page.locator("#scan-camera").getAttribute("capture"), "environment");
  assert.equal(await scanner.locator("#scan-save").isHidden(), true);
  await button(scanner, "Abbrechen").click();
  await scanner.waitFor({state: "hidden"});
  await text(page, "#entries", "Schon-vorgemerkt.txt");
  await button(page, "Dokument scannen").click();
  await page.locator("#scan-camera").setInputFiles(await photo("red", "jpeg"));
  await text(page, "#scan-summary", "Seite 1 von 1");
  assert.equal(await scanner.locator("#scan-order").isHidden(), true);
  await page.locator("#scan-file").setInputFiles(await photo("blue"));
  await text(page, "#scan-summary", "Seite 2 von 2");
  await button(scanner, "Nach vorn").click();
  await text(page, "#scan-summary", "Seite 1 von 2");
  await button(scanner, "Drehen").click();
  assert.equal(await scanner.getByAltText("Aufnahme von Seite 1").getAttribute("data-turn"), "90");
  await page.locator("#scan-pages").getByRole("button", {name: "Seite 2", exact: true}).click();
  const oldPreview = await scanner.getByAltText("Aufnahme von Seite 2").getAttribute("src");
  phase = "scan-replace-and-reject-invalid";
  const [retakePicker] = await Promise.all([
    page.waitForEvent("filechooser"), button(scanner, "Seite ersetzen").click(),
  ]);
  await retakePicker.setFiles(await photo("lime", "png", true));
  await page.waitForFunction(previous => {
    const image = document.querySelector("#scan-preview img");
    return image?.getAttribute("src") !== previous && image.complete;
  }, oldPreview);
  phase = "scan-crop-suggest-adjust-and-apply";
  await button(scanner, "Drehen").click();
  const selectedPreview = scanner.getByAltText("Aufnahme von Seite 2");
  const uncropped = await selectedPreview.getAttribute("src");
  const crop = page.getByRole("dialog", {name: "Seite zuschneiden"});
  await button(scanner, "Zuschnitt").click();
  await text(crop, "#crop-feedback", "Ausschnitt vorgeschlagen");
  await button(crop, "Ganzes Foto").click();
  assert.equal(await crop.locator("#crop-frame").evaluate(frame => frame.style.width), "100%");
  await button(crop, "Vorschlag").click();
  const proposed = await crop.locator("#crop-frame").evaluate(frame => parseFloat(frame.style.left));
  assert.ok(proposed > 0);
  await button(crop, "Ecke oben links verschieben").press("ArrowRight");
  assert.ok(await crop.locator("#crop-frame").evaluate(frame => parseFloat(frame.style.left)) > proposed);
  await page.setViewportSize({width: 320, height: 720});
  assert.ok(await crop.evaluate(dialog => {
    const stage = dialog.querySelector("#crop-stage");
    return dialog.scrollWidth <= dialog.clientWidth && stage.clientWidth <= stage.parentElement.clientWidth - 16;
  }));
  await page.setViewportSize({width: 390, height: 844});
  if (process.argv.includes("--screenshots")) {
    await page.screenshot({path: path.join(root, ".impeccable", "review", "android-crop.png"), animations: "disabled"});
  }
  await button(crop, "Abbrechen").click();
  await crop.waitFor({state: "hidden"});
  assert.equal(await selectedPreview.getAttribute("src"), uncropped);
  await button(scanner, "Zuschnitt").click();
  await button(crop, "Zuschnitt übernehmen").click();
  await crop.waitFor({state: "hidden"});
  await page.waitForFunction(() => {
    const image = document.querySelector("#scan-preview img");
    return image.complete && image.naturalWidth > 0 && image.naturalWidth < 240 && image.naturalHeight < 340;
  });
  assert.equal(await selectedPreview.getAttribute("data-turn"), "90");
  phase = "scan-reject-invalid";
  await page.locator("#scan-file").setInputFiles({name: "bad.jpg", mimeType: "image/jpeg", buffer: Buffer.from("not a photo")});
  await text(page, "#scan-message", "Dieses Foto konnte nicht geöffnet werden");
  await text(page, "#scan-summary", "Seite 2 von 2");
  const oversized = await photo("yellow");
  oversized.buffer.writeUInt32BE(65535, 16);
  await page.locator("#scan-file").setInputFiles(oversized);
  await text(page, "#scan-message", "Die Auflösung ist zu hoch");
  await text(page, "#scan-summary", "Seite 2 von 2");
  await page.locator("#scan-file").setInputFiles(await photo("yellow"));
  await text(page, "#scan-summary", "Seite 3 von 3");
  await button(scanner, "Seite entfernen").click();
  await text(page, "#scan-summary", "Seite 2 von 2");
  phase = "scan-crop-real-multitouch";
  const oldCrop = await selectedPreview.getAttribute("src");
  const [tiltedPicker] = await Promise.all([
    page.waitForEvent("filechooser"), button(scanner, "Seite ersetzen").click(),
  ]);
  await tiltedPicker.setFiles(await photo("lime", "png", true, 20));
  await page.waitForFunction(previous => {
    const image = document.querySelector("#scan-preview img");
    return image?.getAttribute("src") !== previous && image.complete && image.naturalWidth === 240;
  }, oldCrop);
  await button(scanner, "Zuschnitt").click();
  await button(crop, "Ganzes Foto").click();
  assert.ok(await crop.locator(".crop-touch-hint").isVisible());
  assert.ok(await crop.locator(".crop-key-hint").isHidden());
  const putCorner = async (name, x, y) => {
    const handle = crop.locator('[data-corner="' + name + '"]');
    await handle.press("Shift+Arrow" + x);
    await handle.press("Shift+Arrow" + x);
    await handle.press("Shift+Arrow" + y);
    await handle.press("Shift+Arrow" + y);
  };
  await putCorner("left top", "Right", "Down");
  await putCorner("right bottom", "Left", "Up");
  const stage = crop.locator("#crop-stage");
  const box = await stage.boundingBox();
  const cx = box.x + box.width / 2;
  const cy = box.y + box.height / 2;
  const cdp = await phone.newCDPSession(page);
  const dispatch = (type, touchPoints) => cdp.send("Input.dispatchTouchEvent", {type, touchPoints});
  const fingers = (radius, angle) => [-1, 1].map((sign, id) => ({
    id, x: cx + sign * radius * Math.cos(angle), y: cy + sign * radius * Math.sin(angle),
  }));
  await dispatch("touchStart", fingers(42, 0));
  await dispatch("touchMove", fingers(51, -20 * Math.PI / 180));
  await dispatch("touchEnd", []);
  await text(crop, "#crop-alignment", /-20° · 12[01] %/);
  const pixelsBeforePan = await crop.locator("#crop-image").evaluate(image => image.toDataURL());
  await dispatch("touchStart", [{id: 0, x: cx, y: cy}]);
  await dispatch("touchMove", [{id: 0, x: cx + 7, y: cy + 3}]);
  await dispatch("touchEnd", []);
  await cdp.detach();
  await page.waitForFunction(previous => document.querySelector("#crop-image").toDataURL() !== previous, pixelsBeforePan);
  assert.equal(await crop.locator("#crop-frame").evaluate(frame => Math.round(parseFloat(frame.style.width))), 80);
  if (process.argv.includes("--screenshots")) {
    await page.screenshot({path: path.join(root, ".impeccable", "review", "android-crop-gestures.png"), animations: "disabled"});
  }
  await button(crop, "Zuschnitt übernehmen").click();
  await crop.waitFor({state: "hidden"});
  await page.waitForFunction(() => document.querySelector("#scan-preview img").naturalWidth === 192);
  await button(scanner, "Zuschnitt").click();
  await text(crop, "#crop-alignment", /-20° · 12[01] %/);
  await button(crop, "Abbrechen").click();
  await crop.waitFor({state: "hidden"});
  await page.waitForFunction(() => {
    const image = document.querySelector("#scan-preview img");
    const size = image.getBoundingClientRect();
    return image.complete && image.naturalWidth > 0 && size.width > 0 && size.height > 0;
  });
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
  if (process.argv.includes("--screenshots")) {
    await page.screenshot({path: path.join(root, ".impeccable", "review", "android-scanner.png"), animations: "disabled"});
  }
  await page.setViewportSize({width: 320, height: 720});
  assert.equal(await scanner.evaluate(dialog => dialog.scrollWidth <= dialog.clientWidth), true);
  const toolTops = await scanner.locator(".scan-tools button").evaluateAll(buttons => buttons.map(button => button.offsetTop));
  assert.equal(new Set(toolTops).size, 1);
  await page.setViewportSize({width: 390, height: 844});
  assert.equal((await (await ownerApi("items")).json()).total, total);
  phase = "scan-persist";
  await button(scanner, "PDF vormerken").click();
  await scanner.waitFor({state: "hidden"});
  const scan = page.locator(".android-file").filter({hasText: /Scan \d{4}-.*\.pdf/});
  await scan.getByText("Auf diesem Gerät vorgemerkt.", {exact: true}).waitFor();
  assert.equal(await page.locator(".android-file").count(), 2);
  await page.getByRole("heading", {name:"Zum Upload vorgemerkt"}).waitFor();
  assert.equal(await page.locator("#upload-history").getAttribute("open"), null);
  if (process.argv.includes("--screenshots")) {
    await page.screenshot({path: path.join(root, ".impeccable", "review", "android-scan-queue.png"), animations: "disabled"});
  }
  assert.equal((await (await ownerApi("items")).json()).total, total);

  await page.reload();
  await scan.getByText("Auf diesem Gerät vorgemerkt.", {exact: true}).waitFor();
  await button(page, "Schon-vorgemerkt.txt aus Warteschlange entfernen").click();
  await page.getByText("Schon-vorgemerkt.txt", {exact: true}).waitFor({state: "detached"});
  phase = "scan-network-retry";
  await phone.route(url => url.pathname === "/api/android/upload" && /^Scan /.test(url.searchParams.get("filename")),
    route => route.abort("internetdisconnected"), {times: 1});
  await button(page, "Dateien hochladen").click();
  await page.locator('.android-file[data-state="failed"]').filter({hasText: /Scan \d{4}-.*\.pdf/}).waitFor();
  await page.reload();
  await scan.locator("button", {hasText: "Erneut versuchen"}).click();
  await text(page, "#status", "Alles in der Inbox angekommen");
  await text(page, "#mobile-stamp", "Upload bestätigt");
  const rows = (await (await ownerApi("items")).json()).items;
  const generated = rows.find(item => /^Scan .*\.pdf$/.test(item.filename));
  assert.ok(generated);
  assert.equal(rows.length, total + 1);
  phase = "history-details-and-preview-after-reload";
  await page.reload();
  await openHistory(page);
  await button(page, generated.filename).click();
  const history = page.getByRole("dialog", {name: "Datei im Verlauf"});
  await text(history, "#history-name", generated.filename);
  const bytes = Buffer.from(await (await ownerApi("items/" + generated.id + "/download")).arrayBuffer());
  await button(history, "Vorschau").click();
  const rendered = async (number, channel) => {
    await page.waitForFunction(({number, channel}) => {
      const canvas = document.querySelector("#history-preview-content .pdf-canvas");
      if (!canvas?.getAttribute("aria-label")?.startsWith("Seite " + number + " von 2")) return false;
      const [r, g, b, a] = canvas.getContext("2d").getImageData(canvas.width >> 1, canvas.height >> 1, 1, 1).data;
      return a === 255 && (channel === "blue" ? b > Math.max(r, g) : g > Math.max(r, b));
    }, {number, channel});
  };
  await rendered(1, "blue");
  assert.ok(await history.locator(".pdf-canvas").evaluate(canvas => canvas.clientWidth <= canvas.parentElement.clientWidth));
  if (process.argv.includes("--screenshots")) {
    await page.screenshot({path: path.join(root, ".impeccable", "review", "android-history-detail.png"), animations: "disabled"});
  }
  await button(history, "Weiter").click();
  await rendered(2, "green");
  assert.ok(await history.locator(".pdf-canvas").evaluate(canvas => {
    const ctx = canvas.getContext("2d");
    return [0.25, 0.75].every(x => {
      const [r, g, b] = ctx.getImageData(Math.round(canvas.width * x), canvas.height >> 1, 1, 1).data;
      return g > Math.max(r, b) + 20;
    });
  }));
  const [download] = await Promise.all([
    page.waitForEvent("download"), button(history, "Original herunterladen").click(),
  ]);
  assert.equal(download.suggestedFilename(), generated.filename);
  const downloadMatches = fs.readFileSync(await download.path()).equals(bytes);
  assert.ok(downloadMatches);
  await button(history, "Schließen").click();
  phase = "scan-render-pdf";
  const pages = await owner.evaluate(async data => {
    const pdfjs = await import("/vendor/pdfjs/pdf.min.mjs");
    pdfjs.GlobalWorkerOptions.workerSrc = "/vendor/pdfjs/pdf.worker.min.mjs";
    const task = pdfjs.getDocument({data: Uint8Array.from(atob(data), c => c.charCodeAt(0)), isEvalSupported: false});
    const pdf = await task.promise;
    try {
      const found = [];
      for (let i = 1; i <= pdf.numPages; i++) {
        const page = await pdf.getPage(i);
        const viewport = page.getViewport({scale: 0.25});
        const canvas = document.createElement("canvas");
        canvas.width = Math.ceil(viewport.width);
        canvas.height = Math.ceil(viewport.height);
        const context = canvas.getContext("2d");
        await page.render({canvasContext: context, canvas, viewport}).promise;
        const [r, g, b] = context.getImageData(canvas.width >> 1, canvas.height >> 1, 1, 1).data;
        found.push({rotate: page.rotate, color: ["red", "green", "blue"][[r, g, b].indexOf(Math.max(r, g, b))]});
      }
      return found;
    } finally {
      await task.destroy();
    }
  }, bytes.toString("base64"));
  assert.deepEqual(pages, [{rotate: 90, color: "blue"}, {rotate: 0, color: "green"}]);
}

async function main() {
  try {
    child = spawn(python, ["-I", "-m", "universal_inbox", "--android-web-app", "--no-browser", "--parent-pipe",
      "--data-dir", path.join(temporary, "data"), "--launch-file", launch],
      {cwd: root, stdio: ["pipe", "ignore", "ignore"], windowsHide: true});
    child.stdin.on("error", () => {});
    let startupFailed = false;
    child.once("error", () => { startupFailed = true; });
    const desc = await wait(() => {
      assert.equal(child.exitCode, null);
      assert.equal(startupFailed, false);
      return fs.existsSync(launch) && JSON.parse(fs.readFileSync(launch, "utf8"));
    }, 30000);
    assert.match(desc.url, /^http:\/\/127\.0\.0\.1:\d+\/$/);
    assert.match(desc.token, /^[A-Za-z0-9_-]{43}$/);
    const ownerApi = async route => {
      const r = await fetch(desc.url + "api/" + route, {headers: {Authorization: "Bearer " + desc.token}, signal: AbortSignal.timeout(8000)});
      assert.ok(r.ok);
      return r;
    };
    try { browser = await chromium.launch({headless:true}); }
    catch { browser = await chromium.launch({channel:"msedge",headless:true}); }
    const owner = await browser.newPage({viewport:{width:1360,height:880}});
    await owner.goto(desc.url + "#token=" + desc.token);
    await button(owner, "Verbindungen").click();
    await text(owner, "#android-device-status", "Kein Handy gekoppelt");
    const issue = async () => {
      await button(owner, "Einmalcode erstellen").click();
      await owner.locator("#android-code").waitFor();
      const code = await owner.locator("#android-code").textContent();
      assert.match(code, /^[A-F0-9]{4}( [A-F0-9]{4}){2}$/);
      return code;
    };
    const code = await issue();
    const phone = await browser.newContext({viewport:{width:390,height:844}, isMobile:true, hasTouch:true});
    await phone.route(desc.url + "android/test-driver", route => route.fulfill({contentType:"text/html", body:testForm}));
    const page = await phone.newPage();
    const pageErrors = [];
    page.on("pageerror", () => pageErrors.push(true));
    page.setDefaultTimeout(10000);
    phase = "manifest-worker";
    await page.goto(desc.url + "android/", {waitUntil: "domcontentloaded", timeout: 30000});
    await page.waitForFunction(() => Boolean(navigator.serviceWorker.controller), undefined, {timeout: 20000});
    await page.getByRole("heading", {name:"Handy verbinden"}).waitFor();
    const manifest = await (await fetch(desc.url + "android/manifest.webmanifest")).json();
    assert.equal(manifest.display, "standalone");
    assert.equal(manifest.start_url, "/android/");
    assert.equal(manifest.scope, "/android/");
    assert.equal(manifest.share_target.method, "POST");
    const cdp = await phone.newCDPSession(page);
    const installability = await cdp.send("Page.getInstallabilityErrors");
    assert.deepEqual(installability.installabilityErrors.map(item => item.errorId), []);
    await cdp.detach();
    for (const item of manifest.icons) {
      const png = Buffer.from(await (await fetch(new URL(item.src, desc.url))).arrayBuffer());
      assert.equal(png.readUInt32BE(16) + "x" + png.readUInt32BE(20), item.sizes);
    }
    phase = "share-before-pair";
    async function share(targetPage, selected) {
      await targetPage.goto(desc.url + "android/test-driver");
      await targetPage.waitForFunction(() => Boolean(navigator.serviceWorker.controller));
      await targetPage.locator("input[type=file]").setInputFiles(selected.map(([name, buffer]) => ({name, mimeType:"application/octet-stream", buffer})));
      await button(targetPage, "Share fixture").click();
      await targetPage.waitForURL(url => url.pathname === "/android/");
    }
    await share(page, files);
    await page.getByRole("heading", {name:"Handy verbinden"}).waitFor();
    assert.equal(await page.locator("#entries").textContent(), "");
    assert.equal((await (await ownerApi("items")).json()).total, 0);
    phase = "pair";
    await page.getByLabel("Einmalcode").fill(code);
    await button(page, "Verbinden").click();
    await text(page, "#entries", "Mail-Anhang.pdf");
    await text(owner, "#android-device-status", "Handy gekoppelt");
    await owner.locator("#android-code").waitFor({state:"hidden"});
    await text(page, "#entries", "Auf diesem Gerät vorgemerkt.");
    assert.equal(await page.locator(".android-file").count(), 3);
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
    assert.equal((await (await ownerApi("items")).json()).total, 0);
    const sessionCookie = (await phone.cookies()).find(cookie => cookie.name === "inbox_android");
    assert.ok(sessionCookie?.httpOnly && sessionCookie.secure && sessionCookie.sameSite === "Strict");
    assert.equal((await page.evaluate(async () => (await fetch("/api/items")).status)), 401);
    assert.equal((await page.evaluate(async () => (await fetch("/api/android/owner")).status)), 401);

    phase = "append-to-queue";
    const second = await phone.newPage();
    await share(second, [["nicht-ersetzen.pdf", Buffer.from("%PDF-1.4 another share")]]);
    await text(second, "#entries", "Mail-Anhang.pdf");
    await text(second, "#entries", "nicht-ersetzen.pdf");
    assert.equal(await second.locator(".android-file").count(), 4);
    await button(second, "nicht-ersetzen.pdf aus Warteschlange entfernen").click();
    await second.getByText("nicht-ersetzen.pdf", {exact: true}).waitFor({state: "detached"});
    if (process.argv.includes("--screenshots")) {
      const review = path.join(root, ".impeccable", "review");
      await page.screenshot({path:path.join(review,"android-mobile.png"),fullPage:true,animations:"disabled"});
      await second.setViewportSize({width:1360,height:880});
      await second.screenshot({path:path.join(review,"android-desktop.png"),fullPage:true,animations:"disabled"});
    }
    await second.close();

    await owner.locator('[data-view="inbox"]').click();
    phase = "partial-and-retry";
    await phone.route("**/api/android/paperless-tags", route => route.fulfill({json: {
      state: "ready", tags: [{id: 17, name: "Rechnung"}],
    }}));
    let photo = page.locator(".android-file").filter({hasText: "Foto.png"});
    await photo.locator("summary").click();
    await photo.getByLabel("Link", {exact: true}).fill("https://example.org/beleg");
    await photo.getByLabel("Begleitnotiz").fill("Notiz für Foto\nZweite Zeile");
    await photo.getByLabel("Freie Tags").fill("Einkauf, Mobil");
    await button(photo, "Paperless-Tags laden").click();
    await photo.getByLabel("Vorhandene Paperless-Tags").selectOption("17");
    let resume;
    let held = false;
    await phone.route(url => url.pathname === "/api/android/upload" && url.searchParams.get("filename") === "Foto.png",
      async route => {
        held = true;
        await new Promise(resolve => { resume = resolve; });
        await route.abort("internetdisconnected");
      }, {times:1});
    await button(page, "Dateien hochladen").click();
    await wait(() => held);
    await page.locator(".android-file").filter({hasText:"Foto.png"}).locator("progress").waitFor();
    resume();
    await button(page, "Erneut versuchen").waitFor();
    assert.equal(await page.locator('.android-file[data-state="saved"]').count(), 1);
    assert.equal(await page.locator('.android-file[data-state="waiting"]').count(), 1);
    assert.equal((await (await ownerApi("items")).json()).total, 1);
    await page.reload();
    await text(page, "#entries", "Foto.png");
    assert.equal(await page.locator(".android-file").count(), 2);
    await openHistory(page);
    await page.locator("#history-entries li").first().waitFor();
    assert.equal(await page.locator("#history-entries li").count(), 1);
    assert.equal(await page.locator("#history-entries").getByText("Foto.png").count(), 0);
    photo = page.locator(".android-file").filter({hasText: "Foto.png"});
    await photo.locator("summary").click();
    assert.equal(await photo.getByLabel("Begleitnotiz").inputValue(), "Notiz für Foto\nZweite Zeile");
    await button(photo, "Rechnung entfernen").waitFor();
    await button(photo, "Erneut versuchen: Foto.png").click();
    await photo.filter({has: page.getByText("Original gespeichert.", {exact: true})}).waitFor();
    await button(page, "Dateien hochladen").waitFor();
    assert.equal((await (await ownerApi("items")).json()).total, 2);
    await button(page, "Dateien hochladen").click();
    await text(page, "#status", "Alles in der Inbox angekommen");
    await owner.getByRole("button", {name: "Foto.png", exact: true}).waitFor({timeout: 15000});
    const inbox = (await (await ownerApi("items")).json()).items;
    assert.equal(inbox.length, 3);
    assert.deepEqual(inbox.find(item => item.filename === "Foto.png").intake, {
      link: "https://example.org/beleg", note: "Notiz für Foto\nZweite Zeile", tags: ["Einkauf", "Mobil"],
      paperless_tags: [{id: 17, name: "Rechnung"}],
    });
    for (const [name, bytes] of files) {
      const item = inbox.find(item => item.filename === name);
      assert.ok(item);
      assert.ok(Buffer.from(await (await ownerApi("items/"+item.id+"/download")).arrayBuffer()).equals(bytes));
    }

    phase = "dedup-and-discard";
    await share(page, [files[0]]);
    await button(page, "Dateien hochladen").click();
    await text(page, "#entries", "Schon in der Inbox vorhanden");
    await openHistory(page);
    await text(page, "#history-entries li:first-child", "Bereits vorhanden");
    await page.reload();
    await openHistory(page);
    await text(page, "#history-entries li:first-child", files[0][0]);
    assert.equal(await page.locator("#history-entries li").count(), 4);
    assert.ok(await page.locator("#history-entries time").first().getAttribute("datetime"));
    await share(page, [["verwerfen.txt", Buffer.from("discard synthetic")]]);
    await button(page, "Verwerfen").click();
    await text(page, "#status", "Auswahl verworfen");
    assert.equal((await (await ownerApi("items")).json()).total, 3);

    if (process.argv.includes("--large")) {
      phase = "large-48-MiB";
      const size = 48 * 1024 ** 2;
      const blob = Buffer.alloc(size, 0x41);
      blob.write("%PDF-1.4\n% synthetic bytes\n");
      // Use a path-backed File; avoid transferring 48 MiB through the test driver protocol.
      const sample = path.join(temporary, "Grosses-Test-PDF.pdf");
      fs.writeFileSync(sample, blob);
      await page.goto(desc.url + "android/test-driver");
      await page.locator("input").setInputFiles(sample);
      await button(page, "Share fixture").click();
      await page.waitForURL(url => url.pathname === "/android/");
      await text(page, "#entries", "48 MiB");
      await button(page, "Dateien hochladen").click();
      await text(page, "#status", "Alles in der Inbox angekommen");
      const record = (await (await ownerApi("items?q=Grosses-Test-PDF.pdf")).json()).items[0];
      assert.equal(record.size_bytes, size);
      assert.equal(record.sha256, createHash("sha256").update(blob).digest("hex"));
    }

    phase = "scan-review-queue-and-retry";
    await scannerTest(page, owner, phone, ownerApi);

    phase = "revocation";
    await button(owner, "Verbindungen").click();
    await button(owner, "Handyzugang widerrufen").click();
    await text(owner, "#android-owner-status", "widerrufen");
    await text(owner, "#android-device-status", "Kein Handy gekoppelt");
    await share(page, [["nach-widerruf.txt", Buffer.from("still on source")]]);
    await page.getByRole("heading", {name:"Handy verbinden"}).waitFor();
    assert.equal(await page.locator("#entries").textContent(), "");
    assert.equal(await page.getByRole("heading", {name: "Upload-Verlauf"}).isVisible(), false);
    assert.equal(pageErrors.length, 0);
    console.log("PASS Android PWA: pairing, share, review, retry, receipts, dedup, PDF scanner, revoke" +
      (process.argv.includes("--large") ? ", 48 MiB byte verification" : ""));
  } finally {
    if (browser) await browser.close();
    if (child && child.pid && child.exitCode === null && child.signalCode === null) {
      const closed = new Promise(resolve => child.once("close", () => resolve(true)));
      child.stdin.end();
      if (!await Promise.race([closed,delay(6000,false,{ref:false})])) {
        child.kill();
        assert.equal(await Promise.race([closed,delay(3000,false,{ref:false})]), true);
      }
    }
    const dir = fs.realpathSync(temporary);
    assert.equal(path.dirname(dir), fs.realpathSync(os.tmpdir()));
    assert.ok(path.basename(dir).startsWith("inbox-android-"));
    fs.rmSync(dir,{recursive:true,force:true});
  }
}
main().catch(error => {
  const line = /android\.e2e\.cjs:(\d+):/.exec(error.stack || "")?.[1] || "?";
  console.error("FAIL " + phase + " (" + error.name + ", line " + line + ")");
  process.exitCode = 1;
});
