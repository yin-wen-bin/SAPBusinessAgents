// Runs on the real built management page. Supply either an in-app browser or standard
// Playwright adapter. The sentinel below rejects any server without our mock request log.
import assert from 'node:assert/strict';
import {pathToFileURL} from 'node:url';
import {resolve} from 'node:path';

export async function verifyDetailLayout({page, goto, resize, writes, capture}) {
  const slug='fi-ap-supplier-open-items-key-date', findings=[];
  const history=await writes(); assert.ok(Array.isArray(history),'Offline fixture required');
  const initial=history.length;
  const btn=(s,scope=page)=>scope.getByRole('button',{name:s,exact:true});
  const at=async(lang,id=slug)=>{
    await goto('/'+lang+'/agent-management/?agent='+id);
    await page.getByRole('complementary').waitFor({state:'visible'});
    await page.getByText(lang==='zh'?'更多管理':'More management',{exact:true}).waitFor({state:'visible'});
  };
  for(const lang of ['zh','en']){
    const zh=lang==='zh', create=zh?'创建新版本':'Create new version', manage=zh?'更多管理':'More management';
    await at(lang); await page.getByText(zh?'验收通过':'Acceptance passed',{exact:true}).waitFor({state:'visible'});
    for (const width of [1280,694,642,640,639,550,390]) {
      const height=width===390?844:width===1280?800:678;
      await resize(width,height);
      const geometry=await page.evaluate(()=>{
        const r=s=>document.querySelector(s).getBoundingClientRect(),business=r('.agent-detail-business'),rail=r('.agent-detail-rail');
        return {w:innerWidth, scroll:document.documentElement.scrollWidth, client:document.documentElement.clientWidth,
          side:rail.left>=business.right-1,stack:business.top>=rail.bottom-1,
          actionBottom:r('.agent-detail-actions > button').bottom, height:innerHeight};
      });
      assert.equal(geometry.w,width);
      assert.ok(geometry.scroll<=geometry.client+1,`${lang} ${width}: horizontal overflow`);
      assert.ok(width>=640?geometry.side:geometry.stack,`${lang} ${width}: column order`);
      assert.ok(geometry.actionBottom<=geometry.height,'Primary action must stay in the first viewport of the regular fixture');
      assert.equal(await btn(create).count(),1);
      if(capture && [1280,694,642,550,390].includes(width)) await capture(lang+'-'+width);
      findings.push({lang,width,columns:geometry.side?2:1});
    }
    const dialog=page.getByRole('dialog');
    await btn(create).press('Enter'); await dialog.waitFor({state:'visible'});
    await dialog.getByRole('combobox').selectOption('major');
    await dialog.getByRole('combobox').press('Escape'); await dialog.waitFor({state:'hidden'});
    assert.equal(await page.evaluate(()=>document.activeElement?.textContent?.trim()),create);
    await btn(create).click(); assert.equal(await page.evaluate(()=>document.querySelector('dialog[open] select').value),'patch');
    await btn(zh?'取消':'Cancel',dialog).click();
    await btn(manage).press('Enter'); await dialog.getByText(slug,{exact:true}).waitFor({state:'visible'});
    await dialog.getByText(zh?'调整所属模块':'Change catalog module',{exact:true}).press('Enter');
    assert.equal(await btn(zh?'保存所属模块':'Save module',dialog).isEnabled(),false);
    await dialog.getByRole('combobox').selectOption('FI');
    assert.equal(await btn(zh?'保存所属模块':'Save module',dialog).isEnabled(),true);
    await btn(zh?'关闭':'Close',dialog).press('Escape'); await dialog.waitFor({state:'hidden'});
    assert.equal(await page.evaluate(()=>document.activeElement?.textContent?.trim()),manage);
    await page.getByText(zh?'查看完整说明':'View full description',{exact:true}).press('Enter');
    assert.ok(await page.locator('.agent-detail-full[open] p').isVisible());
  }
  await at('zh','legacy-fixture');
  await page.getByText('历史可运行，正式发布待核对',{exact:true}).waitFor({state:'visible'});
  assert.equal(await btn('创建新版本').isEnabled(),false);
  assert.equal(await page.getByText('验收通过',{exact:true}).count(),0);
  await page.getByText('当前版本未通过验收',{exact:true}).waitFor({state:'visible'});
  assert.match(await page.locator('.agent-detail-verdict').innerText({timeout:2000}),/证据不足/);
  await btn('更多管理').click();
  const dlg=page.getByRole('dialog');
  await dlg.locator('summary').filter({hasText:'永久删除'}).press('Enter');
  const confirm=dlg.getByRole('textbox',{name:'输入完整 Agent ID 确认永久删除'}), del=btn('永久删除',dlg);
  await confirm.fill('legacy'); assert.equal(await del.isEnabled(),false);
  await confirm.fill('legacy-fixture'); assert.equal(await del.isEnabled(),true);
  await confirm.press('Escape'); await btn('更多管理').click();
  await dlg.locator('summary').filter({hasText:'永久删除'}).press('Enter');
  assert.equal(await del.isEnabled(),false); await btn('关闭',dlg).click();
  await at('zh','pending-fixture');
  await page.getByRole('heading',{name:'待启用版本 1.0.0'}).waitFor({state:'visible'});
  assert.equal(await btn('启用此版本').isEnabled(),false);
  assert.match(await page.locator('.agent-detail-verdict').innerText({timeout:2000}),/版本 1.0.0/);
  assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=document.documentElement.clientWidth+1));
  await at('en','unknown-fixture');
  await page.getByRole('heading',{name:'Activation needs verification'}).waitFor({state:'visible'});
  assert.equal(await page.getByRole('heading',{name:'Version activation is running'}).count(),0);
  await goto('/zh/agent-management/');
  const filter=page.locator('.agent-filter-bar select').first();
  await filter.selectOption('MM');
  const rowButton=btn('管理',page.locator('[data-row-key="agent:'+slug+'"]'));
  await rowButton.press('Shift'); // focus the catalog row before recording its scroll position
  const rowPosition=()=>page.evaluate(()=>document.activeElement.getBoundingClientRect().top);
  // The app uses smooth scrolling. Record the settled, focused row, not a frame mid-scroll.
  let top=await rowPosition(), stable=0; const stop=Date.now()+3500;
  while(stable<3 && Date.now()<stop) {
    await new Promise(ok=>setTimeout(ok,50)); const next=await rowPosition();
    stable=Math.abs(top-next)<1 ? stable+1 : 0; top=next;
  }
  await rowButton.press('Enter'); await btn('Agent 目录').press('Enter');
  await page.locator('[data-row-key="agent:'+slug+'"] .agent-list-actions button:focus').waitFor({state:'visible'});
  assert.equal(await page.evaluate(()=>document.querySelector('.agent-filter-bar select').value),'MM');
  assert.equal(await page.evaluate(()=>document.activeElement?.closest('[data-row-key]')?.getAttribute('data-row-key')),'agent:'+slug);
  const returnedTop=await rowPosition();
  assert.ok(Math.abs(returnedTop-top)<=2,`Return to the filtered row: ${top} vs ${returnedTop}`);
  assert.equal((await writes()).length,initial,'Reading, selecting, cancelling and expanding must not write');
  await rowButton.click(); await btn('创建新版本').click();
  await dlg.getByRole('combobox').selectOption('minor');
  await btn('确认创建草稿',dlg).click();
  await page.getByRole('heading',{name:'明确用途',exact:true}).waitFor({state:'visible'});
  await page.getByText('目标版本 0.2.0',{exact:true}).waitFor({state:'visible'});
  const draftId=await page.evaluate(()=>new URL(location.href).searchParams.get('draft'));
  assert.match(draftId,/^preview_draft_\d+$/);
  const requests=(await writes()).slice(initial);
  const createRequest={method:'POST',path:'/fixture/api/agents/'+slug+'/versions/draft',body:{bump:'minor',expectedVersion:'0.1.0',expectedAgentHash:'fixture-only-revision'}};
  // The original draft editor may also persist its current UI step after navigation; this isn't a second draft.
  assert.deepEqual(requests.filter(r=>r.method==='POST'),[createRequest]);
  const remaining=requests.filter(r=>r.method!=='POST');
  assert.ok(remaining.length<=1); for(const r of remaining) assert.deepEqual(r,{method:'PUT',path:'/fixture/api/authoring/agents/'+draftId+'/ui-state',body:{lastStep:'purpose'}});
  return {viewports:findings,draftsCreated:1,destinationUiStateWrites:remaining.length};
}

// Optional CLI equivalent for developers with Playwright installed. Never accepts a live API URL.
if (typeof process !== 'undefined' && process.argv?.[1] && pathToFileURL(resolve(process.argv[1])).href===import.meta.url) {
  const {serveDetailPreview}=await import('../fixtures/agent-detail-preview.mjs');
  const {createRequire}=await import('node:module');
  const {chromium}=createRequire(import.meta.url)(process.env.SAPBA_PLAYWRIGHT_MODULE || 'playwright');
  const server=await serveDetailPreview(process.argv[2]);
  const origin='http://127.0.0.1:'+server.address().port;
  let browser;
  try {
    browser=await chromium.launch({headless:true,channel:process.platform==='win32'?'msedge':undefined});
    const page=await browser.newPage(), errors=[];
    page.on('pageerror',e=>errors.push(e.message));
    console.log(await verifyDetailLayout({page,goto:p=>page.goto(origin+p),resize:(width,height)=>page.setViewportSize({width,height}),
      writes:async()=>(await fetch(origin+'/fixture/requests')).json()}));
    assert.deepEqual(errors,[]);
  } finally {await browser?.close();server.close();}
}
