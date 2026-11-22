"use strict";
// Browser acceptance for a running isolated intranet pilot with its own test CA.
const assert = require("node:assert/strict");
const {createHash, randomUUID, X509Certificate} = require("node:crypto");
const fs = require("node:fs");
const path = require("node:path");
const {chromium} = require("playwright");
const root = path.resolve(__dirname, "..");
const pilot = path.join(root, ".test-tmp", "intranet-live-20261112");
let phase = "startup";
const button = (page, name) => page.getByRole("button", {name, exact:true});
const form = '<!doctype html><form method="POST" enctype="multipart/form-data" action="/android/share"><input name="files" type="file"><button>Synthetic share</button></form>';

async function main() {
  const origin = new URL(process.argv[2] || "https://192.168.56.44:19443/");
  assert.match(origin.href, /^https:\/\/192\.168\.178\.44:19443\/$/);
  const desc = JSON.parse(fs.readFileSync(path.join(pilot, "launch.json"), "utf8"));
  assert.equal(desc.url, "http://127.0.0.1:19167/");
  assert.match(desc.token, /^[A-Za-z0-9_-]{43}$/);
  const certificate = new X509Certificate(fs.readFileSync(path.join(pilot, "server.pem")));
  assert.equal(certificate.checkIP("192.168.56.44"), "192.168.56.44");
  const pin = createHash("sha256").update(certificate.publicKey.export({type:"spki", format:"der"})).digest("base64");
  const config = {headless:true,args:["--no-proxy-server","--ignore-certificate-errors-spki-list="+pin]};
  let browser;
  try {
    try { browser = await chromium.launch(config); }
    catch { browser = await chromium.launch({...config,channel:"msedge"}); }
    const owner = await browser.newPage({viewport:{width:1360,height:900}});
    await owner.goto(desc.url + "#token=" + desc.token);
    assert.equal(await button(owner, "App installieren").isVisible(), false);
    await button(owner, "Verbindungen").click();

    phase = "landing";
    const phone = await browser.newContext({viewport:{width:390,height:844},isMobile:true,hasTouch:true});
    const page = await phone.newPage();
    page.setDefaultTimeout(10000);
    await page.goto(origin.href);
    await page.getByRole("heading",{name:"Mobiler Eingang"}).waitFor();
    await page.waitForURL(url=>url.pathname==="/android/");
    await page.waitForFunction(() => window.isSecureContext && Boolean(navigator.serviceWorker.controller));
    const manifest = await page.evaluate(async () => {
      const manifest = await (await fetch("/manifest.webmanifest")).json();
      return {id:manifest.id,start:manifest.start_url,scope:manifest.scope,target:manifest.share_target.action};
    });
    assert.deepEqual(manifest,{id:"/",start:"/",scope:"/",target:"/android/share"});
    const cdp = await phone.newCDPSession(page);
    const installability = await cdp.send("Page.getInstallabilityErrors");
    assert.deepEqual(installability.installabilityErrors.map(item => item.errorId),[]);
    await cdp.detach();
    assert.ok(await button(page,"App installieren").isVisible());
    assert.ok(await page.evaluate(() => {
      const action=document.getElementById("install").getBoundingClientRect();
      const brand=document.querySelector(".android-brand .kopf").getBoundingClientRect();
      return action.x>=brand.x+brand.width-1 && action.right<=innerWidth && document.documentElement.scrollWidth<=innerWidth;
    }));
    const desktop = await browser.newPage({viewport:{width:1360,height:900}});
    await desktop.goto(origin.href);
    await button(desktop,"App installieren").waitFor();
    if(process.argv.includes("--screenshots")) {
      const review = path.join(root, ".impeccable", "review");
      await page.screenshot({path:path.join(review,"intranet-mobile.png"),fullPage:true,animations:"disabled"});
      await desktop.screenshot({path:path.join(review,"intranet-desktop.png"),fullPage:true,animations:"disabled"});
    }
    await desktop.close();

    phase = "install-controls";
    // Reset capability for the deterministic menu fallback lane, then exercise the prompt callback.
    await page.evaluate(() => { Object.defineProperty(navigator,"install",{value:undefined,configurable:true}); });
    await button(page,"App installieren").click();
    await page.getByText("Über Chrome installieren",{exact:true}).waitFor();
    await page.getByText(/^Auf Android: Öffne das Chrome-Menü/).waitFor();
    await page.keyboard.press("Escape");
    assert.equal(await page.getByText("Über Chrome installieren",{exact:true}).isVisible(),false);
    await page.evaluate(() => {
      const event = new Event("beforeinstallprompt",{cancelable:true});
      window.testPromptCount=0;
      event.prompt=async()=>{window.testPromptCount++};
      dispatchEvent(event);
    });
    await button(page,"App installieren").click();
    await page.waitForFunction(()=>window.testPromptCount===1);
    await page.evaluate(()=>dispatchEvent(new Event("appinstalled")));
    assert.equal(await button(page,"App installieren").isVisible(),false);
    if (process.argv.includes("--ui-only")) {
      console.log("PASS: HTTPS install button, Chrome fallback and installed mode");
      return;
    }

    phase = "share-delivery";
    await button(owner,"Einmalcode erstellen").click();
    await owner.locator("#android-code").waitFor();
    const code=await owner.locator("#android-code").textContent();
    assert.match(code,/^[A-F0-9]{4}( [A-F0-9]{4}){2}$/);
    await phone.route(origin.href + "android/test-driver", route => route.fulfill({contentType:"text/html",body:form}));
    await page.goto(origin.href+"android/test-driver");
    await page.waitForFunction(()=>Boolean(navigator.serviceWorker.controller));
    const marker=randomUUID();
    const name="Intranet-Abnahme-"+marker.slice(0,8)+".pdf";
    const bytes=Buffer.from("%PDF-1.4\n% Synthetic Intranet receipt "+marker+"\n");
    await page.locator("input").setInputFiles({name,mimeType:"application/pdf",buffer:bytes});
    await button(page,"Synthetic share").click();
    await page.waitForURL(url=>url.pathname==="/android/");
    await page.getByRole("heading",{name:"Handy verbinden"}).waitFor();
    await page.getByLabel("Einmalcode").fill(code);
    await button(page,"Verbinden").click();
    await page.getByText(name,{exact:true}).waitFor();
    const ownerApi=async route=>{
      const r=await fetch(desc.url+"api/"+route,{headers:{Authorization:"Bearer "+desc.token},signal:AbortSignal.timeout(5000)});
      assert.ok(r.ok);
      return r;
    };
    const query="items?q="+encodeURIComponent(name);
    assert.equal((await (await ownerApi(query)).json()).total,0);
    await button(page,"Dateien hochladen").click();
    await page.getByText("Original gespeichert.",{exact:true}).waitFor();
    const item=(await (await ownerApi(query)).json()).items[0];
    assert.ok(Buffer.from(await (await ownerApi("items/"+item.id+"/download")).arrayBuffer()).equals(bytes));
    assert.equal(await page.evaluate(async ()=>(await fetch("/api/items")).status),404);
    await button(owner,"Handyzugang widerrufen").click();
    await owner.getByText("Der bisherige Handyzugang wurde widerrufen.",{exact:true}).waitFor();
    assert.equal(await page.evaluate(async ()=>(await fetch("/api/android/session")).status),401);
    console.log("PASS: HTTPS landing and manifest, install button and fallback, synthetic share plus byte-identical receipt, revocation");
  } finally { if(browser)await browser.close(); }
}
main().catch(error=>{
  const line=/intranet\.e2e\.cjs:(\d+):/.exec(error.stack||"")?.[1]||"?";
  console.error("FAIL "+phase+" ("+error.name+", line "+line+")");
  process.exitCode=1;
});
