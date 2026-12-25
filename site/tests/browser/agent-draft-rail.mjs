// Browser regression against an isolated, fixture-bound Astro build only.
import assert from "node:assert/strict";
import { createRequire } from "node:module";
import { readFile, mkdir } from "node:fs/promises";
import path from "node:path";
import { createServer } from "node:http";

const id = "agent_draft_rail_fixture";
const base = "/api/authoring/agents/" + id;
const url = lang => "/" + lang + "/agent-management/?draft=" + id + "&step=purpose";
const dist = path.resolve(process.env.SAPBA_BROWSER_DIST);
const out = path.resolve(process.env.SAPBA_BROWSER_OUTPUT);
const initial = () => ({
  draft_id:id,agent_id:"free-query-6a53ba83",module:"MM",revision:2,status:"needs_review",target_version:"0.1.0",
  wizard:{steps:{purpose:"incomplete",io:"available",logic:"available"}},
  technical_identity:{kind:"new_agent",agent_id:"free-query-6a53ba83",confirmed:true,locked:false,can_rename:true,blockers:[]},
  package:{manifest:{schemaVersion:2,slug:"free-query-6a53ba83",version:"0.1.0",module:"MM",owner:"Inventory",
    title:{zh:"EWMS4-02的库存有多少？",en:"How much stock is available for EWMS4-02?"},
    summary:{zh:"由已验证的自由 SAP 查询生成的只读 Agent 草稿。",en:"Read-only Agent draft generated from a verified free SAP query."},
    inputs:{zh:[],en:[]},outputs:{zh:[],en:[]},workflow:[],sapModules:["MM"],guardrails:{zh:[],en:[]},
    execution:{inputSchema:{type:"object",properties:{material:{type:'string'},plant:{type:'string'}},required:[]}}},readme:"Fixture",rules:null},
  acceptance:{verdict:"NOT_TESTED"}, publishability:{can_publish:false,blockers:[]},
  revisions:[{revision:1},{revision:2}],active_operation:null,
  conversation:[{turn:1,kind:"feedback",status:"completed",base_revision:1,result_revision:2,user_message:"Earlier request"}],pending_clarifications:[]
});

function fixture() {
  const state = {draft:initial(),sent:[],turns:[],unexpected:[]};
  const reply = (p,method,body) => {
    const d=state.draft;
    if (method==="GET") {
      if(p==="/api/agents/catalog" || p===base+"/acceptance-campaigns")return [];
      if(p==="/api/agents" || p==="/api/workflows/catalog" || p==="/api/authoring/workflows")return [];
      if(p==="/api/authoring/workflows/workflow_layout")return {
        draft_id:"workflow_layout",revision:1,status:"draft",workflow:{id:"layout",version:"0.1.0",title:{zh:"测试工作流",en:"Test workflow"},
        description:{zh:"测试",en:"Test"},nodes:[],connections:[],bindings:[],inputs:[],outputs:[],
        inputSchema:{type:"object",properties:{}},outputSchema:{type:"object",properties:{}}}
      };
      if(p==="/api/authoring/workflows/workflow_layout/conversation")return {turns:[],events:[],revision:1};
      if(p==="/api/runs/run_layout")return {run_id:"run_layout",mode:"free_query",status:"completed",query:"Synthetic result",
        input:{},runtime:{provider_id:"workbuddy",model:"example"},result:{},progress:{phase:"completed",state:"finished"}};
      if(p.includes("integration-actions"))return [];
      if(p==="/api/authoring/agents")return [d];
      if(p===base)return d;
      if(p===base+"/validation-report")return {acceptance:d.acceptance,publishability:d.publishability};
      if(p===base+"/diff")return {changes:[]};
      if(p.startsWith("/api/work-assistant/sessions/"))return {sessionId:p.split("/").at(-1),turns:state.turns};
    }
    if(method==="PUT" && p===base+"/ui-state")return {};
    if(method==="PUT" && p===base && body.expectedRevision===d.revision){
      d.package.manifest=body.manifest; d.revision++;return d;
    }
    if(method==="POST" && p===base+"/validate")return d;
    if(method==="POST" && p==="/api/work-assistant/turns"){
      state.sent.push(body);
      const turn={turnId:"t"+state.sent.length, requestId:body.requestId,status:"completed",message:body.message,target:body.target,answer:"Mock receipt"};
      state.turns.push(turn);return turn;
    }
    state.unexpected.push(method+" "+p);return null;
  };
  return {state,reply};
}

