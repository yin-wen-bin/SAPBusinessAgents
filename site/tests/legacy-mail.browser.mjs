// Offline browser regression. The built page uses deterministic API fixtures.
import assert from "node:assert/strict";
import { mkdir, readFile, writeFile } from "node:fs/promises";
import { createRequire } from "node:module";
import path from "node:path";

const { chromium } = createRequire(import.meta.url)(process.env.SAPBA_PLAYWRIGHT_MODULE || "playwright");
const dist = path.resolve(process.env.SAPBA_BROWSER_DIST || "dist");
const output = path.resolve(process.env.SAPBA_BROWSER_REPORT || "../.local-data/plugin-management/browser");
await mkdir(output, { recursive: true });
const browser = await chromium.launch({ headless: true, channel: "msedge" });
const results = [];
try {
  for (const locale of ["zh", "en"]) for (const width of [1440, 768, 678, 390]) {
    const context = await browser.newContext({ viewport: { width, height: width === 678 ? 686 : 1000 } });
    const page = await context.newPage();
    const errors = [];
    page.on("pageerror", (error) => errors.push(error.message));
    let discard = false;
    page.on("dialog", (dialog) => discard ? dialog.accept() : dialog.dismiss());
    page.setDefaultTimeout(30000);
    await page.addInitScript(() => {
      const core = { plugin_id: "embedded-sap-odata", version: "2.0.0", name: { zh: "内嵌 SAP 只读连接器", en: "Embedded SAP Read-only Provider" },
        publisher: "SAPBusinessAgents", enabled: true, status: "ready", managed: false, can_disable: false,
        capabilities: [{ capability: "sap_read.v2", operations: ["health"] }], permissions: { sap_read: true }, health: { ok: true } };
      const definition = { plugin_id: "fixture-display", name: { zh: "显示测试", en: "Example display" },
        publisher: "SAPBusinessAgents", capabilities: [{ capability: "display.v1", operations: ["render"] }], permissions: { sap_read: true }, managed: true };
      const state = { installed: false, enabled: false, version: "1.0.0", rollback: null, busy: false, failNext: null, calls: [], reads: [], evals: [],
        settings: { mode: "shadow", provider_id: "codex", model: null, reasoning_effort: null, concurrency: 1 } };
      const connection = {connection_id:"inbox", display_name:"Outlook", catalog_id:"mail-server", native_id:"mail-server",
        backend_id:"fixture", provider_id:"codex", enabled:true, status:"ready", ready:true, callable:true, source_kind:"mcp_server",
        bindings:[], health_status:"healthy", auth_status:"logged_in",workflow_reference_count:2};
      state.connections = [];
      state.queries = [];
      window.pluginFixture = state;
      const plugin = () => ({ ...definition, installed: true, enabled: state.enabled, version: state.version,
        rollback_version: state.rollback, status: state.enabled ? "ready" : "disabled", busy: state.busy, health: { ok: true }, can_disable: true });
      window.fetch = async (url, options = {}) => {
        const endpoint = new URL(url, location.href).pathname;
        state.queries.push(new URL(url,location.href).search);
        const method = options.method || "GET";
        const body = options.body ? JSON.parse(options.body) : undefined;
        let value;
        if (method === "GET") state.reads.push(endpoint);
        if (state.mailTimeout && endpoint === "/api/plugins/connections") {
          state.mailTimeout = false;
          throw new DOMException("Mail status timed out", "TimeoutError");
        }
        if (endpoint === state.failRead) {
          state.failRead = null;
          return new Response(JSON.stringify({ detail: { code: "temporary_error" } }), { status: 503 });
        }
        const catalogRequest = endpoint === "/api/plugins/catalog" || endpoint === "/api/plugins/catalog/refresh";
        if (catalogRequest && state.timeoutCatalog) {
          state.timeoutCatalog = false;
          throw new DOMException("Catalog timed out", "TimeoutError");
        }
        if (method !== "GET" && !catalogRequest) {
          state.calls.push({ endpoint, method, body, headers: options.headers });
          if (state.failNext && endpoint.endsWith("/installation")) {
            const code = state.failNext;
            state.failNext = null;
            return new Response(JSON.stringify({ detail: { code } }), { status: 409 });
          }
          if (endpoint.endsWith("/installation")) {
            if (method === "DELETE") { state.installed = false; state.enabled = false; }
            else {
              if (body.action === "upgrade" || body.action === "rollback") state.rollback = state.version;
              state.installed = true;
              state.version = body.version;
            }
            value = state.installed ? plugin() : { plugin_id: "fixture-display", installed: false };
          } else if (endpoint.endsWith("/fixture-display/enabled")) {
            state.enabled = body.enabled;
            value = plugin();
          } else if (endpoint.endsWith("/fixture-display/settings")) {
            state.settings = body;
            value = { settings: state.settings, installed: true, enabled: state.enabled, runtime: { available: true } };
          } else if (endpoint.endsWith("/health")) value = { plugin: plugin(), health: { ok: true } };
          else if (endpoint.endsWith("/verify")) value = { ok: true };
          else if (endpoint === "/api/fixture-displays") {
            state.evals = [{ split: body.split, status: "running", eval_id: "trial" }];
            value = state.evals[0];
          }
          else if (endpoint.endsWith("/rescan")) value = { items: [core, ...(state.installed ? [plugin()] : [])], errors: [] };
          else if (endpoint.endsWith("/mail-server/connect")) {
            state.connections.push(connection);
            value = {connection};
          } else if (endpoint.includes("/bindings/mail.v1/")) {
            await new Promise(resolve => setTimeout(resolve, 60));
            const operation = endpoint.split("/").pop();
            connection.bindings.push({...body, operation, schema_hash:body.expected_schema_hash});
            value = {binding:connection.bindings.at(-1)};
          } else if (endpoint.endsWith("/inbox/refresh")) value = {connection};
          else if (endpoint.endsWith("/inbox/enabled")) {
            if (options.headers["X-SAPBA-CSRF"] !== "local-token" || (!body.enabled && body.impact_digest !== "digest")) throw new Error("Missing confirmation");
            connection.enabled = connection.ready = body.enabled;
            value = {connection};
          }
          else throw new Error(`Unexpected fixture mutation ${method} ${endpoint}`);
        } else if (endpoint === "/api/security/csrf") value = {csrf_token:"local-token"};
        else if (endpoint === "/api/plugins/mail/providers") value = {enabled:true,items:[{provider:"gmail",configured:false},{provider:"qq",configured:true}]};
        else if (endpoint === "/api/plugins/connections") value = {items: state.connections};
        else if (endpoint === "/api/plugins/mail/state") value = {enabled:true,revision:0,impact:{items:[],digest:"digest"}};
        else if (endpoint === "/api/plugins") value = [
          {...core, status:"degraded", health:{ok:false,validation_issues:[{code:"sap_base_url_missing"}]}},
          {...core, plugin_id:"codex-runtime",name:{zh:"Agent Runtime 路由",en:"Agent Runtime Router"}},
          {...core, plugin_id:"sapskillhub",name:{zh:"SAPSkillhub 只读技能",en:"SAPSkillhub Read-only Skills"}},
          {...core, plugin_id:"business-agent-catalog",name:{zh:"业务 Agent 包",en:"Business Agent Packages"}},
          { ...core, plugin_id: "future-plugin", name: { en: "Future", zh: "新插件" }, can_disable: true, status: "failed", error: { code: "fixture_error" } },
          ...(state.installed ? [plugin()] : [])];
        else if (endpoint === "/api/plugins/local-releases") value = { items: ["1.0.0", "1.1.0"].map((version) => ({ ...definition, version })), errors: [] };
        else if (endpoint === "/api/plugins/setup-options") value = { items: [{ enabled: true, runtime_provider_id: "codex", find_available_apps:true,
          modes: [{ id: "runtime_app" }, { id: "http_mcp" }] },
          {enabled:true,runtime_provider_id:"workbuddy", modes:[{id:"runtime_app"}]}] };
        else if (endpoint === "/api/plugins/runtime-adapters") value = { items: [{ runtime_provider_id: "codex", integration_backend_id: "fixture",
          source_status: state.sourceFailure ? {app:{status:"error"}} : {} }] };
        else if (catalogRequest) {
          const query = new URL(url, location.href).searchParams;
          if (method === "POST") {
            if (!endpoint.endsWith("/refresh") || !query.get("runtime_provider_id") || query.get("capability") !== "mail.v1") {
              throw new Error("Catalog refresh must be scoped");
            }
            state.refreshes = (state.refreshes || 0) + 1;
          }
          if (state.slowCatalog) await new Promise(resolve=>setTimeout(resolve,350));
          value = { items: query.get("source_kind")==="app" ? [
            { catalog_id:"optional-app", source_kind:"app", runtime_provider_id:"codex", name:"Outlook", installed:false,
              installable:true, capabilities:[{capability:"mail.v1",operations:[]}] }
          ] : state.emptyCatalog ? [] : [
          { catalog_id: "mail-app", native_id: "mail-app", source_kind: "app", runtime_provider_id: "codex", name: "Mail App",
            capabilities: [{ capability: "mail.v1", operations: ["search"] }] },
          { catalog_id: "mail-server", integration_backend_id: "fixture", native_id: "mail-server", name: "Mail Server", source_kind: "mcp_server",
            runtime_provider_id: "codex", capabilities: [{ capability: "mail.v1", operations: ["read"] }],
            tools: state.emptyTools ? [] : [
              {native_tool:"read_mail", mail_operation:"read", schema_hash:"r1"},
              {native_tool:"search_mail", mail_operation:"search", schema_hash:"s1"},
              {native_tool:"list_mail", mail_operation:"search", schema_hash:"s2"},
              {native_tool:"send_mail", mail_operation:"send", schema_hash:"s3"}
            ], compatibility: { supported:true, blockers: [] } },
          { catalog_id: "other", native_id: "other", source_kind: "mcp_server", runtime_provider_id: "workbuddy",
            name: "WorkBuddy mail", compatibility:{supported:false}, capabilities: [{ capability: "mail.v1", operations: ["read"] }] },
          { source_kind: "local_plugin", native_id: "local", capabilities: [{ capability: "mail.v1", operations: ["read"] }] }
        ] };
        } else value = { items: [], next_offset: null };
        return new Response(JSON.stringify(value), { status: 200, headers: { "Content-Type": "application/json" } });
      };
    });
    await page.route("**/*", async (route) => {
      const url = new URL(route.request().url());
      if (url.origin !== "http://127.0.0.1:4339") return route.abort();
      const relative = url.pathname.replace(/^\/SAPBusinessAgents\//, "/");
      const file = path.resolve(dist, (relative.endsWith("/") ? relative + "index.html" : relative).replace(/^\//, ""));
      if (!file.startsWith(dist + path.sep)) return route.abort();
      try {
        const type = file.endsWith(".html") ? "text/html" : file.endsWith(".css") ? "text/css" : file.endsWith(".woff2") ? "font/woff2" : "text/javascript";
        return route.fulfill({ body: await readFile(file), contentType: type });
      } catch { return route.abort(); }
    });
    await page.goto(`http://127.0.0.1:4339/${locale}/plugins/`);
    const card = page.locator('[data-platform-plugin="fixture-display"]');
    const action = (name) => card.locator(`[data-plugin-action="${name}"]`);
    const locate = (key) => page.locator("[data-" + key + "]");
    const view = (key) => page.locator('[data-drawer-tab="' + key + '"]');
    const closed = () => locate("plugin-drawer").waitFor({ state: "hidden" });
    const checkWidth = async () => {
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth), false);
    };
    const failRead = (endpoint) => page.evaluate((value) => { window.pluginFixture.failRead = value; }, endpoint);
    const reads = () => page.evaluate(() => window.pluginFixture.reads);
    await action("install").waitFor();
    await checkWidth();
    assert.deepEqual((await reads()).sort(), ["/api/plugins", "/api/plugins/connections", "/api/plugins/local-releases"]);
    assert.equal(await card.count(), 1);
    assert.equal(await page.locator("[data-platform-plugin]").count(), 2);
    assert.equal(await page.locator("[data-service]:visible").count(), 2);
    assert.equal(await page.locator('[data-count="extensions"]').textContent(), "4");
    assert.equal(await page.locator('[data-count="core"]').textContent(), "4");
    assert.equal(await page.locator('[data-section="extensions"]').getAttribute("aria-pressed"), "true");
    await page.locator('[data-section="core"]').click();
    assert.equal(await page.locator("[data-platform-plugin]").count(), 4);
    assert.equal(await page.locator("[data-platform-plugin] summary").count(), 0);
    for (const core of await page.locator("[data-platform-plugin]").all()) {
      assert.deepEqual(await core.locator("button").evaluateAll(nodes => nodes.map(n => n.dataset.pluginAction).sort()), ["details","health"]);
    }
    assert(!(await reads()).some(x=>x.includes("catalog")));
    await page.screenshot({path:path.join(output,locale + "-" + width + "-core.png"),fullPage:true});
    await locate("plugin-filter").selectOption("unconfigured");
    assert.equal(await page.locator("[data-platform-plugin]").count(), 1);
    await page.locator('[data-plugin-action="details"]').click();
    assert.match(await locate("plugin-details").textContent(), /sap_base_url_missing/);
    assert.equal(await locate("plugin-details").locator("button, input, select").count(), 0);
    await page.keyboard.press("Escape");
    await closed();
    await checkWidth();
    await page.locator('[data-section="extensions"]').click();
    assert.equal(await page.locator("h1").textContent(), locale === "zh" ? "插件管理" : "Plugin management");
    assert.equal(await page.locator('[data-platform-plugin="embedded-sap-odata"] [data-plugin-action="toggle"]').count(), 0);
    assert.equal(await page.locator('[data-platform-plugin="embedded-sap-odata"] [data-plugin-action="uninstall"]').count(), 0);
    assert.equal(await locate("quality-settings").isVisible(), false);
    await locate("plugin-search").fill("FIXTURE-DISPLAY");
    assert.equal(await locate("plugin-count").textContent(), "1 / 4");
    await locate("plugin-filter").selectOption("installed");
    assert(await locate("plugin-empty").isVisible());
    await locate("plugin-clear").click();
    await locate("plugin-search").fill(locale === "zh" ? "新插件" : "future");
    await locate("plugin-filter").selectOption("error");
    assert.equal(await page.locator("[data-platform-plugin]").count(), 1);
    await page.locator('[data-plugin-action="details"]').click();
    assert.match(await locate("plugin-details").textContent(), /fixture_error/);
    assert.equal(await view("settings").count(), 0);
    await page.keyboard.press("Escape");
    await closed();
    assert.equal(await page.evaluate(() => document.activeElement.dataset.pluginAction), "details");
    await locate("plugin-clear").click();
    await action("details").click();
    await page.keyboard.press("Escape");
    await closed();
    await checkWidth();
    await page.screenshot({ path: path.join(output, locale + "-" + width + "-complete.png"), fullPage: true });
    const calls = await page.evaluate(() => window.pluginFixture.calls);
    assert(calls.every((call) => call.headers["X-SAPBA-Action"] === "plugin-lifecycle"));
    assert.equal(await locate("mail-advanced").count(), 0);
    assert.equal(await page.locator('[data-service="mail.v1"] footer button').count(), 2);
    assert.equal(await page.locator('[data-mail-toggle]').count(), 1);
    assert.equal(await page.locator('[data-service="mail.v1"] button:visible').count(), 3);
    assert.equal(await page.locator('[data-service="wecom"] button').count(),0);
    await locate("mail-manage").click();
    await page.locator('[data-mail-connections] .plugin-mail-empty').waitFor();
    assert(!(await reads()).some(x=>x.includes("catalog")));
    await locate("add-mail").click();
    await page.locator("#platform-mail .pm-compat summary").click();
    await page.locator("#platform-mail .pm-compat button").click();
    await page.locator('[data-mail-app] option').first().waitFor({state:"attached"});
    assert.equal(await locate("mail-app").inputValue(), "mail-app");
    assert.equal(await locate("mail-app").locator("option").count(), 2);
    assert.equal(await locate("mcp-setup").isVisible(), false);
    await locate("custom-mail").locator("summary").click();
    assert(await locate("mcp-setup").isVisible());
    assert.match(await locate("setup-panel").textContent(), /config.toml/);
    assert.equal(await page.locator('[name="auth_mode"]').inputValue(), "oauth");
    await page.locator('[name="auth_mode"]').selectOption("bearer_env");
    assert(await locate("env-field").isVisible());
    await checkWidth();
    await locate("cancel-setup").click();
    await locate("add-mail").click();
    await page.locator("#platform-mail .pm-compat summary").click();
    await page.locator("#platform-mail .pm-compat button").click();
    await locate("mail-app").selectOption("mail-server");
    assert.equal((await reads()).filter(x=>x.endsWith("/catalog")).length,1);
    await locate("submit-setup").click();
    const form = page.locator(".mail-permissions");
    await form.waitFor();
    assert(await form.locator('[name="read"]').isChecked());
    assert(!await form.locator('[name="search"]').isChecked());
    assert(!await form.locator('[name="send"]').isChecked());
    assert.equal(await form.locator("select").inputValue(),"");
    await form.locator("select").selectOption("search_mail");
    assert(await form.locator('[name="search"]').isChecked());
    assert.equal(await page.evaluate(()=>window.pluginFixture.connections[0].bindings.length),0);
    await form.scrollIntoViewIfNeeded();
    await page.screenshot({path:path.join(output,locale + "-" + width + "-permissions.png")});
    await form.evaluate(f => { f.requestSubmit(); f.requestSubmit(); });
    await page.waitForFunction(()=>window.pluginFixture.connections[0].bindings.length===2);
    await form.waitFor({state:"hidden"});
    assert.deepEqual(await page.evaluate(()=>window.pluginFixture.connections[0].bindings.map(b=>b.native_tool)),["search_mail","read_mail"]);
    assert(await page.evaluate(()=>window.pluginFixture.queries.some(q=>q.includes("capability=mail.v1&runtime_provider_id=codex"))));
    await page.locator(".mail-more summary").click();
    await page.locator(".mail-more button").first().click();
    await form.waitFor();
    assert.match(await form.textContent(),/read_mail/);
    assert(!await form.locator('[name="send"]').isChecked());
    await checkWidth();
    await page.locator("#mail-management").screenshot({ path: path.join(output, locale + "-" + width + "-mail.png") });
    discard=true;
    await page.locator(".mail-more button").last().click();
    await locate("permissions").waitFor({state:"detached"});
    await page.locator(".mail-more summary").click();
    discard=true;
    await page.locator(".mail-more button").last().click();
    await locate("permissions").waitFor();
    await page.locator(".plugin-mail-connection-actions > button").first().click();
    await page.waitForFunction(()=>window.pluginFixture.calls.some(c=>c.endpoint.endsWith("/inbox/refresh")));
    assert.equal(await page.evaluate(()=>window.pluginFixture.calls.filter(c=>c.endpoint.endsWith("/refresh")).length),1);
    await page.locator('[data-section="core"]').click();
    await page.goBack();
    await page.locator("#mail-management").waitFor();
    await page.goForward();
    await page.locator('[data-platform-plugin="embedded-sap-odata"]').waitFor();
    const url = "http://127.0.0.1:4339/" + locale + "/plugins/";
    await page.goto(url+"?tab=platform");
    await page.locator('[data-platform-plugin="codex-runtime"]').waitFor();
    await page.goto(url+"?tab=platform&plugin=quality-eval&view=reviews");
    await locate("mail-toggle").waitFor();
    await closed();
    await page.goto(url+"#quality-title");
    await locate("mail-toggle").waitFor();
    await closed();
    assert(!(await reads()).some(x=>x.includes("quality")));
    await page.goto(url+"?tab=external");
    await page.locator("#mail-management").waitFor();
    await page.goto(url+"?tab=extensions&capability=mail.v1");
    await page.locator("#mail-management").waitFor();
    const catalogStatus = locate("app-status");
    const retry = locate("retry-catalog");
    const checkStopped = async () => {
      assert.doesNotMatch(await locate("setup-panel").innerText(),/正在读取|Loading…/);
      assert.equal(await locate("mail-app").getAttribute("aria-busy"),"false");
      assert(await locate("mail-app").isDisabled());
      assert(await locate("submit-setup").isDisabled());
      assert(await retry.isEnabled());
    };
    await failRead("/api/plugins/setup-options");
    await locate("add-mail").click();
    await page.locator("#platform-mail .pm-compat summary").click();
    await page.locator("#platform-mail .pm-compat button").click();
    await locate("runtime-blocker").getByText(/无法读取运行环境|Unable to load Runtimes/).waitFor();
    await checkStopped();
    await page.evaluate(()=>{ window.pluginFixture.timeoutCatalog=true; });
    await retry.click();
    await catalogStatus.getByText(/超时|timed out/).waitFor();
    await checkStopped();
    await locate("setup-panel").screenshot({path:path.join(output,locale+"-"+width+"-timeout.png")});
    assert.equal(await locate("runtime-blocker").textContent(),"");
    assert.match(await retry.textContent(),/重试|Retry/);
    await failRead("/api/plugins/catalog/refresh");
    await retry.click();
    await catalogStatus.getByText(/无法读取邮件服务|Unable to load mail services/).waitFor();
    await checkStopped();
    await locate("custom-mail").locator("summary").click();
    await page.locator("[data-submit-setup]:enabled").waitFor();
    assert(await locate("submit-setup").isEnabled());
    await locate("custom-mail").locator("summary").click();
    await page.locator("[data-submit-setup]:disabled").waitFor();
    await checkStopped();
    await page.evaluate(()=>{ window.pluginFixture.emptyCatalog=true; });
    await retry.click();
    await catalogStatus.getByText(/未发现|No compatible/).waitFor();
    await checkStopped();
    await page.evaluate(()=>{ window.pluginFixture.sourceFailure=true; });
    await retry.click();
    await catalogStatus.getByText(/无法读取邮件服务|Unable to load mail services/).waitFor();
    await checkStopped();
    await page.evaluate(()=>{ window.pluginFixture.emptyCatalog=false; });
    await retry.click();
    await locate("runtime-blocker").getByText(/部分来源|Some sources/).waitFor();
    assert(await locate("mail-app").isEnabled());
    await page.evaluate(()=>{window.pluginFixture.sourceFailure=false; window.pluginFixture.slowCatalog=true;});
    await retry.click();
    assert.equal(await locate("mail-app").getAttribute("aria-busy"),"true");
    assert(await retry.isDisabled());
    await locate("setup-runtime").selectOption("workbuddy");
    await page.waitForFunction(()=>document.querySelector("[data-mail-app]").value==="other");
    assert.equal(await locate("runtime-blocker").textContent(),"");
    assert.equal(await page.evaluate(()=>window.pluginFixture.refreshes),4);
    await page.evaluate(()=>{window.pluginFixture.slowCatalog=false;});
    await failRead("/api/plugins/runtime-adapters");
    await locate("setup-runtime").selectOption("codex");
    await locate("runtime-blocker").getByText(/部分来源|Some sources/).waitFor();
    assert.equal(await locate("mail-app").locator("option").count(),2);
    assert.doesNotMatch(await catalogStatus.textContent(),/无法读取|Unable to load/);
    await retry.click();
    await locate("mail-app").selectOption("mail-server");
    assert.equal(await locate("runtime-blocker").textContent(),"");
    await locate("more-apps").click();
    await page.locator('[data-mail-app] option[value=optional-app]').waitFor({state:"attached"});
    assert.equal(await locate("mail-app").inputValue(),"mail-server");
    assert.equal(await page.evaluate(()=>window.pluginFixture.calls.length),0);
    await checkWidth();
    await locate("cancel-setup").click();
    await page.goto(url+"?capability=mail.v1&operation=read&runtime=codex&workflowDraft=d1&gap=g1");
    await page.locator("#mail-management").waitFor();
    assert.match(await locate("mail-context").textContent(), /codex/);
    await page.evaluate(()=>{ window.pluginFixture.slowCatalog = true; });
    await locate("add-mail").click();
    await page.locator("#platform-mail .pm-compat summary").click();
    await page.locator("#platform-mail .pm-compat button").click();
    await page.waitForFunction(()=>window.pluginFixture.reads.includes("/api/plugins/catalog"));
    assert.equal(await locate("setup-runtime").inputValue(), "codex");
    assert.equal(await locate("setup-runtime").locator('option[value="workbuddy"]').evaluate(option => option.disabled), true);
    await locate("cancel-setup").click();
    await page.waitForTimeout(400);
    assert(!await locate("setup-panel").isVisible());
    await page.locator('[data-section="core"]').click();
    assert.equal(new URL(page.url()).searchParams.get("gap"), "g1");
    assert.equal(new URL(page.url()).searchParams.get("workflowDraft"), "d1");
    await page.locator('[data-section="extensions"]').click();
    await card.waitFor();
    await page.evaluate(()=>{ window.pluginFixture.mailTimeout = true; });
    await locate("mail-manage").click();
    await page.locator("[data-mail-connections] button").waitFor();
    await page.locator('[data-section="core"]').click();
    await page.locator('[data-platform-plugin="business-agent-catalog"]').waitFor();
    assert.match(await page.locator("a[data-language-link]").getAttribute("href"), /tab=core/);
    await page.locator('[data-section="extensions"]').click();
    await action("install").waitFor();
    await page.goto(url);
    await card.waitFor();
    await page.evaluate(()=> {
      const state = window.pluginFixture;
      state.connections = [{connection_id:"expired",display_name:"Expired",provider_id:"codex",
        enabled:true,status:"authentication_required",auth_status:"expired",source_kind:"mcp_server",
        ready:false,callable:true,bindings:[]}];
    });
    await locate("mail-manage").click();
    await page.locator('[data-connection-id="expired"]').waitFor();
    await page.locator(".mail-more summary").click();
    assert.match(await page.locator(".mail-more").textContent(), /重新授权|Reauthorize/);
    assert.equal(await locate("permissions").count(),0);
    await locate("add-mail").click();
    await page.locator("#platform-mail .pm-compat summary").click();
    await page.locator("#platform-mail .pm-compat button").click();
    await locate("custom-mail").locator("summary").click();
    await page.locator('[name="native_id"]').fill("codex-only");
    assert.equal(await page.locator('[name="native_id"]').inputValue(), "codex-only");
    await page.locator('[name="url"]').fill("https://example.invalid/private");
    await locate("setup-runtime").selectOption("workbuddy");
    await page.waitForFunction(()=>document.querySelector("[data-mail-app]").value==="other");
    assert.equal(await locate("mail-app").locator("option").count(),1);
    assert(await locate("submit-setup").isDisabled());
    await locate("setup-runtime").selectOption("codex");
    await page.waitForFunction(()=>document.querySelector("[data-mail-app]").value==="mail-app");
    assert.equal(await locate("mail-app").locator("option").count(),2);
    assert.equal(await page.locator('[name="native_id"]').inputValue(), "");
    assert.equal(await page.locator('[name="url"]').inputValue(), "");
    await page.goto(url);
    await action("install").waitFor();
    await page.evaluate(()=>{ window.pluginFixture.emptyTools = true; });
    await locate("add-mail").click();
    await page.locator("#platform-mail .pm-compat summary").click();
    await page.locator("#platform-mail .pm-compat button").click();
    await locate("mail-app").selectOption("mail-server");
    await locate("submit-setup").click();
    await form.waitFor();
    assert.equal(await form.locator("input:disabled").count(), 3);
    assert(await form.locator("button").isDisabled());
    assert.match(await form.textContent(), /暂不可用|Unavailable/i);
    assert.deepEqual(errors, []);
    results.push({ locale, width, status: "passed", mode: "offline", assertions: "legacy routes, linked inbox, core protection, mail discovery timeout, retry, partial results and runtime switch", mutation_count: calls.length });
    await context.close();
  }
} finally {
  await browser.close();
  await writeFile(path.join(output, "results.json"), JSON.stringify({ mode: "offline", results }, null, 2));
}
console.log(JSON.stringify({ mode: "offline", passed: results.length }));
