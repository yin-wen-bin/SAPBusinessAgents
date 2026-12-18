import { useEffect, useMemo, useRef, useState } from "react";
import AgentDraftWorkspace from "./AgentDraftWorkspace";
import AgentActivationDialog from "./AgentActivationDialog";
import AgentDetailActions, { type VersionBump } from "./AgentDetailActions";
import { acceptanceIcons } from "../lib/acceptanceIcons";
import { ListResource, managementRows, filterManagementRows, pollingDelay, detailDescription, authoredDetailLabel, acceptanceState } from "../lib/agentManagement";
import { CatalogResource, catalogPollingDelay } from "../lib/agentCatalog";
import { legacyDraftStep } from "../lib/agentDraft";
import type { DraftStep } from "../lib/agentDraft";

type Locale = "zh" | "en";
type Props = { apiBase: string; locale: Locale; runPath: string; askPath: string };
const catalogModules = ["CO", "Common", "FI", "MM", "PP", "SD"] as const;

const text = {
  zh: {
    eyebrow: "固定 Agent 全生命周期管理", heading: "Agent 管理中心",
    lead: "从自由查询创建 Agent，在这里修改、验证、发布并管理固定 Agent。",
    active: "使用中的 Agent", inactive: "已停用 Agent", drafts: "未发布草稿", create: "创建 Agent",
    all: "全部", reset: "重置筛选", retry: "重试", catalogSource: "固定 Agent 目录", draftSourceName: "未发布草稿",
    partialData: "已加载数据，数据不完整", stale: "数据可能不是最新", lastLoaded: "上次成功加载", count: "条记录",
    partialEmpty: "已加载数据中无匹配记录。", allFailed: "目录和草稿均加载失败，请重试。", allEmpty: "当前没有固定 Agent 或未发布草稿。",
    changedFilter: "验收或状态已更新，部分记录已移出当前筛选。", syncError: "验收状态同步失败，请刷新重试。",
    loading: "正在加载…", empty: "当前没有符合条件的记录。", view: "管理", continueDraft: "继续编辑", handleIssue: "处理问题", reviewPublish: "审核发布", viewProgress: "查看进度",
    version: "版本", validation: "验收", dependencies: "工作流引用", createVersion: "创建新版本",
    deactivate: "停用", activate: "重新启用", rollback: "回滚", delete: "永久删除",
    activateBlocked: "当前版本尚未通过启用门禁。请创建新版本并完成验收后再重新启用。",
    activationBlockerLabels: { agent_must_be_inactive: "只有已停用Agent可以重新启用", agent_validation_pass_required: "当前版本未通过验收", agent_version_not_found: "找不到可启用的版本", agent_activation_state_unconfirmed: "上次启用的提交结果尚未确认，请先核对 Git 状态" },
    deleteBlocked: "当前不能永久删除", back: "返回目录", source: "创建方式", blank: "从空白模板",
    clone: "复制现有 Agent", free: "从成功自由查询", gap: "从工作流缺口", agentId: "Agent 技术 ID",
    module: "模块", sourceAgent: "源 Agent", runId: "自由查询运行编号", workflowDraft: "工作流草稿编号",
    gapId: "能力缺口编号", start: "生成草稿", compose: "定义与修改", review: "检查 Diff",
    validate: "验证", publish: "发布与启用", save: "保存新修订", feedback: "告诉 Codex 需要如何修改",
    sendFeedback: "提交修改要求", manifest: "Agent 结构化定义", readme: "业务说明", rules: "受控规则代码",
    diff: "本轮变更", noDiff: "当前修订没有变更。", staticCheck: "运行自动检查", liveCheck: "GET-only 真机验证",
    autoDiscover: "留空时使用 Agent 验收默认样本", input: "验证输入（JSON）", report: "验证报告",
    targetVersion: "目标版本", publishInactive: "发布为未启用版本", publishActive: "发布并启用",
    gitNote: "发布会自动创建本地 Git 分支和提交，不会推送远端。", passRequired: "只有 PASS 版本才能启用。",
    confirmId: "输入完整 Agent ID 确认永久删除", reason: "原因（可选）", patch: "补丁版本",
    minor: "次版本", major: "主版本", openRun: "查看验证运行", refresh: "刷新",
    agent: "Agent", state: "状态", actions: "操作", revision: "修订", updatedAt: "更新时间",
    draftSource: "创建来源", deleteDraft: "删除草稿", cancel: "取消",
    catalogModule: "所属模块", saveModule: "保存所属模块",
    overview: "版本与状态", moreDescription: "查看完整说明", editModule: "调整所属模块", riskActions: "风险操作",
    catalogBack: "Agent 目录", businessNotes: "业务说明", currentVersion: "当前版本", moreManagement: "更多管理",
    versionType: "选择版本类型", confirmCreate: "确认创建草稿", close: "关闭", accepted: "验收通过",
    verifyStatus: "启用结果待核对", connectionLost: "暂未取得最新启用状态，请核对原操作。",
    moduleHelp: "仅调整目录归类、导航和发现方式，不改变SAP范围、执行逻辑或验收状态。",
    moduleSaved: "所属模块已更新；原版本与验收保持不变。",
    moduleReloadRequired: "所属模块已更新；请重新启动前台以刷新静态目录。",
    pendingVersion: "待启用版本", activeVersion: "当前活动版本", activateVersion: "启用此版本",
    activationProgress: "查看启用进度", activationHelp: "版本已发布但尚未启用；启用不会改变已有工作流固定引用。",
    activationBlocked: "此版本暂不能启用。", noActiveVersion: "无",
    activationDone: "版本已启用", activationSiteFailed: "版本已启用，页面刷新失败", activationRunning: "正在启用版本", activationFailed: "版本启用未完成",
    createHelp: "创建时选择目录模块；进入草稿后仍可调整。自由查询和工作流缺口生成的草稿也可在定义页调整。",
    sourceType: "创建方式", createBlank: "空白Agent", createClone: "复制现有Agent", createFromQuery: "从自由查询创建",
    deleteDraftWarning: "此操作会永久删除草稿包、修订和对话，无法恢复。历史验证运行将继续保留。",
    confirmDraftId: "输入完整 Agent ID 确认删除草稿", draftDeleted: "未发布草稿已删除。",
    statusLabels: { legacy_runnable: "历史可运行，正式发布待核对", template: "历史模板", publication_needs_review: "发布依据待核对", unpublished: "未发布草稿", PARTIAL: "部分通过", PENDING: "验证中", UNRECORDED: "未记录", draft: "编辑中", invalid: "检查未通过", validated: "已验证", validating: "正在真机验证", needs_review: "需要复核", published: "已发布", cancelled: "已取消", active: "使用中", inactive: "已停用", PASS: "通过", BLOCKED: "阻塞", NOT_TESTED: "未测试", INCONCLUSIVE: "证据不足", FAIL: "失败" },
    sourceLabels: { blank: "空白模板", clone: "复制现有 Agent", free_query: "自由查询结果", workflow_gap: "工作流能力缺口" },
  },
  en: {
    eyebrow: "Deterministic Agent lifecycle", heading: "Agent management center",
    overview: "Version and status", moreDescription: "View full description", editModule: "Change catalog module", riskActions: "Risk actions",
    catalogBack: "Agent catalog", businessNotes: "Business description", currentVersion: "Current version", moreManagement: "More management",
    versionType: "Choose version type", confirmCreate: "Confirm draft creation", close: "Close", accepted: "Acceptance passed",
    verifyStatus: "Activation needs verification", connectionLost: "The latest activation status is unavailable. Check the original operation.",
    lead: "Create Agents from free queries; revise, validate, publish and manage fixed Agents here.",
    active: "Active Agents", inactive: "Inactive Agents", drafts: "Unpublished drafts", create: "Create Agent",
    all: "All", reset: "Reset filters", retry: "Retry", catalogSource: "Fixed Agent catalog", draftSourceName: "Unpublished drafts",
    partialData: "Loaded data; incomplete", stale: "Data may be out of date", lastLoaded: "Last successful load", count: "records",
    partialEmpty: "No matches in the loaded data.", allFailed: "Both catalog and drafts failed to load. Please retry.", allEmpty: "No fixed Agents or unpublished drafts.",
    changedFilter: "Acceptance or status changed; some records no longer match these filters.", syncError: "Acceptance synchronization failed. Refresh to retry.",
    loading: "Loading…", empty: "No records match this view.", view: "Manage", continueDraft: "Continue editing", handleIssue: "Resolve issue", reviewPublish: "Review and publish", viewProgress: "View progress",
    version: "Version", validation: "Acceptance", dependencies: "Workflow references", createVersion: "Create new version",
    deactivate: "Deactivate", activate: "Activate", rollback: "Roll back", delete: "Delete permanently",
    activateBlocked: "The current version has not passed activation gates. Create and validate a new version before activation.",
    activationBlockerLabels: { agent_must_be_inactive: "Only inactive Agents can be activated", agent_validation_pass_required: "The current version has not passed acceptance", agent_version_not_found: "No activatable version was found", agent_activation_state_unconfirmed: "The previous activation commit is unconfirmed; inspect Git state first" },
    deleteBlocked: "Permanent deletion is unavailable", back: "Back to catalog", source: "Creation source", blank: "Blank template",
    clone: "Clone existing Agent", free: "Successful free query", gap: "Workflow capability gap", agentId: "Agent technical ID",
    module: "Module", sourceAgent: "Source Agent", runId: "Free-query run ID", workflowDraft: "Workflow draft ID",
    gapId: "Capability gap ID", start: "Generate draft", compose: "Define and revise", review: "Review Diff",
    validate: "Validate", publish: "Publish and activate", save: "Save revision", feedback: "Tell Codex what to change",
    sendFeedback: "Submit revision request", manifest: "Structured Agent definition", readme: "Business README", rules: "Managed rule code",
    diff: "Revision changes", noDiff: "This revision has no changes.", staticCheck: "Run automatic checks", liveCheck: "GET-only live validation",
    autoDiscover: "Use Agent acceptance defaults when input is empty", input: "Validation input (JSON)", report: "Validation report",
    targetVersion: "Target version", publishInactive: "Publish inactive", publishActive: "Publish and activate",
    gitNote: "Publication creates and commits a local Git branch. It never pushes.", passRequired: "Only PASS versions can be activated.",
    confirmId: "Enter the complete Agent ID to confirm permanent deletion", reason: "Reason (optional)", patch: "Patch",
    minor: "Minor", major: "Major", openRun: "Open validation run", refresh: "Refresh",
    agent: "Agent", state: "Status", actions: "Actions", revision: "Revision", updatedAt: "Updated",
    draftSource: "Source", deleteDraft: "Delete draft", cancel: "Cancel",
    catalogModule: "Catalog module", saveModule: "Save module",
    moduleHelp: "This changes catalog grouping, navigation and discovery only. It does not change SAP scope, execution or acceptance.",
    moduleSaved: "The module was updated; the version and acceptance are unchanged.",
    moduleReloadRequired: "The module was updated; restart the site to refresh the static catalog.",
    pendingVersion: "Pending version", activeVersion: "Current active version", activateVersion: "Activate this version",
    activationProgress: "View activation progress", activationHelp: "This version is published but not active. Activation does not change pinned workflow references.",
    activationBlocked: "This version cannot be activated yet.", noActiveVersion: "None",
    activationDone: "Version activated", activationSiteFailed: "Version activated; page refresh failed", activationRunning: "Version activation is running", activationFailed: "Version activation did not complete",
    createHelp: "Choose the catalog module at creation; it remains editable in the draft. Drafts generated from free queries or workflow gaps can be reclassified on their definition page.",
    sourceType: "Creation source", createBlank: "Blank Agent", createClone: "Clone Agent", createFromQuery: "Create from free query",
    deleteDraftWarning: "This permanently deletes the draft package, revisions and conversation. Validation runs remain available.",
    confirmDraftId: "Enter the complete Agent ID to confirm draft deletion", draftDeleted: "The unpublished draft was deleted.",
    statusLabels: { legacy_runnable: "Historically runnable; formal publication unverified", template: "Historical template", publication_needs_review: "Publication unverified", unpublished: "Unpublished draft", PARTIAL: "Partially passed", PENDING: "Validating", UNRECORDED: "Unrecorded", draft: "Editing", invalid: "Checks failed", validated: "Validated", validating: "Live validation running", needs_review: "Needs review", published: "Published", cancelled: "Cancelled", active: "Active", inactive: "Inactive", PASS: "Passed", BLOCKED: "Blocked", NOT_TESTED: "Not tested", INCONCLUSIVE: "Inconclusive", FAIL: "Failed" },
    sourceLabels: { blank: "Blank template", clone: "Existing Agent copy", free_query: "Free-query result", workflow_gap: "Workflow capability gap" },
  },
};