async function serve(port = 0) {
  assert.match(await readFile(path.join(dist,"zh/agent-management/index.html"),"utf8"), /\/fixture/);
  const {state,reply}=fixture();
  const server=createServer(async (req,res)=>{
    try {
      const p = new URL(req.url,"http://127.0.0.1").pathname;
      if(p.startsWith("/fixture/api/")){
        let payload="";for await(const piece of req) payload+=piece;
        if(p.endsWith("/conversation/events") || (req.method==="GET" && p==="/fixture/api/runs/run_layout/events")){res.writeHead(204);res.end();return;}
        const result=reply(p.slice(8),req.method,payload?JSON.parse(payload):null);
        res.writeHead(result===null?418:200,{"Content-Type":"application/json"});
        res.end(JSON.stringify(result));return;
      }
      const file=path.resolve(dist,"."+p+(p.endsWith("/")?"index.html":""));
      assert.ok(file.startsWith(dist+path.sep) && req.method==="GET");
      const raw=await readFile(file);
      const mime={".js":"application/javascript",".css":"text/css",".html":"text/html; charset=utf-8",".woff2":"font/woff2",".svg":"image/svg+xml"};
      res.writeHead(200,{"Content-Type":mime[path.extname(file)] || "application/octet-stream","Content-Security-Policy":"connect-src 'self'; img-src 'self' data:; font-src 'self'; script-src 'self' 'unsafe-inline'"});res.end(raw);
    }catch{res.writeHead(404);res.end();}
  });
  await new Promise((resolve,reject)=>server.once("error",reject).listen(port,"127.0.0.1",resolve));
  const origin="http://127.0.0.1:"+server.address().port;
  return {state,server,origin};
}

