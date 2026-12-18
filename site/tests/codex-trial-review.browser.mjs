// Real React component and Chromium; only in-memory draft/SDK callbacks, no platform API.
import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
import { createServer } from 'node:http';
import { mkdir } from 'node:fs/promises';
import { join } from 'node:path';
import { build } from 'esbuild';
const {chromium} = createRequire(import.meta.url)(process.env.SAPBA_PLAYWRIGHT_MODULE || 'playwright');
const bundle = await build({entryPoints:['tests/fixtures/codex-trial-review.tsx'], bundle:true, write:false,
  jsx:'automatic', outdir:'virtual', logLevel:'silent'});
const resource = ext => bundle.outputFiles.find(f=>f.path.endsWith(ext)).contents;
const server = createServer((req,res)=>{
  if (req.method!=='GET') {res.writeHead(405);res.end();return;}
  const route=new URL(req.url,'http://localhost').pathname;
  res.setHeader('Content-Security-Policy', "default-src 'self'; connect-src 'none'; object-src 'none'");
  res.setHeader('Content-Type',route==='/app.js'?'text/javascript':route==='/app.css'?'text/css':'text/html; charset=utf-8');
  res.end(route==='/app.js'?resource('.js'):route==='/app.css'?resource('.css'):'<!doctype html><meta charset=utf-8><meta name=viewport content="width=device-width"><link rel=stylesheet href=/app.css><main class="agent-management agent-draft-workspace"></main><script src=/app.js></script>');
});
await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));
let browser;
try {
  const url='http://127.0.0.1:'+server.address().port;
  browser=await chromium.launch({headless:true,channel:process.platform==='win32'?'msedge':undefined});
  // Optional, reproducible before/after captures of the same offline component and saved result.
  const screenshots = process.env.SAPBA_REVIEW_SCREENSHOTS;
  if (screenshots) {
    await mkdir(screenshots,{recursive:true});
    for (const width of [390,1280]) {
      const page = await browser.newPage({viewport:{width,height:820}});
      await page.goto(url+'/?zh&sample=business');
      await page.getByRole('textbox').waitFor();
      await page.screenshot({path:join(screenshots,'review-zh-'+width+'.png'),fullPage:true});
      await page.goto(url+'/?zh&sample=legacy-action');
      await page.getByRole('textbox').waitFor();
      await page.screenshot({path:join(screenshots,'review-legacy-zh-'+width+'.png'),fullPage:true});
      await page.close();
    }
  }
  for (const lang of ['zh','en']) for(const width of [390,550,642,1280]){
    const page=await browser.newPage({viewport:{width,height:820}}), external=[], errors=[];
    page.on('pageerror',e=>errors.push(e.message));
    await page.route('**/*',r=>{ if(new URL(r.request().url()).origin!==url){external.push(r.request().url());return r.abort();}return r.continue(); });
    const text=(zh,en)=>lang==='zh'?zh:en, btn=(zh,en)=>page.getByRole('button',{name:text(zh,en),exact:true});
    const provider=(width===390 || width===642)?'workbuddy':'codex';
    await page.goto(url+'/?'+lang+'&provider='+provider);
    const start=btn('开始审阅','Start review');await start.waitFor();
    assert.doesNotMatch(await page.locator('main').innerText(),/Codex|WorkBuddy|WRONG-DRAFT-MODEL/i);
    assert.equal(await page.evaluate(()=>window.reviewFixture.writes.length),0);
    await btn('查看运行结果','View trial result').click();assert(await page.evaluate(()=>window.reviewFixture.viewed));
    await page.evaluate(()=>window.reviewFixture.loseOnce=true);
    await start.focus();await page.keyboard.press('Enter');
    await btn('读取状态','Check status').click(); // GET only: original POST reached the server
    const answer=page.getByRole('textbox',{name:text('回复审阅意见','Reply to review')});await answer.fill('Only the scoped company.');
    await page.getByText(provider==='workbuddy'?/WorkBuddy · synthetic-glm/:/Codex · synthetic-gpt/).waitFor();
    await btn('发送答复','Send reply').click();
    await page.getByText(text('查看差异','View difference'),{exact:true}).click();
    assert((await page.locator('pre').textContent()).includes('A → B') || (await page.locator('pre').textContent()).includes('"A" → "B"'));
    assert(await page.getByText(/1710/).isVisible());
    assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1));
    const apply=btn('应用修改并试运行','Apply changes and run trial');
    await apply.evaluate(el=>{el.click();el.click();});
    await page.getByText(text('试运行审阅通过。','Trial review passed.'),{exact:false}).waitFor();
    const actions=await page.evaluate(()=>window.reviewFixture.writes);
    assert.deepEqual(actions.map(x=>x.reviewAction),['start','answer','apply']);
    assert.equal(new Set(actions.map(x=>x.requestId)).size,3);
    assert(actions.every(x=>x.intent==='review_trial' && x.runId==='saved-trial-A'));
    assert.deepEqual(external,[]);assert.deepEqual(errors,[]);await page.close();
    console.log(lang,width,'PASS');
  }
  const tab=await browser.newPage();
  await tab.goto(url+'/?en');
  const start=tab.getByRole('button',{name:'Start review',exact:true});
  await start.waitFor();await tab.evaluate(()=>window.reviewFixture.dropBefore=true);
  await start.click();await tab.getByRole('button',{name:'Check status'}).waitFor();
  const original=await tab.evaluate(()=>window.reviewFixture.writes[0]);
  await tab.reload();await tab.getByRole('button',{name:'Check status'}).click();
  assert.deepEqual(await tab.evaluate(()=>window.reviewFixture.writes),[]);
  await start.click();await tab.getByRole('textbox',{name:'Reply to review'}).waitFor();
  assert.deepEqual(await tab.evaluate(()=>window.reviewFixture.writes),[original]);
  await tab.close();console.log('reload and exact request recovery PASS');
  for (const lang of ['en','zh']) {
    const page = await browser.newPage();
    await page.goto(url+'/?'+lang+'&provider=workbuddy&history');
    await page.getByRole('textbox').waitFor();
    // Older turns remain mounted behind native details. Inspect their recorded attribution without changing state.
    const history = await page.locator('.draft-conversation-history').textContent();
    assert.match(history, /WorkBuddy · synthetic-glm/);
    assert.match(history, lang === 'zh' ? /审阅 Runtime: 未记录/ : /Review runtime: Not recorded/);
    const headings=await page.locator('.draft-conversation-history .review-narrative dt').allTextContents();
    assert.deepEqual(headings, lang === 'zh' ? ['结论','依据','待确认','下一步'] : ['Conclusion','Evidence','To confirm','Next step']);
    assert.doesNotMatch(await page.locator('main').textContent(), /WRONG-DRAFT-MODEL|Codex/);
    assert.equal(await page.evaluate(()=>window.reviewFixture.writes.length),0);
    await page.close();
  }
  console.log('bound reviewer and unrecorded history PASS');
  for (const lang of ['zh','en']) {
    const zh = lang === 'zh';
    const page = await browser.newPage({viewport:{width:390,height:820}}), errors=[], external=[];
    page.on('pageerror',e=>errors.push(e.message));
    await page.route('**/*',r=>{
      if (new URL(r.request().url()).origin!==url){external.push(r.request().url());return r.abort();}
      return r.continue();
    });
    const view = page.locator('.codex-trial-review');
    const openSample = async sample => {
      await page.goto(url+'/?'+lang+'&sample='+sample);
      await view.getByRole('textbox').waitFor();
      assert.deepEqual(await page.evaluate(()=>window.reviewFixture.writes),[]);
    };
    const labels = zh ? ['结论','依据','待确认','下一步'] : ['Conclusion','Evidence','To confirm','Next step'];
    await openSample('business');
    const titles = view.locator('.review-narrative dt');
    assert.deepEqual(await titles.allInnerTexts(),labels,'semantic headings retain order and locale');
    const content = await view.innerText();
    for (const fragment of (zh ? ['两笔收货已匹配','结果列出了两笔','另一页收货记录','补齐收货记录']
      : ['Two goods receipts matched','This result lists the two','Another page of receipts','Read the remaining receipts'])) {
      assert(content.includes(fragment),fragment);
    }
    assert(!content.includes(zh?'Two goods receipts':'两笔收货'), 'use the active summary language');
    assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1));

    await openSample('partial');
    assert.deepEqual(await titles.allInnerTexts(),[labels[0],labels[3]],'do not invent missing summary sections');
    await openSample('long-reference');
    for (const width of [390,550,642,1280]) {
      await page.setViewportSize({width,height:820});
      const dims=await page.evaluate(()=>[document.documentElement.scrollWidth,innerWidth]);
      assert(dims[0]<=dims[1]+1,`${lang} ${width}: long review caused horizontal scrolling (${dims})`);
    }
    await page.setViewportSize({width:390,height:820});
    await openSample('literal');
    assert((await view.innerText()).includes('<strong data-fixture-marker>PLAIN TEXT</strong>'));
    assert.equal(await view.locator('[data-fixture-marker]').count(),0,'render summary as plain text');
    await openSample('overclaim');
    const verdictText=await view.innerText();
    assert.match(await view.getByRole('status').innerText(),zh?/依据不足，暂不能通过审阅/:/More evidence is needed before the review can pass/);
    assert.match(verdictText,zh?/读取不完整|未读完|未完整|没有读完/:/incomplete|not complete|not fully read|not all.*read/i);
    assert.doesNotMatch(verdictText,zh?/试运行审阅通过。|可前往发布/:/Trial review passed\.|Continue to publication/i);
    assert.equal(await view.getByRole('button',{name:/发布|publish|apply changes|应用修改/i}).count(),0);

    await openSample('legacy-action');
    const nextAction=zh?'请补充历史分类记录。':'Please provide the historical classification records.';
    assert.deepEqual(await titles.allInnerTexts(),[labels[3]],'only the explicitly stated old action is surfaced');
    assert((await view.innerText()).includes(nextAction));
    assert(!(await view.innerText()).includes(zh?'原始说明结束。':'End of the original review.'));
    await openSample('legacy');
    const originalEnd=zh?'原始说明结束。':'End of the original review.';
    const legacyText=await view.innerText();
    assert(!legacyText.includes(originalEnd),'old long summary is collapsed initially');
    assert.doesNotMatch(legacyText,/historical_classification_proof_missing|invoice_definition_requires_review/);
    for (const title of (zh?['历史项目的分类依据','哪些项目算作发票','公司代码','供应商','过账截止日']
      :['How historical items were classified','Which items count as invoices','Company code','Supplier','Posting date through'])) assert(legacyText.includes(title),title);
    for (const value of ['0000009001','1710','2025-12-31']) assert(legacyText.includes(value),value);
    const disclosure=pattern=>view.locator('summary').filter({hasText:pattern});
    const raw=disclosure(zh?/审阅原文/:/original.*review|review.*original/i);
    await raw.focus(); await page.keyboard.press('Enter');
    assert((await view.innerText()).includes(originalEnd),'read full legacy text with keyboard');
    assert.equal((await view.locator('.review-legacy details[open] p').allTextContents()).join('\n\n'),
      await page.evaluate(()=>window.reviewFixture.originalSummary),'the entire saved legacy narrative is available verbatim');
    await page.keyboard.press('Space'); assert(!(await view.innerText()).includes(originalEnd));
    const technical=disclosure(zh?/技术详情/:/technical details/i);
    await technical.focus(); await page.keyboard.press('Enter');
    assert.match(await view.innerText(),/historical_classification_proof_missing/);
    assert.match(await view.innerText(),/invoice_definition_requires_review/);
    assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1));
    assert.deepEqual(await page.evaluate(()=>window.reviewFixture.writes),[]);
    const exclude = disclosure(zh?/有数据不再需要/:/No longer need a data item/i);
    await exclude.focus(); await page.keyboard.press('Enter');
    const select = view.getByRole('combobox');
    await select.selectOption({label:zh?'哪些项目算作发票':'Which items count as invoices'});
    await view.getByRole('button',{name:zh?'这项数据不再需要':'This data is no longer needed',exact:true}).click();
    await page.waitForFunction(()=>window.reviewFixture.writes.length===1);
    const [request] = await page.evaluate(()=>window.reviewFixture.writes);
    assert.equal(request.reviewAction,'exclude'); assert.equal(request.reviewGap,'invoice_definition_requires_review');
    assert.equal(request.runId,'saved-trial-A'); assert.equal(request.locale,lang);
    assert.deepEqual(errors,[]); assert.deepEqual(external,[]);
    await page.close(); console.log(lang,'structured, partial, literal and historical review; saved blockers and keyboard PASS');
  }
  for (const lang of ['en','zh']) {
    const page = await browser.newPage({viewport:{width:390,height:820}});
    for (const [code,en,zh] of [
      ['draft_prompt_capacity_preflight','was not sent','该请求未发送'],
      ['draft_prompt_provider_context_limit','model service reported','模型服务明确报告'],
      ['draft_prompt_transport_limit','transport size limit','传输大小限制'],
      ['draft_prompt_workspace_limit','platform file size limit','平台大小限制'],
      ['agent_authoring_context_too_large','former character limit','当时的平台字符数预检'],
      ['trial_review_context_too_large','former character limit','当时的平台字符数预检'],
    ]) {
      await page.goto(url+'/?'+lang+'&capacity='+code); const alerts=page.getByRole('alert');
      await alerts.nth(1).waitFor();
      assert.equal(await alerts.count(),2);
      for (const msg of await alerts.allTextContents()) {
        assert(msg.includes(lang==='zh'?zh:en)); assert(!msg.includes('PRIVATE_RAW'));
        if (!code.endsWith('too_large')) assert(msg.includes('9,081'));
      }
      assert((await alerts.nth(1).textContent()).includes(lang==='zh'?'未产生通过结论':'did not grant a pass'));
      assert.deepEqual(await page.evaluate(()=>window.reviewFixture.writes),[]);
      assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1));
    }
    await page.close(); console.log(lang, 'draft and review context diagnostics PASS');
  }
} finally { await browser?.close(); await new Promise(resolve=>server.close(resolve)); }
