// Exercise the shipped HTML against an in-memory receipt. Never connect a real SDK.
import assert from 'node:assert/strict';
import {mkdir, readFile, writeFile} from 'node:fs/promises';
import {createRequire} from 'node:module';
import path from 'node:path';
const require = createRequire(import.meta.url);
const {chromium} = require(process.env.SAPBA_PLAYWRIGHT || 'C:/Users/wenbi/.cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules/playwright');
const dist = path.resolve(process.env.SAPBA_BROWSER_DIST), out = path.resolve(process.env.SAPBA_BROWSER_REPORT);
const origin = 'http://127.0.0.1:4339', results = [];
await mkdir(out,{recursive:true});
const browser = await chromium.launch({headless:true,channel:'msedge'});
try {
  for (const locale of ['zh','en']) for (const width of [1440,694,390]) for (const action of ['keep_current','verify_once']) {
    const ctx = await browser.newContext({viewport:{width,height:850}}), page = await ctx.newPage(), errors = [];
    await ctx.route('**/*',async route => {
      const u = new URL(route.request().url()), p = path.resolve(dist,'.'+u.pathname+(u.pathname.endsWith('/')?'index.html':''));
      if(u.origin!==origin || !p.startsWith(dist+path.sep)) {errors.push('unexpected network');return route.abort();}
      try {return await route.fulfill({body:await readFile(p),contentType:p.endsWith('.html')?'text/html':p.endsWith('.css')?'text/css':'text/javascript'});}
      catch {return route.fulfill({status:404,body:''});}
    });
    page.on('pageerror',err=>errors.push(err.message));
    await page.addInitScript(action=>{
      const op='update_885ce057cd73083c37d621e8853670c2', prepared=action==='verify_once';
      const state={operation_id:op,request_id:'original',before_version:'0.163.0',target_version:'0.174.0',status:'needs_review',phase:'awaiting_review',
        cleanup_complete:true,preparation_blocked:!prepared,candidate_prepared:prepared,verification_model:'test-model',
        ...(prepared?{outcome:'candidate_prepared'}:{}),error:{code:prepared?'sdk_candidate_verification_required':'sdk_target_evidence_required',phase:prepared?'awaiting_review':'preparing'},
        available_actions:[action],recovery:{available:true,parent_operation_id:op,target_version:'0.174.0',actions:[action]}};
      const sdk={sdk_id:'codex-python-sdk',provider_id:'codex',provider_implemented:true,platform_supported:true,name:{zh:'Codex',en:'Codex'},enabled:true,installed:true,
        current_version:'0.163.0',cli_version:'0.163.0',latest_version:'0.174.0',update_enabled:true,update_available:true,update_supported:true,
        default_model_id:'test-model',authenticated:true,authentication:{status:'authenticated',authenticated:true,revision:1,capabilities:{check:true}},
        status_refresh:{status:'ready',stale:false,running:false},update_status:state,blockers:[]};
      const probe=window.testReceipt={reads:0,posts:0,ack:false,id:null};
      window.fetch=async(url,options={})=>{
        const u=new URL(url,location.href),method=options.method||'GET';
        if(method!=='GET'){
          if(++probe.posts!==1 || method!=='POST'|| !u.pathname.endsWith('/'+op+'/recover') || u.searchParams.get('action')!==action
            || u.searchParams.get('expectedTargetVersion')!=='0.174.0'|| options.headers?.['X-SAPBA-Action']!=='sdk-update')throw Error('invalid or repeated action');
          probe.id=u.searchParams.get('requestId');
          throw Error('simulated response loss after acceptance');
        }
        probe.reads++;
        if(probe.ack)Object.assign(state,{last_action_request_id:probe.id,available_actions:[],recovery:null,preparation_blocked:false,
          ...(prepared?{status:'running',phase:'candidate_verification'}:{status:'failed',phase:'preparing',outcome:'not_installed'})});
        const data=u.pathname.endsWith('/models')?{items:[],catalog_status:'ready'}:u.pathname.endsWith('/authentication')?{authentication:sdk.authentication}:{items:[sdk],default_provider_id:'codex'};
        return {ok:true,status:200,json:async()=>data};
      };
    },action);
    await page.goto(origin+'/'+locale+'/settings/?section=runtime&provider=codex');
    const card=page.locator('[data-provider-panel=codex]'), maintenance=card.locator('.settings-maintenance');
    await maintenance.locator(':scope > summary').click();
    const versions=maintenance.locator('.settings-maintenance-versions'), modal=page.locator('.sdk-update-progress-dialog');
    await versions.getByRole('button',{name:locale==='zh'?'重新读取状态':'Read status again',exact:true}).click();
    assert.ok(!await modal.isVisible());assert.equal(await page.evaluate(()=>testReceipt.posts),0);
    await versions.locator('.sdk-update-feedback-entry').click();
    const next=modal.locator('[data-action="'+action+'"]');
    await next.waitFor({state:'visible'});
    const stateText=await modal.locator('.sdk-update-progress-state').innerText();
    assert.match(stateText,action==='keep_current'?/未安装|before installation/:/等待接入验证|verification required/);
    const confirm=async accept=>{
      const got=page.waitForEvent('dialog').then(async d=>{const msg=d.message();await (accept?d.accept():d.dismiss());return msg;});
      const [msg]=await Promise.all([got,next.click()]);
      if(action==='verify_once'){assert.match(msg,/test-model/);assert.match(msg,/费用|charge/);}
    };
    await confirm(false);assert.equal(await page.evaluate(()=>testReceipt.posts),0);
    await confirm(true);
    await page.waitForFunction(()=>testReceipt.posts===1);
    assert.match(await page.evaluate(()=>testReceipt.id),/^[\da-f-]{36}$/);
    assert.ok(await next.isDisabled());
    await page.keyboard.press('Escape');await modal.waitFor({state:'hidden'});
    await versions.locator('.sdk-update-feedback-entry').click();
    await page.evaluate(()=>{testReceipt.ack=true;});await modal.locator('footer button').nth(1).click();
    await next.waitFor({state:'hidden'});
    assert.equal(await page.evaluate(()=>testReceipt.posts),1);
    assert.equal(await versions.locator('.sdk-version-block strong').first().textContent(),'0.163.0');
    assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1));
    await page.screenshot({path:path.join(out,locale+'-'+width+'-'+action+'.png')});
    assert.deepEqual(errors,[]);results.push({locale,width,action,passed:true});await ctx.close();
  }
  await writeFile(path.join(out,'report.json'),JSON.stringify({passed:true,results},null,2));
  console.log(JSON.stringify({cases:results.length,passed:true}));
} finally {await browser.close();}