function localized(value: any, locale: Locale): string {
  if (value && typeof value === "object") return String(value[locale] || value.zh || value.en || "");
  return String(value || "");
}

function mappedLabel(values: Record<string, string>, value: unknown): string {
  const key = String(value || "");
  return values[key] || key || "—";
}

function formattedDate(value: unknown, locale: Locale): string {
  const date = new Date(String(value || ""));
  return Number.isNaN(date.getTime())
    ? "—"
    : date.toLocaleString(locale === "zh" ? "zh-CN" : "en-US", {
        dateStyle: "medium",
        timeStyle: "short",
      });
}

function draftPrimaryStep(item: any): DraftStep | undefined {
  if (item.active_operation && ["queued", "running", "cancelling"].includes(item.active_operation.status)) {
    return ({ trial: "trial", sample_discovery: "trial", formal_acceptance: "acceptance", publish: "publish", site_refresh: "publish", feedback: "logic", static_validation: "logic" } as Record<string, DraftStep>)[item.active_operation.kind];
  }
  if (item.wizard?.recommended_step === "publish" && item.wizard?.steps?.publish === "available") return "publish";
  if (Object.values(item.wizard?.steps || {}).includes("needs_action")) return legacyDraftStep(item.wizard?.recommended_step);
  return undefined;
}

async function request(url: string, init?: RequestInit) {
  const response = await fetch(url, { headers: { "Content-Type": "application/json", ...(init?.headers || {}) }, ...init });
  const body = await response.json().catch(() => ({}));
  if (!response.ok) {
    const detail = body?.detail;
    throw Object.assign(new Error(detail?.message || detail || body?.message || `HTTP ${response.status}`), { status: response.status, code: detail?.code });
  }
  return body;
}

function creationProblem(locale: Locale, code: string) {
  const zh = locale === "zh";
  if (/schema|structured_output|correction_stalled/.test(code))
    return zh ? "生成内容的格式未通过校验，未保存草稿。" : "Draft output failed validation. No draft was saved.";
  if (code === "draft_creation_interrupted" || code === "draft_creation_cancelled")
    return zh ? "生成已中断，未自动重试。" : "Generation was interrupted. No automatic retry.";
  if (/authentication/.test(code)) return zh ? "请先核对原账号的认证状态。" : "Check the original account authentication.";
  if (/deadline/.test(code)) return zh ? "生成超时，原查询仍保留。" : "Generation timed out. The query was kept.";
  return zh ? "未收到可保存的草稿。已保留原查询和确认结果。" : "No usable draft was delivered. Your confirmed result is intact.";
}

