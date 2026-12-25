// Offline interaction tests. Vite keeps the entire fixture in memory and every URL is intercepted.
import assert from "node:assert/strict";
import { testWorkProgress } from "./work-progress.fixture.mjs";
import {build} from "vite";
import ts from "typescript";
import path from "node:path";
import {mkdir} from "node:fs/promises";
import {createRequire} from "node:module";
const require=createRequire(import.meta.url);
const {chromium}=require(process.env.SAPBA_PLAYWRIGHT_MODULE || "playwright");
const virtual="virtual:work-assistant-test";
const entry=`import React from 'react';import {createRoot} from 'react-dom/client';
import Panel from '${path.resolve("src/components/WorkAssistant.tsx").replaceAll("\\","/")}';
import {openWorkAssistant} from '${path.resolve("src/lib/workAssistant.ts").replaceAll("\\","/")}';
window.shortcut=()=>openWorkAssistant({target:{kind:"agent",id:"agent_A",revision:3},context:{kind:"run",id:"run_example"},prompt:"Find the reason"});
createRoot(document.querySelector('#fixture')).render(React.createElement(Panel,{locale:location.pathname.includes('/en/')?'en':'zh',apiBase:''}));`;
const built=await build({configFile:false,logLevel:"error",
  plugins:[{name:"fixture",resolveId:id=>id===virtual?"\0fixture":null,load:id=>id==="\0fixture"?entry:null,
    transform(code,id){if(id.endsWith(".tsx"))return ts.transpileModule(code,{compilerOptions:{jsx:ts.JsxEmit.ReactJSX,module:ts.ModuleKind.ESNext,target:ts.ScriptTarget.ES2022}}).outputText;}}],
  build:{write:false,rollupOptions:{input:virtual}}});
