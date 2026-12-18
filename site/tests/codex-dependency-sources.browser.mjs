// Isolated built settings page. No live API, pip, SDK, SAP or personal browser session.
import assert from 'node:assert/strict';
import {readFile, mkdir, writeFile} from 'node:fs/promises';
import {createRequire} from 'node:module';
import path from 'node:path';

const {chromium}=createRequire(import.meta.url)(process.env.SAPBA_PLAYWRIGHT_MODULE || 'playwright');
const dist=path.resolve(process.env.SAPBA_BROWSER_DIST),out=path.resolve(process.env.SAPBA_BROWSER_REPORT);
const origin='https://sdk-update.test',results=[];
const browser=await chromium.launch({headless:true,channel:'msedge'});
try {
  const scenarios=['source','handoff','workbuddy',...(process.env.SAPBA_BROWSER_PROBE==='1'?['probe','probeLegacy']:[]),
    ...(process.env.SAPBA_BROWSER_RECOVERY==='1'?['recoveryAvailable','recoveryBlocked']:[])];
  for(const locale of ['zh','en']) for(const width of [1440,390]) for(const scenario of scenarios) {
    const provider=scenario==='workbuddy'||scenario.startsWith('probe')||scenario.startsWith('recovery')?'workbuddy':'codex';
    const ctx=await browser.newContext({viewport:{width,height:880},serviceWorkers:'block'});
    const page=await ctx.newPage(),errors=[];page.on('pageerror',e=>errors.push(e.message));
    await ctx.route('**/*',async route=>{
      const url=new URL(route.request().url()),file=path.resolve(dist,'.'+url.pathname+(url.pathname.endsWith('/')?'index.html':''));
      if(url.origin!==origin || !file.startsWith(dist+path.sep)){errors.push('unexpected request');return route.abort();}
      try{return await route.fulfill({body:await readFile(file),contentType:file.endsWith('.html')?'text/html':file.endsWith('.css')?'text/css':file.endsWith('.js')?'text/javascript':'application/octet-stream'});}
      catch{return route.fulfill({status:404,body:''});}
    });
    await page.addInitScript(({provider,scenario})=>{
      const codex=provider==='codex',version=codex?'0.163.0':'0.3.299',op='update_'+'a'.repeat(32);
      const error=codex?{code:'sdk_dependency_source_failed',phase:'verification',package:'codebuddy-agent-sdk',version:'0.3.247',
        source:'reviewed_vendor',reason:'not_found',raw_log:'not_for_display'}:{code:'workbuddy_update_authentication_failed',phase:'authentication_verification'};
      const sdk={provider_id:provider,sdk_id:codex?'codex-python-sdk':'codebuddy-agent-sdk',name:{zh:provider,en:provider},
        provider_implemented:true,platform_supported:true,enabled:true,installed:true,current_version:version,cli_version:codex?version:'2.180.0',
        latest_version:codex?'0.174.0':'0.3.300',update_enabled:true,update_supported:true,update_available:true,
        blockers:[],status_refresh:{status:'ready',running:false,stale:false},authentication:{status:'authenticated',authenticated:true,capabilities:{}},
        update_status:{operation_id:op,request_id:'fixture',status:'failed',phase:error.phase,before_version:version,
          target_version:codex?'0.174.0':'0.3.300',cleanup_complete:true,available_actions:[],error}};
      if(scenario==='handoff')Object.assign(sdk.update_status,{status:'needs_review',phase:'waiting_maintenance',target_version:'0.175.0',
        outcome:'candidate_prepared',candidate_prepared:true,available_actions:['continue'],
        error:{code:'sdk_activation_handoff_unconfirmed',phase:'activation_handoff',reason:'identity'}});
      if(scenario.startsWith('probe'))Object.assign(sdk.update_status,{phase:'model_verification',target_version:'0.3.310',
        error:{code:'workbuddy_update_model_failed',phase:'model_verification',reason:scenario==='probe'?'probe_data_outer':'probe_root_fields_missing',ended_by:'workbuddy_deadline_exceeded'}});
      if(scenario.startsWith('recovery')){
        sdk.latest_version='0.3.310';sdk.default_model_id='model-fixture';
        const blocked=scenario==='recoveryBlocked';
        Object.assign(sdk.update_status,{target_version:sdk.latest_version,operation_id:blocked?'recovery_'+'b'.repeat(32):op,
          phase:blocked?'recovery_verification':'target_audit',error:{code:'workbuddy_update_evidence_required'},
          recovery:{available:!blocked,parent_operation_id:op,target_version:sdk.latest_version,
            ...(blocked?{blocked_reason:'workbuddy_recovery_final_missing'}:{})}});
        if(blocked){delete sdk.update_status.request_id;sdk.update_status.parent_operation_id=op;}
      }
      window.fixture={reads:0,writes:0,confirmedMockPosts:[]};
      window.fetch=async(url,options={})=>{
        if(scenario==='recoveryBlocked' && options.method==='POST' && window.fixture.allowMockUpdate===true){
          const u=new URL(url,location.href),id=u.searchParams.get('requestId');
          window.fixture.confirmedMockPosts.push({path:u.pathname,id,target:u.searchParams.get('expectedTargetVersion'),action:options.headers['X-SAPBA-Action']});
          sdk.update_status={operation_id:'update_'+'d'.repeat(32),request_id:id,status:'running',phase:'version_check',before_version:'0.3.299',target_version:sdk.latest_version};
          return {ok:true,status:202,json:async()=>({operation_id:sdk.update_status.operation_id,item:{...sdk,maintenance_kind:'online_upgrade'}})};
        }
        if((options.method || 'GET')!=='GET'){window.fixture.writes++;throw Error('unexpected mutation');}
        window.fixture.reads++;
        const u=new URL(url,location.href),data=u.pathname.endsWith('/models')?{items:[],catalog_status:'ready'}:
          u.pathname.endsWith('/authentication')?{authentication:sdk.authentication}:{items:[sdk],default_provider_id:provider};
        return {ok:true,status:200,json:async()=>data};
      };
    },{provider,scenario});
    await page.goto(origin+'/'+locale+'/settings/?section=runtime&provider='+provider);
    const card=page.locator('[data-provider-panel="'+provider+'"]'),maintenance=card.locator('.settings-maintenance'),modal=page.locator('.sdk-update-progress-dialog');
    await maintenance.locator(':scope > summary').click();
    const entry=maintenance.locator('.sdk-update-feedback-entry');
    await entry.click();await modal.waitFor({state:'visible'});
    if(scenario==='handoff'){
      for(const target of [modal,maintenance]){
        const visible=await target.innerText();
        assert.match(visible,locale==='zh'?/0\.175\.0 已准备，切换未开始.*0\.163\.0/:/0\.175\.0 is ready; activation has not started.*0\.163\.0/);
        assert.match(visible,locale==='zh'?/未能确认切换进程的身份/:/identity could not be confirmed/);
        assert.doesNotMatch(visible,/等待任务与清理结束|Waiting for tasks and cleanup/);
      }
    }else if(provider==='codex'){
      const reason=locale==='zh'?/已审核厂商制品.*恢复原文件/:/reviewed vendor artifact.*Restore the original file/;
      for(const target of [modal,maintenance]){
        assert.match(await target.innerText(),/codebuddy-agent-sdk 0\.3\.247/);assert.match(await target.innerText(),reason);
        assert.doesNotMatch(await target.innerText(),/not_for_display/);
      }
    }else if(scenario==='recoveryBlocked'){
      for(const panel of [modal,maintenance]){
        assert.match(await panel.innerText(),locale==='zh'?/没有留下有效的 SDK 最终结果/:/no valid SDK final result/);
        assert.match(await panel.innerText(),locale==='zh'?/选择“更新 SDK”并确认/:/choose Update SDK and confirm/);
      }
      assert.equal(await maintenance.locator('.sdk-recovery-button').isVisible(),false);
    }else if(scenario==='recoveryAvailable'){
      assert.ok(await maintenance.locator('.sdk-recovery-button').isVisible());
      assert.equal(await maintenance.locator('.sdk-update-button:not(.sdk-recovery-button)').isVisible(),false);
    }else if(scenario.startsWith('probe')){
      for(const target of [modal,maintenance]){
        const visible=await target.innerText();
        assert.match(visible,scenario==='probe'?/data/:locale==='zh'?/六个验证字段位于最外层/:/six fields at the root/);
        assert.match(visible,locale==='zh'?/验证随后超时/:/then timed out/);
        assert.match(visible,locale==='zh'?/当前版本未切换/:/not switched/);
      }
    }else{
      assert.match(await maintenance.innerText(),locale==='zh'?/候选环境登录核对未通过/:/Candidate authentication failed/);
      assert.doesNotMatch(await modal.innerText(),/codebuddy-agent-sdk 0\.3\.247|reviewed vendor artifact|已审核厂商制品/);
    }
    await page.keyboard.press('Escape');await modal.waitFor({state:'hidden'});
    await entry.click();await modal.locator('footer button').nth(1).click();
    const counts=await page.evaluate(()=>window.fixture);assert.ok(counts.reads>0);assert.equal(counts.writes,0);
    if(scenario==='recoveryBlocked'){
      await page.keyboard.press('Escape');await modal.waitFor({state:'hidden'});
      const update=maintenance.getByRole('button',{name:locale==='zh'?'更新 SDK':'Update SDK',exact:true});
      assert.ok(await update.isEnabled());
      const confirmations=[];
      page.once('dialog',async d=>{confirmations.push(d.message());await d.dismiss();});await update.click();
      assert.deepEqual((await page.evaluate(()=>window.fixture)).confirmedMockPosts,[]);
      await page.evaluate(()=>window.fixture.allowMockUpdate=true);
      page.once('dialog',async d=>{confirmations.push(d.message());await d.accept();});await update.click();
      await page.waitForFunction(()=>window.fixture.confirmedMockPosts.length===1);
      const writes=(await page.evaluate(()=>window.fixture)).confirmedMockPosts;
      assert.equal(confirmations.length,2);assert.ok(confirmations.every(x=>x.includes('0.3.310')&&x.includes('model-fixture')));
      assert.equal(writes[0].path,'/api/system/sdks/codebuddy-agent-sdk/update');assert.ok(writes[0].id);
      assert.equal(writes[0].target,'0.3.310');assert.equal(writes[0].action,'sdk-update');
      assert.equal((await page.evaluate(()=>window.fixture)).writes,0);
    }
    assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1));assert.deepEqual(errors,[]);
    results.push({locale,width,provider,scenario,writes:counts.writes,passed:true});await ctx.close();
  }
  await mkdir(out,{recursive:true});await writeFile(path.join(out,'report.json'),JSON.stringify({results},null,2));
  console.log(JSON.stringify({cases:results.length,real_install_calls:0}));
}finally{await browser.close();}
