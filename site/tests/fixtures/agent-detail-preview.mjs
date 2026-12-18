// Serve an already-built /fixture front end on loopback, backed only by disposable in-memory data.
// node tests/fixtures/agent-detail-preview.mjs /absolute/path/to/isolated/dist [port]
import { createServer } from 'node:http';
import { readFile, stat } from 'node:fs/promises';
import { extname, resolve, sep } from 'node:path';
import { pathToFileURL } from 'node:url';

export const example = 'fi-ap-supplier-open-items-key-date';
const title = { zh: '供应商截止日采购未清发票查询', en: 'Supplier open purchase invoices on a key date' };
const summary = {
  zh: '只读查询指定供应商在截止日仍未清的采购发票。按供应商、对象凭证类型及过账截止日期查询，公司代码可选。凭证类型：默认 RE；显式选择的类型决定本次查询范围。采购来源、已过账属性和历史未清状态仍须本轮证据支持。',
  en: 'Read open purchase invoices for a supplier on the key date. Select the supplier, document types and posting cutoff; company code is optional. Document types: The default is RE; explicitly selected types define the scope. Evidence must still establish purchasing origin, posting and historical open status.',
};
const snapshot = { id: 1, instance: 'offline-fixture', available: true, refreshing: false, stale: false, error_code: null, checked_at: '2026-12-08T00:00:00Z' };
const entry = id => ({ id, title, summary, version: '0.1.0', digest: 'fixture-only-revision', module: 'MM', catalog_revision: 1,
  lifecycle: { state: 'active', active_version: '0.1.0' }, validation: { verdict: 'PASS' }, publication_evidence: 'published',
  workflow_dependencies: [], management: { can_create_version: true, can_delete: false, delete_blockers: ['fixture_active'] } });
const mime = { '.html':'text/html; charset=utf-8', '.js':'text/javascript', '.mjs':'text/javascript', '.css':'text/css', '.woff2':'font/woff2', '.svg':'image/svg+xml', '.png':'image/png', '.json':'application/json' };

export async function serveDetailPreview(dist, port = 0) {
  dist = resolve(dist);
  const html = await readFile(resolve(dist, 'zh/agent-management/index.html'), 'utf8');
  if (!html.includes('/fixture') || html.includes('127.0.0.1:8765')) throw Error('Use an isolated build with PUBLIC_SAPBA_API_URL=/fixture');
  const drafts = new Map(), writes = [];
  const items = [entry(example),
    { ...entry('legacy-fixture'), module: 'FI', title: { zh:'历史样例', en:'Legacy fixture' }, lifecycle:{state:'inactive',active_version:null},
      publication_evidence:'legacy_runnable', validation:{verdict:'INCONCLUSIVE'}, management:{can_create_version:false,can_activate:false,activate_blockers:['agent_validation_pass_required'],can_delete:true} },
    { ...entry('pending-fixture'), title:{ zh:'待启用及长标题检验样例'.repeat(7), en:'LongUnbrokenAgentTitle'.repeat(9) }, version:'1.0.0',
      pending_activation:{version:'1.0.0',draft_id:'fixture_activation',can_activate:false,blockers:['agent_activation_state_unconfirmed']} },
    { ...entry('unknown-fixture'), title:{zh:'启用状态待核对',en:'Unconfirmed activation'}, latest_activation:{draft_id:'fixture_activation',operation_id:'fixture_op',status:'interrupted',activation_status:'unknown',version:'0.1.0'} },
  ];
  const op = items.at(-1).latest_activation;
  const server = createServer(async (req, res) => {
    const origin = 'http://127.0.0.1:' + server.address().port;
    res.setHeader('Cache-Control','no-store');
    res.setHeader('Content-Security-Policy',"connect-src 'self'; form-action 'none'; frame-src 'none'; object-src 'none'");
    const json = (v, status=200) => { res.writeHead(status,{'Content-Type':'application/json; charset=utf-8'}); res.end(JSON.stringify(v)); };
    try {
      if (req.headers.host !== new URL(origin).host) return json({},403);
      const path = decodeURIComponent(new URL(req.url,origin).pathname);
      if (req.method === 'GET') {
        if (path === '/fixture/requests') return json(writes);
        if (path === '/fixture/api/agents/catalog') return json({items,snapshot});
        if (path === '/fixture/api/authoring/agents') return json([...drafts.values()]);
        if (path === '/fixture/api/authoring/agents/fixture_activation') return json({activation_operation:op});
        if (path.startsWith('/fixture/api/authoring/agents/')) {
          const item = drafts.get(path.split('/').at(-1)); return json(item || {},item ? 200 : 404);
        }
        if (path.startsWith('/fixture/api/agents/')) {
          const item = items.find(i=>i.id===path.split('/').at(-1)); return json(item || {detail:'Offline fixture unavailable'},item ? 200 : 404);
        }
        if (path.startsWith('/fixture/')) return json({detail:'Not part of this offline preview'},404);
        let file = resolve(dist,'.'+path);
        if (file !== dist && !file.startsWith(dist+sep)) return json({},404);
        if ((await stat(file)).isDirectory()) file = resolve(file,'index.html');
        const body = await readFile(file);
        res.writeHead(200,{'Content-Type':mime[extname(file)] || 'application/octet-stream'}); return res.end(body);
      }
      if (req.headers.origin !== origin || !path.startsWith('/fixture/')) return json({},403);
      let str=''; for await (const chunk of req) { str+=chunk; if(str.length>4096) return json({},413); }
      const body=JSON.parse(str || '{}'); writes.push({method:req.method,path,body});
      const savedStep = /^\/fixture\/api\/authoring\/agents\/(preview_draft_\d+)\/ui-state$/.exec(path);
      if (req.method==='PUT' && savedStep && drafts.has(savedStep[1]) && body.lastStep==='purpose') {
        const draft = drafts.get(savedStep[1]); draft.ui_state = {last_step:body.lastStep};
        return json(draft.ui_state);
      }
      const agent=items[0];
      if (body.expectedVersion !== agent.version || body.expectedAgentHash !== agent.digest) return json({detail:'Fixture binding mismatch'},409);
      if (req.method==='POST' && path==='/fixture/api/agents/'+example+'/versions/draft' && ['patch','minor','major'].includes(body.bump)) {
        const target = {patch:'0.1.1',minor:'0.2.0',major:'1.0.0'}[body.bump], id='preview_draft_'+(drafts.size+1);
        drafts.set(id,{draft_id:id, agent_id:example, title, module:agent.module, status:'draft', source_type:'clone', revision:1, target_version:target,
          package:{manifest:{slug:example,title,summary,module:agent.module,version:target,execution:{inputSchema:{type:'object',properties:{}}}},readme:'Offline preview',rules:null},revisions:[],conversation:[]});
        return json({draft_id:id});
      }
      if (req.method==='PUT' && path==='/fixture/api/agents/'+example+'/catalog-module' && body.expectedCatalogRevision===agent.catalog_revision) {
        agent.module=body.module; return json({catalog_module:agent.module,catalog_revision:++agent.catalog_revision});
      }
      return json({detail:'This action is not enabled in the offline preview'},403);
    } catch { return json({},404); }
  });
  await new Promise((ok,fail)=>{server.once('error',fail);server.listen(port,'127.0.0.1',ok);});
  return server;
}
if (process.argv[1] && pathToFileURL(resolve(process.argv[1])).href === import.meta.url) {
  const server=await serveDetailPreview(process.argv[2], Number(process.argv[3] || 0));
  console.log('Isolated preview: http://127.0.0.1:'+server.address().port+'/zh/agent-management/?agent='+example);
}