const js=built.output.find(o=>o.type==="chunk").code,css=built.output.filter(o=>o.fileName.endsWith(".css")).map(o=>o.source).join("\n");
const browser=await chromium.launch({channel:process.env.SAPBA_BROWSER_CHANNEL||"msedge",headless:true});
try{
 await testWorkProgress(browser,js,css);
 for(const [loc,width] of [["zh",724],["en",724],["zh",390],["en",390],["zh",642],["en",1280],["en",550],["en",642],["zh",694],["en",694],["zh",1280]]){
  const ctx=await browser.newContext({viewport:{width,height:720},serviceWorkers:"block",locale:loc});
  const page=await ctx.newPage(),rows=[],posts=[],other=[],errors=[];
  page.setDefaultTimeout(6000);
  page.on("pageerror",e=>errors.push(String(e)));
  let lost=false, savedRevision=3;
  await ctx.route("**/*",async route=>{
    const req=route.request(),url=new URL(req.url()),p=url.pathname;
    assert.equal(url.origin,"http://127.0.0.1:48761");
    if(p==="/assets.js")return route.fulfill({contentType:"text/javascript",body:js});
    if(p==="/assets.css")return route.fulfill({contentType:"text/css",body:css});
    if(/^\/(zh|en)\/(?:settings|agent-management)\/$/.test(p))return route.fulfill({contentType:"text/html",body:`<html style="--header-height:44px"><meta name=viewport content="width=device-width, initial-scale=1"><link rel=stylesheet href=/assets.css><button data-open-work-assistant>Open</button><div class=site-workspace data-site-workspace>${p.includes('agent-management')?'<main data-work-kind="agent" data-work-id="agent_A" data-work-revision="'+savedRevision+'" data-work-step="purpose" data-work-dirty="true"><label data-draft-ref="/manifest/owner">Owner<input value="unsaved business domain"></label><input type=password value="secret-test"></main>':''}</div><div id=fixture></div><script type=module src=/assets.js></script></html>`});
    if(p==="/api/work-assistant/turns" && req.method()==="POST"){
      const body=req.postDataJSON();posts.push(body);
      assert.ok(!("intent" in body));assert.equal(typeof body.requestId,"string");
      const r={turnId:"turn"+posts.length,requestId:body.requestId,status:"completed",message:body.message,target:body.target,answer:"Bound answer",references:[{label:"Platform record",ref:"ev_A"}]};
      if(body.applyTurnId){r.savedIncomplete=body.saveIncomplete;r.applied=true;r.readback="matched";r.sourceTurnId=body.applyTurnId;savedRevision=body.target.revision+1;r.resultRevision=savedRevision;}
      else if(posts.length===1)r.candidate={digest:"a".repeat(64),summary:"isolated candidate",changes:[{path:"/title",before:"A",after:"B"}],validation:{status:"validated_offline",live_run:false}};
      if(body.message==="automatic" || body.message==="draft changed")
        Object.assign(r,{framework:"codex_native",savePolicy:"auto",autoApply:true,editOutcome:"candidate_ready",
          candidate:{digest:"b".repeat(64),summary:"checked candidate",changes:[]},
          coverage:{review:"direct",issues:[],items:[{status:"changed",zh:"业务域",en:"Business domain",path:"/manifest/owner"}]}});
      if(body.message==="id advice")Object.assign(r,{editOutcome:"awaiting_action",pendingCandidate:{digest:"c".repeat(64),changes:[]},
        assistantResponse:"Example assistant claim: changes saved.",answer:"Check identity",
        coverage:{review:"required",issues:["separate_action_required:/manifest/slug"],items:[
          {path:"/manifest/slug",zh:"技术 ID",en:"Technical ID",status:"separate",required:true,suggested:"case-query",current:"auto-id"},
          {path:"/manifest/sapModules",status:"changed",before:["MM"],after:["MM-IM"]}]}});
      if(body.message==="draft changed")await page.locator("main").evaluate(el=>el.dataset.workDirty="true");
      if(body.message==="new target")Object.assign(r,{lastIssue:{tool:"source",error:"unavailable_fixture",unresolved:true},
        firstIssue:{tool:"offline_check",basis:"saved_revision",error:"fixture_failed",validation:{expected:1,actual:0}},
        providerHistory:[{provider:"codex",model:"alpha",fromStep:1,throughStep:2},{provider:"workbuddy",model:"beta",fromStep:3,throughStep:3}]});
      rows.push(r);
      if(lost){lost=false;return route.abort("connectionreset");}
      return route.fulfill({json:r});
    }
    if(p.endsWith("/sources/0"))return route.fulfill({json:{ref:"ev_A",label:"Platform record",text:"Synthetic source receipt"}});
    if(/^\/api\/work-assistant\/sessions\/[^/]+$/.test(p) && req.method()==="GET")return route.fulfill({json:{sessionId:decodeURIComponent(p.split("/").pop()),turns:rows}});
    other.push(p);return route.abort();
  });
  await page.goto(`http://127.0.0.1:48761/${loc}/agent-management/?draft=agent_A`);await page.waitForFunction(()=>typeof window.shortcut==="function");
  // Wait for effects to install listeners without sleeping.
  await page.waitForFunction(()=>!!sessionStorage.getItem("sapba:work-assistant:v1"));
  await page.evaluate(()=>window.shortcut());const dialog=page.getByRole("complementary"),input=dialog.locator("textarea");
  await input.waitFor();assert.equal(await input.inputValue(),"Find the reason");assert.equal(posts.length,0);
  const send=dialog.getByRole("button",{name:loc==="zh"?"发送":"Send",exact:true});
  await send.click();await dialog.getByText("isolated candidate").waitFor();
  assert.equal(posts.length,1);assert.equal(posts[0].context.id,"run_example");assert.equal(posts[0].target.id,"agent_A");
  await dialog.getByText(/依据与出处|Sources/).first().click();await dialog.getByRole("button",{name:"Platform record"}).first().click();
  await dialog.getByText("Synthetic source receipt").waitFor();
  await dialog.getByText(loc==="zh"?"查看差异与验证":"View changes and checks").click();
  await dialog.getByText(loc==="zh"?"离线验证通过":"Validated offline",{exact:true}).waitFor();assert.ok(!(await dialog.innerText()).includes("[object Object]"));
  await page.locator("main").evaluate(el=>el.dataset.workDirty="false");
  const firstRevision=dialog.getByRole("button",{name:loc==="zh"?"保存修订":"Save revision"});await firstRevision.click();
  await dialog.getByText(loc==="zh"?"已保存修订，尚未发布。":"Revision saved, not published.").first().waitFor();
  assert.equal(posts[1].applyTurnId,"turn1");assert.equal(posts[1].expectedCandidateDigest,"a".repeat(64));assert.equal(posts[1].target.id,"agent_A");
  await input.fill("unsent");await page.keyboard.press("Escape");await dialog.waitFor({state:"hidden"});await page.getByRole("button",{name:"Open",exact:true}).click();
  assert.equal(await input.inputValue(),"unsent");
  await page.goto(`http://127.0.0.1:48761/${loc}/settings/`);await dialog.waitFor();assert.equal(await input.inputValue(),"unsent");
  await input.fill("diagnose unchanged A");lost=true;await send.click();
  await dialog.getByText(loc==="zh"?"发送结果未知。仅重新读取原请求，不会重发。":"Submission unconfirmed. Read the original request; it will not be resent.").waitFor();
  await page.reload();await dialog.getByText("diagnose unchanged A",{exact:true}).waitFor();assert.equal(posts.length,3);
  assert.equal(posts[2].target.id,"agent_A");assert.equal(posts[2].target.revision,4);assert.match(posts[2].context.id,/settings/);assert.equal(await input.inputValue(),"");
  await dialog.getByRole("button",{name:loc==="zh"?"改为处理当前页":"Work on this page instead"}).click();await input.fill("new target");await send.click();
  await dialog.getByText("new target",{exact:true}).waitFor();assert.match(posts[3].target.id,/settings/);
  const changed=dialog.locator("article").filter({hasText:"new target"});
  assert.doesNotMatch(await changed.innerText(),/unavailable_fixture|fixture_failed|alpha/);
  await changed.locator(".work-diagnostics > summary").click();
  await changed.getByText("source · unavailable_fixture").waitFor();
  const change=dialog.getByText(loc==="zh"?"模型交接记录":"Model handoffs");await change.focus();await page.keyboard.press("Enter");
  await dialog.getByText("3–3 · workbuddy · beta").waitFor();
  await dialog.getByText(loc==="zh"?/首个失败检查.*原修订/:/First failed check.*Saved revision/).click();
  await dialog.getByText(/fixture_failed/).waitFor();assert.equal(posts.length,4);
  // A reload reads the stored outcomes; it must neither resend nor treat a transport error as overflow.
  for(const [i,code,contextDiagnostic] of [
    [1,"draft_prompt_provider_context_limit",{stage:"provider"}],
    [2,"draft_prompt_capacity_preflight",{stage:"preflight",exact_input_tokens:8000,reserved_output_tokens:256,window_tokens:8192}],
    [3,"draft_prompt_transport_limit",{stage:"transport"}],
  ]) rows.push({turnId:"capacity"+i,requestId:"capacity"+i,message:"capacity fixture "+i,
                status:"failed",target:posts[3].target,error:code,contextDiagnostic});
  await page.reload();await dialog.waitFor();
  const alert=i=>dialog.locator("article").filter({hasText:"capacity fixture "+i}).getByRole("alert");
  await alert(1).waitFor();
  assert.match(await alert(1).innerText(),loc==="zh"?/模型服务明确报告.*超出上下文窗口/:/model service reported.*exceeds its context window/i);
  assert.doesNotMatch(await alert(1).innerText(),/tokens|8192/);
  assert.match(await alert(2).innerText(),loc==="zh"?/未发送.*输入 8000.*预留输出 256.*窗口 8192/s:/not sent.*Input 8000.*reserved output 256.*window 8192/is);
  assert.match(await alert(3).innerText(),loc==="zh"?/超过平台传输大小限制.*不是模型窗口错误/:/transport size limit, not the model context window/i);
  assert.equal(posts.length,4);
  rows.push({turnId:"research",requestId:"research",message:"consultation fixture",target:posts[3].target,
    status:"completed",answer:"Research delivered",references:[
      {label:"SAP documentation",ref:"https://help.sap.com/docs/example",url:"https://help.sap.com/docs/example",readStatus:"opened"}],
    investigationNotes:[{tool:"capability_search",error:"work_capability_kind_required"},
                        {tool:"document_read",error:"official_document_unavailable"}]});
  rows.push({turnId:"guard",requestId:"guard",message:"identical verification",target:posts[3].target,
    status:"failed",error:"work_repeated_step_without_progress",failedAtStage:"validating",
    repeatBlocker:{stage:"validating",tool:"project_test",cause:"work_project_test_failed"},
    lastIssue:{tool:"project_test",error:"work_project_test_failed",unresolved:true}});
  rows.push({turnId:"original", requestId:"original",message:"original checklist fixture",status:"interrupted",
    target:posts[3].target,editOutcome:"verification_incomplete",answer:"All changes saved.",
    error:"work_assistant_rule_timeout",verification:{completed:6,total:8,currentIndex:6,phase:"blocked",itemSeconds:30,remainingSeconds:210}});
  await page.reload();const original=dialog.locator("article").filter({hasText:"original checklist fixture"});
  await original.getByText(/6\/8/).waitFor();
  const research=dialog.locator("article").filter({hasText:"consultation fixture"});
  assert.equal(await research.getByRole("alert").count(),0);
  assert.doesNotMatch(await research.innerText(),/首个失败检查|First failed check|未解决|Unresolved|official_document_unavailable/);
  await research.locator(".work-diagnostics > summary").click();
  await research.getByText(/调查记录|Investigation log/).focus();await page.keyboard.press("Enter");
  await research.getByText(/capability_search/).waitFor();
  await research.getByText(/依据与出处|Sources/).click();
  await research.getByText(/正文未核实|Opened · unverified/).waitFor();
  const guard=dialog.locator("article").filter({hasText:"identical verification"});
  assert.match(await guard.innerText(),loc==="zh"?/连续两次失败/:/failed twice/i);
  assert.match(await guard.innerText(),loc==="zh"?/退出码/:/exit code/i);
  await original.getByText(loc==="zh"?"验证未完成，草稿未修改。":"Verification incomplete. The draft was not changed.").waitFor();
  assert.equal(await original.getByText("All changes saved.").isVisible(),false);
  assert.equal(await original.getByRole("button").count(),0);
  assert.equal(posts.length,4);
  rows.push({turnId:"recover1",requestId:"recover",message:"held checkpoint",status:"interrupted",
    target:posts[3].target,progress:"waiting_for_default",error:"runtime_not_selectable",resumable:true});
  await page.reload();const restart=dialog.getByRole("button",{name:loc==="zh"?"从检查点继续":"Continue from checkpoint"});
  await restart.waitFor();assert.equal(posts.length,4);await restart.focus();
  await Promise.all([page.waitForResponse(r=>r.url().endsWith("/api/work-assistant/turns")),page.keyboard.press("Enter")]);
  await restart.waitFor({state:"hidden"});
  assert.equal(posts.at(-1).resumeTurnId,"recover1");assert.equal(posts.at(-1).applyTurnId,undefined);
  assert.equal(await dialog.evaluate(el=>el.scrollWidth<=el.clientWidth+1),true);assert.deepEqual(other,[]);assert.deepEqual(errors,[]);
  await page.goto(`http://127.0.0.1:48761/${loc}/agent-management/?draft=agent_A`);
  await dialog.getByRole("button",{name:loc==="zh"?"改为处理当前页":"Work on this page instead"}).click();
  await input.fill("purpose");
  await send.click();await dialog.getByText("purpose",{exact:true}).waitFor();
  assert.equal(posts[5].pageContext.step,"purpose");assert.equal(posts[5].pageContext.local,undefined);
  const include=dialog.getByRole("checkbox");await include.focus();await page.keyboard.press("Space");
  await input.fill("compare");await send.click();await dialog.getByText("compare",{exact:true}).waitFor();
  assert.equal(posts[6].pageContext.local["/manifest/owner"],"unsaved business domain");
  assert.ok(!JSON.stringify(posts).includes("secret-test"));assert.equal(await include.isChecked(),false);
  assert.equal(await dialog.evaluate(el=>el.scrollWidth<=el.clientWidth+1),true);
  assert.equal(posts[5].savePolicy,"auto");assert.equal(posts[5].pageGuard,true);
  await page.locator("main").evaluate(el=>el.dataset.workDirty="false");
  await input.fill("draft changed");await send.click();
  await dialog.getByText(loc==="zh"?/已暂停保存/:/Save paused/).first().waitFor({timeout:4000});
  assert.equal(posts.length,8);
  await page.locator("main").evaluate(el=>el.dataset.workDirty="false");
  const ack=page.waitForResponse(r=>r.request().method()==="POST"&&r.request().postDataJSON()?.applyTurnId==="turn9",{timeout:5000});
  await input.fill("automatic");await send.click();await ack;
  assert.equal(posts.length,10);assert.equal(posts[9].requestId,"save:turn9");
  assert.equal(posts[9].expectedCandidateDigest,"b".repeat(64));
  await page.reload();await dialog.getByText("automatic",{exact:true}).waitFor({timeout:5000});
  assert.equal(posts.length,10);assert.deepEqual(other,[]);assert.deepEqual(errors,[]);
  const savedTurn=dialog.locator("article").filter({hasText:"automatic"}).last();
  assert.doesNotMatch(await savedTurn.innerText(),/待保存|awaiting save/);
  assert.match(await savedTurn.innerText(),/已修改|Changed/);
  await input.fill("id advice");await send.click();
  const review=dialog.locator("article").filter({hasText:"id advice"}).last();
  await review.getByText("case-query").first().waitFor({timeout:5000});
  assert.doesNotMatch(await review.innerText(),/Example assistant claim/);
  await review.getByText(loc==="zh"?/助手分析与建议/:/Assistant analysis/).focus();await page.keyboard.press("Enter");
  await review.getByText(/Example assistant claim/).waitFor({timeout:3000});
  await review.locator(".work-goal summary").click();
  assert.ok((await review.innerText()).includes("auto-id"));
  assert.ok(await dialog.evaluate(el=>el.scrollWidth<=el.clientWidth+1));
  await page.locator("main").evaluate(el=>{el.dataset.workRevision="6";el.dataset.workDirty="false"});
  const confirmation=review.getByRole("button",{name:loc==="zh"?/重新核对并保存/:/recheck and save/});
  const saved=page.waitForResponse(r=>r.request().method()==="POST" && r.request().postDataJSON()?.applyTurnId==="turn11",{timeout:5000});
  await confirmation.focus();await page.keyboard.press("Enter");await saved;
  assert.equal(posts[11].target.revision,6);assert.equal(posts[11].expectedCandidateDigest,"c".repeat(64));
  assert.equal(posts[11].pageContext.step,"purpose");assert.deepEqual(errors,[]);
  rows.push({turnId:"no-edit",requestId:"no-edit",message:"unchanged fixture",target:posts[11].target,
    framework:"native",status:"completed",editOutcome:"unchanged",answer:"Advice only",assistantResponse:"Advice only",
    verification:{total:0,completed:0,phase:"finished"},
    coverage:{review:"verified",issues:[],items:[{path:"/manifest/name",status:"retained",reason:"Proposal"}]},
    usage:{calls:1,tools:3,tokens:null,prepareMs:122,admissionMs:250,dispatchMs:717,
      promptBytes:8000,toolSchemaBytes:2021,toolResultBytes:3500,
      toolStats:{prepare:{calls:3,elapsedMs:50,errors:2,bytes:3500,formatErrors:2,verified:1}}}});
  await page.reload();
  const noEdit=dialog.locator("article").filter({hasText:"unchanged fixture"});
  await noEdit.getByText(/未创建新修订|No revision was created/).first().waitFor({timeout:5000});
  await noEdit.getByText("Advice only",{exact:true}).waitFor({timeout:3000});
  assert.match(await noEdit.innerText(),loc==="zh"?/此前修改尝试未通过/:/earlier attempt failed/);
  await noEdit.locator(".work-goal summary").click();
  assert.match(await noEdit.innerText(),loc==="zh"?/建议保留原值/:/Keep current value/);
  assert.doesNotMatch(await noEdit.innerText(),/无需修改|no changes needed|0\/0/i);
  await noEdit.locator(".work-diagnostics > summary").click();
  await noEdit.getByText(loc==="zh"?"执行详情":"Execution details").focus();await page.keyboard.press("Enter");
  await noEdit.getByText(/格式问题 2|Format errors 2/).waitFor({timeout:3000});
  assert.match(await noEdit.innerText(),/Token: (未返回|Not reported)/);
  assert.ok(await noEdit.evaluate(e=>e.scrollWidth<=e.clientWidth+1));
  assert.equal(posts.length,12);assert.deepEqual(errors,[]);
  rows.push({turnId:"partial",requestId:"partial",message:"partial fixture",target:{...posts[11].target,revision:savedRevision},
    status:"completed",canSaveIncomplete:true,editOutcome:"unresolved",remainingIssues:["unmapped_input:plant"],
    pendingCandidate:{digest:"f".repeat(64),changes:[{path:"/title",before:"A",after:"B"}]}});
  await page.reload();
  const savePartial=dialog.getByRole("button",{name:loc==="zh"?"存为待完善草稿":"Save unfinished draft"});
  await savePartial.waitFor({timeout:5000});assert.equal(posts.length,12);
  await page.locator("main").evaluate(el=>el.dataset.workDirty="false");
  lost=true; // The server records the save, but its response never reaches this tab.
  await savePartial.focus();await page.keyboard.press("Enter");
  const lookup=dialog.getByRole("button",{name:loc==="zh"?"核对保存结果":"Check save"});
  await lookup.waitFor();
  await dialog.getByText(/保存结果待核对|Save unconfirmed/).first().waitFor();
  assert.equal(posts.length,13);
  assert.equal(await savePartial.isEnabled(),false);
  await lookup.click();
  await dialog.locator("article").filter({hasText:"partial fixture"}).getByText(loc==="zh"?/^待完善草稿已保存/:/^Unfinished draft saved/).first().waitFor({timeout:5000});
  assert.equal(posts.length,13);assert.equal(posts[12].applyTurnId,"partial");
  assert.equal(posts[12].saveIncomplete,true);assert.equal(posts[12].expectedCandidateDigest,"f".repeat(64));
  assert.deepEqual(errors,[]);
  const main=page.locator("main");
  const targetRevision=revision=>page.waitForFunction(value=>JSON.parse(sessionStorage.getItem("sapba:work-assistant:v1")).target.revision===value,revision,{timeout:5000});
  await targetRevision(savedRevision);
  const changeRevision=async (revision,dirty=false)=>main.evaluate((el,[rev,dirty])=>{
    el.dataset.workDirty=String(dirty);el.dataset.workRevision=String(rev);
  },[revision,dirty]);
  await changeRevision(++savedRevision,true);
  await dialog.getByText(/请先核对并保存|Review and save local/).first().waitFor({timeout:5000});
  await changeRevision(savedRevision);await targetRevision(savedRevision);
  await page.keyboard.press("Escape");await dialog.waitFor({state:"hidden"});await changeRevision(++savedRevision);
  await page.getByRole("button",{name:"Open",exact:true}).click();await targetRevision(savedRevision);
  await input.fill("new revision");await send.click();await dialog.getByText("new revision",{exact:true}).waitFor();
  assert.equal(posts.length,14);assert.equal(posts[13].target.revision,savedRevision);
  assert.deepEqual(posts[13].target,posts[13].context);
  await input.fill("retained instruction");await changeRevision(++savedRevision);
  const useCurrent=dialog.getByRole("button",{name:/核对后处理当前修订|Use current revision/});
  await useCurrent.waitFor({timeout:5000});await send.click();assert.equal(posts.length,14);
  assert.equal(await input.inputValue(),"retained instruction");
  await useCurrent.focus();await page.keyboard.press("Enter");await targetRevision(savedRevision);
  await input.fill("");await changeRevision(savedRevision-1);
  await dialog.getByText(/页面仍是旧修订|Refresh the page to load/).first().waitFor({timeout:5000});
  await targetRevision(savedRevision);await changeRevision(savedRevision);
  const target={kind:"agent",id:"agent_A",revision:savedRevision};
  rows.push({turnId:"conflict",requestId:"conflict",message:"revision conflict",target,status:"failed",
    error:"work_target_revision_changed",revisionConflict:{role:"target",requested:savedRevision,actual:savedRevision+1}},
    {turnId:"format",requestId:"format",message:"format",target,status:"completed",editOutcome:"unresolved",
      lastIssue:{tool:"prepare",error:"work_tool_invalid_arguments",unresolved:true,field:["recommendations"]}},
    {turnId:"plan",requestId:"plan",message:"给当前页面所有字段设置合适的值",target,status:"completed",editOutcome:"unresolved",
      editIssue:"work_edit_candidate_missing",assistantResponse:"Review the English summary.",
      answer:loc==="zh"?"模型未提交可核验的修改，未保存。":"No draft candidate was submitted. Nothing saved."});
  await page.reload();
  const format=dialog.locator("article").filter({has:page.getByText("format",{exact:true})});
  await format.locator(".work-diagnostics > summary").click();
  await format.getByText(/prepare · work_tool_invalid_arguments · recommendations/).waitFor({timeout:5000});
  await dialog.getByText(/模型未提交|No draft candidate/).waitFor({timeout:5000});
  await dialog.getByText(/修订已变化，请刷新|Revision changed. Refresh/).first().waitFor({timeout:5000});
  const again=dialog.getByRole("button",{name:/重新处理|Review original request/}).last();
  assert.ok(await again.isDisabled(),"unsaved local input must be protected");
  await changeRevision(savedRevision);
  await again.scrollIntoViewIfNeeded();
  if(process.env.WA_SCREENSHOTS){
    await mkdir(process.env.WA_SCREENSHOTS,{recursive:true});
    await page.screenshot({path:path.join(process.env.WA_SCREENSHOTS,loc+"-"+width+".png")});
  }
  await again.click();assert.equal(await input.inputValue(),"给当前页面所有字段设置合适的值");
  assert.equal(posts.length,14);assert.deepEqual(errors,[]);
  // A delayed receipt must not silently move an unsent instruction to a newer revision.
  rows.push({turnId:"late",requestId:"late",target,status:"completed",applied:true,
    readback:"matched",resultRevision:savedRevision+1,message:"delayed receipt"});
  await page.keyboard.press("Escape");await dialog.waitFor({state:"hidden"});await changeRevision(++savedRevision);
  await page.getByRole("button",{name:"Open",exact:true}).click();
  await dialog.getByText("delayed receipt",{exact:true}).waitFor();
  await targetRevision(savedRevision-1);await useCurrent.waitFor();
  assert.equal(await input.inputValue(),"给当前页面所有字段设置合适的值");
  await input.fill("");await targetRevision(savedRevision);
  // Identical IDs in different workspaces stay separate until explicitly switched.
  await main.evaluate(el=>{el.dataset.workKind="workflow";el.dataset.workStep="design";el.dataset.workRevision="3";});
  await dialog.getByRole("button",{name:loc==="zh"?"改为处理当前页":"Work on this page instead"}).click();
  await targetRevision(3);await changeRevision(4,true);
  await dialog.getByText(/请先核对并保存页面|Review and save local edits/).first().waitFor({timeout:5000});
  await targetRevision(3);await changeRevision(4);await targetRevision(4);
  await input.fill("new workflow edit");await send.click();await dialog.getByText("new workflow edit",{exact:true}).waitFor();
  assert.deepEqual(posts.at(-1).target,{kind:"workflow",id:"agent_A",revision:4});
  assert.deepEqual(posts.at(-1).target,posts.at(-1).context);
  assert.equal(posts.length,15);assert.deepEqual(errors,[]);
  assert.ok(await dialog.evaluate(el=>el.scrollWidth<=el.clientWidth+1));
  const session=()=>page.evaluate(()=>JSON.parse(sessionStorage.getItem("sapba:work-assistant:v1")).sessionId);
  const old=await session();
  await dialog.locator(".work-history > summary").click();
  await dialog.getByRole("button",{name:loc==="zh"?"新对话":"New chat"}).click();
  assert.notEqual(await session(),old);
  await dialog.locator(".work-history > summary").click();
  await dialog.locator(".work-history nav button").nth(1).click();
  assert.equal(await session(),old);assert.equal(posts.length,15);
  await ctx.close();console.log(loc,width,"pass",posts.length,"explicit submissions");
 }
}finally{await browser.close();}
