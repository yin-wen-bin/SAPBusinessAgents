// The rendered production page with synthetic APIs. No network reaches an SDK or SAP.
import assert from 'node:assert/strict';
import {readFile, mkdir, writeFile} from 'node:fs/promises';
import {createRequire} from 'node:module';
import path from 'node:path';
const {chromium}=createRequire(import.meta.url)(process.env.SAPBA_PLAYWRIGHT_MODULE || 'playwright');
const dist=path.resolve(process.env.SAPBA_BROWSER_DIST || 'dist');
const out=process.env.SAPBA_BROWSER_REPORT; assert.ok(out); await mkdir(out,{recursive:true});
async function checkSummaryColumns(page) {
 const rows=await page.locator('[data-runtime-list] .environment-summary:visible').evaluateAll(headers=>headers.map(header=>{
  const bounds=node=>{const {left,width}=node.getBoundingClientRect();return {left,width};};
  const columns=['identity','choice','model','meta','actions'].map(key=>bounds(header.querySelector('.environment-'+key)));
  const controls=[...header.querySelectorAll('.environment-default,[data-select-runtime]')].filter(node=>node.getClientRects().length);
  const refresh=header.querySelector('[data-reread]').getBoundingClientRect();
  const maintenance=header.parentElement.querySelector('.settings-maintenance > summary').getBoundingClientRect();
  const overlap=refresh.width>0 && maintenance.width>0 && refresh.bottom>maintenance.top && refresh.right>maintenance.left;
  return {columns,controls:controls.map(bounds),overflow:header.scrollWidth>header.clientWidth,overlap};
 }));
 assert.ok(rows.length>=2);
 for (const {columns,controls,overflow,overlap} of rows) {
  assert.deepEqual(columns,rows[0].columns,'each runtime uses the same column positions and widths');
  assert.ok(columns[1].left>=columns[0].left+columns[0].width,'default column follows the SDK name');
  assert.ok(controls.length<=1,'the current default never also offers Set default');
  for(const control of controls) assert.deepEqual(control,columns[1],'badge and button fill the same column');
  assert.equal(overflow,false);
  assert.equal(overlap,false,'refresh and maintenance hit areas must not intersect');
 }
 return rows[0].columns;
}
const browser=await chromium.launch({headless:true,channel:process.platform==='win32'?'msedge':undefined});
const results=[];
try {
for (const locale of ['zh','en']) for (const width of [1440,1024,690,550,390]) {
 const context=await browser.newContext({viewport:{width,height:1024}}), page=await context.newPage();
 const errors=[]; page.on('pageerror',e=>errors.push(e.message));
 await page.addInitScript(()=>{
  const auth={status:'authenticated',authenticated:true,identity:'demo***',method:'browser',source:'official_cli',revision:1,capabilities:{check:true,login:true,logout:true,switch_account:true},blockers:[]};
  const base={provider_implemented:true,platform_supported:true,installed:true,current_version:'synthetic',cli_version:'synthetic',enabled:true,selectable:true,can_enable:true,authenticated:true,authentication:auth,model_discovery_supported:true,model_check_supported:true,check_status:'checked',capabilities:[],blockers:[],update_enabled:false,status_refresh:{status:'ready',stale:false,checked_at:'2026-10-20T00:00:00Z'}};
  const model=(id,selected=true)=>({model_id:id,display_name:id,selected,selectable:selected,check_status:selected?'compatible':'not_checked',compatibility_applicability:{status:selected?'reusable':'recovery_pending'},supported_reasoning_efforts:['low','high'],saved_reasoning_effort:'high',default_reasoning_effort:'low',input_modalities:['text']});
  window.fixture={reads:[],writes:[],count:Number(sessionStorage.getItem('fixture-count')||2),revision:1,default:JSON.parse(sessionStorage.getItem('fixture-default')||'"workbuddy"'),delayModels:false,pending:null,operation:null,failLists:false};
  window.fetch=async(url,options={})=>{
   const f=window.fixture, method=options.method||'GET';
   if (method!=='GET') {
    f.writes.push({url,method,body:options.body,headers:options.headers});
    if (f.inline && method==='PUT' && new URL(url).pathname.endsWith('/sdk-runtimes/default')) {
      f.default=JSON.parse(options.body).provider_id;
      return {ok:true,json:async()=>({default_provider_id:f.default})};
    }
    if (f.inline && method==='PUT' && new URL(url).pathname.endsWith('/workbuddy/default-model') && !f.rejectSave) {
      f.saved=JSON.parse(options.body).model_id; f.revision++;
      return {ok:true,json:async()=>({})};
    }
    if(f.maintenance && String(url).includes('/codex/check')) {
     f.latest='1.1.0';return {ok:true,json:async()=>({item:{current_version:f.installed||'1.0.0',latest_version:f.latest,update_enabled:true,update_available:true,version_check:{status:'checked',checked_at:'2026-10-23T00:00:00Z'}}})};
    }
    if(f.maintenance && new URL(url).pathname.endsWith('/codex/update')) {
     if(f.updateUnknown)throw new Error('Synthetic response loss');
     if(f.deferUpdate) {
      f.remoteUpdate={operation_id:'synthetic_update',request_id:new URL(url).searchParams.get('requestId'),status:'running',phase:'downloading',target_version:'1.1.0',started_at:new Date().toISOString(),updated_at:new Date().toISOString(),filename:'openai_codex_cli_bin-1.1.0-py3-none-win_amd64.whl',downloaded_bytes:80000000,total_bytes:154000000,cleanup_complete:false};
      await new Promise(resolve=>{f.releaseUpdate=resolve;});
     }
     f.installed='1.1.0';return {ok:true,json:async()=>({item:{current_version:f.installed,latest_version:f.latest,update_enabled:true,update_available:false,version_check:{status:'checked',checked_at:'2026-10-23T00:00:00Z'}},restart_required:true})};
    }
    return {ok:false,status:409,json:async()=>({detail:{message:'Synthetic rejection'}})};
   }
   f.reads.push(String(url)); let data;
   if (String(url).endsWith('/free-query-history')) data={retention_days:30};
   else if (new URL(url).pathname.endsWith('/models')) {
     const models = new URL(url).pathname.endsWith('/codex/models') ? [{...model('gpt-6.1-sol'),reasoning_effort:'high',default_reasoning_effort:'high',saved_reasoning_effort:null,reasoning_effort_source:'sdk_default'}] :
       [model('deepseek-v4.1-flash',!f.saved),model('another-model',false),
        {...model('ready-model'),selected:f.saved==='ready-model'}];
     data={catalog_status:'ready',model_catalog_complete:true,items:models};
     if (f.delayModels) await new Promise(resolve=>{f.pending=resolve;});
   }
   else {
    if(f.failLists) throw new Error('Synthetic offline');
    const codex={...base,provider_id:'codex',sdk_id:'codex',update_enabled:true,name:{zh:'Codex',en:'Codex'},default_model_id:'gpt-6.1-sol',selected:f.default==='codex',...(f.maintenance?{current_version:f.installed||'1.0.0',latest_version:f.latest,update_enabled:true,update_available:!!f.latest&&!f.installed,version_check:{status:f.latest?'checked':'not_checked',checked_at:f.latest?'2026-10-23T00:00:00Z':null},update_status:f.remoteUpdate}:{})};
    const wb={...base,provider_id:'workbuddy',sdk_id:'workbuddy',name:{zh:'WorkBuddy',en:'WorkBuddy'},default_model_id:f.saved||'deepseek-v4.1-flash',selected:f.default==='workbuddy',runtime_configuration_revision:f.revision,authentication:{...auth,operation:f.operation},service_site:'china',service_site_revision:1,service_site_digest:'a'.repeat(64),service_site_switch_allowed:false};
    const items=[codex,wb];
    for(let n=2;n<f.count;n++)items.push({...base,provider_id:'provider-'+n,sdk_id:'provider-'+n,name:{zh:'Provider '+n,en:'Provider '+n},enabled:n!==2,selectable:n!==2,default_model_id:'model-'+n,runtime_configuration_revision:f.revision});
    items.push({...base,provider_id:'reserved',sdk_id:'reserved',name:{zh:'预留 SDK',en:'Reserved SDK'},provider_implemented:false,enabled:false,can_enable:false,selectable:false,blockers:['provider_not_implemented']});
    if(f.unknown){delete items[1].provider_implemented;delete items[1].platform_supported;items[1].enabled=null;}
    const selected=new URL(url).searchParams.get('provider_id');data={items:selected?items.filter(item=>item.provider_id===selected):items,default_provider_id:f.default};
   }
   return {ok:true,json:async()=>data};
  };
 });
 await page.route('**/*',async route=>{
   const url=new URL(route.request().url()); if(url.origin!=='http://127.0.0.1:4339')return route.abort();
   const clean=url.pathname.replace(/^\/SAPBusinessAgents\//,'/');
   const pathname=clean==='/'?`/${locale}/settings/index.html`:clean.endsWith('/')?clean+'index.html':clean;
   const file=path.resolve(dist,pathname.replace(/^\//,'')); if(!file.startsWith(dist+path.sep))return route.abort();
   try{return route.fulfill({body:await readFile(file),contentType:file.endsWith('.html')?'text/html':file.endsWith('.css')?'text/css':file.endsWith('.js')?'text/javascript':'application/octet-stream'});}catch{return route.abort();}
 });
 await page.goto(`http://127.0.0.1:4339/${locale}/settings/`);
 const card=page.locator('[data-provider-panel="workbuddy"]');
 await card.locator('.sdk-model-section .sdk-model-picker select').waitFor();
 await page.locator('[data-runtime-tab="workbuddy"][aria-expanded="true"]').waitFor();
 assert.equal(await page.locator('[data-provider-panel]:visible').count(),1);
 assert.deepEqual(await page.locator('.settings-navigation a').evaluateAll(links=>links.map(link=>link.dataset.settingsSection)),
   ['runtime','mail','history']);
 assert.equal(await page.locator('[data-default-summary]').count(),0);
 assert.match(await page.locator('[data-environment="workbuddy"] .environment-default').innerText(),/系统默认|System default/);
 assert.equal(await page.evaluate(()=>window.fixture.reads.filter(url=>url.endsWith('/models')).length),1);
 await card.locator('.sdk-model-section .sdk-model-picker select').selectOption('another-model');
 assert.match(await card.locator('.sdk-model-row').innerText(),locale==='zh'?/历史结果待承接/:/Historical result awaits/);
 assert.equal(await card.getByRole('button',{name:locale==='zh'?'检查兼容性':'Check compatibility',exact:true}).isDisabled(),true);
 assert.equal(await page.evaluate(()=>window.fixture.writes.length),0);
 await page.screenshot({path:path.join(out,`${locale}-${width}-pending-review.png`),fullPage:true});
 assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth>innerWidth),false);
 await card.locator('.sdk-model-section .sdk-model-picker select').selectOption('deepseek-v4.1-flash');
 await page.screenshot({path:path.join(out,`${locale}-${width}.png`),fullPage:true});
 assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth>innerWidth),false);
 const choose=async provider=>{
    const row=page.locator(`[data-environment="${provider}"]`);
    const toggle=row.locator('[data-runtime-tab]');
    if(await toggle.getAttribute('aria-expanded')==='true') await row.locator('[data-reread]').click();
    else await toggle.click();
  };
 const input=card.locator('.sdk-model-section .sdk-model-picker select');
 await input.selectOption('another-model');
 assert.equal(await input.locator('option[value="__custom__"]').count(),0);
 assert.equal(await card.locator('.sdk-model-section input').count(),0);
 await choose('codex'); await page.locator('[data-provider-panel="codex"] .sdk-model-picker select').waitFor();
 await choose('workbuddy'); assert.equal(await input.inputValue(),'another-model');
 await page.locator('.settings-other > summary').click(); await choose('reserved');
 const reserved=page.locator('[data-provider-panel="reserved"]');
 assert.equal(await reserved.locator('.settings-overview').isVisible(),false);
 assert.equal(await reserved.locator('.settings-unavailable').isVisible(),true);
 assert.equal(await page.evaluate(()=>window.fixture.reads.some(url=>url.endsWith('/reserved/models'))),false);
 await choose('workbuddy');
 await input.focus(); await choose('workbuddy');
 assert.equal(await input.inputValue(),'another-model');
 await page.locator('[data-settings-section="history"]').click();
 await page.locator('[data-settings-pane="history"]').waitFor();
 const reads=await page.evaluate(()=>window.fixture.reads.filter(url=>url.endsWith('/models')).length);
 await page.locator('[data-settings-section="runtime"]').click(); assert.equal(await input.inputValue(),'another-model');
 assert.ok(await page.evaluate(()=>window.fixture.reads.filter(url=>url.endsWith('/models')).length)>=reads);
 await page.goBack(); await page.locator('[data-settings-pane="history"]').waitFor();
 await page.goForward(); await card.waitFor();
 assert.match(await page.locator('[data-language-link]').getAttribute('href'),/provider=workbuddy/);
 await page.evaluate(()=>{sessionStorage.setItem('fixture-count','6');});await page.reload();await choose('workbuddy');await input.selectOption('another-model');
 await page.waitForFunction(()=>document.querySelectorAll('[data-runtime-list] [data-runtime-tab]').length===6);
 assert.equal(await page.locator('[data-environment="provider-2"] .environment-choice [data-select-runtime]').count(),0);
 await checkSummaryColumns(page);
 await choose('provider-5');
 await page.locator('[data-provider-panel="provider-5"]').waitFor();
 await choose('workbuddy');
 await page.evaluate(()=>{window.fixture.revision=2;}); await choose('workbuddy');
 await card.locator('.settings-binding-warning').waitFor(); assert.equal(await input.inputValue(),'another-model'); assert.equal(await input.isDisabled(),true);
 await choose('workbuddy'); assert.equal(await card.locator('.settings-binding-warning button').isEnabled(),true);
 if(locale==='zh' && width===1440){
  // Dirty-view recovery remains explicit, only GET after confirmation.
  page.once('dialog',dialog=>dialog.accept()); await card.locator('.settings-binding-warning button').click();
  await page.waitForFunction(()=>!document.querySelector('.settings-binding-warning'));
  await page.locator('[data-runtime-tab="codex"]').focus(); await page.keyboard.press('End');
  assert.equal(await page.locator('[data-runtime-tab="provider-5"]').evaluate(el=>el===document.activeElement),true);
  await page.keyboard.press('Home'); assert.equal(await page.locator('[data-runtime-tab="workbuddy"]').evaluate(el=>el===document.activeElement),true);
  await page.evaluate(()=>{sessionStorage.setItem('fixture-count','4');sessionStorage.setItem('fixture-default','null');}); await page.reload();await choose('codex');
  await page.waitForFunction(()=>document.querySelectorAll('[data-runtime-list] [data-runtime-tab]').length===4);
  assert.equal(await page.locator('[data-no-default]').isVisible(),true);
  await page.evaluate(()=>{window.fixture.unknown=true;}); await choose('workbuddy');
  await page.waitForFunction(()=>document.querySelector('[data-environment="workbuddy"] .environment-identity')?.textContent.includes('待核对'));
  await choose('workbuddy'); await card.locator('button').filter({hasText:'启用 Runtime'}).waitFor();
  assert.equal(await card.getByRole('button',{name:'启用 Runtime',exact:true}).isDisabled(),true);
  // An authentication workflow can be followed from another SDK without cancellation.
  await page.evaluate(()=>{window.fixture.operation={operation_id:'synthetic_auth',status:'cleanup_pending'};});
  await choose('workbuddy'); await choose('codex');
  await page.waitForFunction(()=>document.querySelector('[data-environment="workbuddy"] .environment-identity')?.textContent.includes('操作进行中'));
  await page.evaluate(()=>{window.fixture.failLists=true;}); await choose('codex');
  await page.waitForFunction(()=>document.querySelector('[data-provider-panel="codex"] .sdk-display-read-note')?.textContent.includes('读取失败'));
  assert.equal(await page.locator('[data-provider-panel="codex"]').isVisible(),true);
  await page.evaluate(()=>{window.fixture.failLists=false;window.fixture.operation=null;window.fixture.unknown=false;}); await choose('workbuddy');
 }
 assert.deepEqual(await page.evaluate(()=>window.fixture.writes),[]);
 if(locale==='zh' && width===1440) {
  // Explicit user action against a synthetic rejecting API only. Navigation above is write-free.
  await page.reload();
  await page.locator('[data-runtime-tab="workbuddy"]').waitFor(); await choose('workbuddy');
  const check=card.locator('.sdk-model-section').getByRole('button',{name:'检查兼容性',exact:true});
  await check.waitFor(); await check.click();
  await page.waitForFunction(()=>document.querySelector('[data-environment="workbuddy"] .environment-identity')?.textContent.includes('需处理'));
  await choose('codex');
  assert.match(await page.locator('[data-environment="workbuddy"] .environment-identity').innerText(),/需处理/);
  const writes=await page.evaluate(()=>window.fixture.writes);
  assert.equal(writes.length,1); assert.equal(writes[0].method,'POST');
  assert.ok(writes[0].url.endsWith('/workbuddy/models/check'));
  const body=JSON.parse(writes[0].body); assert.equal(body.model_id,'deepseek-v4.1-flash'); assert.ok(body.requestId);
 }
 assert.deepEqual(errors,[]);
 // Row disclosure and cancellation do not change server state.
 await page.evaluate(()=>{sessionStorage.removeItem('fixture-default');sessionStorage.removeItem('fixture-count');});
 await page.goto(`http://127.0.0.1:4339/${locale}/settings/?provider=workbuddy`);
 const wbRow=page.locator('[data-environment=workbuddy]');
 const cxRow=page.locator('[data-environment=codex]');
 const footer=card.locator('.settings-editor-footer');
 const saveModel=footer.getByRole('button',{name:locale==='zh'?'保存模型':'Save model',exact:true});
 await wbRow.locator('.environment-choice .environment-default').waitFor();
 await cxRow.locator('.environment-choice [data-select-runtime]').waitFor();
 if(width===1440) {
  for(const viewport of [1920,1536,1280,1200,960,820,720,1440]) {
   await page.setViewportSize({width:viewport,height:1024});
   await checkSummaryColumns(page);
  }
 }
 const columns=await checkSummaryColumns(page);
 await input.selectOption('ready-model');
 assert.equal(await wbRow.locator('.environment-model strong').innerText(),'deepseek-v4.1-flash');
 await wbRow.locator('[data-runtime-tab]').click();
 assert.equal(await page.locator('[data-provider-panel]:visible').count(),0);
 assert.deepEqual(await checkSummaryColumns(page),columns);
 await page.screenshot({path:path.join(out,`${locale}-${width}-collapsed.png`),fullPage:true});
 await wbRow.locator('[data-expand]').click();
 assert.equal(await input.inputValue(),'ready-model');
 await footer.locator('.settings-cancel').click();
 assert.equal(await input.inputValue(),'deepseek-v4.1-flash');
 assert.equal(await footer.locator('.settings-saved').isVisible(),true);
 await cxRow.locator('[data-expand]').click();
 const effort=cxRow.locator('.sdk-model-row select');
 await effort.waitFor();
 assert.deepEqual(await checkSummaryColumns(page),columns);
 assert.match(await cxRow.innerText(),locale==='zh'?/当前使用 SDK 默认推理强度/:/Using the SDK default reasoning effort/);
 assert.equal(await cxRow.locator('.settings-saved').innerText(),locale==='zh'?'模型已保存':'Model saved');
 await effort.selectOption('low');
 assert.equal(await cxRow.locator('[data-select-runtime]').isDisabled(),true);
 await cxRow.locator('.settings-cancel').click();
 assert.equal(await effort.inputValue(),'high');
 assert.equal(await cxRow.locator('[data-select-runtime]').isEnabled(),true);
 await choose('workbuddy');
 await page.evaluate(()=>{window.fixture.inline=true;});
 page.once('dialog',d=>d.dismiss());await cxRow.locator('[data-select-runtime]').click();
 assert.deepEqual(await page.evaluate(()=>window.fixture.writes),[]);
 page.once('dialog',d=>d.accept());await cxRow.locator('[data-select-runtime]').click();
 await cxRow.locator('.environment-default').waitFor();
 assert.deepEqual(await checkSummaryColumns(page),columns);
 assert.equal(await wbRow.locator('.environment-default').isVisible(),false);
 assert.equal(await card.isVisible(),true);
 await input.selectOption('ready-model');
 await page.evaluate(()=>{window.fixture.rejectSave=true;});
 await saveModel.click();
 await card.locator('[data-feedback=save][data-tone=error]').waitFor();
 assert.equal(await page.locator('[data-sdk-alert]').isVisible(),false);
 assert.equal(await input.inputValue(),'ready-model');
 assert.equal(await wbRow.locator('.environment-model strong').innerText(),'deepseek-v4.1-flash');
 await page.evaluate(()=>{window.fixture.rejectSave=false;});
 await saveModel.click();
 await wbRow.locator('.environment-model strong').filter({hasText:'ready-model'}).waitFor();
 await footer.locator('.settings-saved').waitFor();
 assert.deepEqual(await page.evaluate(()=>window.fixture.writes.map(w=>[w.method,new URL(w.url).pathname,JSON.parse(w.body)])),[
  ['PUT','/api/system/sdk-runtimes/default',{provider_id:'codex'}],
  ['PUT','/api/system/sdk-runtimes/workbuddy/default-model',{model_id:'ready-model'}],
  ['PUT','/api/system/sdk-runtimes/workbuddy/default-model',{model_id:'ready-model'}],
 ]);
 // Maintenance is the actual rendered component; writes below are synthetic only.
 await page.reload();await choose('workbuddy');await card.locator('.sdk-model-section .sdk-model-picker select').waitFor();
 const maintenance=card.locator('.settings-maintenance');
 if(await maintenance.getAttribute('open')===null)await maintenance.locator(':scope > summary').click();
 assert.equal(await maintenance.locator(':scope > section').count(),3);
 assert.equal(await card.getByRole('button',{name:locale==='zh'?'同版本环境修复':'Repair same-version environment',exact:true}).isDisabled(),true);
 assert.equal(await card.getByRole('button',{name:locale==='zh'?'更新到最新版本':'Update to latest',exact:true}).count(),0);
 await page.screenshot({path:path.join(out,`${locale}-${width}-maintenance-workbuddy.png`),fullPage:true});
 assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth>innerWidth),false);
 await page.evaluate(()=>{window.fixture.maintenance=true;window.fixture.writes=[];});await choose('codex');
 const codex=page.locator('[data-provider-panel="codex"]'),cm=codex.locator('.settings-maintenance');
 if(await cm.getAttribute('open')===null){await cm.locator(':scope > summary').focus();await page.keyboard.press('Enter');}
 const versions=cm.getByRole('button',{name:locale==='zh'?'检查可用版本':'Check available versions',exact:true});
 const checkInstall=cm.getByRole('button',{name:locale==='zh'?'检查安装与登录':'Check installation and login',exact:true});
 const update=cm.getByRole('button',{name:locale==='zh'?'更新到最新版本':'Update to latest',exact:true});
 await versions.click();await page.waitForFunction(()=>window.fixture.latest==='1.1.0');
 await page.waitForFunction(()=>[...document.querySelectorAll('[data-provider-panel="codex"] .settings-version-actions button')].filter(button=>!button.hidden).every(button=>!button.disabled));
 await checkInstall.click();await page.waitForFunction(()=>document.querySelector('[data-provider-panel="codex"] .settings-maintenance-versions')?.innerText.includes('检查完成')||document.querySelector('[data-provider-panel="codex"] .settings-maintenance-versions')?.innerText.includes('Check completed'));
 assert.equal(await checkInstall.isEnabled(),true);
 assert.equal(await versions.isEnabled(),true);
 const writes=await page.evaluate(()=>window.fixture.writes);
 assert.equal(writes.length,2);assert.ok(writes[0].url.endsWith('/codex/check?scope=versions'));assert.ok(writes[1].url.endsWith('/codex/check'));
 await page.screenshot({path:path.join(out,`${locale}-${width}-maintenance-codex.png`),fullPage:true});
 assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth>innerWidth),false);
 if(width===390) {
  await page.evaluate(()=>{window.fixture.deferUpdate=true;});
  page.once('dialog',dialog=>dialog.accept());await update.click();
  await page.waitForFunction(()=>document.querySelector('[data-provider-panel="codex"] .settings-maintenance-versions')?.innerText.includes('80.0 / 154.0 MB'));
  assert.equal(await cm.locator('.sdk-update-button:not(.sdk-recovery-button)').isDisabled(),true);assert.equal(await versions.isDisabled(),true);
  await page.screenshot({path:path.join(out,`${locale}-${width}-download-progress.png`),fullPage:true});
  assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth>innerWidth),false);
  await page.evaluate(()=>{Object.assign(window.fixture.remoteUpdate,{phase:'cleanup',status:'cleanup_pending',cleanup_complete:false,updated_at:new Date().toISOString()});});
  await page.locator('.sdk-update-progress-dialog').getByRole('button',{name:locale==='zh'?'重新读取状态':'Read status again',exact:true}).click();
  await page.waitForFunction(()=>document.querySelector('[data-provider-panel="codex"] .settings-maintenance-versions')?.innerText.includes(document.documentElement.lang.startsWith('zh')?'清理':'cleanup'));
  assert.equal(await cm.locator('.sdk-update-button:not(.sdk-recovery-button)').isDisabled(),true);assert.equal(await versions.isDisabled(),true);
  await page.evaluate(()=>{Object.assign(window.fixture.remoteUpdate,{phase:'restart_pending',status:'completed',outcome:'installed',cleanup_complete:true,updated_at:new Date().toISOString()});window.fixture.releaseUpdate();});
  await page.locator('.sdk-update-progress-dialog').getByRole('button',{name:locale==='zh'?'重新读取状态':'Read status again',exact:true}).click();
  await page.waitForFunction(()=>document.querySelector('[data-provider-panel="codex"] .settings-maintenance-versions')?.innerText.includes(document.documentElement.lang.startsWith('zh')?'重启':'restart'));
  const count=await page.evaluate(()=>window.fixture.writes.filter(w=>new URL(w.url).pathname.endsWith('/codex/update')).length);
  assert.equal(count,1);assert.equal(await versions.isEnabled(),true);
 }
 if(width===1440) {
  if(locale==='zh')await page.evaluate(()=>{window.fixture.updateUnknown=true;});
  page.once('dialog',dialog=>dialog.accept());await update.click();
  if(locale==='zh') {
   await cm.getByRole('button',{name:'重新读取状态',exact:true}).waitFor();
   await page.reload();await choose('codex');await cm.locator(':scope > summary').click();
   assert.equal(await update.isDisabled(),true);assert.match(await cm.innerText(),/结果待核对/);
   assert.equal(await page.evaluate(()=>window.fixture.writes.length),0);
  } else {
   await page.waitForFunction(()=>document.querySelector('[data-provider-panel="codex"] .settings-maintenance-versions')?.innerText.includes('restart required'));
  }
 }
 assert.deepEqual(errors,[]);
 results.push({locale,width,single_panel:true,lazy_models:true,input_preserved:true,history_and_language:true,six_providers:true,binding_change_guarded:true,navigation_writes:0,cancel_reverts:true,default_confirmed:true,failed_save_retains_draft:true,maintenance_synthetic_writes:true,no_overflow:true});
 await context.close();
}
} finally {await browser.close();}
await writeFile(path.join(out,'report.json'),JSON.stringify(results,null,2)); console.log(JSON.stringify(results));