function DraftCreation({ apiBase, locale, runPath, session, source }: Props & { session: string; source: string }) {
  const zh = locale === "zh";
  const [value, setValue] = useState<any>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [epoch, refresh] = useState(0);
  const writing = useRef(false);
  const active = useRef(false);
  const base = window.location.pathname;
  const url = apiBase + "/api/free-query-sessions/" + encodeURIComponent(session);
  const open = (id: string) => window.location.replace(base + "?draft=" + encodeURIComponent(id));
  const progress = value?.draft_creation;
  const failed = progress?.status === "failed";
  const generated = progress?.status === "generated";
  useEffect(() => {
    active.current = true;
    return () => { active.current = false; };
  }, []);
  useEffect(() => {
    if (busy || error) return;
    let done = false, reading = false, timer: ReturnType<typeof setTimeout> | undefined;
    const read = async () => {
      clearTimeout(timer);
      if (done || reading || document.hidden || writing.current) return;
      reading = true;
      try {
        const result = await request(url);
        if (done || writing.current) return;
        if (result.session_id !== session) throw Error();
        if (result.draft_id === source && result.managed_draft_id) return open(result.managed_draft_id);
        const p = result.draft_creation;
        if (p?.source_draft_id !== source || (result.draft_id && result.draft_id !== source)) throw Error();
        setValue(result); setError("");
        if (p.status === "creating") timer = setTimeout(read, 3000);
      } catch {
        if (!done) { setValue(null); setError(zh ? "未能核对原任务。请重新读取状态，或返回目录查看。" : "Could not verify this attempt. Reload its status or return to the list."); }
      } finally { reading = false; }
    };
    void read();
    document.addEventListener("visibilitychange", read);
    return () => { done = true; clearTimeout(timer); document.removeEventListener("visibilitychange", read); };
  }, [epoch, busy, error, session, source]);

  async function act(kind: "retry" | "dismiss" | "import") {
    if (writing.current || !progress) return;
    if (kind === "dismiss" && !window.confirm(zh ? "从列表移除这条失败记录？保留原查询和诊断。" : "Remove the failed entry? The source and diagnostics are kept.")) return;
    if (kind === "retry" && !window.confirm(zh ? "使用已确认的结果重新生成草稿？可能调用模型，不重跑 SAP 查询。" : "Regenerate from the confirmed result? This may call the model but will not rerun SAP.")) return;
    writing.current = true;
    setBusy(true); setError("");
    try {
      if (kind === "dismiss") {
        await request(apiBase + "/api/authoring/draft-creations/" + encodeURIComponent(source) +
          "?expected=" + encodeURIComponent(progress.updated_at), { method: "DELETE" });
        if (active.current) window.location.replace(base);
        return;
      }
      const result = kind === "import" ? await request(apiBase + "/api/authoring/drafts/" + encodeURIComponent(source) + "/import-to-management", { method: "POST" })
        : await request(url + "/agent-draft?background=true&retry=" + encodeURIComponent(source + "@" + progress.updated_at),
          { method: "POST", body: JSON.stringify({ module: progress.module,
            expectedIteration: value.accepted_iteration, expectedResultDigest: value.accepted_result_digest }) });
      if (!active.current) return;
      if (result.managed_draft_id && result.draft_id === source) open(result.managed_draft_id);
      else { setValue(null); refresh(n => n + 1); }
    } catch {
      if (active.current) setError(zh ? "操作未能确认，请核对当前状态。不会自动重发。" : "Operation unconfirmed. Check its status. No automatic retry.");
    } finally {
      writing.current = false;
      if (active.current) setBusy(false);
    }
  }

  const canRetry = failed && value.status === "satisfied" && value.can_create_draft === true;
  return <main className="agent-management">
    <a href={base}>{zh ? "返回目录" : "Back to catalog"}</a>
    <section className="agent-panel" aria-live="polite" aria-busy={busy}>
      <h1>{zh ? "生成固定 Agent 草稿" : "Create fixed Agent draft"}</h1>
      {error ? <p role="alert">{error}</p> : busy ? <p>{zh ? "正在提交操作…" : "Submitting…"}</p> : !progress
        ? <p>{zh ? "正在核对生成状态…" : "Checking draft status…"}</p>
        : <>
          <p><strong>{progress.module} · {failed ? (zh ? "草稿生成失败" : "Draft generation failed")
            : generated ? (zh ? "草稿已生成，待接入管理" : "Generated, pending import")
            : (zh ? "已接收查询结果，正在编写草稿…" : "Query result received. Writing draft…")}</strong></p>
          {failed ? <>
            <p>{creationProblem(locale, progress.error_code || "")}</p>
            {!canRetry && <p>{zh ? "当前结果暂不可重新生成，请查看来源并核对确认状态。" : "Check the source and confirmation before retrying."}</p>}
            {progress.error_code && <details><summary>{zh ? "诊断信息" : "Diagnostics"}</summary><code>{progress.error_code}</code></details>}
          </> : generated ? <p>{zh ? "可单独重试接入，无需重新生成。" : "Retry import without generating again."}</p>
            : <p>{zh ? "完成后自动打开草稿。离开页面不会停止生成。" : "The editor will open when ready. Leaving will not stop generation."}</p>}
        </>}
      <div className="agent-actions">
        {error ? <button className="agent-secondary-action" disabled={busy} onClick={() => setError("")}>{zh ? "重新读取状态" : "Reload status"}</button> :
          !busy && <>
            {canRetry && <button className="agent-primary-action" onClick={() => act("retry")}>{zh ? "重新生成" : "Regenerate"}</button>}
            {failed && <button className="agent-danger-action" onClick={() => act("dismiss")}>{zh ? "移除失败记录" : "Dismiss failed entry"}</button>}
            {generated && value.draft_id === source && <button className="agent-primary-action" onClick={() => act("import")}>{zh ? "重试接入" : "Retry import"}</button>}
          </>}
        {progress && <a className="agent-secondary-action" href={`${runPath}?session=${encodeURIComponent(session)}&run=${encodeURIComponent(progress.source_run_id)}`}>{zh ? "查看来源" : "View source"}</a>}
      </div>
    </section>
  </main>;
}

export default function AgentManagementCenter(props: Props) {
  const [params, setParams] = useState<URLSearchParams | null>(null);
  useEffect(() => setParams(new URLSearchParams(window.location.search)), []);
  if (!params) return null;
  const session = params.get("session"), source = params.get("creation");
  return session && source ? <DraftCreation {...props} session={session} source={source} /> : <ManagementDirectory {...props} />;
}

