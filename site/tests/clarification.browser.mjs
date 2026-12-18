// Real React components, synthetic responses only; no production API or SDK.
import assert from 'node:assert/strict';
import {mkdir, writeFile} from 'node:fs/promises';
import path from 'node:path';
import {createRequire} from 'node:module';
import ts from 'typescript';
import {build} from 'vite';
const {chromium}=createRequire(import.meta.url)(process.env.SAPBA_PLAYWRIGHT_MODULE || 'playwright');
const out=process.env.SAPBA_BROWSER_REPORT; assert.ok(out); await mkdir(out,{recursive:true});
const file=name=>path.resolve('src/components',name+'.tsx').replaceAll('\\','/');
const entry=`import React from 'react'; import {createRoot} from 'react-dom/client';
import Draft from '${file('AgentDraftWorkspace')}'; import Workflow from '${file('WorkflowAssistant')}';
import '${path.resolve('src/styles/global.css').replaceAll('\\','/')}';
import '${path.resolve('src/styles/assistant-compact.css').replaceAll('\\','/')}';
const q={id:'q',revision:1,turn:1,state:'pending',question:{zh:'本次发票是否包含贷项？',en:'Include credit notes in this definition?'},answer_mode:'text',options:[]};
window.draft={draft_id:'synthetic',agent_id:'example',revision:1,status:'draft',target_version:'0.1.0',package:{manifest:{slug:'example',module:'Common',title:{zh:'示例',en:'Example'},summary:{zh:'离线',en:'Offline'},version:'0.1.0',execution:{inputSchema:{type:'object',properties:{}}}},readme:'',rules:'',files:{}},conversation:[{turn:1,kind:'feedback',status:'completed',base_revision:1,result_revision:1,user_message:'Set the definition',decision:{action:'clarify',pending_clarification:q}}],pending_clarifications:[q],technical_identity:{kind:'new_agent',confirmed:true,locked:false,can_rename:true},publishability:{can_publish:false,blockers:[]}};
window.rounds=[{request_id:'ask',status:'waiting_input',intent:'explain',base_revision:1,clarification_id:'q',question:'本次发票是否包含贷项？ / Include credit notes?',message:'Set the definition'}];
const root=createRoot(document.getElementById('root'));const noop=()=>{};
window.renderHost=(kind,locale)=>root.render(kind==='draft'?React.createElement(Draft,{initialDraft:window.draft,locale,apiBase:'',runPath:'/run',onBack:noop,onPublished:noop}):React.createElement('div',{className:'workflow-builder-shell'},React.createElement('main',null,'Offline workflow'),React.createElement(Workflow,{locale,apiBase:'',draftId:'synthetic',revision:1,step:'review',published:false,dirty:false,busy:false,prepare:()=>{throw Error('Deferral must not prepare/save');},refresh:noop})));`;
const output=await build({configFile:false,root:process.cwd(),logLevel:'error',plugins:[{
  name:'offline-clarification',resolveId:id=>id==='virtual:clarification'?'\0clarification':null,
  load:id=>id==='\0clarification'?entry:null,
  transform(code,id){if(id.endsWith('.tsx'))return ts.transpileModule(code,{compilerOptions:{jsx:ts.JsxEmit.ReactJSX,module:ts.ModuleKind.ESNext,target:ts.ScriptTarget.ES2022}}).outputText;}
}],build:{write:false,minify:false,rollupOptions:{input:'virtual:clarification'}}});
const js=output.output.filter(x=>x.type==='chunk').map(x=>x.code).join('\n');
const css=output.output.filter(x=>x.type==='asset'&&x.fileName.endsWith('.css')).map(x=>x.source).join('\n');
const browser=await chromium.launch({headless:true,channel:process.platform==='win32'?'msedge':undefined});
const results=[];
try{
 for(const kind of ['draft','workflow'])for(const locale of ['zh','en'])for(const width of [1440,642,550,390]){
  const context=await browser.newContext({viewport:{width,height:1000}}),page=await context.newPage(),errors=[];
  page.on('pageerror',e=>errors.push(e.message));
  await page.route('**/*',r=>r.request().url()==='http://127.0.0.1:4339/'?r.fulfill({contentType:'text/html',body:`<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><style>${css}</style></head><body><div id="root"></div></body></html>`}):r.abort());
  await page.addInitScript(()=>{
   window.posts=[];window.streams=[];window.confirm=()=>{throw Error('No permission escalation');};
   window.EventSource=class{constructor(){this.listeners={};window.streams.push(this);}addEventListener(k,f){this.listeners[k]=f;}close(){}};
   window.fetch=async(url,options={})=>{
    if(options.method&&options.method!=='GET'&&!String(url).endsWith('/ui-state')){
     if(!String(url).endsWith('/feedback'))throw Error('Unexpected write: '+url);
     const body=JSON.parse(options.body);window.posts.push(body);
     if(body.clarificationDisposition!=='defer'||body.replyToClarificationId!=='q')throw Error('Wrong question');
     if(String(url).includes('/workflows/')){
      window.rounds[0]={...window.rounds[0],status:'completed',clarification_resolution:'deferred'};
      window.rounds.push({request_id:body.requestId,status:'completed',intent:'explain',base_revision:1,clarification_disposition:'defer',answer:'Unconfirmed',message:body.feedback});
     }else{
      window.draft={...window.draft,pending_clarifications:[{...window.draft.pending_clarifications[0],state:'deferred'}],conversation:[...window.draft.conversation,{turn:2,kind:'feedback',status:'completed',base_revision:1,result_revision:1,user_message:body.feedback,decision:{action:'reply',reply_to_clarification_id:'q',clarification_disposition:'defer'}}]};
     }
     return {ok:true,json:async()=>({draft_id:'synthetic',status:'completed',turn:2})};
    }
    return {ok:true,json:async()=>String(url).includes('/assistant')?{rounds:window.rounds,events:[]}:window.draft};
   };
  });
  await page.goto('http://127.0.0.1:4339/');await page.addScriptTag({type:'module',content:js});
  await page.evaluate(([kind,locale])=>window.renderHost(kind,locale),[kind,locale]);
  if(kind==='draft'){
    await page.locator('.draft-recovery').click();
    await page.getByRole('button',{name:locale==='zh'?'答复原问题':'Answer original question',exact:true}).click();
  }else if(width<1200)await page.locator('.workflow-assistant-toggle').click();
  const aside=page.locator(kind==='draft'?'.draft-assistant':'.workflow-assistant-v2');
  const input=aside.locator('textarea').last();await input.fill('unsent local text');
  const button=aside.getByRole('button',{name:locale==='zh'?'暂无法确认':"I don't know",exact:true});
  await button.focus();await page.keyboard.press('Enter');
  await page.waitForFunction(()=>window.posts.length===1);
  await page.waitForFunction(()=>window.draft.pending_clarifications[0].state==='deferred'||window.rounds[0].clarification_resolution==='deferred');
  // The progress dialog can remain open without cancelling or resubmitting.
  await page.waitForTimeout(150);
  assert.equal(await input.inputValue(),'unsent local text');
  assert.equal(await page.evaluate(()=>window.posts.length),1);
  assert.equal(await page.evaluate(()=>window.draft.revision),1);
  const body=await page.evaluate(()=>window.posts[0]);assert.ok(body.requestId);assert.equal(body.baseRevision,1);
  assert.equal(body.clarificationDisposition,'defer');assert.deepEqual(body.references||body.annotations,[]);
  assert.deepEqual(errors,[]);
  const overflow=await page.evaluate(()=>document.documentElement.scrollWidth>innerWidth+1);assert.equal(overflow,false);
  await page.screenshot({path:path.join(out,`${kind}-${locale}-${width}.png`)});
  results.push({kind,locale,width,result:'passed',writes:1,model_calls:0,sap_calls:0});await context.close();
 }
}finally{await browser.close();await writeFile(path.join(out,'report.json'),JSON.stringify(results,null,2));}
console.log(JSON.stringify({passed:results.length}));
