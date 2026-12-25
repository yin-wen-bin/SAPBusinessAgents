// Replay the settings page with delayed, stale and disconnected projections.
// Only local build files are served. No request reaches an SDK, SAP or a user account.
import assert from 'node:assert/strict';
import {mkdir, readFile, writeFile} from 'node:fs/promises';
import {createRequire} from 'node:module';
import path from 'node:path';
const {chromium} = createRequire(import.meta.url)(process.env.SAPBA_PLAYWRIGHT_MODULE || 'playwright');
const dist = path.resolve(process.env.SAPBA_BROWSER_DIST);
const out = path.resolve(process.env.SAPBA_BROWSER_REPORT);
await mkdir(out, {recursive:true});
const origin = 'http://127.0.0.1:4339';
const browser = await chromium.launch({headless:true, channel:process.env.SAPBA_BROWSER_CHANNEL || 'msedge'});
const results = [];

function fixture() {
  const state = window.runtimeFixture = {
    summary:[], catalogs:[], writes:[], unexpected:[], pending:0, fail:'', current:'workbuddy',
    workbuddy:{saved:'hy4std', rev:1}, codex:{saved:'model-a', effort:'high', rev:1}
  };
  const auth = {authenticated:true, identity:'fixture', revision:1, status:'authenticated',
    blockers:[], capabilities:{check:true,login:false,switch_account:true}};
  function projection(id, pending) {
    const wb = id === 'workbuddy', current = state[id];
    const status = {status:pending?'refreshing':'ready',stale:pending,running:pending,checked_at:new Date().toISOString()};
    return {provider_id:id,sdk_id:id,installed:true,provider_implemented:true,platform_supported:true,
      selected:id===state.current, enabled:true, selectable:!pending, model_discovery_supported:true,
      current_version:wb?'0.3.310':'1.0.0', name:{zh:wb?'WorkBuddy':'Codex',en:wb?'WorkBuddy':'Codex'},
      default_model_id:pending && !wb ? 'model-a' : current.saved,
      runtime_configuration_revision:pending?current.rev-1:current.rev,
      authentication:pending && wb?{...auth,display_only:true,capabilities:{}}:auth,
      model_check_supported:!(wb && pending),authenticated:wb && pending?null:true,
      blockers:pending?['runtime_status_pending']:[],status_refresh:status,
      ...(wb ? {service_site:'china',service_site_digest:'CN',environment_digest:'wb',
        display_status:{...status,status:'ready',stale:false,running:false,instance_id:'boot1',snapshot_id:current.rev,binding:'env'}}
        : {})};
  }
  function catalog(id) {
    const wb = id==='workbuddy', current = state[id];
    const values = wb?['hy4std','kimi-k3.1-pro','glm-5.4','minimax-m4','mimo-v2.6-pro','glm-5.3','minimax-m4-highspeed']:['model-a','model-b'];
    const items = values.map(model=>{
      const good=!wb || model==='hy4std' || model===current.checked;
      const timeout=current.timeout?.model_id===model ? current.timeout : null;
      return {model_id:model,display_name:model,selected:model===current.saved,selectable:good,
        source:good?'user_verified':'locked_cli_help',check_status:good?'compatible':'not_checked',
        compatibility_applicability:{status:good?'reusable':'check_required'},
        check:good?{compatible:true}:null,actual_model:wb?null:model,identity_known:!wb,
        business_evaluation:{status:'not_evaluated'},supported_reasoning_efforts:wb?[]:['high','low'],
        reasoning_effort:current.effort,saved_reasoning_effort:current.effort,
        ...(timeout?{selectable:false,check_status:timeout.status,check:timeout,
          compatibility_applicability:{status:'check_required',reason:timeout.status}}:{})};
    });
    return {provider_id:id,items,default_model_id:current.saved,catalog_status:wb?'incomplete':'ready',
      model_catalog_complete:!wb,catalog_digest:'catalog',display_status:projection(id,false).display_status};
  }
  window.fetch=async(url,opt={})=>{
    const uri=new URL(url,location.href);
    const route=uri.pathname.replace('/api/system/sdk-runtimes','');
    const id=route.split('/')[1],method=opt.method||'GET';
    const ok=value=>({ok:true,status:200,json:async()=>structuredClone(value)});
    if(method==='GET'){
      if(route.startsWith("/api/work-assistant/sessions/")) return ok({turns:[]});
      if(!route) {
        const provider=uri.searchParams.get('provider_id');
        state.summary.push(provider);
        if(state.fail==='summary') throw new TypeError('offline');
        const pending=state.pending>0;
        if(pending) state.pending--;
        const result={default_provider_id:state.current,items:(provider?[provider]:['codex','workbuddy'])
          .map(p=>projection(p,pending && p===provider))};
        if (provider && state.accountBusy) {
          --state.accountBusy;
          Object.assign(result.items[0],{
            authenticated:null,model_check_supported:false,
            authentication:{status:'not_checked',authenticated:null,identity:null,display_only:true,capabilities:{}},
            status_refresh:{status:'ready',running:false,stale:true,account_read_pending:true}
          });
        }
        if(provider==='workbuddy' && state.syncAccount) {
          Object.assign(result.items[0],{authenticated:null,model_check_supported:false,
            authentication:{...auth,authenticated:null,status:'not_checked',identity:null,service_site_digest:'CN',
              last_successful_check:'2026-12-25T01:54:48Z',authentication_context_status:'check_required',
              failure_code:'runtime_authentication_check_required',authentication_sync:{status:'checking'}}});
        }
        if(state.hold) {
          state.hold=false;
          return new Promise(resolve=>{state.release=()=>resolve(ok(result));});
        }
        return ok(result);
      }
      if(route.endsWith('/models')) {
        state.catalogs.push(id);
        if(state.fail==='catalog') return {ok:false,status:503,json:async()=>({detail:'fixture'})};
        return ok(catalog(id));
      }
      if(route.endsWith('/authentication')) {
        if(state.syncAccount) {
          state.syncAccount=false;
          return ok({provider_id:id,authentication:{...auth,service_site_digest:'CN',authentication_context_status:'current'}});
        }
        return ok({authentication:auth});
      }
      if(route.endsWith('/free-query-history')) return ok({retention_days:30});
    } else {
      const data=opt.body?JSON.parse(opt.body):{};
      state.writes.push({route,method,model:data.model_id,effort:data.reasoning_effort});
      if(route==='/default') {
        state.current=data.provider_id;
        return ok({default_provider_id:state.current,item:projection(state.current,false)});
      }
      state.pending=1;
      if(route.endsWith('/authentication/check')) return ok({authentication:auth});
      if(route.endsWith('/models/refresh')) return ok(catalog(id));
      const current=state[id];
      if(route.endsWith('/models/check')){
        if(!data.model_id || (id==='workbuddy' && !data.requestId)) throw Error('Missing model or request identity');
        if(id==='codex' && state.fail==='timeout'){
          state.pending=0;
          current.timeout={...data,compatible:false,status:'runtime_model_probe_timeout',
            probe_diagnostics:{phase:'model_response',timeout_source:'platform',timeout_seconds:120}};
          return ok({check:current.timeout});
        }
        if(data.model_id==='minimax-m4-highspeed') {
          state.pending=0;state.syncAccount=true;
          return ok({check:{model_id:data.model_id,compatible:false,status:'workbuddy_terminal_correction_stalled'}});
        }
        current.checked=data.model_id;
        if(state.longCheck) {
          state.pending=4;
          await new Promise(resolve=>state.finishCheck=resolve);
        }
        if(id==='codex') current.rev++;
        return ok({check:{compatible:true}});
      }
      if(route.endsWith('/reasoning-effort')){
        current.effort=data.reasoning_effort; current.rev++;
        return ok({item:catalog(id)});
      }
      if(route.endsWith('/default-model')){
        current.saved=data.model_id;current.rev++;
        return ok({item:projection(id,false)});
      }
    }
    state.unexpected.push(uri.pathname);
    throw Error('Unexpected request');
  };
}

