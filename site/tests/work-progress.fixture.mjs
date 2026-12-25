import assert from "node:assert/strict";
import path from "node:path";

export async function testWorkProgress(browser,js,css){
  for(const [loc,width] of [["zh",694],["en",390],["zh",642],["en",1280]]){
    const zh=loc==="zh";
    const ctx=await browser.newContext({viewport:{width,height:740},serviceWorkers:"block"});
    const page=await ctx.newPage();
    page.setDefaultTimeout(5000);
    const errors=[],posts=[],gets=[],other=[];
    page.on("pageerror",err=>errors.push(String(err)));
    const target={kind:"agent",id:"agent_A",revision:3};
    const start=new Date("2026-01-01T10:00:00Z");
    await page.clock.install({time:start});
    await page.clock.pauseAt(new Date(+start+1000));
    const event=(seq,kind,state="running",extra={})=>({seq,kind,state,at:start.toISOString(),...extra});
    const row={turnId:"r1",requestId:"req1",status:"running",target,message:zh?"完善草稿的名称和业务组件":"Improve the title and business component",
      progressEvents:[event(1,"queued"),event(2,"reading","done"),event(3,"candidate","done"),
        event(4,"verification","running",{completed:2,total:3})]};
    let snapshot=[row],status=200;
    await ctx.route("**/*",async route=>{
      const req=route.request(),url=new URL(req.url()),p=url.pathname;
      if(url.origin!=="http://127.0.0.1:48761"){other.push(p);return route.abort();}
      if(req.method()!=="GET"){posts.push(req.method()+p);return route.abort();}
      if(p==="/assets.js")return route.fulfill({contentType:"text/javascript",body:js});
      if(p==="/assets.css")return route.fulfill({contentType:"text/css",body:css});
      if(p==="/"+loc+"/agent-management/")return route.fulfill({contentType:"text/html",body:'<html lang="'+loc+'" style="--header-height:44px"><meta name=viewport content="width=device-width,initial-scale=1"><link rel="stylesheet" href="/assets.css"><button data-open-work-assistant>Open</button><div data-site-workspace><main data-work-kind="agent" data-work-id="agent_A" data-work-revision="3"></main></div><div id="fixture"></div><script type=module src="/assets.js"></script></html>'});
      if(p==="/api/work-assistant/sessions/progress"){
        gets.push(status);
        return route.fulfill({status,json:{sessionId:"progress",turns:snapshot}});
      }
      other.push(p);return route.abort();
    });
    await page.addInitScript(({target})=>{
      const key="sapba:work-assistant:v1";
      if(!sessionStorage.getItem(key))sessionStorage.setItem(key,JSON.stringify({
        sessionId:"progress",target,open:true,text:"Unsent",autoRequest:"req1"}));
    },{target});
    const feed=page.locator(".work-assistant-body"),processBox=feed.locator(".work-process");
    const input=page.locator("#work-assistant-message");
    const progress=feed.locator(".work-process li");
    const advance=async(ms)=>{
      await page.clock.fastForward(ms);
      await page.waitForTimeout(80);
    };
    const visibility=async hidden=>page.evaluate(hidden=>{
      Object.defineProperty(document,"hidden",{configurable:true,value:hidden});
      document.dispatchEvent(new Event("visibilitychange"));
    },hidden);
    await page.goto("http://127.0.0.1:48761/"+loc+"/agent-management/");
    await progress.nth(3).waitFor();
    assert.equal(await progress.count(),4);
    assert.match(await progress.nth(3).innerText(),/2 项，共 3|2 of 3/);
    assert.equal(gets.length,1);
    const snap=async name=>{
      if(process.env.SAPBA_PROGRESS_SHOTS)await page.screenshot({path:path.join(process.env.SAPBA_PROGRESS_SHOTS,name+"-"+loc+"-"+width+".png")});
    };
    await snap("working");
    await advance(125000);
    assert.equal(gets.length,2);
    assert.equal(await page.locator(".work-outage").count(),0);
    assert.equal(await progress.count(),4);
    await input.focus();
    await input.fill("Do not erase");
    snapshot=[];await advance(1800);
    await page.locator(".work-outage").waitFor();
    assert.equal(await progress.count(),4);
    snapshot=[{...row,progressEvents:row.progressEvents.slice(0,1)}];
    await advance(999);assert.equal(gets.length,3);
    await advance(1);assert.equal(gets.length,4);
    snapshot=[{...row,requestId:"other"}];
    await advance(1999);assert.equal(gets.length,4);
    await advance(1);assert.equal(gets.length,5);
    status=503;
    await advance(4999);assert.equal(gets.length,5);
    await advance(1);assert.equal(gets.length,6);
    await visibility(true);
    await advance(111000);
    assert.equal(gets.length,6);
    status=200;
    snapshot=[{...row,progressEvents:[...row.progressEvents,event(5,"reply")]}];
    await visibility(false);
    await page.locator(".work-outage").waitFor({state:"detached"});
    assert.equal(gets.length,7);
    assert.equal(await input.inputValue(),"Do not erase");
    assert.ok(await input.evaluate(el=>document.activeElement===el));
    status=503;await advance(1800);
    await page.locator(".work-outage").waitFor();
    await visibility(true);
    await advance(120000);
    await visibility(false);
    const manual=page.getByRole("button",{name:zh?"手动重连":"Reconnect",exact:true});
    await manual.waitFor();
    const stopped=gets.length;
    await advance(300000);assert.equal(gets.length,stopped);
    await snap("reconnect");
    status=200;
    snapshot=[{...snapshot[0],status:"completed",autoApply:true,editOutcome:"candidate_ready",
      recommendations:{"/manifest/slug":"material-stock-query"},
      coverage:{items:[{status:"changed",path:"/manifest/title/zh",zh:"中文名称",en:"Chinese title",before:"Old title ".repeat(15),after:"物料库存总量查询"},
        {status:"changed",path:"/manifest/sapModules",zh:"SAP 业务组件",en:"SAP component",before:"MM",after:"MM-IM"},
        {status:"separate",path:"/manifest/slug",zh:"技术 ID",en:"Technical ID",suggested:"material-stock-query"}],issues:[]},
      candidate:{digest:"c".repeat(64),summary:"Prepared",changes:[]}}];
    await manual.focus();await page.keyboard.press("Enter");
    await page.locator(".work-outage").waitFor({state:"detached"});
    await advance(6000);assert.equal(gets.length,stopped+1);
    assert.equal(await processBox.evaluate(el=>el.open),false);
    await processBox.locator("summary").focus();await page.keyboard.press("Enter");
    await progress.first().waitFor();
    assert.equal(await input.inputValue(),"Do not erase");
    // Simulate a separately acknowledged write, then re-read its durable receipt.
    const save={turnId:"r2",requestId:"save:r1",sourceTurnId:"r1",status:"completed",applied:true,
      resultRevision:4,target,readback:"mismatch",progressEvents:[event(1,"saving")]};
    snapshot.push(save);
    await visibility(false);
    await feed.getByText(/读回内容不同|fields differ/).waitFor();
    assert.equal(await feed.locator("article").count(),1);
    assert.equal(await processBox.evaluate(el=>el.open),true);
    assert.doesNotMatch(await feed.innerText(),/已保存修订|Revision saved|已保存 2|Saved 2/);
    save.readback="matched";
    await visibility(false);
    await feed.getByText(/已保存 2|Saved 2/).waitFor();
    assert.match(await feed.innerText(),/MM-IM/);
    assert.equal((await feed.innerText()).split("material-stock-query").length,2);
    await processBox.locator("summary").click();
    await input.focus();
    await snap("receipt");
    await feed.locator(".work-goal > summary").click();
    await feed.locator(".work-compare > summary").click();
    assert.equal(await feed.locator(".work-compare pre").first().textContent(),"Old title ".repeat(15));
    const answer=[zh?"建议先核对当前业务范围。":"Check the current business scope first.",
      "1. **A**","2. B","|Field|Status|","|---|---|","|A|OK|",
      "[bad](javascript:alert(1)) ![track](https://tracker.invalid/) <script>alert(1)</script>",
      "very long line ".repeat(2200),"END-OF-ANSWER"].join("\n");
    snapshot.push({turnId:"r3",requestId:"r3",target,status:"completed",answer,message:"Explain"});
    await visibility(false);
    const md=feed.locator(".draft-safe-markdown").last();
    await md.locator("table").waitFor();
    assert.ok(await md.locator("table th").first().evaluate(cell=>{
      const table=cell.closest("table");
      return table.rows[0].getBoundingClientRect().width>=table.parentElement.clientWidth-2;
    }));
    assert.equal(await md.locator("ol li").count(),2);
    assert.equal(await md.locator("script,img,a").count(),0);
    assert.doesNotMatch(await md.innerText(),/END-OF-ANSWER/);
    await md.getByRole("button").click();
    assert.match(await md.innerText(),/END-OF-ANSWER/);
    assert.ok(await feed.evaluate(el=>el.scrollWidth<=el.clientWidth+1));
    await feed.evaluate(el=>{el.scrollTop=0;el.dispatchEvent(new Event("scroll"));});
    await page.locator(".work-latest").waitFor();
    await visibility(false);await page.waitForTimeout(100);
    assert.equal(await feed.evaluate(el=>el.scrollTop),0);
    await page.locator(".work-latest").click();
    assert.ok(await feed.evaluate(el=>el.scrollTop>0));
    status=403;await visibility(false);await manual.waitFor();
    const denied=gets.length;
    await advance(10000);
    assert.equal(gets.length,denied);
    assert.deepEqual(other,[]);assert.deepEqual(errors,[]);
    assert.deepEqual(posts,[]);
    await ctx.close();
    console.log("progress",loc,width,"GETs",gets.length,"writes",posts.length);
  }
}
