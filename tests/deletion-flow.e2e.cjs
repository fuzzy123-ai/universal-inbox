"use strict";
const assert = require("node:assert/strict");
const {spawn} = require("node:child_process");
const fs = require("node:fs"), os = require("node:os"), path = require("node:path");
const {setTimeout: delay} = require("node:timers/promises");
const engines = require("playwright");
const engine = process.argv.find(x => x.startsWith("--browser="))?.slice(10) || "chromium";
const root = path.resolve(__dirname, ".."), temporary = fs.mkdtempSync(path.join(os.tmpdir(), "inbox-deletion-flow-"));
const launch = path.join(temporary, "launch.json");
const backend = spawn(path.join(root, process.platform === "win32" ? ".venv/Scripts/python.exe" : ".venv/bin/python"),
  ["-I", "tests/deletion_server_fixture.py", "--data-dir", path.join(temporary, "data"), "--launch-file", launch, "--no-browser", "--parent-pipe", "--import-review"],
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
    const output=process.env.INBOX_TEST_OUTPUT||path.join(root,"build","file-actions-proof");fs.mkdirSync(output,{recursive:true});
    const posts = [];
    page.on("request", request => { if (request.method() === "POST" && /\/deletion(?:\/restore)?$/.test(new URL(request.url()).pathname)) posts.push({url:request.url(),data:request.postDataJSON()}); });
    const response = await page.request.post(new URL("/api/items?filename=Delete-fixture.txt", descriptor.url).href,
      {headers:{Authorization:"Bearer "+descriptor.token},data:Buffer.from("synthetic deletion flow")});
    assert.equal(response.status(),200);
    const item=(await response.json()).item;
    await page.goto(descriptor.url+"#token="+descriptor.token);
    const trigger = page.getByRole("button", {name:"Dateiaktionen f\u00fcr Delete-fixture.txt"});
    await trigger.waitFor();
    await trigger.click();
    await page.getByRole("menuitem",{name:"\u00dcberall l\u00f6schen \u2026"}).click();
    const dialog=page.getByRole("dialog",{name:"\u00dcberall l\u00f6schen"});
    const confirm=dialog.getByRole("checkbox");
    await confirm.waitFor();
    const schedule=dialog.getByRole("button",{name:"F\u00fcr L\u00f6schung vormerken"});
    assert.equal(await schedule.isDisabled(),true);
    assert.equal(posts.length,0);
    await confirm.check();
    await schedule.click();
    await dialog.getByRole("status").filter({hasText:/Zur L\u00f6schung vorgemerkt/}).waitFor();
    assert.equal(posts.length,1);assert.deepEqual(posts[0].data,{confirm:true});
    await page.screenshot({path:path.join(output,`deletion-pending-${engine}.png`)});
    await page.emulateMedia({colorScheme:"dark"});
    await page.screenshot({path:path.join(output,`deletion-pending-dark-${engine}.png`)});
    await page.emulateMedia({colorScheme:"light"});
    await page.locator("#file-rows tr[data-item-id]").waitFor({state:"hidden"});
    await dialog.getByRole("button",{name:"Schlie\u00dfen"}).click();
    const queueButton=page.getByRole("button",{name:"Vorgemerkte L\u00f6schungen",exact:true});
    await queueButton.click();
    const queue=page.getByRole("dialog",{name:"Vorgemerkte L\u00f6schungen"});
    await queue.getByRole("button",{name:"Delete-fixture.txt",exact:true}).click();
    await dialog.getByRole("button",{name:"Wiederherstellen"}).click();
    await dialog.getByRole("checkbox").waitFor();
    assert.equal(posts.length,2);assert.deepEqual(posts[1].data,{});
    await trigger.waitFor();
    await dialog.getByRole("button",{name:"Schlie\u00dfen"}).click();
    await queueButton.click();
    await queue.getByText("Keine L\u00f6schungen vorgemerkt.",{exact:true}).waitFor();
    await queue.getByRole("button",{name:"Schlie\u00dfen",exact:true}).click();
    // A committed schedule with a lost HTTP response must reconcile with GET,
    // never issue a second POST. All fixture state remains in the real Store.
    await page.route("**/api/items/*/deletion",async route=>{
      if(route.request().method()!=="POST")return route.continue();
      await route.fetch();await route.abort();
    });
    await trigger.click();await page.getByRole("menuitem",{name:"\u00dcberall l\u00f6schen \u2026"}).click();
    await confirm.check();await schedule.click();
    await dialog.getByText(/Die Antwort auf deine Aktion war unklar/).waitFor();
    assert.equal(posts.length,3);
    await dialog.getByRole("button",{name:"Schlie\u00dfen"}).click();
    // Bounded queue pagination is a projection fixture, separate from mutation tests.
    await page.route("**/api/deletions?*",route=>{
      const offset=Number(new URL(route.request().url()).searchParams.get("offset"));
      const records=Array.from({length:offset?1:100},(_,i)=>({item_id:(offset+i+1).toString(16).padStart(32,"0"),filename:"Queue-"+(offset+i)+".txt",delete_after:"2030-01-01T12:00:00+00:00",state:"pending",can_restore:true,targets:[]}));
      return route.fulfill({json:{items:records,total:101}});
    });
    await queueButton.click();await queue.locator("li").nth(99).waitFor();
    assert.equal(await queue.locator("li").count(),100);
    await queue.getByRole("button",{name:"Weitere 100 laden"}).click();
    await queue.locator("li").nth(100).waitFor();assert.equal(await queue.locator("li").count(),101);
    await queue.locator(".file-deletion-targets").evaluate(node => {node.scrollTop=node.scrollHeight;});
    const layout=await queue.evaluate(node=>{
      const list=node.querySelector(".file-deletion-targets");
      const header=node.querySelector(".file-deletion-queue-header").getBoundingClientRect();
      const actions=node.querySelector(".file-deletion-actions").getBoundingClientRect();
      return {listScrolled:list.scrollTop>0,titleVisible:header.top>=0&&header.bottom<=innerHeight,actionsVisible:actions.top>=0&&actions.bottom<=innerHeight,modalScrollTop:node.scrollTop};
    });
    assert.deepEqual(layout,{listScrolled:true,titleVisible:true,actionsVisible:true,modalScrollTop:0});
    await page.screenshot({path:path.join(output,`deletion-queue-${engine}.png`)});
    await page.unroute("**/api/items/*/deletion");
    await page.route("**/api/items/*/deletion",route=>route.fulfill({json:{state:"pending",can_schedule:false,can_restore:false,delete_after:"2020-01-01T12:00:00+00:00",targets:[{provider:"inbox",state:"ready"}]}}));
    await queue.getByRole("button",{name:"Queue-0.txt",exact:true}).click();
    await dialog.getByText(/R\u00fcckholfrist ist abgelaufen/).waitFor();
    assert.equal(await dialog.getByRole("button",{name:"Wiederherstellen"}).isDisabled(),true);
    assert.equal(posts.length,3);
    assert.deepEqual(errors,[]);
    console.log(`PASS ${engine}: real Store explicit schedule, empty-list queue, restore, lost-response readback, bounded queue pagination`);
  }catch(e){console.error(`FAIL ${engine}: ${e.name}: ${String(e.message).slice(0,240)}`);process.exitCode=1;}
  finally{await browser?.close();backend.stdin.end();await delay(300);if(backend.exitCode===null)backend.kill();}
})();
