import test from "node:test";
import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import path from "node:path";
import { loadAgentCatalog } from "../scripts/generate-agent-catalog.mjs";

const readPage = (...segments) => readFile(path.join(process.env.SAPBA_BROWSER_DIST || "dist", ...segments, "index.html"), "utf8");
const readManifest = async (module, slug) =>
  JSON.parse(await readFile(path.join("..", "agents", module, slug, "agent.json"), "utf8"));

test("acceptance labels use recorded mode and preserve documentation-reuse provenance", async () => {
  for (const agent of loadAgentCatalog(undefined, { includeInactive: false })) {
    if (!agent.validation) continue;
    for (const lang of ["zh", "en"]) {
      const html = await readPage(lang, "agents", agent.module, agent.slug);
      const profile = html.match(/<section[^>]*id="agent-profile"[\s\S]*?<\/section>/)?.[0];
      assert.ok(profile, agent.slug);
      if (agent.validation.documentationReuse) {
        assert.ok(profile.includes(lang === "zh" ? "复用原版本验收" : "Original acceptance reused"));
      } else if (agent.validation.acceptanceMode !== "three_stage" || agent.validation.verdict !== "PASS") {
        assert.doesNotMatch(profile, /三级验收通过|Three-stage acceptance passed/);
      }
      if (lang === "zh") assert.doesNotMatch(profile, /Three-stage live acceptance passed|Live acceptance passed/);
    }
  }
});

