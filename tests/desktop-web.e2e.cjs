"use strict";
const assert=require("node:assert/strict");
const fs=require("node:fs"),path=require("node:path"),os=require("node:os");
const {spawn}=require("node:child_process");
const {setTimeout:delay}=require("node:timers/promises");
const engines=require("playwright");
const engine=(process.argv.find(x=>x.startsWith("--browser="))||"--browser=chromium").split("=")[1];
assert(["chromium","firefox","webkit"].includes(engine));
const root=path.resolve(__dirname,"..");
const temp=fs.mkdtempSync(path.join(os.tmpdir(),"inbox-desktop-web-"));
const python=process.platform==="win32"?path.join(root,".venv","Scripts","python.exe"):path.join(root,".venv","bin","python");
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


const child=spawn(python,[path.join(__dirname,"desktop_web_fixture.py"),temp],{cwd:root,stdio:["pipe","ignore","ignore"],windowsHide:true});
const childClosed=new Promise(resolve=>child.once("close",()=>resolve(true)));
child.stdin.on("error",()=>{});
let browser,lastPage;let step="fixture-start";
(async()=>{
  const selector=fs.readFileSync(path.join(root,"src/universal_inbox/web/surface.mjs"),"utf8").split("\nconst standalone")[0];
  const {preferredSurface}=await import("data:text/javascript;base64,"+Buffer.from(selector).toString("base64"));
  for(const standalone of [false,true]){
    assert.equal(preferredSurface({mobile:false,standalone,width:1440}),"/desktop/");
    assert.equal(preferredSurface({mobile:false,standalone,width:800}),"/desktop/");
    assert.equal(preferredSurface({mobile:true,standalone,width:412}),"/android/");
    assert.equal(preferredSurface({mobile:true,standalone,width:915}),"/android/");
  }
  let descriptor;
  for(let i=0;i<100;i++){
    if(child.exitCode!==null)throw Error("fixture exited");
    try{descriptor=JSON.parse(fs.readFileSync(path.join(temp,"fixture.json"),"utf8"));break;}catch{}
    await delay(100);
  }
  assert(descriptor);
  for(let i=0;i<100;i++){try{if((await fetch(descriptor.url+"/api/health")).ok)break;}catch{}await delay(100);}
  try{browser=await engines[engine].launch({headless:true});}
  catch(error){if(engine!=="chromium")throw error;browser=await engines.chromium.launch({headless:true,channel:"msedge"});}
  for(const profile of [
    {name:"desktop",width:1440,height:1000,mobile:false},
    {name:"narrow-desktop",width:800,height:900,mobile:false},
    {name:"pixel",width:412,height:915,mobile:true},
    {name:"pixel-landscape",width:915,height:412,mobile:true}
  ]){
    const context=await browser.newContext({viewport:{width:profile.width,height:profile.height},
      userAgent:profile.mobile?"Mozilla/5.0 (Linux; Android 14; Pixel 7) AppleWebKit/537.36 Chrome/130.0.0.0 Mobile Safari/537.36":undefined});
    const page=lastPage=await context.newPage();
    const errors=[],bearers=[];
    page.on("pageerror",error=>errors.push(error.message));
    page.on("request",r=>{if(new URL(r.url()).pathname.startsWith("/api/")&&r.headers().authorization)bearers.push(true);});
    // Replay exact source HTML only, matching incumbent harnesses that isolate host filtering.
    await page.route("**/*",async route=>{
      const pathname=new URL(route.request().url()).pathname;
      if(route.request().resourceType()==="document"&&["/","/desktop/","/android/"].includes(pathname)){
        const response=await route.fetch();
        assert.equal(response.status(),200);
        const name=pathname==="/"?"root":pathname==="/desktop/"?"desktop":"mobile";
        const html=fs.readFileSync(path.join(temp,"rendered-"+name+".html"),"utf8");
        if(pathname==="/desktop/")assert(html.includes('href="/android/">Mobile Ansicht</a>'));
        if(pathname==="/android/")assert(html.includes('href="/desktop/">Desktop-Ansicht</a>'));
        await route.fulfill({response,body:html});return;
      }
      await route.continue();
    });
    step=profile.name+" landing";
    await page.goto(descriptor.url+"/");
    await page.waitForURL("**/"+(profile.mobile?"android":"desktop")+"/");
    if(profile.mobile){
      await page.getByRole("heading",{name:"Mobiler Eingang"}).waitFor();
      await page.getByRole("button",{name:"Dokument scannen",exact:true}).waitFor();
      assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1),true,"mobile has no horizontal overflow");
      const session=page.locator(".session-menu > summary");
      const bounds=await session.boundingBox();
      assert(bounds && bounds.x>=0 && bounds.x+bounds.width<=profile.width+1,"session control remains in viewport");
      if(!process.argv.includes("--skip-screenshots"))await page.screenshot({animations:"disabled",path:path.join(temp,profile.name+"-mobile.png")});
      await session.click();
      await page.getByRole("link",{name:"Desktop-Ansicht",exact:true}).waitFor();
      for(const theme of ["light","dark"]){
        await page.emulateMedia({colorScheme:theme});
        if(!process.argv.includes("--skip-screenshots"))await page.screenshot({animations:"disabled",path:path.join(temp,profile.name+"-mobile-menu-"+theme+".png")});
        const menu=await page.locator(".session-actions").boundingBox();
        assert(menu && menu.x>=0 && menu.x+menu.width<=profile.width+1,"session menu remains in viewport");
        const menuState=await page.evaluate(()=>{
          const link=document.querySelector('.session-actions a[href="/desktop/"]');
          const panel=link.parentElement, rect=link.getBoundingClientRect();
          const hit=document.elementFromPoint(rect.x+rect.width/2,rect.y+rect.height/2);
          const rgb=value=>value.match(/[\d.]+/g).slice(0,3).map(Number).map(v=>{v/=255;return v<=.04045?v/12.92:((v+.055)/1.055)**2.4;});
          const lum=value=>{const c=rgb(value);return .2126*c[0]+.7152*c[1]+.0722*c[2];};
          const foreground=lum(getComputedStyle(link).color), background=lum(getComputedStyle(panel).backgroundColor);
          return {visible:link===hit||link.contains(hit),contrast:(Math.max(foreground,background)+.05)/(Math.min(foreground,background)+.05)};
        });
        assert.equal(menuState.visible,true,"session menu paints above main content");
        assert(menuState.contrast>=4.5,"session menu text contrast");
        if(!process.argv.includes("--skip-screenshots"))await page.screenshot({animations:"disabled",path:path.join(temp,profile.name+"-mobile-menu-"+theme+".png")});
      }
      await page.emulateMedia({colorScheme:"light"});
      await page.getByRole("link",{name:"Desktop-Ansicht",exact:true}).click();
    }
    await page.locator('[data-view="files"]').waitFor();
    step=profile.name+" upload";
    await page.locator("#file-picker").setInputFiles({name:profile.name+"-surface-test.txt",mimeType:"text/plain",buffer:Buffer.from("Synthetic desktop preview text "+profile.name)});
    await page.getByRole("button",{name:profile.name+"-surface-test.txt",exact:true}).first().waitFor();
    await page.getByRole("button",{name:profile.name+"-surface-test.txt",exact:true}).first().click();
    step=profile.name+" analyse";
    await page.locator("#detail-tab").click();
    await page.locator("#analyse").click();
    await page.locator("#preview-tab").click();
    await page.getByText("Synthetic desktop preview text "+profile.name,{exact:true}).waitFor();
    if(!process.argv.includes("--skip-screenshots"))await page.screenshot({animations:"disabled",path:path.join(temp,profile.name+"-preview.png")});
    if(await page.locator("#close-detail").isVisible())await page.locator("#close-detail").click();
    step=profile.name+" search";
    await page.locator("#search").fill("surface-test");
    step=profile.name+" search-results";
    await page.locator("#global-search-list").getByText(profile.name+"-surface-test.txt",{exact:true}).first().waitFor();
    await page.locator("#search").press("Escape");
    if(profile.name==="desktop"){
      step="desktop PDF preview and download";
      const pdf=twoPagePdf();
      await page.locator("#file-picker").setInputFiles({name:"remote-preview.pdf",mimeType:"application/pdf",buffer:pdf});
      await page.getByRole("button",{name:"remote-preview.pdf",exact:true}).first().click();
      await page.locator(".pdf-canvas").waitFor({state:"visible"});
      assert.equal(await page.locator(".pdf-canvas").getAttribute("aria-label"),"Seite 1 von 2");
      const download=page.waitForEvent("download");
      await page.locator("#download").click();
      const artifact=await download;
      assert.deepEqual(fs.readFileSync(await artifact.path()),pdf);
    }
    step=profile.name+" connections";
    await page.locator('[data-view="connections"]').click();
    await page.locator("#watchdog-status").filter({hasText:"Windows-App"}).waitFor();
    assert.equal(bearers.length,0,"unexpected bearer");assert.deepEqual(errors,[],"browser errors");
    assert.equal(await page.locator("#watchdog-choose").isDisabled(),true,"native Watchdog disabled");
    if(profile.name==="desktop"){
      await page.route("**/api/capabilities",route=>route.fulfill({status:401,contentType:"application/json",body:'{"error":{"code":"unauthorized"}}'}),{times:1});
      await page.evaluate(()=>probeBackend());
      await page.getByRole("heading",{name:"Anmeldung abgelaufen"}).waitFor();
      assert.equal(await page.getByRole("link",{name:"Erneut anmelden",exact:true}).getAttribute("href"),"/desktop/");
    }
    if(!process.argv.includes("--skip-screenshots"))await page.screenshot({animations:"disabled",path:path.join(temp,profile.name+".png")});
    await page.getByRole("link",{name:"Mobile Ansicht",exact:true}).click();
    await page.getByRole("heading",{name:"Mobiler Eingang"}).waitFor();
    await context.close();
  }
  if(!process.argv.includes("--skip-screenshots"))console.log("Synthetic screenshots: "+temp);
  console.log("PASS "+engine+" desktop/mobile owner-web surfaces, real synthetic upload/list/preview/search, no bearer");
})().catch(async(error)=>{
  console.error("FAIL desktop-web browser lane: "+step);
  if(lastPage){
    console.error(JSON.stringify(await lastPage.evaluate(()=>({searchVisible:!!document.querySelector("#search")?.getClientRects().length, searchDisabled:document.querySelector("#search")?.disabled, resultsHidden:document.querySelector("#global-search-results")?.hidden, results:document.querySelector("#global-search-list")?.textContent, detailOpen:document.body.classList.contains("detail-open")}))));
    await lastPage.screenshot({path:path.join(temp,"failure.png")});
  }
  console.error(error.message.split("\n")[0]);process.exitCode=1;
}).finally(async()=>{
  if(browser)await browser.close();
  child.stdin.end();
  if(!await Promise.race([childClosed,delay(5000,false)])){
    child.kill();
    throw Error("synthetic fixture failed to stop after parent EOF");
  }
  // The temporary fixture contains synthetic uploads only; keep it for bounded failure inspection.
});