async function run(locale,width) {
  const key=locale+'-'+width, zh=locale==='zh', errors=[];
  const context=await browser.newContext({viewport:{width,height:width===678?686:900}});
  const page=await context.newPage();
  page.setDefaultTimeout(6000);
  page.on('pageerror',e=>errors.push(e.message));
  page.on('dialog',dialog=>dialog.accept());
  await page.clock.install({time:new Date('2026-10-29T00:00:00Z')});
  await page.addInitScript(fixture);
  await context.route('**/*',async route=>{
    const u=new URL(route.request().url());
    const file=path.resolve(dist,u.pathname.replace(/^\/(?:SAPBusinessAgents\/)?/,'')+(u.pathname.endsWith('/')?'index.html':''));
    if(u.origin!==origin || !file.startsWith(dist+path.sep)) {
      errors.push('Outside fixture: '+u.origin);
      return route.abort();
    }
    try {
      return route.fulfill({body:await readFile(file),contentType:file.endsWith('.html')?'text/html':
        file.endsWith('.css')?'text/css':file.endsWith('.svg')?'image/svg+xml':'text/javascript'});
    } catch {return route.fulfill({status:404,body:''});}
  });
  const row=id=>page.locator('[data-environment="'+id+'"]');
  const wb=row('workbuddy'), cx=row('codex');
  const picker=r=>r.locator('.sdk-model-section .sdk-model-picker select');
  const check=r=>r.getByRole('button',{name:zh?'检查兼容性':'Check compatibility',exact:true});
  const save=r=>r.getByRole('button',{name:zh?'保存模型':'Save model',exact:true});
  const effort=cx.locator('.sdk-model-row select');
  const saveEffort=cx.getByRole('button',{name:zh?'保存推理强度':'Save reasoning effort',exact:true});
  const saved=r=>r.locator('.environment-model strong').textContent();
  const auth=r=>r.locator('[data-auth-action=check]');
  const retry=r=>r.locator('.sdk-display-read-note button');
  const reads=()=>page.evaluate(()=>window.runtimeFixture.summary.length);
  const writes=()=>page.evaluate(()=>window.runtimeFixture.writes);
  const set=value=>page.evaluate(x=>Object.assign(window.runtimeFixture,x)&&true,value);
  const ready=async r=>{
    assert.equal(await check(r).isDisabled(),true,'stale projection must block probes');
    await page.clock.runFor(1200);
    assert.equal(await check(r).isEnabled(),true,'fresh projection must allow checks');
    assert.equal(await auth(r).isEnabled(),true);
  };
  const capture=async label=>{
    assert.deepEqual(await page.evaluate(()=>{
      const bad=[];
      if(document.documentElement.scrollWidth>innerWidth+1) bad.push('viewport');
      for(const control of document.querySelectorAll('.is-expanded button,.is-expanded select,.is-expanded [role=status]')){
        const box=control.getBoundingClientRect();
        if(box.width && (box.left< -1 || box.right>innerWidth+1)) bad.push(control.className);
      }
      return bad;
    }),[]);
    // Fixed headers are positioned at the current scroll offset in a full-page image.
    await page.evaluate(()=>window.scrollTo({top:0,left:0,behavior:'instant'}));
    await page.screenshot({path:path.join(out,key+'-'+label+'.png'),fullPage:true});
  };
  try {
    await page.goto(origin+'/'+locale+'/settings/?section=runtime&provider=workbuddy');
    await picker(wb).waitFor();
    await wb.locator('[data-runtime-tab][aria-expanded=true]').waitFor();
    assert.equal(await reads(),1);
    assert.deepEqual(await page.evaluate(()=>window.runtimeFixture.catalogs),['workbuddy']);
    await auth(wb).click();
    await picker(wb).selectOption('minimax-m4');
    await picker(wb).selectOption('glm-5.4');
    await picker(wb).focus();
    await picker(wb).press('ArrowUp');
    assert.equal(await picker(wb).inputValue(),'kimi-k3.1-pro', 'keyboard picker');
    assert.equal(await saved(wb),'hy4std');
    const guard=wb.locator('#model-eligibility-workbuddy');
    assert.equal(await check(wb).getAttribute('aria-describedby'),'model-eligibility-workbuddy');
    assert.equal(await guard.getAttribute('role'),'status');
    assert.match(await guard.innerText(),zh?/核对账号/:/Checking account/);
    await ready(wb);
    assert.equal(await picker(wb).evaluate(el=>el===document.activeElement),true);
    assert.equal(await picker(wb).inputValue(),'kimi-k3.1-pro');
    assert.equal(await reads(),3);
    assert.equal(await save(wb).count(),0);
    assert.match(await wb.locator('.sdk-model-row').innerText(),zh?/已发现模型，待兼容性检查/:/Model found/);
    assert.match(await wb.locator('.sdk-model-row').innerText(),zh?/不能用于正式验收/:/not eligible for formal acceptance/);
    assert.deepEqual((await writes()).map(w=>w.route),['/workbuddy/authentication/check']);
    await capture('workbuddy');
    await picker(wb).selectOption('mimo-v2.6-pro');
    const launcher=page.locator('[data-open-work-assistant]');
    const pane=page.locator('#work-assistant'), message=pane.locator('textarea');
    await launcher.click();
    await message.fill('check my selection');
    if(width===1440){
      await pane.getByRole('separator').focus();await page.keyboard.press('ArrowLeft');
      await page.waitForFunction(()=>document.querySelector('#work-assistant').offsetWidth===416);
      await picker(wb).focus();
      assert.ok(await picker(wb).evaluate(el=>el===document.activeElement && el.getBoundingClientRect().right<document.querySelector('#work-assistant').getBoundingClientRect().left));
      await page.setViewportSize({width:940,height:850});
      await page.waitForFunction(()=>document.querySelector('#work-assistant').offsetWidth<=420);
      assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1));
      await page.setViewportSize({width,height:900});
    }else{
      assert.equal(await picker(wb).isVisible(),false);
    }
    await pane.locator('header > button').click();
    await pane.waitFor({state:'hidden'});
    assert.equal(await launcher.evaluate(el=>el===document.activeElement),true);
    await launcher.click();assert.equal(await message.inputValue(),'check my selection');
    await message.press('Escape');await pane.waitFor({state:'hidden'});
    assert.equal(await picker(wb).inputValue(),'mimo-v2.6-pro');
    await set({longCheck:true});
    await check(wb).click();
    const result=wb.locator('[data-feedback=compatibility]');
    await result.waitFor();
    assert.equal(await result.getAttribute('data-tone'),'progress');
    assert.equal(await page.locator('[data-sdk-alert]').isVisible(),false);
    await page.evaluate(()=>window.runtimeFixture.finishCheck());
    await page.clock.runFor(11000);
    assert.equal(await result.getAttribute('data-tone'),'success');
    assert.match(await result.innerText(),/mimo-v2.6-pro/);
    assert.match(await guard.innerText(),/hy4std/);
    assert.doesNotMatch(await wb.locator('.sdk-model-row').innerText(),/待兼容性检查|Compatibility check required/);
    assert.match(await guard.innerText(),zh?/核对账号/:/Checking account/);
    assert.equal(await guard.getAttribute('data-working'),'true');
    assert.equal(await saved(wb),'hy4std');
    assert.equal(await check(wb).isDisabled(),true);
    await capture('checked-pending');
    await page.clock.runFor(2400);
    assert.match(await guard.innerText(),zh?/可以保存，尚未切换/:/Ready to save/);
    await set({longCheck:false});
    assert.equal((await writes()).length,2);
    assert.equal(await save(wb).isEnabled(),true);
    assert.equal(await saved(wb),'hy4std');
    await wb.locator('.settings-cancel').click();
    assert.equal(await picker(wb).inputValue(),'hy4std');
    await wb.locator('.sdk-model-heading button').click();
    await ready(wb);
    assert.match(await wb.locator('.sdk-model-heading button').innerText(),zh?/刷新列表/:/Refresh list/);
    await picker(wb).selectOption('mimo-v2.6-pro');
    await cx.locator('[data-runtime-tab]').click();
    await picker(cx).waitFor();
    await picker(cx).selectOption('model-b');
    await effort.selectOption('low');
    assert.equal(await saveEffort.isDisabled(),true);
    assert.equal(await save(cx).isDisabled(),true);
    await set({accountBusy:1});
    await check(cx).click();
    assert.match(await cx.locator('.sdk-authentication-section .sdk-facts').first().innerText(),
      zh?/正在读取账号状态/:/Reading account status/);
    await ready(cx);
    assert.match(await cx.locator('.sdk-authentication-section .sdk-facts').first().innerText(),/fixture/);
    assert.equal(await effort.inputValue(),'low');
    assert.equal(await saveEffort.isEnabled(),true);
    await capture('codex');
    await saveEffort.click();await ready(cx);
    assert.equal(await effort.inputValue(),'low');
    assert.equal(await saved(cx),'model-a');
    assert.equal(await save(cx).isEnabled(),true);
    await save(cx).click();
    assert.equal(await saved(cx),'model-b');
    await ready(cx);
    assert.equal(await saved(cx),'model-b');
    assert.equal(await picker(cx).inputValue(),'model-b');
    await auth(cx).click();
    await check(cx).evaluate(el=>el.click());
    await ready(cx);
    await set({fail:'catalog'});
    await cx.locator('[data-reread]').click();
    await retry(cx).waitFor();
    assert.equal(await check(cx).isDisabled(),true);
    assert.equal(await auth(cx).isEnabled(),true);
    assert.match(await cx.locator('.sdk-display-read-note').innerText(),zh?/目录未能核对/:/verify the model catalog/);
    await capture('retry');
    await set({fail:''});
    await retry(cx).click();assert.equal(await check(cx).isEnabled(),true);
    await set({hold:true});
    await cx.locator('[data-reread]').click();
    await page.waitForFunction(()=>!!window.runtimeFixture.release);
    await cx.locator('[data-select-runtime]').click();
    await page.evaluate(()=>window.runtimeFixture.release());
    assert.equal(await page.locator('.environment-default:not([hidden])').count(),1);
    assert.equal(await cx.locator('.environment-default').isVisible(),true);
    await wb.locator('[data-runtime-tab]').click();
    assert.equal(await picker(wb).inputValue(),'mimo-v2.6-pro');
    assert.equal(await saved(wb),'hy4std');
    await set({fail:'summary'});
    await wb.locator('[data-reread]').click();await retry(wb).waitFor();
    assert.equal(await check(wb).isDisabled(),true);
    await cx.locator('[data-runtime-tab]').click();
    await set({fail:''});
    await cx.locator('[data-reread]').click();
    assert.equal(await check(cx).isEnabled(),true);
    await wb.locator('[data-runtime-tab]').click();
    assert.equal(await check(wb).isEnabled(),true);
    assert.equal(await picker(wb).inputValue(),'mimo-v2.6-pro');
    const log=await writes();
    assert.deepEqual(log.map(w=>w.method+' '+w.route),[
      'POST /workbuddy/authentication/check','POST /workbuddy/models/check','POST /workbuddy/models/refresh',
      'POST /codex/models/check','PUT /codex/models/model-b/reasoning-effort','PUT /codex/default-model',
      'POST /codex/authentication/check','PUT /default']);
    assert.equal(log[1].model,'mimo-v2.6-pro');
    assert.equal(log[3].model,'model-b'); assert.equal(log[3].effort,'low');
    assert.equal(log[4].effort,'low'); assert.equal(log[5].model,'model-b');
    // The model receipt is final even if the account snapshot misses its lock.
    await picker(wb).selectOption('glm-5.3');
    const before=await reads();
    await set({accountBusy:1});
    await check(wb).focus(); await check(wb).press('Enter');
    const account=wb.locator('.sdk-authentication-section .sdk-facts').first();
    assert.match(await account.innerText(),zh?/正在读取账号状态/:/Reading account status/);
    assert.doesNotMatch(await account.innerText(),/fixture|身份未知|Identity unknown/);
    assert.equal(await result.getAttribute('data-tone'),'success');
    assert.match(await result.innerText(),/glm-5\.3/);
    assert.equal(await saved(wb),'hy4std');
    assert.equal(await check(wb).isDisabled(),true);
    await picker(wb).focus();
    await page.clock.runFor(1200);
    assert.match(await account.innerText(),/fixture/);
    assert.equal(await picker(wb).evaluate(el=>el===document.activeElement),true);
    assert.equal(await save(wb).isEnabled(),true);
    assert.equal(await picker(wb).inputValue(),'glm-5.3');
    assert.equal(await saved(wb),'hy4std');
    await page.clock.runFor(600000);
    assert.equal(await reads(),before+2);
    assert.equal((await writes()).length,log.length+1);
    await capture('account-restored');
    // A completed model check and the subsequent shared-cache verification
    // are independent, even when the account identity is temporarily redacted.
    await picker(wb).selectOption('minimax-m4-highspeed');
    await check(wb).press('Enter');
    await wb.locator('.sdk-authentication-section [data-working=true]').waitFor();
    assert.equal(await wb.locator('.settings-binding-warning').count(),0);
    assert.equal(await check(wb).isDisabled(),true);
    assert.equal(await result.getAttribute('data-tone'),'error');
    await page.clock.runFor(600000);
    assert.equal(await wb.locator('.sdk-authentication-section [data-working=true]').count(),0);
    assert.match(await account.innerText(),/fixture/);
    assert.match(await result.innerText(),zh?/未收到符合要求的最终结果/:/no valid final result/);
    assert.equal(await picker(wb).inputValue(),'minimax-m4-highspeed');
    assert.equal(await saved(wb),'hy4std');
    assert.equal(await check(wb).isEnabled(),true);
    assert.equal(await save(wb).count(),0);
    assert.equal((await writes()).length,log.length+2);
    await capture('cache-verified');
    await cx.locator('[data-runtime-tab]').click();
    await picker(cx).selectOption('model-a');
    assert.equal(await save(cx).isEnabled(),true);
    await set({fail:'timeout'});
    await check(cx).press('Enter');
    await page.clock.runFor(600000);
    const timeout=cx.locator('[data-feedback=compatibility]');
    assert.equal(await timeout.getAttribute('data-tone'),'pending');
    assert.match(await timeout.innerText(),zh?/等待模型响应.*120 秒.*兼容性尚未确认/:/Waiting for the model response.*120 s.*Compatibility is unconfirmed/);
    assert.equal(await saved(cx),'model-b');
    assert.equal(await check(cx).isEnabled(),true);
    assert.equal(await save(cx).count(),0);
    assert.equal(await saveEffort.count(),0);
    assert.equal((await writes()).length,log.length+3);
    await capture('codex-timeout');
    await effort.selectOption('high');
    assert.equal(await saveEffort.isDisabled(),true);
    assert.equal(await timeout.isVisible(),false);
    await effort.selectOption('low');
    assert.match(await cx.locator('.sdk-model-row .sdk-status').innerText(),zh?/兼容性尚未确认/:/Compatibility is unconfirmed/);
    assert.equal((await writes()).length,log.length+3);
    const data=await page.evaluate(()=>window.runtimeFixture);
    assert.equal(data.summary.filter(id=>!id).length,1);
    assert.deepEqual(data.unexpected,[]);assert.deepEqual(errors,[]);
    results.push({locale,width,summary:data.summary,catalogs:data.catalogs,simulatedWrites:data.writes,externalRequests:0});
  } catch(error) {
    console.error(key,errors,await page.evaluate(()=>window.runtimeFixture));
    await page.screenshot({path:path.join(out,key+'-failure.png'),fullPage:true});
    throw error;
  } finally {await context.close();}
}

try {
  for (const locale of ['zh','en']) for (const width of [678,1440,724,694,642,390]) await run(locale,width);
  await writeFile(path.join(out,'report.json'),JSON.stringify({passed:true,results},null,2));
  console.log(JSON.stringify({passed:true,cases:results.length}));
} finally {await browser.close();}