test("static catalog renders every active Agent in both languages", async () => {
  const activeAgents = loadAgentCatalog(undefined, { includeInactive: false });
  for (const lang of ["zh", "en"]) {
    const html = await readPage(lang);
    assert.equal((html.match(/data-agent-id="/g) ?? []).length, activeAgents.length);
    for (const agent of activeAgents) {
      assert.ok(html.includes(`data-agent-id="${agent.module}/${agent.slug}"`), `${lang} catalog is missing ${agent.slug}`);
      assert.ok(html.includes(`/SAPBusinessAgents/${lang}/agents/${agent.module}/${agent.slug}/`), `${lang} catalog link is missing ${agent.slug}`);
      await assert.doesNotReject(() => readPage(lang, "agents", agent.module, agent.slug));
    }
    assert.match(html, /class="odata-version-tag">V2</);
    assert.doesNotMatch(html, new RegExp(`href="/${lang}/`));
  }
  const zh = await readPage("zh");
  assert.match(
    zh,
    /<div class="sidebar-footer">\s*<a href="https:\/\/github\.com\/yin-wen-bin\/SAPBusinessAgents"[^>]*aria-label="GitHub">\s*GitHub\s*<\/a>/,
  );
  assert.doesNotMatch(zh, /贡献指南/);
  assert.doesNotMatch(zh, /<a class="header-link"[^>]*aria-label="GitHub"/);
});

test("CO detail pages render the exact manifest execution workflows", async () => {
  for (const slug of [
    "cost-center-expense-anomaly",
    "co-month-end-allocation-settlement",
    "product-cost-variance",
    "budget-rolling-forecast",
    "internal-order-project-control",
  ]) {
    const zh = await readPage("zh", "agents", "CO", slug);
    const en = await readPage("en", "agents", "CO", slug);
    const manifest = await readManifest("CO", slug);
    assert.equal((zh.match(/class="workflow-step"/g) ?? []).length, manifest.execution.steps.length);
    assert.equal((en.match(/class="workflow-step"/g) ?? []).length, manifest.execution.steps.length);
    assert.match(zh, /Embedded SAP OData Provider/);
    for (const skillStep of manifest.execution.steps.filter((step) => step.executor === "skill")) {
      assert.match(zh, new RegExp(skillStep.skillId));
    }
    assert.ok(zh.includes(manifest.validation.reportPath), `${slug} acceptance report link is missing`);
  }
});

test("affected Agent run forms render input titles in the selected language", async () => {
  const cases = [
    ["CO", "budget-rolling-forecast", ["会计年度", "成本中心", "当前期间", "计划类别", "风险阈值（%）"], ["Fiscal Year", "Cost Center", "Current Period", "Planning Category", "Risk Threshold Pct"]],
    ["CO", "co-month-end-allocation-settlement", ["会计年度", "控制范围", "会计期间", "内部订单", "分配循环"], ["Fiscal Year", "Controlling Area", "Period", "Internal Order", "Allocation Cycle"]],
    ["CO", "cost-center-expense-anomaly", ["会计年度", "控制范围", "成本中心", "起始期间", "结束期间", "计划类别", "差异阈值（%）"], ["Fiscal Year", "Controlling Area", "Cost Center", "Period From", "Period To", "Planning Category", "Variance Threshold Pct"]],
    ["MM", "supplier-performance-risk", ["开始日期", "结束日期"], ["Date From", "Date To"]],
  ];

  for (const [module, slug, zhTitles, enTitles] of cases) {
    const zh = await readPage("zh", "agents", module, slug);
    const en = await readPage("en", "agents", module, slug);
    const zhForm = zh.match(/<form class="agent-run-form"[\s\S]*?<\/form>/)?.[0] ?? "";
    const enForm = en.match(/<form class="agent-run-form"[\s\S]*?<\/form>/)?.[0] ?? "";
    for (const title of zhTitles) {
      assert.ok(zhForm.includes(`<span>${title}</span>`), `${slug} zh form is missing ${title}`);
      assert.ok(!enForm.includes(`<span>${title}</span>`), `${slug} en form contains ${title}`);
    }
    for (const title of enTitles) {
      assert.ok(enForm.includes(`<span>${title}</span>`), `${slug} en form is missing ${title}`);
      assert.ok(!zhForm.includes(`<span>${title}</span>`), `${slug} zh form contains ${title}`);
    }
  }
});

test("new MM detail pages render exact steps and fail-closed validation metadata", async () => {
  for (const slug of [
    "material-shortage-procurement-response",
    "inventory-health-balancing",
    "intelligent-sourcing-rfq",
    "supplier-performance-risk",
  ]) {
    const zh = await readPage("zh", "agents", "MM", slug);
    const manifest = await readManifest("MM", slug);
    assert.equal((zh.match(/class="workflow-step"/g) ?? []).length, manifest.execution.steps.length);
    assert.match(zh, /Embedded SAP OData Provider/);
    assert.match(zh, /sap-adt-table-export/);
    assert.match(zh, /验收通过/);
    assert.match(zh, /three-stage-live-acceptance\.md/);
    assert.match(zh, /class="odata-version-badge">V2</);
  }
});

test("catalog reclassification keeps the repository path as a redirect", async () => {
  const canonical = await readPage("zh", "agents", "MM", "mm-po-gr-status");
  const legacy = await readPage("zh", "agents", "Common", "mm-po-gr-status");
  assert.match(canonical, /采购订单入库状态检查/);
  assert.match(legacy, /url=\/SAPBusinessAgents\/zh\/agents\/MM\/mm-po-gr-status\//);
});

test("role matching assistant renders description and document input modes", async () => {
  const zh = await readPage("zh", "agents", "Common", "role-agent-matching");
  const en = await readPage("en", "agents", "Common", "role-agent-matching");
  const component = await readFile(path.join("src", "components", "RoleMatchingAssistant.tsx"), "utf8");
  assert.match(zh, /运行岗位匹配助理/);
  assert.match(zh, /岗位描述文字和\/或本地文件或目录路径/);
  assert.match(zh, /用户描述与正式文档来源分开标记/);
  assert.match(en, /Run role-matching assistant/);
  assert.match(en, /Role description text and\/or local file or directory paths/);
  assert.match(component, /使用当前完整目录重新匹配/);
  assert.match(component, /已排除候选/);
  assert.match(component, /Rematch using the complete current catalog/);
  assert.doesNotMatch(zh, /执行这个 Agent/);
});

test("fixed Agent lifecycle management is available in both languages", async () => {
  const zh = await readPage("zh", "agent-management");
  const en = await readPage("en", "agent-management");
  const component = await readFile(path.join("src", "components", "AgentManagementCenter.tsx"), "utf8");
  const workbench = await readFile(path.join("src", "components", "AgentDraftWorkspace.tsx"), "utf8");
  const globalStyles = await readFile(path.join("src", "styles", "global.css"), "utf8");
  const draftStyles = await readFile(path.join("src", "styles", "agent-draft.css"), "utf8");
  assert.match(zh, /Agent 管理中心/);
  assert.match(en, /<title>Agent management — SAP Business Agents<\/title>/);
  for (const [locale, html] of [["zh", zh], ["en", en]]) {
    assert.match(html, new RegExp(`class="header-link" href="/SAPBusinessAgents/${locale}/ask/"`));
    assert.match(html, /AgentManagementCenter\.[\w-]+\.js/);
    assert.equal((html.match(/<select/g) || []).length, 0);
    assert.doesNotMatch(html, /agent-tabs|agent-create-form/);
  }
  assert.match(component, /onClick=\{\(\) => setShowCreate\(\(value\) => !value\)\}/);
  assert.match(component, /showCreate && <section className="agent-panel agent-create-panel"/);
  assert.match(component, /<select value=\{createSource\}/);
  assert.match(component, /\/catalog-module/);
  assert.match(component, /expectedCatalogRevision/);
  assert.match(workbench, /保存所属模块/);
  for (const label of ["明确用途", "设置查询条件与输出", "确认处理逻辑", "试运行", "正式验收", "审核与发布"]) assert.match(workbench, new RegExp(label));
  assert.match(workbench, /结果结构预览/);
  assert.match(component, /创建新版本/);
  assert.match(component, /GET-only 真机验证/);
  assert.match(component, /发布并启用/);
  assert.match(component, /永久删除/);
  assert.match(workbench, /validation-report/);
  assert.match(component, /expectedAgentHash/);
  assert.match(workbench, /validationReportDigest/);
  assert.match(workbench, /详细变更信息/);
  assert.match(draftStyles, /\.agent-steps\.draft-wizard-nav button\.active\s*\{[^}]*color: var\(--color-primary\);/);
  const assistant = await readFile(path.join("src", "components", "WorkAssistant.tsx"), "utf8");
  assert.match(zh, /data-open-work-assistant/);
  assert.match(en, /data-open-work-assistant/);
  assert.match(assistant, /id="work-assistant-message"/);
  assert.match(assistant, /className="work-pick-notes"/);
  assert.doesNotMatch(workbench, /draft-assistant-toggle|查看原助手记录/);
  assert.doesNotMatch(workbench, /draft-assistant-modes/);
  assert.match(workbench, /sampleConfirmed/);
  assert.match(component, /agent-management-list/);
  assert.match(component, /state=unpublished/);
  assert.match(component, /method: "DELETE"/);
  assert.match(component, /删除草稿/);
  assert.match(component, /Delete draft/);
  assert.doesNotMatch(component, /agent-card-grid/);
  assert.match(globalStyles, /\.agent-management-list/);
  assert.match(globalStyles, /@media \(max-width: 820px\)/);
});

test("material shortage inputs are localized, documented, and prefilled", async () => {
  const zh = await readPage("zh", "agents", "MM", "material-shortage-procurement-response");
  const en = await readPage("en", "agents", "MM", "material-shortage-procurement-response");

  assert.match(zh, /MRP 区域/);
  assert.match(zh, /短缺参数文件/);
  assert.match(zh, /短缺定义序号/);
  assert.match(zh, /通常使用默认值 SAP000000001，无需修改/);
  assert.match(zh, /通常使用默认值 001，无需修改/);
  assert.match(zh, /name="shortage_profile"[^>]*value="SAP000000001"/);
  assert.match(zh, /name="shortage_counter"[^>]*value="001"/);
  assert.doesNotMatch(zh, />mrp area</i);
  assert.doesNotMatch(zh, />shortage profile</i);
  assert.doesNotMatch(zh, />shortage counter</i);

  assert.match(en, /MRP Area/);
  assert.match(en, /Shortage Profile/);
  assert.match(en, /Shortage Definition Counter/);
  assert.match(en, /The default SAP000000001 normally requires no change/);
  assert.match(en, /The default 001 normally requires no change/);
});

test("supplier performance accepts punctuated SAP identifiers and localizes run errors", async () => {
  const zh = await readPage("zh", "agents", "MM", "supplier-performance-risk");
  const en = await readPage("en", "agents", "MM", "supplier-performance-risk");
  const manifest = await readManifest("MM", "supplier-performance-risk");
  const panelSource = await readFile(path.join("src", "components", "AgentRunPanel.astro"), "utf8");
  const supplier = manifest.execution.inputSchema.properties.supplier;

  assert.equal(manifest.version, "0.2.3");
  assert.equal(supplier.maxLength, 10);
  assert.equal(supplier["x-sapba-sap-identifier"], true);
  assert.equal(supplier.pattern, undefined);
  assert.equal(supplier.description, undefined);
  assert.doesNotMatch(zh, /允许企业供应商编码中的连字符/);
  assert.doesNotMatch(en, /enterprise supplier IDs may contain non-control characters such as hyphens/);
  assert.match(zh, /准时足量交付率\(OTIF\)/);
  assert.match(en, /On Time In Full \(OTIF\)/);
  assert.match(zh, /<form class="agent-run-form" novalidate>/);
  assert.match(zh, /data-field-error="supplier"/);
  assert.match(zh, /请修正标出的输入后重试/);
  assert.match(zh, /无法连接本地运行服务/);
  assert.doesNotMatch(zh, /无法创建任务，请确认本地运行服务已经启动/);
  assert.match(panelSource, /class RunCreateHttpError extends Error/);
  assert.match(panelSource, /agent_input_invalid/);
  assert.match(panelSource, /caught instanceof RunCreateHttpError/);
});

test("month-end detail renders profile management before the gated run form", async () => {
  const zh = await readPage("zh", "agents", "FI", "month-end-closing");
  const en = await readPage("en", "agents", "FI", "month-end-closing");
  const other = await readPage("zh", "agents", "FI", "ap-payment");
  assert.match(zh, /data-month-end-profile-manager/);
  assert.match(zh, /公司配置状态/);
  assert.match(zh, /Agent 验收状态/);
  assert.match(zh, /PASS/);
  assert.match(zh, /已通过三阶段真机验收/);
  assert.doesNotMatch(zh, /NOT_TESTED/);
  assert.match(en, /Company configuration/);
  assert.ok(zh.indexOf("data-month-end-profile-manager") < zh.indexOf("data-agent-run"));
  assert.match(zh, /data-month-end-profile-select/);
  assert.doesNotMatch(other, /data-month-end-profile-manager/);
});

test("primitive array Agent inputs use the compact resizable list field", async () => {
  const forecast = await readPage("zh", "agents", "PP", "demand-forecast-planning");
  const collection = await readPage("zh", "agents", "FI", "ar-collection");
  const p2p = await readPage("zh", "agents", "MM", "procure-to-pay-status");
  const globalStyles = await readFile(path.join("src", "styles", "global.css"), "utf8");

  assert.match(forecast, /<textarea class="runtime-list-input" name="materials" rows="3"/);
  assert.match(collection, /<textarea class="runtime-list-input" name="customers" rows="3"/);
  assert.match(p2p, /<textarea class="runtime-list-input" name="purchase_orders" rows="3"/);
  assert.doesNotMatch(forecast, /name="materials" rows="5"/);
  assert.match(globalStyles, /\.runtime-field-grid \.runtime-list-input\s*\{\s*min-height: 82px;\s*resize: vertical;/);
  assert.match(globalStyles, /\.runtime-field-grid > label\s*\{\s*align-content: start;/);
});

test("SD detail pages render nine execution-mapped workflows", async () => {
  const slugs = [
    "delivered-not-billed", "billing-block-diagnosis", "billing-completeness-check",
    "delivery-delay-prediction", "due-delivery-prioritization",
    "shortage-allocation-advisor", "returns-credit-anomaly",
    "order-to-cash-status",
  ];
  for (const slug of slugs) {
    const zh = await readPage("zh", "agents", "SD", slug);
    const manifest = await readManifest("SD", slug);
    assert.equal((zh.match(/class="workflow-step"/g) ?? []).length, manifest.execution.steps.length);
    assert.match(zh, /Embedded SAP OData Provider/);
    if (manifest.execution.steps.some((step) => step.executor === "skill")) {
      assert.match(zh, /sap-adt-table-export/);
    }
    assert.match(zh, /严格只读/);
  }
});

test("retired O2C anomaly monitor no longer has a runnable page", async () => {
  await assert.rejects(
    () => readPage("zh", "agents", "SD", "order-to-cash-anomaly-monitor"),
    (error) => error?.code === "ENOENT",
  );
});

test("inactive SD Agents no longer have runnable pages", async () => {
  for (const slug of ["billing-dispute-classification", "billing-output-monitor"]) {
    await assert.rejects(
      () => readPage("zh", "agents", "SD", slug),
      (error) => error?.code === "ENOENT",
    );
  }
});

test("delivered-not-billed renders an editable business-date default marker", async () => {
  const zh = await readPage("zh", "agents", "SD", "delivered-not-billed");
  const panelSource = await readFile(path.join("src", "components", "AgentRunPanel.astro"), "utf8");
  assert.match(zh, /name="date_to"[^>]*type="date"[^>]*data-server-default="business_date"/);
  assert.match(panelSource, /input\[type="date"\]\[data-server-default="business_date"\]/);
  assert.match(panelSource, /if \(field\.value\) return/);
  assert.match(panelSource, /field\.value = `\$\{year\}-\$\{month\}-\$\{day\}`/);
});

test("English catalog reuses the SAPSkillhub UI structure", async () => {
  const html = await readPage("en");
  assert.match(html, /Discover and use SAP business agents/);
  assert.match(html, /class="site-brand"/);
  assert.match(html, /class="sidebar"/);
  assert.match(html, /class="search-shell"/);
  assert.match(html, /class="catalog-table-head"/);
  assert.doesNotMatch(html, /诊断销售订单|核对订单、交货和开票|聚合订单、交货、开票/);
});

test("catalog and Agent run entry points are consistently localized", async () => {
  const zh = await readPage("zh");
  assert.match(zh, /应付账款付款助手/);
  assert.match(zh, /生产订单执行监控助手/);

  const guidedZh = await readPage("zh", "agents", "FI", "ap-payment");
  const guidedEn = await readPage("en", "agents", "FI", "ap-payment");
  assert.match(guidedZh, /执行引擎严格按照已定义步骤运行/);
  assert.match(guidedZh, /执行这个 Agent/);
  assert.match(guidedEn, /The deterministic engine follows the declared steps exactly/);
  assert.match(guidedEn, /Run this Agent/);
  assert.doesNotMatch(guidedZh, /该 Agent 的确定性工作流尚未接入/);

  const deterministic = await readPage("zh", "agents", "MM", "procure-to-pay-status");
  assert.match(deterministic, /执行引擎严格按照已定义步骤运行/);
  assert.doesNotMatch(deterministic, /该 Agent 的确定性工作流尚未接入/);
});

test("dual-mode prototype renders free-query and run pages", async () => {
  const home = await readPage("zh");
  const homeEn = await readPage("en");
  const ask = await readPage("zh", "ask");
  const askEn = await readPage("en", "ask");
  const run = await readPage("zh", "run");
  const runEn = await readPage("en", "run");
  const plugins = await readPage("zh", "plugins");
  const pluginsEn = await readPage("en", "plugins");
  const settings = await readPage("zh", "settings");
  const globalStyles = await readFile(path.join("src", "styles", "global.css"), "utf8");
  assert.match(home, /自由查询/);
  assert.match(homeEn, /Free query/);
  assert.doesNotMatch(home, /没有合适的 Agent？直接询问 SAP/);
  assert.doesNotMatch(homeEn, /No matching Agent\? Ask SAP directly/);
  assert.match(ask, /开始只读查询/);
  assert.match(ask, /你希望查询什么？/);
  assert.match(ask, /for="free-query-question-zh"/);
  assert.match(ask, /安全参数（可选）/);
  assert.match(ask, /<details class="free-query-secure">/);
  assert.match(askEn, /What do you want to query\?/);
  assert.match(askEn, /Secure parameters \(optional\)/);
  assert.match(ask, /<title>自由查询 — SAP Business Agents<\/title>/);
  assert.match(askEn, /<title>Free query — SAP Business Agents<\/title>/);
  assert.match(run, /查询进度/);
  assert.match(run, /业务结论/);
  assert.match(run, /各阶段结果/);
  assert.match(run, /查询结果明细/);
  assert.match(run, /data-input-question/);
  assert.match(run, /请直接回答下面的具体问题/);
  assert.match(run, /data-input-disclosure/);
  assert.match(run, /调整查询方向（可选）/);
  assert.match(run, /data-presentation-blocks/);
  assert.match(run, /presentation-block-/);
  assert.match(run, /预算型/);
  assert.match(run, /const pageSize = 20/);
  assert.match(run, /presentation\/blocks\/\$\{blockIndex\}\/rows\?offset=/);
  assert.match(run, /targetStart >= rows\.length/);
  assert.match(run, /rows\.push\(\.\.\.incoming\)/);
  assert.match(run, /cell\.textContent = localized\(value\)/);
  assert.match(run, /presentation-table-wide/);
  assert.match(run, /columnCount \* 118/);
  assert.match(run, /cell\.dataset\.key = column\.key/);
  assert.doesNotMatch(run, /\.innerHTML\s*=/);
  assert.match(run, /技术详情（供 IT 支持和审计使用）/);
  // Astro may append its scoped-style attribute; the details container and
  // technical class are still required, not an exact serialized tag string.
  assert.match(run, /<details\b(?=[^>]*\bclass="run-technical-details")[^>]*>/);
  assert.match(run, /原始 SAP 证据/);
  assert.match(run, /未执行付款准备复核：没有可复核的上游证据/);
  assert.match(run, /node_skipped_empty_input/);
  assert.match(run, /采购订单汇总/);
  assert.match(run, /AP付款准备度分组/);
  assert.match(run, /workflow-presentation\/tables/);
  assert.match(run, /workflow-report\.md/);
  assert.match(run, /workflow-orders\.csv/);
  assert.match(run, /workflow-ap-scopes\.csv/);
  assert.match(run, /const pageSize = 20/);
  assert.match(run, /payment_run_evidence_incomplete/);
  assert.match(run, /修订历史/);
  assert.match(runEn, /Revision history/);
  assert.match(run, /查看完整问题/);
  assert.match(run, /查询与证据详情/);
  assert.match(run, /data-progress-disclosure/);
  assert.match(run, /data-reconnect hidden/);
  assert.match(run, /data-download-links/);
  assert.ok(run.indexOf('class="business-result-card"') < run.indexOf('class="free-query-session-card"'));
  assert.ok(run.indexOf('class="free-query-session-card"') < run.indexOf('class="run-evidence-details"'));
  assert.match(run, /结果需要修正/);
  assert.match(run, /继续修正此结果/);
  assert.match(run, /结果符合预期/);
  assert.match(run, /用户期望与SAP证据核对/);
  assert.match(run, /free-query-sessions/);
  assert.match(run, /feedback-input/);
  assert.match(run, /agent-draft/);
  assert.match(run, /选择 Agent 所属模块/);
  assert.match(runEn, /Choose the Agent catalog module/);
  assert.match(run, /inferDraftModule/);
  assert.match(run, /JSON\.stringify\(\{ module, expectedIteration, expectedResultDigest \}\)/);
  assert.match(run, /本轮没有新增SAP查询/);
  assert.match(run, /反馈处理进度/);
  assert.match(run, /Agent Runtime正在理解反馈/);
  assert.match(run, /feedback-requests/);
  assert.match(run, /harness_finalization_started/);
  assert.match(run, /已自适应延长/);
  assert.match(globalStyles, /\.free-query-panel\s*\{[^}]*width: min\(100%, 880px\);/s);
  assert.match(globalStyles, /\.run-console\[data-run-mode="free_query"\]/);
  assert.match(globalStyles, /@media \(max-width: 560px\)/);
  assert.doesNotMatch(run, /\.innerHTML\s*=/);
  assert.match(plugins, /<h1>插件管理<\/h1>/);
  assert.match(plugins, /data-plugin-manager/);
  assert.match(plugins, /data-plugin-overview/);
  assert.match(plugins, /data-mail-connections/);
  assert.match(plugins, /企业微信/);
  assert.match(plugins, /规划中/);
  assert.match(plugins, /不能连接或由工作流调用/);
  assert.match(pluginsEn, /<h1>Plugin management<\/h1>/);
  assert.match(pluginsEn, /WeCom/);
  assert.match(pluginsEn, /Planned/);
  assert.doesNotMatch(plugins, /data-mail-advanced|mailOperationsForTool|data-mail-options/);
  assert.match(plugins, /<details data-custom-mail/);
  assert.doesNotMatch(plugins, /高级设置|data-plugin-advanced/);
  assert.doesNotMatch(plugins, /<option value="local_plugin">/);
  assert.match(plugins, /item\.source_kind !== "local_plugin"/);
  assert.match(plugins, /SAP 只读执行不会继承外部连接/);
  assert.match(plugins, /data-setup-runtime/);
  assert.match(plugins, /data-mcp-setup/);
  assert.match(plugins, /添加邮箱服务/);
  assert.match(plugins, /data-setup-form/);
  assert.match(plugins, /自定义 HTTP MCP/);
  assert.match(plugins, /Bearer Token 环境变量/);
  assert.match(plugins, /setup-drafts/);
  assert.match(plugins, /pathFor\(c\) \+ "\/authenticate"/);
  assert.match(plugins, /attempt < 60/);
  assert.match(plugins, /mail\.v1/);
  assert.match(plugins, /确认并保存权限/);
  assert.match(plugins, /t\.mail_operation === operation/);
  assert.match(plugins, /plugin-binding-state/);
  assert.doesNotMatch(plugins, /name="(?:password|token|access_token|refresh_token)"/);
  assert.match(settings, /Agent Runtime 与 SDK/);
  assert.match(settings, /检查全部 Runtime/);
  assert.match(settings, /data-sdk-manager/);
  assert.match(settings, /设为默认 Runtime/);
  assert.match(settings, /停用 Runtime/);
  assert.match(settings, /刷新模型目录/);
  assert.match(settings, /检查兼容性/);
  assert.match(settings, /设为默认模型/);
  assert.match(settings, /models\/refresh/);
  assert.match(settings, /default-model/);
});

test("workflow builder is rendered and consistently localized", async () => {
  const zh = await readPage("zh", "workflows");
  const en = await readPage("en", "workflows");
  const centerSource = await readFile(path.join("src", "components", "WorkflowCenter.tsx"), "utf8");
  const builderSource = await readFile(path.join("src", "components", "WorkflowBuilder.tsx"), "utf8");
  assert.match(zh, /已发布工作流/);
  assert.match(zh, /创建工作流/);
  assert.match(zh, /正在读取已发布工作流/);
  assert.doesNotMatch(zh, />Workflow builder</);
  assert.match(en, /Published workflows/);
  assert.match(en, /Create workflow/);
  assert.match(en, /Loading published workflows/);
  assert.doesNotMatch(en, />工作流编排</);
  assert.match(centerSource, /\/api\/workflows\/catalog/);
  assert.match(centerSource, /使用中的工作流/);
  assert.match(centerSource, /已停用工作流/);
  assert.match(centerSource, /创建新版本/);
  assert.match(centerSource, /永久删除/);
  assert.match(centerSource, /\/versions\/draft/);
  assert.match(centerSource, /method: action === "delete" \? "DELETE" : "POST"/);
  assert.match(centerSource, /mode: "workflow", workflowId: workflow\.id/);
  assert.match(centerSource, /每行一个，也可使用逗号或分号分隔/);
  assert.match(centerSource, /发布验证记录不可用/);
  assert.match(centerSource, /带完整性缺口发布/);
  assert.match(centerSource, /useState<CenterView>\("published"\)/);
  assert.match(builderSource, /用一句话生成工作流/);
  assert.match(builderSource, /你希望完成什么业务任务/);
  assert.match(builderSource, /从空白画布开始/);
  assert.match(builderSource, /Generate a workflow from one request/);
  assert.match(builderSource, /Publish workflow/);
  assert.match(builderSource, /正在通过只读 SAP 查询自动发现真机样本并启动验证/);
  assert.match(builderSource, /workflow_validation_input_unavailable/);
  assert.match(builderSource, /missing_fields/);
  assert.match(builderSource, /aria-required=\{required\}/);
  assert.match(builderSource, /workflow-spinner--button/);
  assert.match(builderSource, /workflow-validation-feedback is-/);
  assert.match(builderSource, /validate: "开始只读验证"/);
  assert.match(builderSource, /validate: "Run read-only validation"/);
  assert.match(builderSource, /额外请 AI 预审设计（可选）/);
  assert.match(builderSource, /Request AI design review \(optional\)/);
  assert.match(builderSource, /\[aiReview,\s*setAiReview\]\s*=\s*useState\(false\)/);
  assert.match(builderSource, /checked=\{aiReview\}/);
  assert.match(builderSource, /aiReview,\s*expectedRevision: current\.revision,\s*requestId/);
  assert.match(builderSource, /草稿已生成/);
  assert.match(builderSource, /下一步：检查工作流/);
  assert.match(builderSource, /平台已清理非业务终态输出/);
  assert.match(builderSource, /重新生成草稿/);
  assert.match(builderSource, /dismissedRequestedOutputs/);
  assert.match(builderSource, /设计预审未通过/);
  assert.match(builderSource, /未启动样本发现、SAP查询或验证运行/);
  assert.match(builderSource, /workflow_runtime_review_blocked/);
  assert.match(builderSource, /preflightIssues/);
  assert.match(builderSource, /真机验证测试报告/);
  assert.match(builderSource, /本次真机验证存在以下证据完整性缺口/);
  assert.match(builderSource, /Live validation test report/);
  assert.match(builderSource, /validation-report/);
  assert.match(builderSource, /validationReportDigest/);
  assert.match(builderSource, /acceptedGapCodes/);
  assert.doesNotMatch(builderSource, /真机验证已启动/);
  assert.doesNotMatch(builderSource, /我确认并接受本次验证中的完整性缺口/);
  assert.match(builderSource, /条件终态/);
  assert.match(builderSource, /node\.onSkip\?\.reasonCode/);
  assert.match(builderSource, /工作流对话记录/);
  assert.match(builderSource, /设计符合预期/);
  assert.match(builderSource, /验证结果需要修正/);
  assert.match(builderSource, /accept-design/);
  assert.match(builderSource, /accept-validation/);
  assert.match(builderSource, /\/feedback/);
  assert.match(builderSource, /\/undo/);
});

test("detail pages render workflow and step-level tools", async () => {
  const ap = await readPage("zh", "agents", "FI", "ap-payment");
  const apEn = await readPage("en", "agents", "FI", "ap-payment");
  const globalStyles = await readFile(path.join("src", "styles", "global.css"), "utf8");
  assert.match(ap, /工作流与 Tools/);
  assert.match(apEn, /Workflow &amp; Tools/);
  assert.doesNotMatch(ap, /class="table-of-contents"/);
  assert.doesNotMatch(ap, /本页目录/);
  assert.doesNotMatch(ap, /class="tag-list detail-tags"/);
  assert.match(ap, /id="sap-scope"/);
  assert.doesNotMatch(ap, /<h3>事务码<\/h3>/);
  assert.doesNotMatch(ap, /<h3>核心对象 \/ 表<\/h3>/);
  assert.match(ap, /class="source-button detail-source-button"/);
  assert.match(ap, /GET API_OPLACCTGDOCITEMCUBE_SRV@2\.0/);
  assert.match(ap, /evaluate_business_agent/);
  assert.match(globalStyles, /\.runtime-field-grid input:not\(\[type="checkbox"\]\):not\(\[type="radio"\]\):not\(\[type="file"\]\):not\(\[type="hidden"\]\)\s*\{\s*height: 46px;/);
  assert.match(globalStyles, /\.agent-document-body > section ~ section\s*\{\s*margin-block-start: 42px;/);
  assert.doesNotMatch(globalStyles, /\.agent-document-body > section \+ section\s*\{/);
  assert.match(globalStyles, /\.agent-document-body > section > h2:first-child\s*\{\s*margin-block-start: 0;/);
  assert.match(globalStyles, /\.markdown-body > h2:first-child\s*\{/);
  assert.doesNotMatch(globalStyles, /\.markdown-body h2:first-child\s*\{/);

  const closing = await readPage("zh", "agents", "FI", "month-end-closing");
  const grir = await readPage("zh", "agents", "FI", "gr-ir-clearing");
  assert.match(closing, /class="detail-module-badge">FI</);
  assert.match(closing, /SAP S\/4HANA/);
  assert.doesNotMatch(closing, /SAP ECC/);
  assert.doesNotMatch(closing, /class="step-sap-scope"/);
  assert.match(closing, /evaluate_month_end_closing/);
  assert.match(closing, /Embedded OData/);
  assert.match(closing, /API_COMPANYCODE_SRV/);
  assert.match(closing, /API_LEDGER_SRV/);
  assert.match(closing, /API_GLACCOUNTLINEITEM/);
  assert.match(closing, /API_BILLING_DOCUMENT_SRV/);
  assert.match(closing, /sap-adt-table-export/);
  assert.doesNotMatch(closing, /sapclaw_runtime|Thin Runtime|Thin SAPClaw/);
  assert.match(grir, /class="detail-module-badge">FI</);
});

test("P2P detail page renders the complete bilingual API workflow", async () => {
  const zh = await readPage("zh", "agents", "MM", "procure-to-pay-status");
  const en = await readPage("en", "agents", "MM", "procure-to-pay-status");

  const manifest = await readManifest("MM", "procure-to-pay-status");
  assert.equal((zh.match(/class="workflow-step"/g) ?? []).length, manifest.execution.steps.length);
  assert.equal((zh.match(/class="step-operations"/g) ?? []).length, manifest.execution.steps.length);
  assert.match(zh, /详细操作/);
  assert.match(zh, /本步骤 API \/ SAPSkill \/ Tools/);
  assert.match(zh, /Embedded SAP OData Provider/);
  assert.match(zh, /API_PURCHASEORDER_PROCESS_SRV/);
  assert.match(zh, /API_MATERIAL_DOCUMENT_SRV/);
  assert.match(zh, /API_SUPPLIERINVOICE_PROCESS_SRV/);
  assert.match(zh, /API_OPLACCTGDOCITEMCUBE_SRV/);
  assert.match(zh, /p2p-ap-workflow-live-acceptance\.md/);
  assert.match(zh, /执行这个 Agent/);
  assert.match(zh, /purchase_order/);

  assert.equal((en.match(/class="workflow-step"/g) ?? []).length, manifest.execution.steps.length);
  assert.equal((en.match(/class="step-operations"/g) ?? []).length, manifest.execution.steps.length);
  assert.match(en, /Detailed operations/);
  assert.match(en, /APIs, SAPSkills &amp; tools used at this step/);
  assert.match(en, /p2p-ap-workflow-live-acceptance\.md/);
});
