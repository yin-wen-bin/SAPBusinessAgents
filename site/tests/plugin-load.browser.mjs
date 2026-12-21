// Repeatable before/after network measurements with no live Runtime or mail access.
import assert from "node:assert/strict";
import { readFile, writeFile } from "node:fs/promises";
import { createRequire } from "node:module";
import path from "node:path";
const { chromium } = createRequire(import.meta.url)(process.env.SAPBA_PLAYWRIGHT_MODULE || "playwright");
const dist = path.resolve(process.env.SAPBA_BROWSER_DIST || "dist");
const baseline = process.argv.includes("--baseline");
const browser = await chromium.launch({ headless: true, channel: "msedge" });
const measurements = [];
try {
  for (let n = 0; n < 3; n++) {
    const page = await browser.newPage();
    const requests = [];
    const origin = "http://127.0.0.1:4339";
    const connections = Array.from({length:20}, (_,i) => ({connection_id:"c"+i,display_name:"Mailbox "+i,provider_id:"codex",enabled:true,status:"ready",ready:true,callable:true,bindings:[],
      metadata:{catalog_snapshot:{capabilities:[{capability:"mail.v1"}]}}}));
    const items = Array.from({length:5000}, (_,i) => ({native_id:"notes"+i,source_kind:"app",name:"Notes "+i,capabilities:[],tools:[{native_tool:"get_page",description:"Returns an error message"}]}));
    await page.route("**/*", async route => {
      const u = new URL(route.request().url());
      if (u.pathname.startsWith("/api/")) {
        const key = u.pathname.replace("/api/plugins","");
        let result = {items:[]};
        if (key === "") result = [{plugin_id:"embedded-sap-odata",name:{zh:"SAP"},version:"1.0.0",status:"ready",can_disable:false,enabled:true,capabilities:[],permissions:{}}];
        if (key === "/connections") result = {items:baseline ? connections :
          connections.map(({metadata, ...summary})=>summary)};
        if (key === "/mail/providers") result = {enabled:true,items:[{provider:"qq",configured:true}]};
        if (key === "/setup-options") result = {items:[{runtime_provider_id:"codex", enabled:true,modes:[{id:"runtime_app"}]}]};
        if (key === "/catalog" && u.searchParams.get("capability") !== "mail.v1") {
          const start = Number(u.searchParams.get("offset") || 0);
          result = {items:items.slice(start,start+100),next_offset:start+100 < items.length ? start+100 : null};
        }
        const body = JSON.stringify(result);
        requests.push({key,bytes:Buffer.byteLength(body),unscoped:key.includes("catalog") && !u.searchParams.get("capability")});
        return route.fulfill({body,contentType:"application/json",headers:{"Access-Control-Allow-Origin":origin}});
      }
      if (u.origin !== origin) return route.abort();
      const file = path.join(dist,u.pathname.replace(/^\/SAPBusinessAgents\//,"/"),u.pathname.endsWith("/")?"index.html":"");
      try { return route.fulfill({path:file}); } catch {return route.abort();}
    });
    const measure = (start) => ({ms:Math.round(performance.now()-start),requests:requests.length,bytes:requests.reduce((n,x)=>n+x.bytes,0),
      full:requests.filter(x=>x.unscoped).length, perConnection:requests.filter(x=>x.key.endsWith("/bindings")).length});
    const start = performance.now();
    await page.goto(origin+"/zh/plugins/");
    if (baseline) await page.locator("[data-connection-id]").last().waitFor();
    if (!baseline) {
      await page.waitForFunction(()=>document.querySelector("[data-mail-overall-status]")?.dataset.tone);
      assert.equal(await page.locator("[data-connection-id]").count(), 0);
    }
    const home = measure(start);
    assert.equal(home.full,baseline?50:0);
    if(baseline)assert.equal(home.perConnection,20);
    if (!baseline) {
      assert.equal(await page.locator('[data-service="mail.v1"]').count(),1);
      assert(!requests.some(x=>x.key.includes("catalog") || x.key.includes("adapters")));
    }
    requests.length=0;
    const opened=performance.now();
    if (!baseline) await page.locator("[data-mail-manage]").click();
    await page.locator("[data-connection-id]").last().waitFor();
    assert.equal(await page.locator("[data-connection-id]").count(),20);
    const manage=measure(opened);
    requests.length=0;
    await page.locator("[data-add-mail]").click();
    if(!baseline){
      await page.locator(".pm-provider").first().waitFor();
      assert(!requests.some(x=>x.key.includes("catalog") || x.key.includes("setup-options")));
      await page.locator(".pm-compat summary").click();
      await page.locator(".pm-compat button").click();
    }
    await page.locator("[data-setup-runtime] option").first().waitFor({state:"attached"});
    await page.waitForLoadState("networkidle");
    const add=measure(opened);
    if (!baseline) {
      assert.equal(home.full+manage.full+add.full+home.perConnection+manage.perConnection+add.perConnection,0);
      assert.ok(requests.some(x=>x.key==="/catalog"));
    } else assert.equal(manage.full,0);
    measurements.push({home,manage,throughAdd:add});
    await page.close();
  }
} finally {await browser.close();}
console.log(JSON.stringify(measurements));
if (process.env.PLUGIN_METRICS) await writeFile(process.env.PLUGIN_METRICS, JSON.stringify(measurements,null,2));