function ManagementDirectory({ apiBase, locale, runPath, askPath }: Props) {
  const t = text[locale];
  const creationText = locale === "zh"
    ? { creating: "正在生成草稿", failed: "草稿生成失败", source: "查看来源与创建进度", noRevision: "尚未生成修订" }
    : { creating: "Generating draft", failed: "Draft generation failed", source: "View source and creation progress", noRevision: "No revision yet" };
  const [, renderResources] = useState(0);
  const loadersRef = useRef<{ catalog: CatalogResource; drafts: ListResource } | null>(null);
  if (!loadersRef.current) {
    const changed = () => renderResources((value) => value + 1);
    loadersRef.current = {
      catalog: new CatalogResource(apiBase, (signal, force) => request(`${apiBase}/api/agents/catalog?view=summary&state=all${force ? '&refresh=true' : ''}`, { signal }), changed),
      drafts: new ListResource((signal) => request(`${apiBase}/api/authoring/agents?state=unpublished`, { signal }), changed),
    };
  }
  const loaders = loadersRef.current;
  const catalog = loaders.catalog.state.data;
  const drafts = loaders.drafts.state.data;
  const [filters, setFilters] = useState({ module: "", state: "", acceptance: "" });
  const selectionInitialized = useRef(false);
  const refreshRef = useRef<(force?: boolean) => Promise<unknown>>(() => Promise.resolve());
  const retrySourceRef = useRef<(name: "catalog" | "drafts") => Promise<unknown>>(() => Promise.resolve());
  const load = (force = false) => refreshRef.current(force);
  const [selected, setSelected] = useState<any>(null);
  const [detailBusy, setDetailBusy] = useState(false);
  const detailGeneration = useRef(0);
  const detailOwner = useRef<string | null>(null);
  const catalogPosition = useRef<{ row: string; top: number; offset: number } | null>(null);
  const [draft, setDraft] = useState<any>(null);
  const [step, setStep] = useState<DraftStep>("purpose");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [confirmId, setConfirmId] = useState("");
  const [reason, setReason] = useState("");
  const [deleteCandidate, setDeleteCandidate] = useState<any>(null);
  const [draftConfirmId, setDraftConfirmId] = useState("");
  const [selectedModule, setSelectedModule] = useState("");
  const [activation, setActivation] = useState<any>(null);
  const [activationDraftId, setActivationDraftId] = useState("");
  const [activationDialogOpen, setActivationDialogOpen] = useState(false);
  const [activationConfirming, setActivationConfirming] = useState(false);
  const [activationConnectionError, setActivationConnectionError] = useState(false);
  const [showCreate, setShowCreate] = useState(false);
  const [createSource, setCreateSource] = useState<"blank" | "clone">("blank");
  const [createAgentId, setCreateAgentId] = useState("");
  const [createModule, setCreateModule] = useState("Common");
  const [createSourceAgent, setCreateSourceAgent] = useState("");

  useEffect(() => {
    let stopped = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    let catalogTimer: ReturnType<typeof setTimeout> | undefined;
    let catalogAttempt = 0;
    let failures = 0;
    const schedule = () => {
      clearTimeout(timer);
      if (stopped || document.hidden || !loaders.drafts.state.data.some((item) => (item.status === "validating" || (item.status === "creating" && item.creation?.phase !== "awaiting_import")))) return;
      timer = setTimeout(async () => {
        await loaders.drafts.refresh();
        failures = loaders.drafts.state.error ? failures + 1 : 0;
        schedule();
      }, pollingDelay(failures));
    };
    const scheduleCatalog = () => {
      clearTimeout(catalogTimer);
      if (stopped || document.hidden || loaders.catalog.state.error) return;
      catalogTimer = setTimeout(async () => {
        await loaders.catalog.refresh();
        catalogAttempt += 1;
        scheduleCatalog();
      }, loaders.catalog.snapshot?.refreshing ? catalogPollingDelay(catalogAttempt)
        : Math.max(1000, 60000 - (Date.now() - (loaders.catalog.state.updatedAt || 0))));
    };
    const refresh = async (force = false) => {
      clearTimeout(timer);
      await Promise.allSettled([loaders.catalog.refresh(force),
        force || !loaders.drafts.state.loaded || !loaders.drafts.state.updatedAt || Date.now() - loaders.drafts.state.updatedAt >= 60000
          ? loaders.drafts.refresh(force) : Promise.resolve()]);
      catalogAttempt = 0;
      scheduleCatalog();
      schedule();
    };
    refreshRef.current = refresh;
    retrySourceRef.current = async (name) => {
      if (name === 'catalog') await loaders.catalog.refresh(true); else await loaders.drafts.refresh(true);
      catalogAttempt = 0; scheduleCatalog(); schedule();
    };
    const onFocus = () => { if (!document.hidden) void refresh(true); };
    const onVisibility = () => {
      if (document.hidden) { clearTimeout(timer); clearTimeout(catalogTimer); loaders.catalog.dispose(); loaders.drafts.dispose(); }
      else {
        void refresh(true);
      }
    };
    window.addEventListener("focus", onFocus);
    document.addEventListener("visibilitychange", onVisibility);
    void refresh();
    return () => {
      stopped = true; clearTimeout(timer); clearTimeout(catalogTimer);
      loaders.catalog.dispose(); loaders.drafts.dispose();
      window.removeEventListener("focus", onFocus);
      document.removeEventListener("visibilitychange", onVisibility);
    };
  }, [loaders]);

  useEffect(() => {
    if (!loaders.catalog.state.loaded || selectionInitialized.current) return;
    selectionInitialized.current = true;
    // Agent deep links are loaded directly; they never wait for a full catalog.
  }, [catalog, loaders]);

  useEffect(() => {
    if (!selected?._management_ready) return;
    const fresh = catalog.find((item: any) => item.id === selected.id);
    if (fresh && (fresh.digest !== selected.digest || JSON.stringify(fresh.lifecycle) !== JSON.stringify(selected.lifecycle))) void openAgent(fresh);
  }, [catalog, selected?.id]);

  useEffect(() => {
    if (!selected?.id) return;
    const requested = new URLSearchParams(window.location.search).get("activationDraft");
    const draftId = requested || selected.pending_activation?.draft_id || selected.latest_activation?.draft_id;
    if (!draftId) return;
    let current = true;
    setActivationDraftId(draftId);
    void request(`${apiBase}/api/authoring/agents/${encodeURIComponent(draftId)}`)
      .then((value) => {
        if (!current) return;
        const activation = value.activation_operation;
        const refresh = value.publication_operation?.kind === "site_refresh" ? value.publication_operation : null;
        const latest = refresh && (!activation || String(refresh.created_at) >= String(activation.created_at)) ? refresh : activation;
        if (latest) setActivation(latest);
        setActivationConnectionError(false);
      })
      .catch(() => { if (current) setActivationConnectionError(true); });
    return () => { current = false; };
  }, [apiBase, selected?.id, selected?.pending_activation?.draft_id, selected?.latest_activation?.draft_id]);

  useEffect(() => {
    if (!activationDraftId || !["starting", "queued", "running"].includes(String(activation?.status))) return;
    let current = true;
    const timer = window.setInterval(() => {
      void request(`${apiBase}/api/authoring/agents/${encodeURIComponent(activationDraftId)}`)
        .then((value) => {
          if (!current) return;
          const latest = [value.activation_operation, value.publication_operation].find((item) => item?.operation_id === activation?.operation_id);
          if (latest) {
            setActivation(latest);
            setActivationConnectionError(false);
            if (!["queued", "running"].includes(latest.status)) {
              loaders.catalog.invalidate(); void retrySourceRef.current('catalog'); void openAgent(selected);
            }
          }
        })
        .catch(() => { if (current) setActivationConnectionError(true); });
    }, 2000);
    return () => { current = false; window.clearInterval(timer); };
  }, [apiBase, activationDraftId, activation?.operation_id, activation?.status, loaders.catalog]);

  useEffect(() => {
    const params = new URLSearchParams(window.location.search);
    const draftId = params.get("draft");
    if (draftId) void openDraft(draftId, params.get("step") || undefined);
    else if (params.get('agent')) void openAgent({ id: params.get('agent') });
    const onPopState = () => {
      const next = new URLSearchParams(window.location.search);
      const nextDraft = next.get("draft");
      if (nextDraft) void openDraft(nextDraft, next.get("step") || undefined, false);
      else if (next.get("agent")) {
        const item = loaders.catalog.state.data.find((entry: any) => entry.id === next.get("agent"));
        setDraft(null); void openAgent(item || { id: next.get('agent') });
      } else backToList(false);
    };
    window.addEventListener("popstate", onPopState);
    return () => window.removeEventListener("popstate", onPopState);
  }, []);

  const rows = useMemo(() => managementRows(catalog, drafts, locale), [catalog, drafts, locale]);
  const list = useMemo(() => filterManagementRows(rows, filters), [rows, filters]);
  const modules = [...new Set(rows.map((item) => item.module || "unknown"))].sort();
  const complete = [loaders.catalog.state, loaders.drafts.state].every((state) => state.loaded && !state.error) && !loaders.catalog.snapshot?.stale;
  const firstLoadPending = [loaders.catalog.state, loaders.drafts.state].some((state) => !state.loaded && !state.error);
  const previousList = useRef<{ filters: string; keys: string[] }>({ filters: "", keys: [] });
  useEffect(() => {
    const filterKey = JSON.stringify(filters);
    const keys = list.map((item) => item.rowKey);
    if (previousList.current.filters === filterKey && previousList.current.keys.some((key) => !keys.includes(key) && rows.some((item) => item.rowKey === key))) setNotice(t.changedFilter);
    previousList.current = { filters: filterKey, keys };
  }, [list, rows, filters, t.changedFilter]);
  const backToList = (writeHistory = true) => {
    ++detailGeneration.current; setDetailBusy(false);
    detailOwner.current = null;
    setDraft(null); setSelected(null); setSelectedModule("");
    setActivationDialogOpen(false); setActivationConfirming(false);
    setActivation(null); setActivationDraftId(""); setActivationConnectionError(false);
    if (writeHistory) history.pushState({}, "", window.location.pathname);
    void load();
  };

  const openAgent = async (item: any) => {
    const generation = ++detailGeneration.current;
    if (detailOwner.current !== item.id) {
      detailOwner.current = item.id;
      setReason(""); setConfirmId("");
      setActivation(null); setActivationDraftId(""); setActivationDialogOpen(false); setActivationConnectionError(false);
    }
    setSelected({ ...item, _management_ready: false }); setDetailBusy(true); setError('');
    try {
      const value = await request(`${apiBase}/api/agents/${encodeURIComponent(item.id)}?view=management`);
      if (generation !== detailGeneration.current) return null;
      setSelected({ ...value, _management_ready: true }); setSelectedModule(value.module || 'Common');
      return value;
    } catch (failure: any) {
      if (generation === detailGeneration.current) setError(failure.message);
      return null;
    } finally {
      if (generation === detailGeneration.current) setDetailBusy(false);
    }
  };

  const openDraft = async (draftId: string, requestedStep?: unknown, writeHistory = true) => {
    ++detailGeneration.current; setDetailBusy(false);
    setBusy(true); setError("");
    try {
      const value = await request(`${apiBase}/api/authoring/agents/${encodeURIComponent(draftId)}`);
      const activeKind = value.active_operation?.kind;
      const activeStep = ({ trial: "trial", sample_discovery: "trial", formal_acceptance: "acceptance", publish: "publish", site_refresh: "publish", feedback: "logic", static_validation: "logic" } as Record<string, DraftStep>)[activeKind];
      const resolved = legacyDraftStep(requestedStep) || activeStep || legacyDraftStep(value.ui_state?.last_step) || legacyDraftStep(value.wizard?.recommended_step) || "purpose";
      setDraft(value); setSelected(null); setStep(resolved);
      if (writeHistory) history.pushState({}, "", `${window.location.pathname}?draft=${encodeURIComponent(draftId)}&step=${resolved}`);
    } catch (e: any) { setError(e.message); } finally { setBusy(false); }
  };

  const createVersion = async (bump: VersionBump) => {
    if (!selected?._management_ready || !selected.management?.can_create_version || detailBusy || busy) return false;
    setBusy(true); setError("");
    try {
      const value = await request(`${apiBase}/api/agents/${encodeURIComponent(selected.id)}/versions/draft`, {
        method: "POST", body: JSON.stringify({ bump, expectedVersion: selected.version, expectedAgentHash: selected.digest }),
      });
      await openDraft(value.draft_id || value.draft?.draft_id);
      return true;
    } catch (e: any) { setError(e.message); return false; } finally { setBusy(false); }
  };

  const lifecycleAction = async (action: string, version?: string) => {
    if (!selected?._management_ready || detailBusy) return; setBusy(true); setError("");
    try {
      const body: any = { expectedVersion: selected.version, expectedAgentHash: selected.digest, reason };
      if (version) body.version = version;
      if (action === "delete") body.confirmAgentId = confirmId;
      const result = await request(`${apiBase}/api/agents/${encodeURIComponent(selected.id)}${action === "delete" ? "" : `/${action}`}`, { method: action === "delete" ? "DELETE" : "POST", body: JSON.stringify(body) });
      setNotice(`${result.branch || ""} ${result.commit_sha || ""}`); setSelected(null);
      loaders.catalog.invalidate(); await retrySourceRef.current('catalog');
    } catch (e: any) { setError(e.message); } finally { setBusy(false); }
  };

  const openPublishedAgent = async (result: any, confirmActivation = false) => {
    setDraft(null);
    setNotice(`${result.branch || ""} · ${result.commit_sha || ""} · ${locale === "zh" ? "未推送" : "not pushed"}`);
    try {
      const item = await openAgent({ id: result.agent_id });
      if (!item) { backToList(); return; }
      history.pushState({}, "", `${window.location.pathname}?agent=${encodeURIComponent(item.id)}`);
      loaders.catalog.invalidate(); void retrySourceRef.current('catalog');
      if (confirmActivation && item.pending_activation?.version === result.version) {
        setActivationDraftId(item.pending_activation.draft_id);
        setActivationConfirming(true);
        setActivationDialogOpen(true);
      }
    } catch (failure: any) { setError(failure.message); backToList(); }
  };

  const confirmActivation = async () => {
    const pending = selected?.pending_activation;
    if (!selected?._management_ready || detailBusy || !pending?.can_activate) return;
    const draftId = pending.draft_id;
    const body = {
      requestId: crypto.randomUUID(), expectedRevision: pending.draft_revision,
      expectedVersion: selected.version, expectedAgentHash: selected.digest,
      targetVersion: pending.version, expectedTargetDigest: pending.digest,
      reason: reason || null,
    };
    setActivationDraftId(draftId); setActivationConfirming(false);
    setActivation({ status: "starting", phase: "checking_version", version: pending.version, created_at: new Date().toISOString() });
    setActivationConnectionError(false);
    history.replaceState({}, "", `${window.location.pathname}?agent=${encodeURIComponent(selected.id)}&activationDraft=${encodeURIComponent(draftId)}`);
    for (let attempt = 0; attempt < 3; attempt += 1) {
      try {
        const value = await request(`${apiBase}/api/authoring/agents/${encodeURIComponent(draftId)}/activate`, { method: "POST", body: JSON.stringify(body) });
        setActivation(value); setActivationConnectionError(false); return;
      } catch (failure: any) {
        try {
          const current = await request(`${apiBase}/api/authoring/agents/${encodeURIComponent(draftId)}`);
          if (current.activation_operation?.request_id === body.requestId) {
            setActivation(current.activation_operation); setActivationConnectionError(false); return;
          }
        } catch { /* An uncertain response is retried with the same request ID. */ }
        if (attempt === 2 || (failure.status && failure.status < 500)) {
          setActivation({ status: "failed", phase: "completed", version: pending.version, failure_code: failure.message });
          setActivationConnectionError(!failure.status || failure.status >= 500);
          return;
        }
      }
    }
  };

  const retryActivationSite = async () => {
    if (!activationDraftId) return;
    try {
      const value = await request(`${apiBase}/api/authoring/agents/${encodeURIComponent(activationDraftId)}/refresh-site`, {
        method: "POST", body: JSON.stringify({ requestId: crypto.randomUUID() }),
      });
      setActivation(value); setActivationConnectionError(false);
    } catch (failure: any) { setError(failure.message); }
  };

  const saveSelectedModule = async () => {
    if (!selected?._management_ready || detailBusy || !selectedModule || selectedModule === selected.module) return;
    setBusy(true); setError("");
    try {
      const result = await request(`${apiBase}/api/agents/${encodeURIComponent(selected.id)}/catalog-module`, {
        method: "PUT",
        body: JSON.stringify({
          module: selectedModule,
          expectedVersion: selected.version,
          expectedAgentHash: selected.digest,
          expectedCatalogRevision: selected.catalog_revision || 1,
        }),
      });
      setSelected({ ...selected, module: result.catalog_module, catalog_module: result.catalog_module, catalog_revision: result.catalog_revision });
      setNotice(result.reload_required ? t.moduleReloadRequired : t.moduleSaved);
      loaders.catalog.invalidate(); await retrySourceRef.current('catalog');
    } catch (e: any) { setError(e.message); } finally { setBusy(false); }
  };

  const createDraft = async () => {
    if (!createAgentId || (createSource === "clone" && !createSourceAgent)) return;
    setBusy(true); setError("");
    try {
      const body: any = { source: createSource, agentId: createAgentId, module: createModule, locale };
      if (createSource === "clone") body.sourceAgentId = createSourceAgent;
      const value = await request(`${apiBase}/api/authoring/agents`, {
        method: "POST", body: JSON.stringify(body),
      });
      setShowCreate(false);
      await openDraft(value.draft_id);
    } catch (e: any) { setError(e.message); } finally { setBusy(false); }
  };

  const deleteDraft = async (item: any) => {
    setBusy(true); setError("");
    try {
      await request(`${apiBase}/api/authoring/agents/${encodeURIComponent(item.draft_id)}`, {
        method: "DELETE",
        body: JSON.stringify({ expectedRevision: item.revision, confirmAgentId: draftConfirmId }),
      });
      setDeleteCandidate(null); setDraftConfirmId("");
      await loaders.drafts.refresh(); setNotice(t.draftDeleted);
    } catch (e: any) { setError(e.message); } finally { setBusy(false); }
  };

  const catalogLoading = loaders.catalog.state.loading || loaders.drafts.state.loading;
  useEffect(() => {
    if (selected || draft || catalogLoading || !catalogPosition.current) return;
    const position = catalogPosition.current;
    const frame = requestAnimationFrame(() => {
      const row = document.querySelector<HTMLElement>(`[data-row-key="${CSS.escape(position.row)}"] .agent-list-actions button`);
      const target = row || document.querySelector<HTMLElement>(".agent-filter-bar select");
      target?.focus({ preventScroll: true });
      // A refresh may insert/remove a status line above the list. Restore the visible row, not a stale pixel offset.
      window.scrollTo({ top: row ? window.scrollY + row.getBoundingClientRect().top - position.offset : position.top, behavior: "instant" });
      catalogPosition.current = null;
    });
    return () => cancelAnimationFrame(frame);
  }, [selected?.id, draft?.draft_id, catalogLoading]);

  if (draft) return <AgentDraftWorkspace key={draft.draft_id} initialDraft={draft} apiBase={apiBase} locale={locale} runPath={runPath} initialStep={step} onBack={() => { loaders.drafts.state.updatedAt = null; backToList(); }} onPublished={(result) => { void openPublishedAgent(result); }} onActivatePublished={(result) => { void openPublishedAgent(result, true); }} />;

  if (selected) {
    const [lead, body] = detailDescription(localized(selected.summary, locale), locale);
    const [paragraph, rest] = detailDescription(body, locale);
    const [scope, more] = detailDescription(rest, locale);
    const [scopeLabel, scopeText] = authoredDetailLabel(scope);
    const active = selected.lifecycle?.state === "active";
    const disabled = busy || detailBusy || !selected._management_ready;
    const verdict = selected._management_ready ? acceptanceState(selected) : null;
    const currentVersion = selected.lifecycle?.active_version;
    const verdictVersion = selected.version && selected.version !== currentVersion ? selected.version : null;
    const provenance = ({ legacy_runnable: t.statusLabels.legacy_runnable, needs_review: t.statusLabels.publication_needs_review, template: t.statusLabels.template } as Record<string, string>)[selected.publication_evidence];
    const pending = selected.pending_activation;
    const recordedOperation = (!pending || activationDraftId === pending.draft_id ? activation : null)
      || (!pending || pending.draft_id === selected.latest_activation?.draft_id ? selected.latest_activation : null);
    const activated = (recordedOperation?.activation_status || recordedOperation?.result?.activation_status) === "active";
    const activationTitle = activated ? recordedOperation.site_refresh_status === "failed" ? t.activationSiteFailed : t.activationDone
      : recordedOperation?.activation_status === "unknown" ? t.verifyStatus
      : recordedOperation?.status === "failed" ? t.activationFailed
      : ["starting", "queued", "running"].includes(recordedOperation?.status) ? t.activationRunning : t.verifyStatus;
    return <main key={selected.id} id="main-content" className="agent-management agent-management-detail">
    <header className="agent-detail-header">
      <button type="button" className="agent-detail-back" onClick={() => backToList()}><img className="agent-detail-chevron back" src={acceptanceIcons["chevron-right"]} alt="" />{t.catalogBack}</button>
      <h1>{localized(selected.title, locale) || selected.id}</h1>
      {lead && <p>{lead}</p>}
    </header>
    {detailBusy && <p role="status">{locale === 'zh' ? '正在核对该 Agent 的管理状态…' : 'Checking this Agent’s management status…'}</p>}
    {error && <p className="agent-alert error" role="alert">{error} {!selected._management_ready && <button onClick={() => void openAgent(selected)}>{t.retry}</button>}</p>}
    {notice && <p className="agent-alert" role="status">{notice}</p>}
    {activationConnectionError && <p className="agent-alert" role="status">{t.connectionLost}</p>}
    <fieldset disabled={disabled} className="agent-detail-gate">
    {pending && <section className="agent-panel agent-activation-card">
      <h2>{t.pendingVersion} {pending.version}</h2>
      {active && currentVersion && <p>{t.activeVersion} {currentVersion} → {t.pendingVersion} {pending.version}</p>}
      <p>{t.activationHelp}</p>
      <div className="agent-actions">
        <button disabled={busy || !pending.can_activate || ["starting", "queued", "running"].includes(recordedOperation?.status)}
          onClick={() => { setActivationDraftId(pending.draft_id); setActivationConfirming(true); setActivationDialogOpen(true); }}>{t.activateVersion}</button>
        {recordedOperation && <button className="agent-secondary-action" onClick={() => { setActivationConfirming(false); setActivationDialogOpen(true); }}>{t.activationProgress}</button>}
      </div>
      {!pending.can_activate && <div role="status"><p>{t.activationBlocked}</p><ul>{pending.blockers.map((item: string) =>
        <li key={item}>{(t.activationBlockerLabels as Record<string, string>)[item] || item}</li>)}</ul></div>}
    </section>}
    {recordedOperation && (!selected.pending_activation || !["starting", "queued", "running"].includes(recordedOperation.status)) && <section className="agent-panel agent-activation-card" role="status"><h2>{activationTitle}</h2><p>{t.version} {recordedOperation.version || recordedOperation.result?.version || "—"}</p><div className="agent-actions">{!selected.pending_activation && <button className="agent-secondary-action" onClick={() => { setActivationConfirming(false); setActivationDialogOpen(true); }}>{t.activationProgress}</button>}{activated && recordedOperation.site_refresh_status === "failed" && <button onClick={() => { void retryActivationSite(); }}>{locale === "zh" ? "重试刷新页面" : "Retry page refresh"}</button>}</div></section>}
    {selected.lifecycle?.state === "inactive" && !selected.pending_activation && <section className="agent-panel"><h2>{t.activate}</h2><label>{t.reason}<input value={reason} onChange={(e) => setReason(e.target.value)} /></label><button disabled={busy || !selected.management?.can_activate} onClick={() => lifecycleAction("activate")}>{t.activate}</button>{!selected.management?.can_activate && <div role="status"><p>{t.activateBlocked}</p><ul>{(selected.management?.activate_blockers || []).map((item: string) => <li key={item}>{(t.activationBlockerLabels as Record<string, string>)[item] || t.activateBlocked}</li>)}</ul></div>}</section>}
    </fieldset>
    <div className="agent-detail-columns">
    <aside className="agent-detail-rail" aria-label={t.overview}>
      <h2>{t.currentVersion}</h2><p className="agent-detail-version">{currentVersion || (selected._management_ready ? t.noActiveVersion : "—")}</p>
      <p className={verdict === "PASS" ? "agent-detail-verdict passed" : "agent-detail-verdict"}>
        {verdict === "PASS" && <img src={acceptanceIcons["circle-check"]} width="18" height="18" alt="" />}
        <span>{verdictVersion && <>{t.version} {verdictVersion} · </>}{verdict === "PASS" ? t.accepted : `${t.validation} · ${mappedLabel(t.statusLabels, verdict)}`}</span>
      </p>
      {selected.lifecycle?.state === "inactive" && <p className="agent-detail-provenance">{t.statusLabels.inactive}</p>}
      {provenance && <p className="agent-detail-provenance">{provenance}</p>}
      <AgentDetailActions labels={t} agentId={selected.id} canCreate={Boolean(selected.management?.can_create_version)} disabled={disabled} onCreate={createVersion}
        onOpenManagement={() => { setConfirmId(""); setReason(""); setSelectedModule(selected.module || ""); }} error={error} notice={notice}>
    <details className="agent-detail-disclosure"><summary>{t.editModule}</summary><div className="agent-detail-fields">
      <div className="draft-module-editor"><select aria-label={t.catalogModule} value={selectedModule || selected.module} disabled={busy} onChange={(event) => setSelectedModule(event.target.value)}>{catalogModules.map((item) => <option key={item} value={item}>{item}</option>)}</select><button disabled={busy || !selectedModule || selectedModule === selected.module} onClick={saveSelectedModule}>{t.saveModule}</button></div><p>{t.moduleHelp}</p>
    </div></details>
    <section className="agent-detail-risk"><h2>{t.riskActions}</h2>
      {active && <details className="agent-detail-disclosure"><summary>{t.deactivate}</summary><div className="agent-detail-fields">
        <label>{t.reason}<input value={reason} onChange={(e) => setReason(e.target.value)} /></label><button className="agent-danger-action" disabled={busy} onClick={() => lifecycleAction("deactivate")}>{t.deactivate}</button>
      </div></details>}
      <details className="agent-detail-disclosure"><summary>{t.delete}</summary><div className="agent-detail-fields">
        {(selected.management?.delete_blockers || []).length > 0 && <ul>{selected.management.delete_blockers.map((item: string) => <li key={item}>{item}</li>)}</ul>}<label>{t.confirmId}<input value={confirmId} onChange={(e) => setConfirmId(e.target.value)} /></label><button className="agent-danger-action" disabled={busy || !selected.management?.can_delete || confirmId !== selected.id} onClick={() => lifecycleAction("delete")}>{t.delete}</button>
      </div></details>
    </section>
      </AgentDetailActions>
    </aside>
    <section className="agent-detail-business" aria-label={t.businessNotes}>
      {paragraph && <><h2>{t.businessNotes}</h2><p>{paragraph}</p>{scopeLabel && <h3>{scopeLabel}</h3>}{scopeText && <p>{scopeText}</p>}</>}
      {more && <details className="agent-detail-full"><summary>{t.moreDescription}<img className="agent-detail-chevron" src={acceptanceIcons["chevron-right"]} alt="" /></summary><p>{more}</p></details>}
      <dl className="agent-detail-meta"><div><dt>{t.catalogModule}</dt><dd>{selected.module || "—"}</dd></div><div><dt>{t.dependencies}</dt><dd>{selected.workflow_dependencies?.length ?? "—"}</dd></div></dl>
    </section>
    </div>
    <AgentActivationDialog open={activationDialogOpen} confirming={activationConfirming} value={recordedOperation} pending={selected.pending_activation} currentVersion={active ? currentVersion : null} locale={locale} connectionError={activationConnectionError} onClose={() => { setActivationDialogOpen(false); setActivationConfirming(false); }} onConfirm={() => { void confirmActivation(); }} onRetrySite={() => { void retryActivationSite(); }} />
  </main>;
  }

  return <main className="agent-management">
    <header className="agent-management-heading">
      <div><p className="eyebrow">{t.eyebrow}</p><h1>{t.heading}</h1><p>{t.lead}</p></div>
      <button type="button" onClick={() => setShowCreate((value) => !value)}>{t.create}</button>
    </header>
    {error && <p className="agent-alert error" aria-live="assertive">{error}</p>}
    {notice && <p className="agent-alert" aria-live="polite">{notice}</p>}
    {showCreate && <section className="agent-panel agent-create-panel"><h2>{t.create}</h2><p>{t.createHelp}</p><div className="draft-basic-grid"><label>{t.sourceType}<select value={createSource} onChange={(event) => { const source = event.target.value as "blank" | "clone"; setCreateSource(source); if (source === "blank") setCreateModule("Common"); }}><option value="blank">{t.createBlank}</option><option value="clone">{t.createClone}</option></select></label><label>{t.catalogModule}<select value={createModule} onChange={(event) => setCreateModule(event.target.value)}>{catalogModules.map((item) => <option key={item} value={item}>{item}</option>)}</select></label><label>{t.agentId}<input value={createAgentId} onChange={(event) => setCreateAgentId(event.target.value.trim().toLowerCase())} /></label>{createSource === "clone" && <label>{t.sourceAgent}<select value={createSourceAgent} onChange={(event) => { const id = event.target.value; setCreateSourceAgent(id); const source = catalog.find((item: any) => item.id === id); if (source?.module) setCreateModule(source.module); }}><option value="">—</option>{catalog.map((item: any) => <option key={item.id} value={item.id}>{localized(item.title, locale)} · {item.id}</option>)}</select></label>}</div><div className="agent-actions"><button disabled={busy || !createAgentId || (createSource === "clone" && !createSourceAgent)} onClick={createDraft}>{t.start}</button><a className="agent-create-link" href={askPath}>{t.createFromQuery}</a><button className="agent-secondary-action" disabled={busy} onClick={() => setShowCreate(false)}>{t.cancel}</button></div></section>}
    <section className="agent-filter-bar" aria-label={locale === "zh" ? "筛选 Agent" : "Filter Agents"}>
      <label>{t.module}<select value={filters.module} onChange={(e) => { setFilters({ ...filters, module: e.target.value }); setDeleteCandidate(null); }}><option value="">{t.all}</option>{modules.map((module) => <option key={module} value={module}>{module === "unknown" ? "—" : module}</option>)}</select></label>
      <label>{t.state}<select value={filters.state} onChange={(e) => { setFilters({ ...filters, state: e.target.value }); setDeleteCandidate(null); }}><option value="">{t.all}</option>{["active", "inactive", "unpublished", "template", "publication_needs_review", "legacy_runnable"].map((state) => <option key={state} value={state}>{mappedLabel(t.statusLabels, state)}</option>)}</select></label>
      <label>{t.validation}<select value={filters.acceptance} onChange={(e) => { setFilters({ ...filters, acceptance: e.target.value }); setDeleteCandidate(null); }}><option value="">{t.all}</option>{["PASS", "PARTIAL", "BLOCKED", "FAIL", "INCONCLUSIVE", "NOT_TESTED", "PENDING", "UNRECORDED"].map((state) => <option key={state} value={state}>{mappedLabel(t.statusLabels, state)}</option>)}</select></label>
      <div className="agent-filter-actions"><button className="agent-secondary-action" onClick={() => { setFilters({ module: "", state: "", acceptance: "" }); setDeleteCandidate(null); }}>{t.reset}</button><button className="agent-secondary-action" onClick={() => void load(true)}>{t.refresh}</button></div>
    </section>
    <div className="agent-resource-status" aria-live="polite">
      {(["catalog", "drafts"] as const).map((name) => {
        const state = loaders[name].state;
        const refreshing = state.loading || name === 'catalog' && loaders.catalog.snapshot?.refreshing;
        return (refreshing || state.error) && <p key={name} className={state.error ? "agent-alert error" : ""}>
          <strong>{name === "catalog" ? t.catalogSource : t.draftSourceName}</strong> · {refreshing ? t.loading : state.error}
          {state.error && <>{state.loaded && <> · {t.stale} · {t.lastLoaded}: {formattedDate(state.updatedAt ? new Date(state.updatedAt).toISOString() : "", locale)}</>} <button className="agent-secondary-action" disabled={state.loading} onClick={() => void retrySourceRef.current(name)}>{t.retry}</button></>}
        </p>;
      })}
    </div>
    {loaders.catalog.state.loaded && <p role="status" className="agent-catalog-snapshot">{t.catalogSource} · {t.lastLoaded}: {formattedDate(loaders.catalog.snapshot?.checked_at, locale)}{loaders.catalog.snapshot?.stale && <> · {t.stale}</>}</p>}
    <p className="agent-result-count" aria-live="polite">{!complete && <>{t.partialData} · </>}{list.length} {t.count}</p>
    {list.length === 0 ? <p>{firstLoadPending ? t.loading : !loaders.catalog.state.loaded && !loaders.drafts.state.loaded && loaders.catalog.state.error && loaders.drafts.state.error ? t.allFailed : !complete ? t.partialEmpty : rows.length === 0 ? t.allEmpty : t.empty}</p> :
      <section className="agent-management-list agent-management-list-unified" aria-label={t.heading}>
        <div className="agent-list-header" aria-hidden="true"><span>{t.module}</span><span>{t.agent}</span><span>{t.version}</span><span>{t.state}</span><span>{t.validation}</span><span>{t.actions}</span></div>
        {list.map((item: any) => <article className="agent-list-item" key={item.rowKey} data-row-key={item.rowKey}>
          <div className="agent-list-row">
            <div data-label={t.module}>{item.module || "—"}</div>
            <div className="agent-list-identity" data-label={t.agent}><strong>{localized(item.title, locale) || item.agent_id || item.id}</strong>{item.summary && <span>{localized(item.summary, locale)}</span>}<code>{item.agent_id || item.id}</code>{item.kind === "draft" && <small>{t.draftSource}: {mappedLabel(t.sourceLabels, item.source_type)} · {t.updatedAt}: {formattedDate(item.updated_at, locale)}</small>}</div>
            <div data-label={t.version}>{item.kind === "draft" ? item.target_version || "—" : item.version || "—"}{item.kind === "draft" && <small>{item.creation_pending ? creationText.noRevision : <>{t.targetVersion} · {t.revision} {item.revision}</>}</small>}</div>
            <div data-label={t.state}><span className="agent-list-status">{item.kind === "draft" && item.creation_pending ? item.creation?.phase === "awaiting_import" ? (locale === "zh" ? "待接入" : "Pending import") : item.status === "creating" ? creationText.creating : creationText.failed : mappedLabel(t.statusLabels, item.state)}</span>{item.kind === "draft" && !item.creation_pending && <small>{mappedLabel(t.statusLabels, item.status)}</small>}</div>
            <div data-label={t.validation}>{mappedLabel(t.statusLabels, item.acceptance)}{item.sync_error && <small role="status">{t.syncError}</small>}</div>
            <div className="agent-list-actions" data-label={t.actions}>
              {item.creation_pending
                ? <>{item.metadata.source_session_id && <a className="agent-secondary-action" href={`?creation=${encodeURIComponent(item.metadata.source_draft_id)}&session=${encodeURIComponent(item.metadata.source_session_id)}`}>
                  {item.status === "creation_failed" ? (locale === "zh" ? "处理失败" : "Review failure") : item.creation?.phase === "awaiting_import" ? (locale === "zh" ? "接入草稿" : "Import draft") : (locale === "zh" ? "查看进度" : "View progress")}</a>}
                  <a href={`${runPath}?run=${encodeURIComponent(item.metadata.source_run_id)}`}>{item.metadata.source_session_id ? (locale === "zh" ? "查看来源" : "View source") : creationText.source}</a></>
                : <button onClick={(event) => {
                  if (item.kind === "draft") void openDraft(item.draft_id, draftPrimaryStep(item));
                  else {
                    catalogPosition.current = { row: item.rowKey, top: window.scrollY, offset: event.currentTarget.getBoundingClientRect().top };
                    void openAgent(item);
                    history.pushState({}, "", `${window.location.pathname}?agent=${encodeURIComponent(item.id)}`);
                    window.scrollTo({ top: 0, behavior: "instant" });
                  }
                }}>{item.kind !== "draft" ? t.view : item.active_operation && ["queued", "running", "cancelling"].includes(item.active_operation.status) ? t.viewProgress : item.wizard?.recommended_step === "publish" && item.wizard?.steps?.publish === "available" ? t.reviewPublish : Object.values(item.wizard?.steps || {}).includes("needs_action") ? t.handleIssue : t.continueDraft}</button>}
              {item.kind === "draft" && !item.creation_pending && <button className="agent-danger-action" disabled={busy || !item.management?.can_delete} title={(item.management?.delete_blockers || []).join(", ")} onClick={() => { setDeleteCandidate(item); setDraftConfirmId(""); setError(""); }}>{t.deleteDraft}</button>}
            </div>
          </div>
          {deleteCandidate?.draft_id === item.draft_id && item.kind === "draft" && <div className="agent-draft-delete-confirm"><p>{t.deleteDraftWarning}</p><label>{t.confirmDraftId}<input value={draftConfirmId} onChange={(event) => setDraftConfirmId(event.target.value)} autoComplete="off" /></label><div className="agent-actions"><button className="agent-secondary-action" disabled={busy} onClick={() => { setDeleteCandidate(null); setDraftConfirmId(""); }}>{t.cancel}</button><button className="agent-danger-action solid" disabled={busy || draftConfirmId !== item.agent_id} onClick={() => deleteDraft(item)}>{t.deleteDraft}</button></div></div>}
        </article>)}
      </section>}
  </main>;
}