async function regression(){
  const {chromium}=createRequire(import.meta.url)(process.env.SAPBA_PLAYWRIGHT_MODULE || "playwright");
  const browser=await chromium.launch({channel:process.env.SAPBA_BROWSER_CHANNEL || "msedge",headless:true});
  await mkdir(out,{recursive:true});
  try{
    for(const locale of ["zh","en"])for(const width of [724,694,642,390,1440]){
      const {origin,state,server}=await serve();
      const ctx=await browser.newContext({viewport:{width,height:width===1440?900:686},serviceWorkers:"block"});
      await ctx.route("**/*",r=>new URL(r.request().url()).origin===origin?r.continue():r.abort());
      const page=await ctx.newPage();
      const errors=[];
      page.on("pageerror",e=>errors.push(e.message));
      page.setDefaultTimeout(6000);
      const shot=(suffix="")=>page.screenshot({path:path.join(out,locale+"-"+width+suffix+".png")});
      const field=page.locator('[data-draft-ref="/manifest/title/zh"] input');
      const modal=page.locator(".work-assistant-panel");
      const message=modal.locator("#work-assistant-message");
      const pick=modal.locator(".work-pick-notes");
      const nav=page.locator(".draft-wizard-nav");
      const opener=page.locator("[data-open-work-assistant]");
      try{
        await page.goto(origin+url(locale)); await field.waitFor();
        await page.evaluate(()=>document.fonts.ready);
        await shot();
        assert.equal(await nav.isVisible(),width>=680);
        assert.equal(await page.locator(".draft-mobile-step").isVisible(),width<680);
        assert.equal(await page.locator(".draft-info").evaluate(e=>e.open),width>=680);
        assert.equal(await page.locator(".draft-rail button").count(),6);
        assert.equal(await page.locator(".draft-recovery,.draft-assistant-toggle,.agent-draft-workspace .assistant-annotation-trigger").count(),0);
        assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1),true);

        await opener.click(); await message.fill("My request");
        if (width===1440) {
          const separator=modal.getByRole("separator");
          await separator.focus();
          await page.keyboard.press("ArrowLeft");
          await page.waitForFunction(()=>document.querySelector(".work-assistant-panel").clientWidth===415);
          const box=await separator.boundingBox();
          await page.mouse.move(box.x+4,box.y+40);await page.mouse.down();
          await page.mouse.move(box.x-40,box.y+40,{steps:6});await page.mouse.up();
          const preferred=Number(await separator.getAttribute("aria-valuenow"));
          assert.ok(preferred>416);
          await page.setViewportSize({width:960,height:780});
          await page.waitForFunction(()=>getComputedStyle(document.querySelector(".draft-mobile-step")).display!=="none");
          assert.ok(await field.isVisible());
          assert.ok(await page.locator(".draft-wizard-footer").evaluate(el=>el.getBoundingClientRect().right<=document.querySelector(".work-assistant-panel").getBoundingClientRect().left+1));
          await page.setViewportSize({width:1440,height:900});
          await page.waitForFunction(value=>document.querySelector(".work-assistant-panel").offsetWidth===value,preferred);
          await separator.dblclick();
          await page.waitForFunction(()=>document.querySelector(".work-assistant-panel").offsetWidth===400);
          await field.focus();await page.keyboard.press("Escape");assert.ok(await modal.isVisible());
        } else {
          assert.equal(await field.isVisible(),false);
          assert.ok(await page.locator("[data-site-workspace]").evaluate(e=>e.inert));
        }
        await pick.click(); await modal.waitFor({state:"hidden"});
        await page.locator(".assistant-annotation-toolbar").waitFor();
        await field.focus();
        assert.equal(await field.evaluate(e=>e===document.activeElement),true);
        await page.keyboard.press("Enter");
        const editor=page.locator(".assistant-annotation-editor textarea");
        await editor.fill("First note");await editor.press("Control+Enter");
        await page.locator('[data-draft-ref="/manifest/summary/zh"] textarea').click();
        await editor.fill("Second note");await editor.press("Control+Enter");
        await page.locator(".assistant-annotation-toolbar button").first().click();
        const items=page.locator(".assistant-annotation-review li");
        assert.equal(await items.count(),2);
        await items.last().locator("button").last().click();
        await items.first().locator("button").nth(1).click();await editor.fill("Edited note");
        await editor.press("Control+Enter");
        await page.locator(".annotation-send").click();
        await message.waitFor();
        assert.equal(await message.inputValue(),"My request");assert.equal(state.sent.length,0);
        await modal.locator(".work-draft-notes summary").click();
        assert.match(await modal.locator(".work-draft-notes").innerText(),/Edited note/);
        await shot("-composer");
        await modal.locator("button[type=submit]").click();await modal.getByText("Mock receipt").waitFor();
        assert.equal(state.sent.length,1);assert.match(state.sent[0].message,/My request[\s\S]*\/manifest\/title\/zh.*Edited note/);
        assert.doesNotMatch(state.sent[0].message,/Second note/);
        assert.equal(state.sent[0].target.revision,2);
        await page.keyboard.press("Escape");await modal.waitFor({state:"hidden"});
        await field.fill("A longer example title to verify text wrapping without dropping the save status");
        await page.locator(".draft-save-pending").waitFor();
        assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1),true);
        await page.locator(".draft-wizard-footer button").last().click();
        await field.waitFor({state:"hidden"});
        assert.equal(state.draft.revision,3);
        await page.locator(".draft-wizard-main").getByText("material",{exact:true}).first().waitFor();
        for(const input of await page.locator(".draft-wizard-main details").all())await input.evaluate(e=>e.open=true);
        assert.doesNotMatch(await page.locator(".draft-wizard-main").innerText(),/让 AI 调整|Ask AI to adjust/i);
        await page.locator(".draft-wizard-footer button").first().click();await field.waitFor();
        assert.match(await field.inputValue(),/^A longer/);
        await opener.click();await message.fill("unsent context");
        for(const [pathName,selector] of [["workflows/?view=create&step=review&draft=workflow_layout","[data-work-kind=workflow]"],
              ["run/?run=run_layout","[data-run-console][data-run-initial-state=ready]"]]){
          await page.goto(origin+"/"+locale+"/"+pathName);
          await page.locator(selector).waitFor({state:"attached"});
          await modal.locator(".work-assistant-context strong").waitFor();
          assert.equal(await message.inputValue(),"unsent context");
          assert.equal(await page.evaluate(()=>JSON.parse(sessionStorage.getItem("sapba:work-assistant:v1")).target.id),id);
          if(width===1440)assert.ok(await page.locator(selector).evaluate(el=>el.getBoundingClientRect().right<=document.querySelector("#work-assistant").getBoundingClientRect().left+1));
          await message.press("Escape");await modal.waitFor({state:"hidden"});
          assert.doesNotMatch(await page.locator(selector).innerText(),/让 AI 调整|Adjust (name|description) with AI/);
          await opener.click();await message.waitFor();
          assert.equal(state.sent.length,1);
        }
        assert.deepEqual(state.unexpected,[]);assert.deepEqual(errors,[]);
        console.log("PASS",locale,width);
      } catch(e) {await shot("-failed");console.error(errors,state.unexpected);throw e;}
      finally{await ctx.close();server.close();}
    }
  }finally{await browser.close();}
}
if(process.argv.includes("--preview")){
  const {origin}=await serve(Number(process.env.SAPBA_BROWSER_PREVIEW_PORT || 0));console.log(origin+url("zh"));
}else await regression();
