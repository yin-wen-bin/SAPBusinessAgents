import { useEffect, useRef, useState } from "react";
import type { Locale } from "../lib/types";
import { canRetryFeedback, changedDefinition, clearDiscoveredInput, discoveryFingerprint, diffBusinessLabel, draftStatus, draftStepNames, draftTerminal, feedbackFailureText, feedbackObjectStep, legacyDraftStep, localText, prepareFeedbackRequest, publicInput, publicValues, restoreDiscoveredInput, retainCompatibleInput, technicalIdentity, technicalIdError, validateDraftInput } from "../lib/agentDraft";
import type { FeedbackObjectReference, FeedbackRequest } from "../lib/agentDraft";
import AgentDraftInputs from "./AgentDraftInputs";
import AgentDraftResult from "./AgentDraftResult";
import AgentDraftConversation from "./AgentDraftConversation";
import { clarificationLabel } from "../lib/assistantClarification";
import { openWorkAssistant, type WorkTarget, matchingHandoff, attachHandoff, notesChanged, readNotes, type DraftNotes } from "../lib/workAssistant";
import { acceptanceIcons } from "../lib/acceptanceIcons";
import { AssistantResize, useAssistantWidth } from "./AssistantResize";
import { AssistantAnnotationOverlay, useAssistantAnnotations } from "./AssistantAnnotations";
import type { AnnotationItem } from "../lib/assistantAnnotations";
import AgentSampleProgress, { SampleProgressSummary } from "./AgentSampleProgress";
import AgentTrialProgress, { TrialProgressSummary } from "./AgentTrialProgress";
import AgentFeedbackProgress, { FeedbackProgressSummary } from "./AgentFeedbackProgress";
import AgentPublicationProgress, { PublicationProgressSummary } from "./AgentPublicationProgress";
import { AgentAcceptanceProgress, AgentAcceptanceSetup } from "./AgentAcceptance";
import CodexTrialReview from "./CodexTrialReview";
import { useAcceptanceRuntimePreview } from "./useAcceptanceRuntimePreview";
import AcceptanceOverview from "./AcceptanceOverview";
import AgentDefinitionDetails from "./AgentDefinitionDetails";
import type { AcceptanceCaseDraft } from "./AgentAcceptance";
import { sampleFieldOptions } from "../lib/agentDraft";
import "../styles/agent-draft.css";
import "../styles/assistant-compact.css";
type Props = { initialDraft: any; apiBase: string; locale: Locale; runPath: string; initialStep?: string; onBack: () => void; onPublished: (result: any) => void; onActivatePublished?: (result: any) => void };
type Step = typeof draftStepNames[number];
type DraftAnnotation = NonNullable<FeedbackRequest["annotations"]>[number];
type DraftAnnotationReference = Omit<DraftAnnotation, "comment">;
const catalogModules = ["CO", "Common", "FI", "MM", "PP", "SD"] as const;

async function call(url: string, data?: any, method = "POST", signal?: AbortSignal) {
  const response = await fetch(url, { method: data === undefined && method === "POST" ? "GET" : method, headers: { "Content-Type": "application/json" }, body: data === undefined ? undefined : JSON.stringify(data), signal });
  const value = await response.json().catch(() => { throw Object.assign(new Error("response_invalid"), { uncertain: true }); });
  if (!response.ok) {
    const detail = value.detail;
    throw Object.assign(new Error(typeof detail === "object" ? detail?.code || detail?.message || `HTTP ${response.status}` : detail || `HTTP ${response.status}`), { detail, status: response.status, uncertain: response.status >= 500 && detail?.accepted !== false });
  }
  return value;
}

export default function AgentDraftWorkspace({ initialDraft, apiBase, locale, runPath, initialStep, onBack, onPublished, onActivatePublished }: Props) {
  const tr = (zh: string, en: string) => locale === "zh" ? zh : en;
  const [draft, setDraft] = useState(initialDraft);
  const draftRef = useRef(initialDraft);
  const [manifestText, setManifestText] = useState(JSON.stringify(initialDraft.package.manifest, null, 2));
  const [readme, setReadme] = useState(initialDraft.package.readme || "");
  const [rules, setRules] = useState(initialDraft.package.rules || "");
  const [step, setStep] = useState<Step>(draftStepNames.includes(initialStep as Step) ? initialStep as Step : "purpose");
  const [input, setInput] = useState<Record<string, any>>(() => publicValues(initialDraft.package.manifest.execution?.inputSchema || {}, {}, true));
  const [secrets, setSecrets] = useState<Record<string, string>>({});
  const [fieldErrors, setFieldErrors] = useState<Record<string, string>>({});
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [remoteConflict, setRemoteConflict] = useState(false);
  const [feedback, setFeedback] = useState("");
  const [assistantOpen, setAssistantOpen] = useState(false);
  const [wideInfo, setWideInfo] = useState(() => typeof window !== "undefined" && window.matchMedia("(min-width: 680px)").matches);
  useEffect(() => {
    const wide = window.matchMedia("(min-width: 680px)");
    const update = () => setWideInfo(wide.matches);
    wide.addEventListener("change", update);
    return () => wide.removeEventListener("change", update);
  }, []);
  const assistantWidth = useAssistantWidth("draft", 360);
  const [annotationMode, setAnnotationMode] = useState(false);
  const [annotationItems, setAnnotationItems] = useState<AnnotationItem<DraftAnnotationReference>[]>([]);
  const [replyToClarificationId, setReplyToClarificationId] = useState<string | undefined>();
  const [clarificationOptionId, setClarificationOptionId] = useState<string | undefined>();
  const [runtimeDiagnostics, setRuntimeDiagnostics] = useState<any[]>([]);
  const [locateSequence, setLocateSequence] = useState(0);
  const [feedbackImages, setFeedbackImages] = useState<{ id: string; name: string }[]>([]);
  const [imageReviewed, setImageReviewed] = useState(false);
  const [feedbackSelection, setFeedbackSelection] = useState<FeedbackRequest["selection"]>();
  const [feedbackContext, setFeedbackContext] = useState<{ fieldPath?: string; runId?: string; acceptanceCampaignId?: string }>({});
  const [retryOfTurn, setRetryOfTurn] = useState<number | undefined>();
  const [retryIntent, setRetryIntent] = useState<"explain" | "revise" | null>(null);
  const [uncertainFeedback, setUncertainFeedback] = useState(false);
  const [feedbackDialogOpen, setFeedbackDialogOpen] = useState(false);
  const [feedbackLaunch, setFeedbackLaunch] = useState<any>(null);
  const [feedbackConnectionError, setFeedbackConnectionError] = useState(false);
  const pendingFeedbackRequest = useRef<FeedbackRequest | null>(null);
  // User-selected product default for NEW Agent-draft revisions, not a server-side bypass.
  const workbuddyTrusted = true;
  const acceptanceRuntimeInfo = useAcceptanceRuntimePreview(`${apiBase}/api/authoring/agents/${encodeURIComponent(draft.draft_id)}`, draft.draft_id, draft.revision, step === "acceptance" && !draft.trial_review);
  const [acceptanceCaseErrors, setAcceptanceCaseErrors] = useState<Record<number, Record<string, string>>>({});
  const [acceptanceSetupError, setAcceptanceSetupError] = useState("");
  const acceptanceSubmission = useRef<{ body: any; uncertain: boolean } | null>(null);
  const acceptanceCasesBinding = useRef("");
  const feedbackAfterClose = useRef<null | (() => void)>(null);
  const [identityInput, setIdentityInput] = useState(initialDraft.agent_id || "");
  const [identityCheck, setIdentityCheck] = useState<{ agent_id: string; revision: number; available: boolean } | null>(null);
  const [autoDiscover, setAutoDiscover] = useState(false);
  const [autoFilled, setAutoFilled] = useState<Record<string, any>>({});
  const autoFilledRef = useRef(autoFilled); autoFilledRef.current = autoFilled;
  const [discovery, setDiscovery] = useState<any>(null);
  const [sampleDialogOpen, setSampleDialogOpen] = useState(false);
  const [selectingSampleFields, setSelectingSampleFields] = useState(false);
  const [selectedSampleFields, setSelectedSampleFields] = useState<string[]>([]);
  const [sampleReadiness, setSampleReadiness] = useState<any>(null);
  const [samplePreflightBusy, setSamplePreflightBusy] = useState(false);
  const [samplePreflightError, setSamplePreflightError] = useState(false);
  const sampleSubmitting = useRef(false);
  const pendingSampleRequest = useRef<any>(null);
  const sampleInputsRef = useRef<HTMLDivElement>(null);
  const sampleManualField = useRef<string | null>(null);
  const sampleReviewFocus = useRef(false);
  const [confirmedSample, setConfirmedSample] = useState("");
  const [discoveryInputHash, setDiscoveryInputHash] = useState("");
  const [trial, setTrial] = useState<any>(initialDraft.trial || null);
  const [run, setRun] = useState<any>(null);
  const [trialDialogOpen, setTrialDialogOpen] = useState(false);
  const [trialConnectionError, setTrialConnectionError] = useState(false);
  const trialResultRef = useRef<HTMLDivElement>(null);
  const trialReviewFocus = useRef(false);
  const [report, setReport] = useState<any>(null);
  const [acceptanceCampaign, setAcceptanceCampaign] = useState<any>(null);
  const [acceptanceSetupOpen, setAcceptanceSetupOpen] = useState(false);
  const [acceptanceProgressOpen, setAcceptanceProgressOpen] = useState(false);
  const [acceptanceConnectionError, setAcceptanceConnectionError] = useState(false);
  const [acceptanceCases, setAcceptanceCases] = useState<AcceptanceCaseDraft[]>([]);
  const [acceptanceSampleCase, setAcceptanceSampleCase] = useState<number | null>(null);
  const acceptanceResultRef = useRef<HTMLDivElement>(null);
  const [operation, setOperation] = useState<any>(initialDraft.active_operation || null);
  const [publication, setPublication] = useState<any>(initialDraft.publication_operation || null);
  const [publicationDialogOpen, setPublicationDialogOpen] = useState(false);
  const [publicationConnectionError, setPublicationConnectionError] = useState(false);
  const [diff, setDiff] = useState<any>(null);
  const [compareBaseline, setCompareBaseline] = useState<"revision" | "source">(initialDraft.technical_identity?.kind === "version_upgrade" ? "source" : "revision");
  const [compareFrom, setCompareFrom] = useState(Math.max(1, initialDraft.revision - 1));
  const [compareTo, setCompareTo] = useState(initialDraft.revision);
  const [targetVersion, setTargetVersion] = useState(initialDraft.target_version || initialDraft.package.manifest.version);
  const [catalogModule, setCatalogModule] = useState(initialDraft.catalog_module || initialDraft.package.manifest.module || "Common");
  const [leaveDialogOpen, setLeaveDialogOpen] = useState(false);
  const [uiStateUnsynced, setUiStateUnsynced] = useState(false);
  const uiStateQueue = useRef<Promise<void>>(Promise.resolve());
  const stepHistoryReady = useRef(false);
  const restoringStepHistory = useRef(false);
  const chatRef = useRef<HTMLTextAreaElement>(null);

  const mainEditorRef = useRef<HTMLDivElement>(null);
  const pendingLocate = useRef<FeedbackObjectReference | null>(null);

  const assistantToggleRef = useRef<HTMLButtonElement>(null);
  const assistantWasOpen = useRef(false);
  const progressRef = useRef<HTMLParagraphElement>(null);
  const pendingFocus = useRef(false);
  const base = `${apiBase}/api/authoring/agents/${encodeURIComponent(draft.draft_id)}`;
  const dirty = changedDefinition(draft, manifestText, readme, rules);
  const dirtyRef = useRef(dirty);
  const inputRef = useRef(input); inputRef.current = input;
  const sampleApplied = useRef("");
  let manifest: any;
  try { manifest = JSON.parse(manifestText); } catch { manifest = draft.package.manifest; }
  const schema = manifest.execution?.inputSchema || { type: "object", properties: {} };
  const sampleFields = sampleFieldOptions(schema, locale, input).map((field) => {
    const assessment = (sampleReadiness?.revision === draft.revision ? sampleReadiness : draft.sample_readiness)?.fields
      ?.find((item: any) => item.field === field.key);
    const reasons: Record<string, [string, string]> = {
      complex_input: ["复杂参数需手工填写", "Enter complex input manually"],
      organizational_scope: ["组织范围需手工指定", "Enter organizational scope manually"],
      input_branch_ambiguous: ["请先确定输入分支", "Select the input branch first"],
      skill_requires_input: ["Skill 需要此参数，不能用它反向查找", "A Skill requires this input and cannot discover it"],
      mapping_missing: ["定义中缺少可核对的读取字段映射", "No verifiable read-field mapping is declared"],
      range_boundary: ["查询范围边界需手工指定，不能从样本记录反推", "Enter the query boundary manually; a sample record cannot determine it"],
      cross_source_scope_unproven: ["已填条件分布在不同来源，当前选样无法证明关联范围；请手工填写", "Supplied scope spans different sources; discovery cannot prove the relationship. Enter manually"],
      declared_odata_relationship: ["沿已声明的关系核对全部条件后选样", "Discover after verifying all conditions through declared relationships"],
      private_or_unknown_input: ["敏感或未声明参数需手工填写", "Enter sensitive or undeclared input manually"],
    };
    return { ...field, disabled: field.disabled || assessment?.status === "manual",
      reason: field.reason || (assessment?.status === "manual" ? reasons[assessment.reason]?.[locale === "zh" ? 0 : 1] || assessment.reason : "") };
  });
  const sampleScopeMissing = Boolean(sampleReadiness?.blocking_fields?.some((name: string) =>
    sampleReadiness.fields?.some((item: any) => item.field === name && item.reason === "organizational_scope")));
  const campaignActive = Boolean(acceptanceCampaign && !["passed", "failed", "blocked", "cancelled", "interrupted", "superseded"].includes(acceptanceCampaign.status));
  const publicationActive = Boolean(publication && !draftTerminal.has(publication.status));
  const active = Boolean(operation && !draftTerminal.has(operation.status)) || publicationActive || campaignActive || (draft.conversation || []).some((turn: any) => turn.kind === "feedback" && ["queued", "running", "cancelling"].includes(turn.status));
  const locked = busy || active || draft.status === "published";
  const actionable = !locked && !dirty && !remoteConflict;
  const identity = technicalIdentity(draft);
  const identityReady = identity.confirmed;
  const identityEditable = actionable && identity.can_rename;
  const identityChanged = identityInput !== identity.agent_id;
  const hasLocalEdits = dirty || identityChanged || catalogModule !== (draft.catalog_module || manifest.module || "Common");
  dirtyRef.current = hasLocalEdits;
  const identityError = technicalIdError(identityInput, locale);
  const checkedIdentity = Boolean(identityCheck?.available && identityCheck.agent_id === identityInput && identityCheck.revision === draft.revision);
  const validationActionable = actionable && identityReady;
  const acceptance = draft.trial_review ? draft.acceptance : report?.acceptance || draft.acceptance;
  const staticChecks = report?.static_checks || draft.static_checks || {};
  const presentation = staticChecks.presentation_contract || draft.presentation || {};
  const acceptanceReadiness = draft.acceptance_readiness || staticChecks.acceptance_readiness;
  const effectiveTrial = report?.effective_trial || draft.effective_trial;
  const presentationReady = presentation.status === "ready";
  const staticLabel = staticChecks.errors?.length
    ? tr("自动检查未通过", "Automatic checks failed")
    : staticChecks.checks?.length && !presentationReady
      ? tr("执行检查通过，基础资料待完善", "Execution checks passed; documentation needs attention")
      : staticChecks.checks?.length
        ? tr("自动检查通过", "Automatic checks passed")
        : tr("尚未检查", "Not checked");
  const formalAcceptanceReady = validationActionable
    && acceptanceReadiness?.status === "ready"
    && acceptance?.reused_validation !== true
    && !staticChecks.errors?.length
    && presentationReady
    && ["PASS", "INCONCLUSIVE"].includes(String(effectiveTrial?.verdict || ""))
    && effectiveTrial?.business_output_available === true
    && effectiveTrial?.output_schema_valid === true
    && effectiveTrial?.read_only_audit === true;
  const publishability = draft.trial_review ? draft.publishability : report?.publishability || draft.publishability;
  const canPublish = identityReady && (publishability?.can_publish === true || publishability?.allowed === true);
  const sampleFingerprint = discoveryFingerprint(draft.revision, input);
  const hasVerifiedSample = Boolean(discovery && ["ready", "completed", "needs_input"].includes(discovery.status) && Object.keys(discovery.field_sources || {}).length);
  const sampleConfirmed = Boolean(hasVerifiedSample && confirmedSample === sampleFingerprint && discoveryInputHash === sampleFingerprint);
  const requiresSampleConfirmation = autoDiscover || Object.keys(autoFilled).length > 0;
  const conversation = draft.conversation || [];
  const latestTurn = conversation[conversation.length - 1];
  const latestFeedbackTurn = [...conversation].reverse().find((item: any) => item.kind === "feedback");
  const feedbackTurnNumber = operation?.kind === "feedback" ? operation?.detail?.turn ?? operation?.turn : feedbackLaunch?.turn;
  const feedbackProgressTurn = (feedbackTurnNumber == null ? null : conversation.find((item: any) => (item.turn ?? item.turn_number) === feedbackTurnNumber && item.kind === "feedback")) || feedbackLaunch || latestFeedbackTurn;
  const feedbackOperation = operation?.kind === "feedback" ? operation : null;
  const feedbackTaskActive = Boolean(feedbackOperation && !draftTerminal.has(feedbackOperation.status)) || ["starting", "start_uncertain", "queued", "running", "cancelling"].includes(String(feedbackProgressTurn?.status || ""));
  const assistantCanSubmit = !busy && !remoteConflict && draft.status !== "published"
    && (!active || feedbackTaskActive);
  const currentClarifications = Array.isArray(draft.pending_clarifications)
    ? draft.pending_clarifications.filter((item: any) => item.state !== "expired" && (item.applicable_revision || item.revision) === draft.revision)
    : conversation.filter((item: any) => item.status === "completed" && item.decision?.pending_clarification?.revision === draft.revision
      && !conversation.some((later: any) => ["completed", "queued", "running", "waiting"].includes(later.status) && later.decision?.reply_to_clarification_id === item.decision.pending_clarification.id))
      .map((item: any) => item.decision.pending_clarification);
  const trialRunId = trial?.run_id || draft.trial?.run_id;
  useEffect(()=>{
    const h=matchingHandoff("agent_trial",{kind:"agent",id:draft.draft_id,revision:draft.revision});
    if(h?.input && !dirtyRef.current)setInput(curr=>({...curr,...publicValues(schema,h.input || {})}));
  },[draft.draft_id,draft.revision]);
  const acceptanceDefaultInput = run && draftTerminal.has(run.status)
    && Number(trial?.revision ?? trial?.draft_revision) === Number(draft.revision)
    ? publicValues(schema, run.input || {})
    : publicValues(schema, input);

  useEffect(() => {
    const url = new URL(window.location.href);
    url.searchParams.set("draft", draft.draft_id);
    url.searchParams.set("step", step);
    const location = `${url.pathname}${url.search}`;
    if (!stepHistoryReady.current || restoringStepHistory.current) history.replaceState({}, "", location);
    else history.pushState({}, "", location);
    stepHistoryReady.current = true;
    restoringStepHistory.current = false;
    uiStateQueue.current = uiStateQueue.current.then(async () => {
      try {
        await call(`${base}/ui-state`, { lastStep: step }, "PUT");
        setUiStateUnsynced(false);
      } catch {
        setUiStateUnsynced(true);
      }
    });
  }, [base, draft.draft_id, step]);

  useEffect(() => {
    const restoreStep = () => {
      const params = new URLSearchParams(window.location.search);
      if (params.get("draft") !== draft.draft_id) return;
      const restored = legacyDraftStep(params.get("step"));
      if (!restored || restored === step) return;
      restoringStepHistory.current = true;
      setStep(restored);
    };
    window.addEventListener("popstate", restoreStep);
    return () => window.removeEventListener("popstate", restoreStep);
  }, [draft.draft_id, step]);

  const replace = (value: any, replaceEditor = true) => {
    if (!value?.package?.manifest || value.draft_id !== draftRef.current.draft_id) return;
    if (value.revision < draftRef.current.revision) return;
    if (!replaceEditor && dirtyRef.current && value.revision > draftRef.current.revision) { setRemoteConflict(true); return; }
    // A background assistant revision must refresh a clean editor. Otherwise
    // the old editor text falsely becomes "unsaved" and can overwrite AI edits.
    const refreshEditor = replaceEditor || value.revision > draftRef.current.revision && !dirtyRef.current;
    if (refreshEditor || !dirtyRef.current) {
      if (value.agent_id !== draftRef.current.agent_id) setIdentityInput(value.agent_id);
      setCatalogModule(value.catalog_module || value.package.manifest.module || "Common");
    }
    if (value.revision !== draftRef.current.revision) {
      const previousSchema = draftRef.current.package.manifest.execution?.inputSchema || {};
      setReport(null); setRun(null); setTrial(null); setTrialDialogOpen(false); setTrialConnectionError(false); setDiscovery(null); setDiscoveryInputHash(""); setConfirmedSample(""); setAutoDiscover(false); setAutoFilled({}); setSecrets({}); setSampleReadiness(null); setAcceptanceCampaign(null); setAcceptanceSetupOpen(false); setAcceptanceProgressOpen(false); setAcceptanceCases([]); setAcceptanceSampleCase(null); sampleApplied.current = "";
      setInput((current) => retainCompatibleInput(previousSchema, value.package.manifest.execution?.inputSchema || {}, current));
      setCompareFrom(Math.max(1, value.revision - 1)); setCompareTo(value.revision);
      setIdentityCheck(null);
      setAnnotationMode(false);
    }
    draftRef.current = value;
    setDraft(value);
    setOperation(value.active_operation || null);
    if (value.publication_operation) setPublication(value.publication_operation);
    setTrial(value.trial || null);
    if (pendingFeedbackRequest.current && value.active_operation?.request_id === pendingFeedbackRequest.current.requestId) {
      pendingFeedbackRequest.current = null; setUncertainFeedback(false); setFeedback(""); setRetryOfTurn(undefined); setRetryIntent(null);
    }
    if (refreshEditor) { setManifestText(JSON.stringify(value.package.manifest, null, 2)); setReadme(value.package.readme || ""); setRules(value.package.rules || ""); }
  };
  const refresh = async (replaceEditor = false) => {
    const value = await call(base);
    replace(value, replaceEditor && !dirtyRef.current);
    return value;
  };
  const action = async (work: () => Promise<void>) => {
    setBusy(true); setError(""); setNotice("");
    try { await work(); } catch (failure: any) {
      const code = String(failure.message || "request_failed");
      const labels: Record<string, [string, string]> = {
        agent_draft_conflict: ["草稿已变化。请刷新并核对修改后再重试。", "The draft changed. Refresh and review before retrying."],
        agent_draft_operation_active: ["当前草稿有任务正在执行，请等待或取消。", "A draft operation is active. Wait or cancel it."],
        agent_draft_published: ["该草稿已经发布，请创建新版本。", "This draft is published. Create a new version."],
        runtime_disabled: ["Runtime已停用，仍可手工输入并试运行。", "The Runtime is disabled. Manual trial input remains available."],
        agent_technical_id_taken: ["该技术 ID 已被占用，请换一个名称并重新检查。", "This technical ID is already taken. Choose another name and check again."],
        agent_technical_id_invalid: ["技术 ID 格式无效或属于系统保留名称。", "The technical ID is invalid or is a reserved system name."],
        agent_identity_unknown: ["无法确认此草稿的身份来源，技术 ID 和发布操作已锁定。", "The draft identity origin cannot be confirmed. Technical ID and publication actions are locked."],
        agent_id_immutable: ["该 Agent 的技术 ID 已锁定，不能在此修改。", "This Agent's technical ID is locked and cannot be changed here."],
        agent_technical_id_confirmation_required: ["请先确认技术 ID，再选样、试运行或发布。", "Confirm the technical ID before discovery, trial or publication."],
        agent_business_output_contract_missing: ["该草稿只有技术状态，缺少确定性业务规则和业务输出。请先完善定义再试运行。", "This draft has technical status only and lacks a deterministic business rule and business output. Complete the definition before running a trial."],
        agent_trial_business_output_missing: ["SAP查询已执行，但没有生成可展示的业务结果。请完善业务规则和展示定义后重试。", "The SAP query ran, but no displayable business result was generated. Complete the business rule and presentation, then retry."],
        agent_trial_required: ["请先完成一次具备业务结果的只读试运行。", "Complete a read-only trial with business output first."],
        agent_acceptance_contract_missing: ["当前定义缺少正式验收比较契约。", "The definition has no formal acceptance comparison contract."],
        agent_acceptance_mode_invalid: ["当前验收模式无效，请在Agent定义中选择三级验收或确定性运行验收。", "The acceptance mode is invalid. Select three-stage or deterministic-runtime acceptance in the Agent definition."],
        agent_acceptance_contract_not_ready: ["验收定义或当前试运行输出尚未就绪，请查看验收准备检查。", "The contract or current trial output is not ready; review acceptance readiness."],
        agent_acceptance_request_conflict: ["该验收请求编号已用于其他案例，请重新开始。", "This acceptance request ID was already used for different cases. Start again."],
        agent_acceptance_reused: ["此纯文案修订已复用来源版本的PASS验收，无需再次访问SAP。", "This documentation-only revision already reuses the source version PASS acceptance; SAP does not need to be queried again."],
        agent_presentation_contract_invalid: ["请先补齐业务域、SAP业务组件和业务步骤详细说明。", "Complete the business domain, SAP components and business-step detail first."],
        runtime_not_selectable: ["请先在系统配置中启用Runtime，并检查模型与推理强度。", "Enable the Runtime and check its model and reasoning effort in system settings."],
        runtime_agent_explanation_unavailable: ["当前 Runtime 无法保障只读解释模式，请更换受支持的 Runtime。", "The current Runtime cannot guarantee read-only explanation mode. Select a supported Runtime."],
        agent_feedback_context_invalid: ["引用的字段或运行记录不属于当前草稿，请刷新后重试。", "The referenced field or run record does not belong to this draft. Refresh and retry."],
      };
      setError(labels[code]?.[locale === "zh" ? 0 : 1] || (/^draft_prompt_|^agent_authoring_context_too_large$|^agent_feedback_|^agent_harness_|^agent_explanation_|^runtime_authentication_|^workbuddy_authentication_|^runtime_model_check_required$/.test(code) ? feedbackFailureText(code, locale) : `${tr("操作未完成，请核对输入或重试。", "The operation did not complete. Check inputs or retry.")}${/^[a-z][a-z0-9_]{0,79}$/.test(code) ? ` (${code})` : ""}`));
    } finally { setBusy(false); }
  };

  useEffect(() => {
    const beforeUnload = (event: BeforeUnloadEvent) => { if (dirtyRef.current) event.preventDefault(); };
    window.addEventListener("beforeunload", beforeUnload);
    return () => { window.removeEventListener("beforeunload", beforeUnload); };
  }, []);
  useEffect(() => {
    if (!assistantOpen) return;
    const closeOnEscape = (event: KeyboardEvent) => {
      if (event.key !== "Escape") return;
      setAnnotationMode(false);
      setAssistantOpen(false);
      requestAnimationFrame(() => assistantToggleRef.current?.focus());
    };
    window.addEventListener("keydown", closeOnEscape);
    return () => window.removeEventListener("keydown", closeOnEscape);
  }, [assistantOpen]);
  useEffect(() => {
    if (assistantWasOpen.current && !assistantOpen) {
      requestAnimationFrame(() => assistantToggleRef.current?.focus());
    }
    assistantWasOpen.current = assistantOpen;
  }, [assistantOpen]);
  useEffect(() => { if (pendingFocus.current && active) { progressRef.current?.focus(); pendingFocus.current = false; } }, [active]);
  useEffect(() => {
    let stopped = false;
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    const poll = async () => {
      try {
        const value = await call(base, undefined, "GET", controller.signal);
        if (stopped) return;
        replace(value, !dirtyRef.current);
        setFeedbackConnectionError(false);
        setPublicationConnectionError(false);
        const sample = value.sample_discovery || value.metadata?.sample_discovery || (value.active_operation?.kind === "sample_discovery" ? value.active_operation.detail : null);
        if (sample?.run_id && sample.revision === value.revision && !sampleSubmitting.current) {
          setDiscovery((current: any) => current?.run_id && current.run_id !== sample.run_id && current.created_at > sample.created_at ? current : sample);
          if (["queued", "running", "cancelling"].includes(sample.status)) setAutoDiscover(true);
        }
        const id = value.trial?.run_id;
        if (id) {
          const latestRun = await call(`${apiBase}/api/runs/${encodeURIComponent(id)}`, undefined, "GET", controller.signal);
          if (!stopped) {
            setRun(latestRun); setTrialConnectionError(false);
            if (draftTerminal.has(latestRun.status)) {
              const latestReport = await call(`${base}/validation-report`, undefined, "GET", controller.signal);
              if (!stopped) { setReport(latestReport); if (latestReport.trial) setTrial(latestReport.trial); }
            }
          }
        }
      } catch (failure: any) { if (!stopped && failure.name !== "AbortError") { if (trialRunId) setTrialConnectionError(true); setFeedbackConnectionError(true); if (publicationActive) setPublicationConnectionError(true); setError(tr("进度连接中断，正在重试；已保存的任务不会丢失。", "Progress connection interrupted; retrying. Saved work is retained.")); } }
      if (!stopped) timer = setTimeout(poll, document.hidden ? 10000 : 3000);
    };
    void poll();
    return () => { stopped = true; controller.abort(); clearTimeout(timer); };
  }, [base, trialRunId, publicationActive]);

  useEffect(() => {
    const controller = new AbortController();
    call(`${base}/acceptance-campaigns`, undefined, "GET", controller.signal)
      .then((items: any[]) => {
        if (!items?.length) return;
        return call(`${base}/acceptance-campaigns/${encodeURIComponent(items[0].campaign_id)}`, undefined, "GET", controller.signal);
      })
      .then((value) => { if (value) setAcceptanceCampaign(value); })
      .catch((failure) => { if (failure.name !== "AbortError") setAcceptanceConnectionError(true); });
    return () => controller.abort();
  }, [base]);

  useEffect(() => {
    const campaignId = acceptanceCampaign?.campaign_id;
    if (!campaignId || !campaignActive) return;
    let stopped = false;
    let timer: ReturnType<typeof setTimeout>;
    const controller = new AbortController();
    const load = async () => {
      try {
        const value = await call(`${base}/acceptance-campaigns/${encodeURIComponent(campaignId)}`, undefined, "GET", controller.signal);
        if (stopped) return;
        setAcceptanceCampaign(value); setAcceptanceConnectionError(false);
        if (["passed", "failed", "blocked", "cancelled", "interrupted", "superseded"].includes(value.status)) {
          setReport(await call(`${base}/validation-report`, undefined, "GET", controller.signal));
          await refresh(false); return;
        }
      } catch (failure: any) {
        if (!stopped && failure.name !== "AbortError") setAcceptanceConnectionError(true);
      }
      if (!stopped) timer = setTimeout(load, document.hidden ? 10000 : 2500);
    };
    void load();
    return () => { stopped = true; controller.abort(); clearTimeout(timer); };
  }, [base, acceptanceCampaign?.campaign_id, campaignActive]);

  useEffect(() => {
    if (typeof EventSource === "undefined") return;
    const after = Number(draftRef.current.conversation_event_sequence || 0);
    const stream = new EventSource(`${base}/conversation/events?after=${Number.isFinite(after) ? after : 0}`);
    let timer: ReturnType<typeof setTimeout> | undefined;
    const received = (event: Event) => {
      if (["runtime_diagnostic", "tool_summary"].includes(event.type)) {
        try {
          const value = JSON.parse((event as MessageEvent).data);
          setRuntimeDiagnostics((current) => current.some((item) => item.sequence === value.sequence) ? current : [...current.slice(-99), value]);
        } catch { /* Malformed diagnostics cannot change draft state. */ }
      }
      if (timer) clearTimeout(timer);
      timer = setTimeout(() => { void refresh(false).then(() => setFeedbackConnectionError(false)).catch(() => setFeedbackConnectionError(true)); }, 100);
    };
    for (const kind of ["turn_queued", "turn_dispatched", "phase", "tool_summary", "runtime_diagnostic", "turn_finished", "turn_withdrawn", "trial_review_recheck_blocked"]) stream.addEventListener(kind, received);
    stream.onerror = () => setFeedbackConnectionError(true);
    stream.onopen = () => setFeedbackConnectionError(false);
    return () => { if (timer) clearTimeout(timer); stream.close(); };
  }, [base, draft.draft_id]);

  useEffect(() => {
    const campaignId = acceptanceCampaign?.campaign_id;
    if (!campaignId || !campaignActive || typeof EventSource === "undefined") return;
    const stream = new EventSource(`${base}/acceptance-campaigns/${encodeURIComponent(campaignId)}/events`);
    const controller = new AbortController();
    let stopped = false;
    const update = async () => {
      try {
        const value = await call(`${base}/acceptance-campaigns/${encodeURIComponent(campaignId)}`, undefined, "GET", controller.signal);
        if (!stopped) { setAcceptanceCampaign(value); setAcceptanceConnectionError(false); }
      } catch (failure: any) {
        if (!stopped && failure.name !== "AbortError") setAcceptanceConnectionError(true);
      }
    };
    const events = ["campaign_queued", "campaign_started", "case_started", "case_stage_started", "source_anchor_captured", "case_completed", "campaign_completed", "campaign_cancelling", "campaign_finished_without_certificate", "campaign_superseded", "campaign_interrupted"];
    events.forEach((name) => stream.addEventListener(name, update));
    stream.onopen = () => setAcceptanceConnectionError(false);
    stream.onerror = () => setAcceptanceConnectionError(true);
    return () => {
      stopped = true;
      controller.abort();
      events.forEach((name) => stream.removeEventListener(name, update));
      stream.close();
    };
  }, [base, acceptanceCampaign?.campaign_id, campaignActive]);

  useEffect(() => {
    if (!discovery?.run_id || sampleApplied.current === discovery.run_id) return;
    let stopped = false; let timer: ReturnType<typeof setTimeout>;
    const controller = new AbortController();
    const poll = async () => {
      try {
        const value = await call(`${base}/sample-discovery/${encodeURIComponent(discovery.run_id)}`, undefined, "GET", controller.signal);
        if (stopped) return;
        setDiscovery(value);
        if (["ready", "completed", "needs_input"].includes(value.status)) {
          const sourceRevision = value.revision ?? value.expected_revision ?? draft.revision;
          if (sourceRevision === draft.revision && !dirtyRef.current) {
            const restored = restoreDiscoveredInput(schema, draft.revision, inputRef.current, value, autoFilledRef.current);
            if (restored) {
              setInput(restored.input); setAutoFilled(restored.autoFilled); setAutoDiscover(restored.autoDiscover);
              setDiscoveryInputHash(restored.fingerprint); setConfirmedSample(restored.confirmedSample); sampleApplied.current = value.run_id;
              if (restored.scopeChanged) setError(tr("当前参数与已保存样本的查询范围不同。未回填旧样本，请重新查找或改用手工参数。", "Current parameters differ from the saved sample scope. No old sample was applied. Discover again or use manual input."));
            }
          }
          void refresh(false); return;
        }
        if (draftTerminal.has(value.status)) { void refresh(false); return; }
      } catch (failure: any) { if (!stopped && failure.name !== "AbortError") setDiscovery((current: any) => ({ ...current, connection_error: true })); }
      if (!stopped) timer = setTimeout(poll, 3000);
    };
    void poll(); return () => { stopped = true; controller.abort(); clearTimeout(timer); };
  }, [base, discovery?.run_id]);

  useEffect(() => {
    if (step !== "publish") return;
    const controller = new AbortController();
    setDiff(null);
    const query = compareBaseline === "source" ? `baseline=source&toRevision=${compareTo}` : `baseline=revision&fromRevision=${compareFrom}&toRevision=${compareTo}`;
    call(`${base}/diff?${query}`, undefined, "GET", controller.signal).then(setDiff).catch((failure) => {
      if (failure.name === "AbortError") return;
      setError(failure.message === "agent_source_baseline_unavailable"
        ? tr("无法读取创建草稿时绑定的来源版本，当前不会用相邻修订冒充全部发布变更。", "The source version pinned at draft creation is unavailable. Adjacent revisions are not being presented as the full publication change.")
        : tr("无法加载修改对比，请重试。", "Cannot load revision comparison. Retry."));
    });
    return () => controller.abort();
  }, [base, step, compareBaseline, compareFrom, compareTo]);

  const save = () => action(async () => {
    const value = await call(base, { expectedRevision: draft.revision, manifest: JSON.parse(manifestText), readme, rules }, "PUT");
    replace(value); setReport(null); setCompareFrom(Math.max(1, value.revision - 1)); setCompareTo(value.revision); setConfirmedSample("");
    const checked = await call(`${base}/validate`, { expectedRevision: value.revision });
    replace(checked, false);
    setReport(await call(`${base}/validation-report`));
    setNotice(tr("新修订已保存并完成自动检查。", "The revision was saved and automatic checks completed."));
  });
  const saveAndLeave = () => action(async () => {
    const value = await call(base, { expectedRevision: draft.revision, manifest: JSON.parse(manifestText), readme, rules }, "PUT");
    await call(`${base}/validate`, { expectedRevision: value.revision });
    setLeaveDialogOpen(false); onBack();
  });
  const discard = () => { void action(async () => { replace(await call(base)); setRemoteConflict(false); setError(""); }); };
  const updateBasic = (key: string, value: string, lang?: string) => {
    let current;
    try { current = JSON.parse(manifestText); } catch { setError(tr("高级定义不是有效JSON，请先修正或放弃修改。", "Advanced definition is not valid JSON. Correct or discard it first.")); return; }
    if (lang) current[key] = { ...current[key], [lang]: value }; else current[key] = value;
    setManifestText(JSON.stringify(current, null, 2));
  };
  const updateSapModules = (value: string) => {
    let current;
    try { current = JSON.parse(manifestText); } catch { setError(tr("高级定义不是有效JSON，请先修正或放弃修改。", "Advanced definition is not valid JSON. Correct or discard it first.")); return; }
    current.sapModules = [...new Set(value.split(/[，,]/).map((item) => item.trim()).filter(Boolean))];
    setManifestText(JSON.stringify(current, null, 2));
  };
  const updateInputProperty = (key: string, updater: (property: any, root: any) => void) => {
    let current;
    try { current = JSON.parse(manifestText); } catch { setError(tr("高级定义不是有效JSON，请先修正或放弃修改。", "Advanced definition is not valid JSON. Correct or discard it first.")); return; }
    const root = current.execution?.inputSchema;
    const property = root?.properties?.[key];
    if (!root || !property) return;
    updater(property, root);
    setManifestText(JSON.stringify(current, null, 2));
  };
  const setInputDefault = (key: string, raw: string, property: any) => updateInputProperty(key, (next) => {
    if (raw === "__unset__") { delete next.default; return; }
    const type = Array.isArray(property.type) ? property.type.find((item: string) => item !== "null") : property.type;
    if (type === "boolean") next.default = raw === "true";
    else if (type === "number" || type === "integer") next.default = raw === "" ? undefined : Number(raw);
    else if (type === "array") {
      const itemType = Array.isArray(property.items?.type) ? property.items.type.find((item: string) => item !== "null") : property.items?.type;
      next.default = raw.split(/[\n,;，；]+/u).map((item) => item.trim()).filter(Boolean).map((item) => {
        if (itemType === "boolean") return item === "true" ? true : item === "false" ? false : item;
        if (itemType === "number" || itemType === "integer") return Number(item);
        return item;
      });
    }
    else next.default = raw;
    if (next.default === undefined) delete next.default;
  });
  const openAssistant = (prompt = "", context: typeof feedbackContext = {}) => {
    const target:WorkTarget = {kind:"agent",id:draft.draft_id,revision:draft.revision};
    const ref = context.fieldPath || context.acceptanceCampaignId;
    openWorkAssistant({target, context:context.runId ? {kind:"run",id:context.runId} : target,
      prompt: [prompt, ref].filter(Boolean).join("\n")});
  };
  useEffect(()=>{
    const applied=(e:Event)=>{const target=(e as CustomEvent<WorkTarget>).detail;
      if(target?.kind==="agent" && target.id===draft.draft_id) void refresh(false).catch(()=>{});};
    window.addEventListener("sapba:work-assistant-applied",applied);
    return ()=>window.removeEventListener("sapba:work-assistant-applied",applied);
  },[draft.draft_id]);
  const chooseSampleFields = async () => {
    if (!validationActionable || sampleSubmitting.current) return;
    if (pendingSampleRequest.current) { void discover(); return; }
    setSelectedSampleFields(sampleFields.filter((field) => !field.disabled && field.required).map((field) => field.key));
    setSelectingSampleFields(true); setSampleDialogOpen(true);
    setSamplePreflightBusy(true); setSamplePreflightError(false);
    try {
      const result = await call(`${base}/sample-discovery/preflight`, {
        expectedRevision: draft.revision, input: publicValues(schema, input), prepareRuntime: true, runtimePolicy: "system_default",
      });
      setSampleReadiness(result);
      const allowed = sampleFieldOptions(schema, locale, input).filter((field) => !field.disabled && field.required
        && result.fields?.some((item: any) => item.field === field.key && item.status === "discoverable"));
      setSelectedSampleFields(allowed.map((field) => field.key));
    } catch {
      setSamplePreflightError(true);
      setSelectedSampleFields([]);
    } finally { setSamplePreflightBusy(false); }
  };
  const discover = () => {
    if (!validationActionable || sampleSubmitting.current) return;
    const selected = selectedSampleFields.filter((key) => sampleFields.some((field) => field.key === key && !field.disabled));
    if (!pendingSampleRequest.current && (!selected.length || samplePreflightBusy || samplePreflightError || sampleScopeMissing)) return;
    sampleSubmitting.current = true;
    setSelectingSampleFields(false);
    setSampleDialogOpen(true);
    setDiscovery({ status: "starting", phase: "starting", timeout_seconds: 600 });
    return action(async () => {
    setConfirmedSample(""); setDiscoveryInputHash("");
    const fingerprint = discoveryFingerprint(draft.revision, { input: publicValues(schema, input), selectedFields: selected.sort(), runtimePolicy: "system_default" });
    const pending = pendingSampleRequest.current;
    if (pending && pending.fingerprint !== fingerprint) {
      setDiscovery({ status: "start_uncertain", codes: ["sample_request_scope_changed"] });
      sampleSubmitting.current = false;
      return;
    }
    const payload = pending?.payload || { expectedRevision: draft.revision, input: publicValues(schema, input), selectedFields: selected, runtimePolicy: "system_default", requestId: crypto.randomUUID() };
    pendingSampleRequest.current = { fingerprint, payload };
    try {
      if (pending) {
        const current = await call(base);
        const restored = current.sample_discovery;
        if (restored?.request_id === payload.requestId) {
          setDiscovery(restored); setOperation(current.active_operation || null); pendingSampleRequest.current = null; return;
        }
      }
      const value = await call(`${base}/sample-discovery`, payload);
      setDiscovery(value); setOperation({ ...value, kind: "sample_discovery", status: value.status || "queued" });
      pendingSampleRequest.current = null;
    } catch (failure: any) {
      const uncertain = failure.uncertain || !failure.status;
      if (!uncertain) pendingSampleRequest.current = null;
      setDiscovery(uncertain ? { status: "start_uncertain", codes: ["sample_start_unconfirmed"] }
        : failure.detail?.detail?.sample_discovery || { status: "start_failed", execution_started: false,
            runtime_binding_source: "system_default",
            codes: [typeof failure.detail?.code === "string" ? failure.detail.code : "sample_discovery_start_failed"] });
    } finally { sampleSubmitting.current = false; }
    });
  };
  const reviewSample = () => {
    sampleReviewFocus.current = true;
    setSampleDialogOpen(false);
  };
  const cancelSample = async () => {
    if (!discovery?.run_id || discovery.status === "cancelling") return;
    setDiscovery((current: any) => ({ ...current, status: "cancelling", phase: "cleaning_up" }));
    try {
      setDiscovery(await call(`${base}/sample-discovery/${encodeURIComponent(discovery.run_id)}/cancel`, {}));
      await refresh(false);
    } catch { setDiscovery((current: any) => ({ ...current, connection_error: true })); }
  };
  const [fixture, setFixture] = useState("");
  const runDebug = (live: boolean) => {
    if (!actionable) return;
    const errors = validateDraftInput(schema, input, live ? secrets : {}, locale);
    setFieldErrors(errors);
    if (Object.keys(errors).length) { setError(tr("请检查参数。离线调试只能使用模拟值。", "Check inputs. Use synthetic values only for offline debugging.")); return; }
    if (live && requiresSampleConfirmation && !sampleConfirmed) { setError(tr("请先确认回填参数。", "Confirm the proposed inputs first.")); return; }
    let data: Record<string, unknown> | undefined;
    if (!live && fixture.trim()) {
      try { data = JSON.parse(fixture); if (!data || typeof data !== "object" || Array.isArray(data)) throw Error(); }
      catch { setError(tr("模拟数据必须是 JSON 对象。", "Fixture must be a JSON object.")); return; }
    }
    if (live && !window.confirm(tr("使用当前参数执行一次真实 SAP 只读调试？结果不能用于验收或发布。", "Run one live, read-only SAP debug with these inputs? This cannot qualify for review or publication."))) return;
    return action(async () => {
      await call(`${base}/live-validate`, { expectedRevision: draft.revision, input: publicValues(schema, input),
        sensitiveInputs: live ? secrets : {}, autoDiscover: false, requestId: crypto.randomUUID(),
        purpose: live ? "debug" : "offline", confirmDebug: live, fixture: data });
      if (live) setSecrets({});
      await refresh(false);
    });
  };
  const runTrial = () => {
    if (!validationActionable) return;
    const errors = validateDraftInput(schema, input, secrets, locale); setFieldErrors(errors);
    if (Object.keys(errors).length) { setError(tr("请修正标出的查询参数。", "Correct the highlighted query parameters.")); return; }
    if (requiresSampleConfirmation && !sampleConfirmed) { setError(tr("请先检查并确认回填参数。关闭自动选样会清除未经手工修改的回填值，再使用手工参数。", "Review and confirm the proposed parameters. Turning off discovery clears unedited suggested values so you can enter parameters manually.")); return; }
    setTrialConnectionError(false); setRun(null); setReport(null);
    setTrial({ status: "starting", verdict: "pending", timeout_seconds: 600, started_at: new Date().toISOString() });
    setTrialDialogOpen(true);
    return action(async () => {
      try {
        const value = await call(`${base}/live-validate`, { expectedRevision: draft.revision, input: publicValues(schema, input), sensitiveInputs: secrets, autoDiscover: false, requestId: crypto.randomUUID() });
        void attachHandoff(apiBase,matchingHandoff("agent_trial",{kind:"agent",id:draft.draft_id,revision:draft.revision}),value.trial?.run_id || value.run_id);
        setSecrets({}); setTrial(value.trial || value); setOperation({ status: "queued", kind: "trial" });
        progressRef.current?.focus();
      } catch (failure) {
        setTrial((current: any) => ({ ...current, status: "start_failed", verdict: "FAIL", completed_at: new Date().toISOString() }));
        throw failure;
      }
    });
  };
  const recheckWorkbuddyAuthentication = () => action(async () => {
    const response = await fetch(`${apiBase}/api/system/sdk-runtimes/workbuddy/authentication/check`, {
      method: "POST", headers: { "X-SAPBA-Action": "runtime-authentication", "X-SAPBA-Service-Site-Digest": draft.metadata?.runtime_snapshot?.service_site_digest || "" },
    });
    const value = await response.json();
    if (!response.ok) throw new Error(value.detail?.code || "runtime_authentication_check_required");
    if (value.authentication?.authenticated !== true) throw new Error(value.authentication?.failure_code || "runtime_authentication_check_required");
    setNotice(tr("认证已核对，尚未提交修改。请核对原意见后再点击修改草稿；无法安全恢复的旧绑定仍会被阻止。", "Authentication was checked; no edit was submitted. Review your request before clicking Revise draft. Old bindings without safe recovery evidence remain blocked."));
    await refresh(false);
  });
  const submitFeedback = (intent: "explain" | "revise", deferQuestion?: string) => {
    if (!assistantCanSubmit || (deferQuestion && (dirty || uncertainFeedback || feedbackTaskActive)) || (!deferQuestion && !feedback.trim() && !uncertainFeedback)) return;
    const message = deferQuestion ? tr("暂无法确认", "I don't know") : feedback;
    const workbuddy = draft.metadata?.runtime_snapshot?.provider_id === "workbuddy";
    if (!uncertainFeedback && dirty && (intent === "revise" || feedbackSelection)) {
      setError(tr("请先保存当前修改，再重新核对标注后发送。", "Save the current edits, then review the annotations before sending.")); return;
    }
    if (!deferQuestion && !uncertainFeedback && feedbackSelection && feedbackSelection.revision !== draft.revision) {
      setError(tr("标注已过期或缺少意见，请重新标注并填写。", "An annotation is stale or has no comment. Select the target again and add a comment.")); return;
    }
    if (uncertainFeedback && pendingFeedbackRequest.current?.intent !== intent) return;
    const matchingRetry = retryOfTurn !== undefined && retryIntent === intent;
    if (!matchingRetry) { setRetryOfTurn(undefined); setRetryIntent(null); }
    // An unconfirmed send is a retransmission of the frozen request, including
    // its queue intention and revision; the progress UI must not rewrite it.
    const request = uncertainFeedback && pendingFeedbackRequest.current ? pendingFeedbackRequest.current : prepareFeedbackRequest(pendingFeedbackRequest.current, {
      baseTurn: latestTurn?.turn ?? latestTurn?.turn_number ?? conversation.length,
      baseRevision: draft.revision, feedback: message, locale, intent, step,
      ...feedbackContext, ...(matchingRetry ? { retryOfTurn } : {}),
      ...(replyToClarificationId ? { replyToClarificationId } : {}),
      ...(clarificationOptionId ? { clarificationOptionId } : {}),
      ...(feedbackTaskActive ? { enqueueIfBusy: true } : {}),
      ...(feedbackImages.length ? { imageIds: feedbackImages.map((item) => item.id) } : {}),
      ...(feedbackSelection ? { selection: feedbackSelection } : {}),
      ...(workbuddy && intent === "revise" ? { executionMode: "trusted_local" as const, trustedLocalConfirmed: workbuddyTrusted } : {}),
      ...(deferQuestion ? { replyToClarificationId: deferQuestion, clarificationDisposition: "defer" as const,
        clarificationOptionId: undefined, annotations: [], imageIds: [], selection: undefined,
        fieldPath: undefined, runId: undefined, acceptanceCampaignId: undefined, retryOfTurn: undefined } : {}),
    }, () => crypto.randomUUID());
    const expectedTurn = request.baseTurn + 1;
    pendingFeedbackRequest.current = request;
    setFeedbackConnectionError(false);
    setFeedbackLaunch({
      turn: expectedTurn,
      kind: "feedback",
      status: "starting",
      user_message: request.feedback,
      base_revision: draft.revision,
      result_revision: null,
      decision: { execution: { timeout_seconds: 3600 } },
    });
    setFeedbackDialogOpen(true);
    return action(async () => {
      let value;
      try { value = await call(`${base}/feedback`, request); }
      catch (failure: any) {
        if (pendingFeedbackRequest.current !== request) return; // Polling already confirmed this exact request was accepted.
        const uncertain = failure instanceof TypeError || failure.uncertain;
        setFeedbackLaunch((current: any) => ({ ...current, status: uncertain ? "start_uncertain" : "failed", decision: { ...(current?.decision || {}), error_code: uncertain ? "runtime_agent_feedback_connection_failed" : String(failure.message || "runtime_agent_feedback_failed") }, completed_at: uncertain ? undefined : new Date().toISOString() }));
        if (uncertain) { setUncertainFeedback(true); setFeedbackConnectionError(true); }
        else { pendingFeedbackRequest.current = null; setUncertainFeedback(false); }
        throw failure;
      }
      pendingFeedbackRequest.current = null; setUncertainFeedback(false); setRetryOfTurn(undefined); setRetryIntent(null);
      pendingFocus.current = true;
      setFeedbackLaunch((current: any) => ({ ...current, turn: value.turn ?? value.turn_number ?? expectedTurn, status: value.status || "queued", decision: { ...(current?.decision || {}), task_id: value.task_id } }));
      if (!deferQuestion) { setFeedback(""); setReplyToClarificationId(undefined); setClarificationOptionId(undefined); setFeedbackImages([]); setImageReviewed(false); setFeedbackSelection(undefined); }
      setAssistantOpen(true);
      if (value.status === "waiting") { setFeedbackDialogOpen(false); setFeedbackLaunch(null); }
      if (value.task_id) setOperation({ ...(value.task || value), kind: "feedback", status: value.status || "queued", turn: value.turn ?? value.turn_number });
      await refresh(false); progressRef.current?.focus();
    });
  };
  const retryFeedback = (turn: any) => {
    if (turn.decision?.intent === "review_trial") { setAssistantOpen(false); setStep("acceptance"); return; }
    if (!actionable || uncertainFeedback || !(canRetryFeedback(turn) || turn.status === "needs_review")) return;
    pendingFeedbackRequest.current = null; setUncertainFeedback(false);
    setFeedback(turn.user_message ?? turn.feedback);
    setRetryOfTurn(turn.status === "needs_review" ? undefined : turn.turn ?? turn.turn_number);
    setReplyToClarificationId(undefined); setClarificationOptionId(undefined); setFeedbackSelection(undefined);
    setRetryIntent(turn.decision?.intent === "explain" ? "explain" : "revise");
    setFeedbackContext(turn.status === "needs_review" ? {} : {
      fieldPath: turn.decision?.context?.field_path,
      runId: turn.decision?.context?.run_id,
      acceptanceCampaignId: turn.decision?.context?.acceptance_campaign_id,
    });
    setAssistantOpen(true);
    setNotice(tr("原意见已回填，请核对后确认发送。新一轮基于当前技术 ID 和修订，使用该绑定模型的最新推理强度。", "The original request is prefilled. Review it before confirming. The new turn uses the current technical ID and revision, and the bound model's latest reasoning effort."));
    chatRef.current?.focus();
  };
  const annotationKey = (ref: DraftAnnotationReference) => `${ref.kind}:${ref.path}:${ref.sourceId || ""}`;
  const findAnnotationTarget = (ref: DraftAnnotationReference) => [...(mainEditorRef.current?.querySelectorAll<HTMLElement>("[data-draft-ref]") || [])].find(element =>
    element.dataset.draftRef === ref.path && (element.dataset.draftAnnotationKind || "manifest_field") === ref.kind
    && (element.dataset.draftSourceId || "") === (ref.sourceId || "")) || null;
  const notesEnabled = !hasLocalEdits && !locked && !remoteConflict && !uncertainFeedback && assistantCanSubmit;
  const annotation = useAssistantAnnotations<DraftAnnotationReference>({
    locale, active: annotationMode, onActive: setAnnotationMode, items: annotationItems, onItems: setAnnotationItems,
    enabled: notesEnabled,
    disabledReason: tr("请先保存草稿并核对当前任务状态。", "Save the draft and check its current task state first."),
    locked: uncertainFeedback || busy, canSend: notesEnabled,
    onStart: () => { setAssistantOpen(false); requestAnimationFrame(() => mainEditorRef.current?.focus({ preventScroll: true })); },
    onSend: () => setAnnotationMode(false),
    host: {
      scopeKey: draft.draft_id, revision: draft.revision, root: () => mainEditorRef.current,
      resolve: element => {
        const target = element.closest<HTMLElement>("[data-draft-ref]");
        if (!target?.dataset.draftRef) return null;
        const kind = (target.dataset.draftAnnotationKind || "manifest_field") as DraftAnnotationReference["kind"];
        const path = target.dataset.draftRef;
        if (/^\/manifest\/(slug|module|version|validation)(\/|$)/.test(path)) return null;
        const reference = { kind, path, revision: draft.revision,
          ...(target.dataset.draftSourceId ? { sourceId: target.dataset.draftSourceId } : {}),
          ...(target.dataset.draftSourceDigest ? { sourceDigest: target.dataset.draftSourceDigest } : {}) };
        const label = target.dataset.assistantLabel || [...target.childNodes].find(node => node.nodeType === 3 && node.textContent?.trim())?.textContent?.trim()
          || target.querySelector("h2,h3,span")?.textContent || path;
        return { key: annotationKey(reference), label: label.slice(0, 100), reference, element: target };
      },
      find: findAnnotationTarget, reveal: reference => locateObject(reference),
      stale: reference => {
        if (reference.revision !== draft.revision) return true;
        const source = reference.kind === "static_issue" ? draft.feedback_sources?.static : reference.kind === "trial_issue" ? draft.feedback_sources?.trial : reference.kind === "acceptance_issue" ? draft.feedback_sources?.acceptance : null;
        return Boolean(reference.sourceDigest && source?.digest !== reference.sourceDigest || reference.sourceId && source?.source_id !== reference.sourceId);
      },
    },
  });
  useEffect(() => {
    const read = (event: Event) => {
      (event as CustomEvent<{ notes: DraftNotes }>).detail.notes = {
        target: {kind: "agent", id: draft.draft_id, revision: draft.revision},
        active: annotationMode, enabled: notesEnabled, blocked: !!annotation.locked, stale: annotation.stale,
        editing: !!annotation.editor,
        items: annotationItems.map(({label, reference, comment}) => ({label, path: reference.path, comment})),
        start: () => annotation.start(annotation.hasUnsent), exit: annotation.exit,
        acknowledge: () => setAnnotationItems(current => current === annotationItems ? [] : current),
      };
    };
    window.addEventListener(readNotes, read);
    window.dispatchEvent(new Event(notesChanged));
    return () => {
      window.removeEventListener(readNotes, read);
      window.dispatchEvent(new Event(notesChanged));
    };
  }, [draft.draft_id, draft.revision, annotationItems, annotationMode, annotation.locked, annotation.stale, annotation.editor, notesEnabled]);
  const locateObject = (reference: FeedbackObjectReference) => {
    if (reference.kind === "revision") {
      setCompareBaseline("revision"); setCompareFrom(reference.revision); setCompareTo(reference.resultRevision || reference.revision);
      setStep("publish"); setAnnotationMode(false); pendingLocate.current = reference;
      setLocateSequence((current) => current + 1); return;
    }
    if (reference.revision !== draft.revision) { setNotice(tr("此对象属于旧修订，不能自动定位到新定义。请查看该回合的 Diff。", "This object belongs to an old revision and cannot be rebound. Review the turn Diff.")); return; }
    const source = reference.kind?.startsWith("trial") ? draft.feedback_sources?.trial : reference.kind?.startsWith("acceptance") ? draft.feedback_sources?.acceptance : reference.kind === "static_issue" ? draft.feedback_sources?.static : null;
    if (reference.sourceId && source?.source_id !== reference.sourceId || reference.sourceDigest && source?.digest !== reference.sourceDigest) {
      setNotice(tr("该证据引用已过期，请重新核对当前报告。", "This evidence reference is stale. Review the current report.")); return;
    }
    setStep(feedbackObjectStep(reference)); pendingLocate.current = reference;
    if (reference.path && window.matchMedia("(max-width: 820px)").matches) setAssistantOpen(false);
    setLocateSequence((current) => current + 1);
  };
  useEffect(() => {
    const root = mainEditorRef.current;
    if (!root) return;
    const targets = [...root.querySelectorAll<HTMLElement>("[data-draft-ref]")];
    const reference = pendingLocate.current;
    if (!reference) return;
    pendingLocate.current = null;
    const target = reference.kind === "revision" ? root.querySelector<HTMLElement>(".draft-publish-details")
      : reference.kind === "trial_report" ? trialResultRef.current
      : reference.kind === "acceptance_report" ? acceptanceResultRef.current
      : reference.path ? targets.find((item) => item.dataset.draftRef === reference.path
        && (item.dataset.draftAnnotationKind || "manifest_field") === (reference.kind || "manifest_field")
        && (!reference.sourceId || item.dataset.draftSourceId === reference.sourceId)) : root;
    if (!target) { setNotice(tr("当前页面没有此对象的控件，请查看对应步骤或回合 Diff。", "No control represents this object here. Review its step or turn Diff.")); return; }
    for (let ancestor: HTMLElement | null = target; ancestor && ancestor !== root; ancestor = ancestor.parentElement) {
      if (ancestor instanceof HTMLDetailsElement) ancestor.open = true;
    }
    if (reference.kind === "revision") { const details = target.querySelector("details"); if (details) details.open = true; }
    target.tabIndex = -1; target.scrollIntoView({ block: "center" }); target.focus({ preventScroll: true });
  }, [annotationItems, step, draft.revision, locateSequence, manifestText]);
  const withdrawFeedback = (turn: any) => action(async () => {
    await call(`${base}/feedback/${encodeURIComponent(turn.turn)}/cancel`, {});
    await refresh(false);
  });
  const uploadFeedbackImage = async (file: File) => {
    if (!imageReviewed || !["image/png", "image/jpeg"].includes(file.type) || file.size > 1_000_000 || feedbackImages.length >= 3) {
      setError(tr("请先检查敏感信息；仅支持最多3张、每张不超过1 MB的 PNG/JPEG 图片。", "Review sensitive content first. Up to three PNG/JPEG images of at most 1 MB each are supported.")); return;
    }
    try {
      const dataUrl = await new Promise<string>((resolve, reject) => {
        const reader = new FileReader();
        reader.onload = () => resolve(String(reader.result));
        reader.onerror = () => reject(new Error("image_read_failed"));
        reader.readAsDataURL(file);
      });
      const uploaded = await call(`${base}/feedback-images`, { dataUrl });
      setFeedbackImages((current) => [...current, { id: uploaded.image_id, name: file.name }]);
    } catch {
      setError(tr("截图上传失败，请检查格式或重试。", "Screenshot upload failed. Check the format and retry."));
    }
  };
  const checkIdentity = () => action(async () => {
    if (!identityEditable || identityError) return;
    const result = await call(`${base}/technical-id/check`, { agentId: identityInput });
    setIdentityCheck({ agent_id: result.agent_id, revision: result.revision, available: result.available === true });
  });
  const confirmIdentity = () => action(async () => {
    if (!identityEditable || identityError || !checkedIdentity) return;
    const renamed = identityChanged;
    const value = await call(`${base}/technical-id`, { expectedRevision: draft.revision, agentId: identityInput }, "PUT");
    replace(value); setIdentityInput(value.agent_id); setIdentityCheck(null);
    setNotice(renamed ? tr("技术 ID 已更新并确认。已保存新修订，需重新验证；历史对话保持不变，后续修改基于当前 ID。", "Technical ID changed and confirmed. A new revision requires fresh validation. Conversation history is preserved; future changes use the current ID.") : tr("技术 ID 已确认，现有验收记录保持不变。", "Technical ID confirmed. Existing acceptance records are unchanged."));
  });
  const cancel = () => action(async () => {
    if (acceptanceCampaign?.campaign_id && campaignActive) await call(`${base}/acceptance-campaigns/${acceptanceCampaign.campaign_id}/cancel`, {});
    else if (discovery?.run_id && !draftTerminal.has(discovery.status)) await call(`${base}/sample-discovery/${discovery.run_id}/cancel`, {});
    else if (trialRunId && run && !draftTerminal.has(run.status)) await call(`${apiBase}/api/runs/${trialRunId}/cancel`, {});
    else if (operation?.kind === "feedback" || latestTurn?.status === "running" || latestTurn?.status === "queued") await call(`${base}/feedback/${operation?.turn ?? operation?.detail?.turn ?? latestTurn?.turn ?? latestTurn?.turn_number}/cancel`, {});
    setSecrets({}); await refresh(false);
  });
  const cancelTrial = async () => {
    const currentStatus = String(run?.status || trial?.status || "starting");
    if (!trialRunId || draftTerminal.has(currentStatus)) return;
    setRun((current: any) => ({ ...(current || {}), status: "cancelling" }));
    try { await call(`${apiBase}/api/runs/${encodeURIComponent(trialRunId)}/cancel`, {}); }
    catch { setTrialConnectionError(true); }
  };
  const cancelFeedback = async () => {
    const turnNumber = feedbackOperation?.detail?.turn ?? feedbackOperation?.turn ?? feedbackProgressTurn?.turn ?? feedbackProgressTurn?.turn_number;
    if (!Number.isInteger(turnNumber) || feedbackOperation?.status === "cancelling") return;
    setOperation((current: any) => current?.kind === "feedback" ? { ...current, status: "cancelling", detail: { ...(current.detail || {}), phase: "cancelling" } } : current);
    setFeedbackLaunch((current: any) => current ? { ...current, status: "cancelling" } : current);
    try {
      await call(`${base}/feedback/${turnNumber}/cancel`, {});
      await refresh(false);
    } catch {
      setFeedbackConnectionError(true);
      setError(tr("取消请求尚未确认，正在继续恢复任务状态。", "Cancellation was not confirmed. Continuing to recover the task status."));
    }
  };
  const readAcceptanceRuntime = async () => {
    await acceptanceRuntimeInfo.read();
  };
  const openAcceptance = () => {
    if (acceptanceSubmission.current?.uncertain) { setAcceptanceSetupOpen(true); return; }
    const binding = `${draft.draft_id}:${draft.revision}`;
    if (acceptanceCasesBinding.current !== binding || !acceptanceCases.length) {
      setAcceptanceCases([{ uiKey: crypto.randomUUID(), caseId: "case-1", source: "current",
        input: acceptanceDefaultInput, sensitiveInputs: { ...secrets } }]);
      acceptanceCasesBinding.current = binding;
      setAcceptanceCaseErrors({});
    }
    setAcceptanceSetupOpen(true); setError(""); setAcceptanceSetupError("");
    void acceptanceRuntimeInfo.read(false);
  };
  const findAcceptanceSample = (index: number) => {
    const selected = acceptanceCases[index];
    const caseSampleFields = sampleFieldOptions(schema, locale, selected?.input || input);
    if (selected) setInput(selected.input);
    setAcceptanceSampleCase(index);
    setAcceptanceSetupOpen(false);
    window.setTimeout(() => {
      setAutoDiscover(true);
      setSelectedSampleFields(caseSampleFields.filter((field) => !field.disabled && field.required).map((field) => field.key));
      setSelectingSampleFields(true); setSampleDialogOpen(true);
    }, 0);
  };
  const confirmSample = (confirmed: boolean) => {
    const fingerprint = confirmed ? sampleFingerprint : "";
    setConfirmedSample(fingerprint);
    if (!confirmed || acceptanceSampleCase === null) return;
    setAcceptanceCases((current) => current.map((item, index) => index === acceptanceSampleCase ? {
      ...item,
      source: "sample",
      input: publicValues(schema, input),
    } : item));
    setAcceptanceSampleCase(null);
    setSampleDialogOpen(false);
    setAcceptanceSetupOpen(true);
  };
  const startAcceptance = () => {
    if (acceptanceSubmission.current?.uncertain) {
      return action(async () => {
        const items = await call(`${base}/acceptance-campaigns`);
        const recovered = (Array.isArray(items) ? items : items.items || []).find((item: any) => item.request_id === acceptanceSubmission.current?.body.requestId);
        if (!recovered) { setAcceptanceSetupError(tr("提交结果仍未知，请核对验收历史；不会自动重复提交。", "Submission remains unknown. Check acceptance history; no request is resubmitted.")); return; }
        acceptanceSubmission.current = null; setAcceptanceCampaign(recovered); setAcceptanceSetupOpen(false); setAcceptanceProgressOpen(true);
      });
    }
    if (!validationActionable || !acceptanceCases.length) return;
    if (!acceptanceRuntimeInfo.ready || acceptanceRuntimeInfo.runtime?.available === false) {
      setAcceptanceSetupError(tr("请先在系统配置核对默认模型的认证、兼容检查及具体身份。", "Verify the default model authentication, compatibility and concrete identity in system settings.")); return;
    }
    const errors = Object.fromEntries(acceptanceCases.map((item, index) => [index, validateDraftInput(schema, item.input, item.sensitiveInputs, locale)]));
    setAcceptanceCaseErrors(errors);
    if (Object.values(errors).some(value => Object.keys(value).length)) {
      setAcceptanceSetupError(tr("请核对已展开案例中的参数错误。", "Review the highlighted input errors.")); return;
    }
    const ids = acceptanceCases.map((item) => item.caseId);
    if (new Set(ids).size !== ids.length || ids.some((value) => !/^[A-Za-z0-9][A-Za-z0-9_-]{0,79}$/.test(value))) {
      const nameErrors: Record<number, Record<string, string>> = {};
      ids.forEach((value, index) => { if (ids.filter(id => id === value).length > 1 || !/^[A-Za-z0-9][A-Za-z0-9_-]{0,79}$/.test(value)) nameErrors[index] = { _caseId: tr("案例名称必须唯一，且仅含字母、数字、下划线或连字符。", "Use a unique case name with letters, digits, underscores or hyphens.") }; });
      setAcceptanceCaseErrors(nameErrors);
      setAcceptanceSetupError(tr("案例名称必须唯一，并使用字母、数字、下划线或连字符。", "Case names must be unique and use letters, numbers, underscores or hyphens."));
      return;
    }
    if (acceptanceSubmission.current) return;
    acceptanceSubmission.current = { uncertain: false, body: { expectedRevision: draft.revision, requestId: crypto.randomUUID(), expectedRuntimeDigest: acceptanceRuntimeInfo.digest,
      cases: acceptanceCases.map(item => ({ caseId: item.caseId, input: item.input, sensitiveInputs: item.sensitiveInputs })) } };
    setAcceptanceSetupError(""); setAcceptanceSetupOpen(false); setAcceptanceProgressOpen(true);
    setAcceptanceConnectionError(false);
    setAcceptanceCampaign({ status: "starting", phase: "preparing", cases: acceptanceCases.map((item) => ({ case_id: item.caseId, status: "queued", phase: "preparing" })), created_at: new Date().toISOString() });
    return action(async () => {
      try {
        const value = await call(`${base}/acceptance-campaigns`, acceptanceSubmission.current!.body);
        acceptanceSubmission.current = null;
        setSecrets({}); setAcceptanceCampaign(value); setOperation({ status: value.status || "queued", kind: "formal_acceptance", detail: { campaign_id: value.campaign_id } });
      } catch (failure) {
        const code = String((failure as any)?.detail?.code || (failure as any)?.message || "agent_acceptance_internal_error");
        setAcceptanceProgressOpen(false); setAcceptanceSetupOpen(true);
        if ((failure as any)?.uncertain || !(failure as any)?.status) {
          if (acceptanceSubmission.current) acceptanceSubmission.current.uncertain = true;
          setAcceptanceSetupError(tr("提交结果未知，请核对验收历史；再次点击仅查询原请求，不会重复提交。", "Submission is unknown. Another click only checks the original request; it does not resubmit.")); return;
        }
        acceptanceSubmission.current = null;
        setAcceptanceSetupError(code === "agent_acceptance_runtime_changed" ? tr("系统默认配置已变化，请核对更新后的使用信息，再重新提交。", "The system default changed. Review the updated selection and submit again.") : code === "startup_maintenance_pending" ? tr("系统正在更新，验收尚未受理。参数已保留，请在更新完成后提交。", "The system is updating; acceptance was not accepted. Inputs are retained. Submit after the update finishes.") : tr(`验收尚未受理，请核对系统配置或案例参数。原因：${code}`, `Acceptance was not accepted. Check settings or case inputs. Reason: ${code}`));
        if (code === "agent_acceptance_runtime_changed") {
          await readAcceptanceRuntime();
        }
        setAcceptanceCampaign((current: any) => ({ ...current, status: "interrupted", phase: "completed", report: { verdict: "NOT_TESTED", error: { code } } }));
        throw failure;
      }
    });
  };
  const cancelAcceptance = async () => {
    const id = acceptanceCampaign?.campaign_id;
    if (!id || !campaignActive) return;
    setAcceptanceCampaign((current: any) => ({ ...current, status: "cancelling" }));
    try {
      setAcceptanceCampaign(await call(`${base}/acceptance-campaigns/${encodeURIComponent(id)}/cancel`, {}));
      await refresh(false);
    } catch {
      setAcceptanceConnectionError(true);
    }
  };
  const check = () => action(async () => { if (!actionable) return; replace(await call(`${base}/validate`, { expectedRevision: draft.revision }), false); setReport(await call(`${base}/validation-report`)); });
  const saveCatalogModule = () => action(async () => {
    if (!actionable || catalogModule === (draft.catalog_module || manifest.module)) return;
    const value = await call(`${base}/catalog-module`, {
      expectedRevision: draft.revision,
      expectedCatalogRevision: draft.catalog_revision || 1,
      module: catalogModule,
    }, "PUT");
    replace(value, false);
    setReport(value);
    const update = value.catalog_module_update;
    setNotice(update?.reload_required
      ? tr("所属模块已保存；前台目录需要手动刷新服务。", "Module saved; the site catalog requires a manual service refresh.")
      : tr("所属模块已保存，不影响执行逻辑或验收。", "Module saved without changing execution or acceptance."));
  });
  const publish = (activate: boolean) => {
    if (!actionable || !canPublish) return;
    const requestId = crypto.randomUUID();
    const request = { expectedRevision: draft.revision, requestId, targetVersion, activate, validationReportDigest: acceptance?.report_digest || report?.report_digest || null };
    setPublicationConnectionError(false);
    setPublication({ status: "starting", phase: "preparing", publication_status: "pending", site_refresh_status: activate ? "pending" : "not_required", version: targetVersion, activate, created_at: new Date().toISOString() });
    setPublicationDialogOpen(true);
    return action(async () => {
      for (let attempt = 0; attempt < 3; attempt += 1) {
        try {
          const value = await call(`${base}/publish`, request);
          setPublicationConnectionError(false);
          setPublication(value); setOperation({ ...value, kind: "publish" });
          return;
        } catch (failure: any) {
          if ((failure.uncertain || !failure.status) && attempt < 2) {
            setPublicationConnectionError(true);
            await new Promise((resolve) => window.setTimeout(resolve, 1500));
            continue;
          }
          if (failure.uncertain || !failure.status) {
            setPublicationConnectionError(true);
            return;
          }
          setPublication((current: any) => ({ ...current, status: "failed", phase: "completed", publication_status: "failed", failure_code: String(failure.message || "agent_publication_failed"), completed_at: new Date().toISOString() }));
          throw failure;
        }
      }
    });
  };
  const retrySiteRefresh = () => {
    setPublicationConnectionError(false);
    setPublication((current: any) => ({ ...current, status: "starting", phase: "building_site", publication_status: "published", site_refresh_status: "queued", failure_code: null, started_at: null, completed_at: null }));
    setPublicationDialogOpen(true);
    return action(async () => {
      const value = await call(`${base}/refresh-site`, { requestId: crypto.randomUUID() });
      setPublication(value); setOperation({ ...value, kind: "site_refresh" });
    });
  };
  const finishPublication = () => {
    setPublicationDialogOpen(false);
    onPublished(publication?.result || publication || {});
  };
  const restore = () => action(async () => {
    if (!actionable) return;
    const value = await call(`${base}/undo`, { baseRevision: draft.revision, targetRevision: compareFrom });
    replace(value); setCompareFrom(Math.max(1, value.revision - 1)); setCompareTo(value.revision); setReport(null); setConfirmedSample("");
    setNotice(tr("已恢复为新修订，原历史记录保持不变。", "Restored as a new revision; history is unchanged."));
  });
  const revisions: number[] = (draft.revisions?.length ? draft.revisions.map((item: any) => item.revision) : Array.from({ length: draft.revision }, (_, index) => index + 1)).sort((a: number, b: number) => a - b);
  const stepLabels: Record<Step, string> = {
    purpose: tr("明确用途", "Define purpose"), io: tr("设置查询条件与输出", "Set query conditions and output"),
    logic: tr("确认处理逻辑", "Confirm logic"), trial: tr("试运行", "Trial"),
    acceptance: tr("正式验收", "Acceptance"), publish: tr("审核与发布", "Review and publish"),
  };
  const statusLabels: Record<string, string> = {
    inconclusive: tr("证据不足", "Inconclusive"), incomplete: tr("待完善", "Incomplete"), needs_action: tr("需处理", "Needs attention"), available: tr("可继续", "Available"),
    running: tr("执行中", "Running"), completed: tr("已完成", "Completed"), reused: tr("已复用", "Reused"),
  };
  const localStepStatus = (name: Step) => dirty && ["purpose", "io", "logic"].includes(name) ? "needs_action" : draft.wizard?.steps?.[name] || "available";
  const currentIndex = draftStepNames.indexOf(step);
  const move = (direction: -1 | 1) => {
    const target = draftStepNames[currentIndex + direction];
    if (!target) return;
    if (direction > 0 && dirty) {
      void action(async () => {
        const value = await call(base, { expectedRevision: draft.revision, manifest: JSON.parse(manifestText), readme, rules }, "PUT");
        replace(value); setCompareFrom(Math.max(1, value.revision - 1)); setCompareTo(value.revision);
        const checked = await call(`${base}/validate`, { expectedRevision: value.revision }); replace(checked, false);
        setReport(await call(`${base}/validation-report`)); setStep(target);
      });
    } else setStep(target);
  };
  const renderDiff = () => !diff ? <p role="status">{tr("正在加载修改对比…", "Loading comparison…")}</p> : diff.changes?.length ? diff.changes.map((change: any, index: number) => <section className="draft-diff-change" key={index}><h3>{diffBusinessLabel(change, manifest, locale)} · {tr(change.change === "added" ? "新增" : change.change === "removed" ? "删除" : "修改", change.change === "added" ? "Added" : change.change === "removed" ? "Removed" : "Modified")}</h3><details><summary>{tr("技术位置", "Technical location")}</summary><code>{change.path}</code></details><div className="draft-diff-values">{(["before", "after"] as const).map((side) => <div key={side} className={`draft-diff-${side}`}><h4>{side === "before" ? tr("修改前", "Before") : tr("修改后", "After")}</h4><pre>{!(side in change) || change[`${side}_exists`] === false ? tr("未设置", "Not set") : change[side] === null ? tr("空值", "Null") : change[side] === "" ? tr("空内容", "Empty content") : typeof change[side] === "string" ? change[side] : JSON.stringify(change[side], null, 2)}</pre></div>)}</div>{change.unified_diff && <details><summary>{tr("查看逐行变更", "View line-by-line changes")}</summary><pre className="draft-unified-diff">{String(change.unified_diff).split("\n").map((line: string, number: number) => <span key={number} className={line.startsWith("+") ? "diff-added" : line.startsWith("-") ? "diff-removed" : ""}>{line}{"\n"}</span>)}</pre></details>}</section>) : <p>{tr("比较范围内没有内容差异。", "There are no changes in this comparison.")}</p>;

  const navLabels = { ...stepLabels, io: tr("条件与输出", "Inputs & outputs"), logic: tr("处理逻辑", "Logic"), publish: tr("审核发布", "Publish") };
  const state = localStepStatus(step);
  const badge = <span className={"draft-step-state wizard-" + state}>{statusLabels[state] || state}</span>;
  const title = <h2 className="draft-step-title">{stepLabels[step]}{badge}</h2>;
  const recovery = feedbackTaskActive || uncertainFeedback || currentClarifications.some((q:any) => ["pending", "deferred", undefined].includes(q.state));
  const draftInfo = <details className="draft-info" open={wideInfo} onToggle={e => setWideInfo(e.currentTarget.open)}>
    <summary>{tr("草稿信息","Draft info")}<img width="16" height="16" src={acceptanceIcons["chevron-right"]} alt="" /></summary>
    <dl>
      <dt>{tr("模块","Module")}</dt><dd>{draft.catalog_module || manifest.module}</dd>
      {draft.source_version && <><dt>{tr("来源版本","Source")}</dt><dd>{draft.source_version}</dd></>}
      <dt>{tr("目标版本","Target")}</dt><dd>{draft.target_version}</dd>
      <dt>{tr("修订","Revision")}</dt><dd>{draft.revision}</dd>
      <dt>{tr("技术 ID","Technical ID")}</dt><dd className="draft-info-id"><code>{draft.agent_id}</code></dd>
    </dl>
    <p>{tr("未发布草稿，不影响当前活动 Agent。", "Unpublished. The active Agent is unchanged.")}</p>
  </details>;
  return <main data-work-kind="agent" data-work-step={step} data-work-dirty={hasLocalEdits} data-work-id={draft.draft_id} data-work-revision={draft.revision} className={`agent-management agent-draft-workspace${assistantOpen ? " assistant-open" : ""}${annotationMode ? " draft-annotating" : ""}`}>
    <header className="draft-workspace-header">
      <button type="button" className="draft-back" aria-label={tr("返回管理列表","Back to management")} onClick={() => {
        if (!annotation.confirmLeave()) return;
        if (dirty) setLeaveDialogOpen(true);
        else if (!hasLocalEdits || window.confirm(tr("目录归类或技术 ID 尚未保存，确定离开？","Discard unsaved grouping or technical ID changes?"))) onBack();
      }}><img src={acceptanceIcons["chevron-right"]} alt="" width="18" height="18" />{tr("管理列表","Back")}</button>
      <div className="draft-name"><h1>{localText(manifest.title, locale) || draft.agent_id}</h1><span>{tr("草稿","Draft")}</span></div>
      <span role="status" className={hasLocalEdits ? "draft-save-pending" : "draft-save-complete"}>
        {!hasLocalEdits && <img src={acceptanceIcons["circle-check"]} alt="" width="16" height="16" />}
        {hasLocalEdits ? tr("未保存","Unsaved") : tr("已保存","Saved")}
      </span>
    </header>
    {recovery && <button ref={assistantToggleRef} type="button" className="agent-secondary-action draft-recovery"
      aria-expanded={assistantOpen} onClick={()=>setAssistantOpen(!assistantOpen)}>
      {feedbackTaskActive || uncertainFeedback ? tr("核对未完成任务","Check pending task") : tr("处理待答问题","Respond to pending questions")}
    </button>}
    {(!assistantOpen || annotationMode) && error && <p className="agent-alert error" role="alert">{error}</p>}{(!assistantOpen || annotationMode) && notice && <p className="agent-alert" role="status">{notice}</p>}
    {uiStateUnsynced && <p className="agent-alert" role="status">{tr("当前位置尚未同步到服务端；您可以继续工作，系统会在下次切换步骤时重试。", "Your current position is not synced yet. You can keep working; the next step change will retry.")}</p>}
    {remoteConflict && <p className="agent-alert error" role="alert">{tr("草稿已在其他操作中生成新修订。当前未保存内容已保留，请复制需要保留的修改，再放弃本地修改并加载最新修订。", "Another operation created a revision. Your unsaved content is retained. Copy any edits you need, then discard local edits and load the latest revision.")}</p>}
    {active && <p className="agent-alert" role="status" ref={progressRef} tabIndex={-1}>{publicationActive ? tr("Agent 发布正在后台执行", "Agent publication is running in the background") : <>{tr("草稿任务", "Draft operation")}: {draftStatus(operation?.status || latestTurn?.status, locale)}</>} {!publicationActive && <button className="agent-secondary-action" disabled={busy || operation?.status === "cancelling"} onClick={cancel}>{tr("取消任务", "Cancel task")}</button>}</p>}

    {draft.metadata?.pending_review && <section className="agent-alert" data-pending-draft-review>
      <strong>{tr("创建时来源证据不足", "Source evidence was incomplete at creation")}</strong>
      <p>{tr("用户确认只表示结果符合预期，不授予PASS、执行或发布资格。请补齐业务输出、确定性规则和参数范围，再完成试运行及正式验收。", "User confirmation does not grant PASS, execution or publication eligibility. Complete business output, deterministic rules and parameter scope, then complete trial and formal acceptance.")}</p>
      <details><summary>{tr("查看创建时的来源与证据缺口（历史记录）", "Source and evidence gaps at creation (historical)")}</summary>
        <p>{tr("来源轮次", "Source round")}: {draft.metadata.pending_review.accepted_iteration}</p>
        <ul>{(draft.metadata.pending_review.evidence_gaps || []).map((gap: string, index: number) => <li key={index}>{gap}</li>)}</ul>
        <p>{tr("这些来源缺口不会被清除；当前修订是否补齐，以后续实际校验结果为准。", "These source gaps are retained; actual subsequent validation determines whether the current revision resolves them.")}</p>
      </details>
    </section>}
    <div className="draft-wizard-layout">
      <aside className="draft-rail" data-annotation-navigation>
        <div className="draft-rail-content">
          <nav className="agent-steps draft-wizard-nav" aria-label={tr("Agent 编辑步骤", "Agent editing steps")}>
            <span>{tr("编辑步骤","Editing steps")}</span>
            {draftStepNames.map((name,index) => {
              const state = localStepStatus(name);
              const hint = stepLabels[name]+" · "+(statusLabels[state] || state);
              return <button key={name} type="button" title={hint} aria-label={hint}
                className={`${step === name ? "active " : ""}wizard-${state}`} aria-current={step === name ? "step" : undefined}
                onClick={() => setStep(name)}><span className="wizard-step-number">{index+1}</span>{navLabels[name]}</button>;
            })}
          </nav>
          {draftInfo}
        </div>
      </aside>
      <div className="draft-editor-column">

      <div ref={mainEditorRef} tabIndex={-1} className="draft-wizard-main">
        {step === "io" && (schema.oneOf?.length || Object.keys(schema.dependentRequired || {}).length) > 0 && <aside className="agent-panel draft-conditional-rules"><h2>{tr("条件必填规则", "Conditional requirement rules")}</h2><p>{tr("以下为当前定义中的实际关系。首版表单只展示这些关系，修改请使用 AI 助手或高级编辑。", "These are the actual relationships in the current definition. The initial form displays them; use the AI assistant or advanced editor to change them.")}</p><ul>{(schema.oneOf || []).map((branch: any, index: number) => <li key={`oneof-${index}`}>{tr(`备选条件 ${index + 1} 必填：`, `Alternative ${index + 1} requires: `)}<code>{(branch.required || []).join(", ") || tr("无", "none")}</code></li>)}{Object.entries(schema.dependentRequired || {}).map(([trigger, fields]: [string, any]) => <li key={`dependent-${trigger}`}><code>{trigger}</code>{tr(" 有值时必填：", " requires when supplied: ")}<code>{(fields || []).join(", ")}</code></li>)}</ul></aside>}
        <div className="draft-mobile-step" data-annotation-navigation><label>{tr("当前步骤", "Current step")}<select value={step} onChange={(event) => setStep(event.target.value as Step)}>{draftStepNames.map((name, index) => <option value={name} key={name}>{index + 1}. {stepLabels[name]} · {statusLabels[localStepStatus(name)]}</option>)}</select></label></div>
        {dirty && <aside className="agent-alert draft-unsaved"><p>{tr("有尚未保存的定义修改。保存后系统会自动检查定义；选样、试运行、AI 助手和发布暂不可用。", "There are unsaved definition changes. Saving automatically checks the definition; discovery, trials, AI and publication are unavailable until then.")}</p><div className="agent-actions"><button disabled={locked || remoteConflict} onClick={save}>{tr("保存并检查", "Save and check")}</button><button className="agent-secondary-action" disabled={locked} onClick={discard}>{tr("放弃未保存修改", "Discard unsaved edits")}</button></div></aside>}

        {step === "purpose" && <div className="agent-document-body"><section className="agent-panel">{title}<p>{tr("说明业务场景，确认发布后使用的技术 ID。", "Describe the business scenario and confirm the technical identity that remains stable after publication.")}</p><div className="draft-module-editor" id="draft-catalog" data-work-field="/manifest/module"><label>{tr("目录归类", "Catalog grouping")}<select value={catalogModule} disabled={!actionable} onChange={(event) => setCatalogModule(event.target.value)}>{catalogModules.map((item) => <option key={item} value={item}>{item}</option>)}</select></label><button type="button" disabled={!actionable || catalogModule === (draft.catalog_module || manifest.module)} onClick={saveCatalogModule}>{tr("保存所属模块", "Save module")}</button></div><div className="draft-basic-grid">{(["zh", "en"] as const).map((lang) => <div key={lang}><label data-draft-ref={`/manifest/title/${lang}`}>{lang === "zh" ? tr("中文名称", "Chinese name") : tr("英文名称", "English name")}<input disabled={locked} value={manifest.title?.[lang] || ""} onChange={(event) => updateBasic("title", event.target.value, lang)} /></label><label data-draft-ref={`/manifest/summary/${lang}`}>{lang === "zh" ? tr("中文说明", "Chinese summary") : tr("英文说明", "English summary")}<textarea disabled={locked} rows={3} value={manifest.summary?.[lang] || ""} onChange={(event) => updateBasic("summary", event.target.value, lang)} /></label></div>)}</div><div className="draft-basic-grid"><label data-draft-ref="/manifest/owner">{tr("业务域", "Business domain")}<input disabled={locked} value={manifest.owner || ""} onChange={(event) => updateBasic("owner", event.target.value)} /></label><label data-draft-ref="/manifest/sapModules">{tr("SAP 业务组件", "SAP business components")}<input disabled={locked} value={(manifest.sapModules || []).join(", ")} onChange={(event) => updateSapModules(event.target.value)} /></label></div></section><section className="agent-panel draft-technical-identity" data-work-field="/manifest/slug" id="draft-technical-identity"><div className="draft-identity-heading"><h2>{tr("技术 ID", "Technical ID")}</h2><span className={identityReady ? "draft-identity-confirmed" : "draft-identity-pending"}>{identityReady ? tr("已确认", "Confirmed") : tr("首次发布前需确认", "Confirm before publication")}</span></div><p>{identity.kind === "version_upgrade" ? tr("这是已有 Agent 的版本升级，技术 ID 保持不变。", "This is a version upgrade; its technical ID is unchanged.") : tr("技术 ID 发布后永久锁定。", "The technical ID is permanently locked after publication.")}</p>{identity.kind === "new_agent" && !identity.locked ? <><label htmlFor="draft-technical-id">{tr("拟使用的技术 ID", "Proposed technical ID")}<input id="draft-technical-id" value={identityInput} disabled={!identityEditable} onChange={(event) => { setIdentityInput(event.target.value); setIdentityCheck(null); }} /></label><p>{identityError}</p><div className="agent-actions"><button className="agent-secondary-action" disabled={!identityEditable || Boolean(identityError)} onClick={checkIdentity}>{tr("检查可用性", "Check availability")}</button><button disabled={!identityEditable || !checkedIdentity || Boolean(identityError) || (identityReady && !identityChanged)} onClick={confirmIdentity}>{tr("确认技术 ID", "Confirm technical ID")}</button></div></> : <code>{identity.agent_id}</code>}</section></div>}

        {step === "io" && <div className="agent-document-body">
          <section className="agent-panel">
            {title}
            <p>{tr("编辑已有查询条件的名称、说明、必填状态和默认值。字段结构、类型和复杂依赖请交给 AI 助手。", "Edit the names, descriptions, required state and defaults of existing query conditions. Use the AI assistant for structure, types and complex dependencies.")}</p>
            <ul className="draft-input-definition-list">
              {Object.entries(schema.properties || {}).filter(([, property]: [string, any]) => publicInput(property)).map(([key, property]: [string, any]) => {
                const type = Array.isArray(property.type) ? property.type.find((item: string) => item !== "null") : property.type;
                const complexRequired = Boolean(schema.oneOf?.some((item: any) => item.required?.includes(key)) || Object.values(schema.dependentRequired || {}).some((items: any) => items.includes(key)));
                const editableDefault = !property["x-sapba-sensitive"] && !property["x-sapba-server-default"] && ["string", "number", "integer", "boolean", "array"].includes(type) && !(type === "array" && property.items?.type === "object");
                const defaultValue = property.default === undefined ? "__unset__" : type === "array" ? property.default.join("\n") : String(property.default);
                return <li className="draft-input-definition" key={key} data-draft-ref={"/manifest/execution/inputSchema/properties/" + key.replace(/~/g, "~0").replace(/\//g, "~1")}>
                  <details>
                    <summary>
                      <span className="draft-input-definition-title"><strong>{localText(property.title, locale) || key}</strong><code>{key}</code></span>
                      <span className="draft-input-definition-meta">
                        <span>{(schema.required || []).includes(key) ? tr("必填", "Required") : complexRequired ? tr("条件必填", "Conditionally required") : tr("可选", "Optional")}</span>
                        <span>{type || tr("未声明类型", "Type not declared")}</span>
                      </span>
                    </summary>
                    <div className="draft-input-definition-editor">
                      <div className="draft-basic-grid">
                        {(["zh", "en"] as const).map((lang) => <div key={lang}>
                          <label>{lang === "zh" ? tr("中文名称", "Chinese name") : tr("英文名称", "English name")}<input disabled={locked} value={property.title?.[lang] || ""} onChange={(event) => updateInputProperty(key, (next) => { next.title = { ...(next.title || {}), [lang]: event.target.value }; })} /></label>
                          <label>{lang === "zh" ? tr("中文说明", "Chinese description") : tr("英文说明", "English description")}<textarea disabled={locked} rows={2} value={property.description?.[lang] || ""} onChange={(event) => updateInputProperty(key, (next) => { next.description = { ...(next.description || {}), [lang]: event.target.value }; })} /></label>
                        </div>)}
                      </div>
                      <label className="draft-checkbox"><input type="checkbox" checked={(schema.required || []).includes(key)} disabled={locked || complexRequired} onChange={(event) => updateInputProperty(key, (_next, root) => { const required = new Set(root.required || []); event.target.checked ? required.add(key) : required.delete(key); root.required = [...required]; })} />{tr("根级必填", "Required at root")}</label>
                      {complexRequired && <p>{tr("该字段参与条件必填或依赖关系，请通过 AI 助手调整。", "This field participates in conditional requirements; use the AI assistant to adjust it.")}</p>}
                      {editableDefault && <label>{tr("默认值", "Default value")}{type === "boolean" ? <select value={defaultValue} disabled={locked} onChange={(event) => setInputDefault(key, event.target.value, property)}><option value="__unset__">{tr("未设置", "Not set")}</option><option value="true">true</option><option value="false">false</option></select> : type === "array" ? <><textarea rows={3} disabled={locked} value={defaultValue === "__unset__" ? "" : defaultValue} onChange={(event) => setInputDefault(key, event.target.value, property)} /><button type="button" className="agent-secondary-action" disabled={locked || property.default === undefined} onClick={() => setInputDefault(key, "__unset__", property)}>{tr("清除默认值", "Clear default")}</button></> : <><input type={type === "number" || type === "integer" ? "number" : "text"} disabled={locked} value={defaultValue === "__unset__" ? "" : defaultValue} onChange={(event) => setInputDefault(key, event.target.value, property)} /><button type="button" className="agent-secondary-action" disabled={locked || property.default === undefined} onClick={() => setInputDefault(key, "__unset__", property)}>{tr("清除默认值", "Clear default")}</button></>}</label>}
                      {!editableDefault && <p>{property["x-sapba-sensitive"] ? tr("敏感字段不保存默认值。", "Sensitive fields do not store defaults.") : property["x-sapba-server-default"] ? tr("默认值由服务端提供。", "The server provides this default.") : tr("复杂默认值请通过 AI 助手调整。", "Use the AI assistant for complex defaults.")}</p>}
                      <button type="button" className="agent-secondary-action" disabled={!actionable} onClick={() => openAssistant(tr("请调整输入字段 " + key + "。", "Please adjust input field " + key + "."), { fieldPath: "/manifest/execution/inputSchema/properties/" + key })}>{tr("让 AI 调整此字段", "Ask AI to adjust this field")}</button>
                    </div>
                  </details>
                </li>;
              })}
            </ul>
          </section>
          <section className="agent-panel">
            <h2>{tr("结果结构预览", "Result structure preview")}</h2>
            <p>{tr("这里展示定义中的结果结构，不代表真实运行结果。真实业务结果将在试运行后显示。", "This previews the defined result structure; it is not a real run result. Actual business output appears after a trial.")}</p>
            {Object.keys(manifest.execution?.outputSchema?.properties || {}).length ? <ul>{Object.entries(manifest.execution.outputSchema.properties).map(([key, property]: [string, any]) => <li key={key} data-draft-ref={"/manifest/execution/outputSchema/properties/" + key.replace(/~/g, "~0").replace(/\//g, "~1")}><strong>{localText(property.title, locale) || key}</strong> <code>{Array.isArray(property.type) ? property.type.join(" | ") : property.type || "unknown"}</code></li>)}</ul> : <ul>{(manifest.outputs?.[locale] || []).map((item: string, index: number) => <li key={index} data-draft-ref={`/manifest/outputs/${locale}/${index}`}>{item}</li>)}</ul>}
          </section>
        </div>}

        {step === "logic" && <div className="agent-document-body"><section className="agent-panel"><div className="draft-section-heading"><div>{title}<p>{tr("核对业务步骤、SAP 范围、规则和只读安全边界。", "Review business steps, SAP scope, rules and read-only guardrails.")}</p></div><button className="agent-secondary-action" onClick={() => openAssistant(tr("请调整 Agent 的处理逻辑。", "Please adjust the Agent processing logic."))}>{tr("让 AI 调整", "Ask AI to adjust")}</button></div><dl><dt>{tr("自动检查", "Automatic checks")}</dt><dd>{staticLabel}</dd></dl>{staticChecks.errors?.length > 0 && <ul className="draft-blockers">{staticChecks.errors.map((item: any, index: number) => <li key={index} data-draft-ref={`/errors/${index}`} data-draft-annotation-kind="static_issue" data-draft-source-digest={draft.feedback_sources?.static?.digest}>{item.message || item.code} {item.path && <code>{item.path}</code>}</li>)}</ul>}<button className="agent-secondary-action" disabled={!actionable} onClick={check}>{tr("重新运行自动检查", "Run automatic checks again")}</button></section><AgentDefinitionDetails agent={manifest} presentation={presentation} locale={locale} idPrefix="draft" annotatable /><section className="agent-panel"><h2>{tr("安全边界", "Guardrails")}</h2><ul>{(manifest.guardrails?.[locale] || []).map((item: string, index: number) => <li key={index} data-draft-ref={`/manifest/guardrails/${locale}/${index}`}>{item}</li>)}</ul></section><details className="agent-panel draft-advanced"><summary>{tr("高级技术编辑", "Advanced technical editing")}</summary><p>{tr("仅在了解数据契约时使用。所有修改仍须通过安全检查。", "Use only when familiar with the contracts. Every change remains subject to safety checks.")}</p><label>Agent JSON<textarea disabled={locked} rows={20} spellCheck={false} value={manifestText} onChange={(event) => setManifestText(event.target.value)} /></label><label data-draft-ref="/readme" data-draft-annotation-kind="readme" data-assistant-label={tr("说明文档", "README")}>README<textarea disabled={locked} rows={8} value={readme} onChange={(event) => setReadme(event.target.value)} /></label><label data-draft-ref="/rules" data-draft-annotation-kind="rules" data-assistant-label={tr("受控规则源码", "Managed rule source")}>{tr("受控规则源码", "Managed rule source")}<textarea disabled={locked} rows={10} value={rules} onChange={(event) => setRules(event.target.value)} /></label></details></div>}

        {step === "trial" && <section className="agent-run-panel">{title}<p>{tr("填写业务参数，使用已保存草稿执行只读查询。试运行不会修改默认值，也不代表正式验收通过。", "Enter business parameters to run the saved draft read-only. A trial does not change defaults or establish formal acceptance.")}</p>
          <details className="agent-panel" open={draft.debug ? true : undefined}>
            <summary>{tr("调试（不计入验收）", "Debug only · not eligible for review")}</summary>
            <p>{tr("离线仅检查下方参数，可选填模拟规则数据。只读调试会访问真实 SAP。两种结果均不替代试运行。", "Check the inputs below offline, optionally with synthetic rule data. Live debugging reads SAP. Neither replaces a trial.")}</p>
            <label>{tr("模拟规则输入（可选 JSON，勿填真实数据）", "Synthetic rule input (optional JSON, no live data)")}<textarea value={fixture} onChange={e => setFixture(e.target.value)} disabled={locked} /></label>
            <div className="agent-actions">
              <button className="agent-secondary-action" type="button" disabled={!actionable} onClick={() => runDebug(false)}>{tr("离线调试", "Check offline")}</button>
              <button className="agent-secondary-action" type="button" disabled={!actionable} onClick={() => runDebug(true)}>{tr("真实只读调试…", "Live read-only debug…")}</button>
            </div>
            {draft.debug && <div role="status">{tr("仅调试", "Debug only")} · {draft.debug.status}
              {draft.debug.run_id && <a href={runPath+"?run="+encodeURIComponent(draft.debug.run_id)}>{tr("查看调试记录", "View debug run")}</a>}
              {draft.debug.checked && <pre>{JSON.stringify({checked:draft.debug.checked, issues:draft.debug.issues, result:draft.debug.result}, null, 2)}</pre>}
            </div>}
          </details>
          <form onSubmit={(event) => { event.preventDefault(); void runTrial(); }} noValidate><AgentDraftInputs schema={schema} values={input} onChange={(next) => { setInput(next); setFieldErrors({}); setConfirmedSample(""); if (hasVerifiedSample && Object.entries(discovery.input || {}).every(([key, value]) => discoveryFingerprint(0, { value }) === discoveryFingerprint(0, { value: next[key] }))) setDiscoveryInputHash(discoveryFingerprint(draft.revision, next)); }} secrets={secrets} onSecrets={setSecrets} locale={locale} errors={fieldErrors} disabled={locked || dirty} /><div className="draft-discovery" ref={sampleInputsRef} tabIndex={-1}><label className="draft-checkbox"><input type="checkbox" checked={autoDiscover} disabled={!validationActionable} onChange={(event) => { const enabled = event.target.checked; setAutoDiscover(enabled); setConfirmedSample(""); if (enabled) chooseSampleFields(); else { setInput((current) => clearDiscoveredInput(current, autoFilledRef.current)); setAutoFilled({}); setDiscoveryInputHash(""); setFieldErrors({}); } }} />{tr("自动查找验证数据", "Find validation data automatically")}</label>{autoDiscover && <><p>{tr("保留已填范围，有界读取真实 SAP 样本；回填后请确认。敏感参考号请手工填写。", "Keep the entered scope and read bounded live SAP samples. Confirm proposed values; enter sensitive references manually.")}</p><button type="button" className="agent-secondary-action" disabled={!validationActionable} onClick={chooseSampleFields}>{tr(discovery ? "重新查找样本" : "查找样本", discovery ? "Find another sample" : "Find sample")}</button>{discovery && <div><SampleProgressSummary value={discovery} locale={locale} />{hasVerifiedSample && <label className="draft-checkbox"><input type="checkbox" disabled={!validationActionable || discoveryInputHash !== sampleFingerprint} checked={sampleConfirmed} onChange={(event) => confirmSample(event.target.checked)} />{tr("已核对回填参数，确认用于本次操作", "I reviewed the proposed parameters and confirm this use")}</label>}</div>}</>}</div><div className="agent-actions"><button type="submit" disabled={!validationActionable || (requiresSampleConfirmation && !sampleConfirmed)}>{tr("执行只读试运行", "Run read-only trial")}</button></div></form>{trialRunId ? <div className="draft-trial-history"><p>{tr("最近一次试运行", "Latest trial")}: {draftStatus(run?.status || trial?.status, locale)}{(trial?.revision ?? trial?.draft_revision) !== undefined && (trial?.revision ?? trial?.draft_revision) !== draft.revision && <strong> · {tr("历史修订结果", "Historical revision result")}</strong>}</p>{run && !draftTerminal.has(run.status) && <><TrialProgressSummary run={run} trial={trial} locale={locale} connectionError={trialConnectionError} /><button className="agent-secondary-action" onClick={() => setTrialDialogOpen(true)}>{tr("查看进度", "View progress")}</button></>}{run && draftTerminal.has(run.status) && <div ref={trialResultRef} tabIndex={-1}><AgentDraftResult run={run} trial={trial} locale={locale} runPath={runPath} apiBase={apiBase} feedbackSource={draft.feedback_sources?.trial} revision={draft.revision} /></div>}<button className="agent-secondary-action" onClick={() => openAssistant(tr("请分析最近一次试运行的结果或失败原因，不要修改草稿。", "Analyze the latest trial result or failure without modifying the draft."), { runId: trialRunId })}>{tr("分析结果或失败原因", "Analyze result or failure")}</button></div> : <p>{tr("当前没有试运行记录。", "No trial has been run yet.")}</p>}{effectiveTrial?.run_id && <p>{tr("当前验收使用的有效试运行：", "Effective trial for acceptance: ")}<code>{effectiveTrial.run_id}</code>{effectiveTrial.run_id !== trialRunId && <span> · {tr("最近尝试未覆盖此有效结果", "The latest attempt did not replace this result")}</span>}</p>}</section>}

        {step === "trial" && discovery?.run_id && <div className="draft-discovery-progress-link"><button type="button" className="agent-secondary-action" onClick={() => { setSelectingSampleFields(false); setSampleDialogOpen(true); }}>{tr("查看查找进度", "View discovery progress")}</button></div>}
        {step === "acceptance" && <section className="agent-panel acceptance-overview-panel" ref={acceptanceResultRef} tabIndex={-1}>
          {draft.trial_review && !campaignActive && <div className="draft-acceptance-heading">{title}</div>}
          {draft.trial_review && !campaignActive ?
            <CodexTrialReview key={draft.draft_id} locale={locale} draft={draft} disabled={!validationActionable}
              acceptance={draft.acceptance} send={body => call(base + "/feedback", body)} refresh={() => refresh(false)} onTrial={() => setStep("trial")} />
          : <AcceptanceOverview locale={locale} acceptance={acceptance} campaign={acceptanceCampaign} readiness={acceptanceReadiness} effectiveTrial={effectiveTrial}
            staticLabel={staticLabel} staticPassed={Boolean(staticChecks.checks?.length && !staticChecks.errors?.length && presentationReady)}
            staticKnown={Boolean(staticChecks.checks?.length)} canPublish={canPublish} publicationKnown={Boolean(publishability)}
            blockers={publishability?.blockers || []} canStart={formalAcceptanceReady && !campaignActive} campaignActive={campaignActive} busy={busy} currentRevision={draft.revision}
            startDisabledReason={tr("当前修订、试运行或操作状态尚未满足验收要求；请核对上方状态及阻碍。", "The revision, trial or operation state is not ready for acceptance. Review the statuses and blockers above.")}
            onSetup={openAcceptance} onResult={() => setAcceptanceProgressOpen(true)}
            onRefresh={() => action(async () => { setReport(await call(`${base}/validation-report`)); await refresh(false); })}
            onAnalyze={() => openAssistant(tr("请分析最近一次正式验收结果，不要修改草稿。", "Analyze the latest formal acceptance without modifying the draft."), { acceptanceCampaignId: acceptanceCampaign?.campaign_id })}
            diagnostics={draft.feedback_sources?.acceptance?.source_id === acceptanceCampaign?.campaign_id && Array.isArray(acceptanceCampaign?.report?.errors) && acceptanceCampaign.report.errors.length > 0
              ? <ul aria-label={tr("可标注的验收诊断", "Annotatable acceptance diagnostics")}>{acceptanceCampaign.report.errors.map((issue: any, index: number) =>
                <li key={index} data-draft-ref={`/errors/${index}`} data-draft-annotation-kind="acceptance_issue" data-draft-source-id={draft.feedback_sources.acceptance.source_id} data-draft-source-digest={draft.feedback_sources.acceptance.digest} data-draft-revision={draft.revision}>
                  {localText(issue.message || issue.description, locale) || issue.code || String(issue)}
                </li>)}</ul> : undefined} />}
        </section>}

        {step === "publish" && <div className="agent-document-body"><section className="agent-panel draft-publish-details"><details><summary>{tr("详细变更信息", "Detailed change information")}</summary><div className="draft-publish-details-content"><p>{compareBaseline === "source" ? tr("正在与创建草稿时绑定的来源版本比较。", "Comparing with the source version pinned when this draft was created.") : tr("正在比较两个草稿修订。", "Comparing two saved draft revisions.")}</p><div className="draft-basic-grid"><label>{tr("比较基准", "Comparison baseline")}<select value={compareBaseline} onChange={(event) => setCompareBaseline(event.target.value as "revision" | "source")}><option value="source">{draft.source_version ? tr(`来源版本 ${draft.source_version}`, `Source version ${draft.source_version}`) : tr("新 Agent 的完整定义", "Full new Agent definition")}</option><option value="revision">{tr("草稿修订", "Draft revision")}</option></select></label>{compareBaseline === "revision" && <label>{tr("修改前修订", "Before revision")}<select value={compareFrom} onChange={(event) => setCompareFrom(Number(event.target.value))}>{revisions.map((revision) => <option key={revision}>{revision}</option>)}</select></label>}<label>{tr("修改后修订", "After revision")}<select value={compareTo} onChange={(event) => setCompareTo(Number(event.target.value))}>{revisions.map((revision) => <option key={revision}>{revision}</option>)}</select></label></div>{renderDiff()}{compareBaseline === "revision" && <button className="agent-secondary-action" disabled={!actionable || compareFrom === draft.revision} onClick={restore}>{tr("恢复修改前修订（创建新修订）", "Restore before revision (creates a new revision)")}</button>}</div></details></section><section className="agent-panel">{title}<p>{tr("正式验收通过后才可发布。系统检查候选包和页面后提交到本地 main，不会推送远端。", "Formal acceptance is required. The package and candidate pages are checked before committing to local main; nothing is pushed.")}</p><p>{tr("技术 ID", "Technical ID")}: <code>{identity.agent_id}</code> · {identityReady ? tr("已确认", "Confirmed") : tr("尚未确认", "Not confirmed")}</p><p>{tr("正式验收", "Formal acceptance")}: {draftStatus(acceptance?.verdict || "NOT_TESTED", locale)}</p>{!canPublish && <p role="status">{tr("发布条件尚未满足，请按左侧状态返回处理。", "Publication requirements are not met. Use the step statuses to resolve them.")}</p>}{publishability?.minimum_bump && <p>{tr("本次变更至少需要升级：","Minimum version change: ")}{locale==="zh"?({major:"主版本",minor:"次版本",patch:"补丁版本"} as Record<string,string>)[publishability.minimum_bump]:publishability.minimum_bump}</p>}<label>{tr("目标版本", "Target version")}<input value={targetVersion} disabled={locked} onChange={(event) => setTargetVersion(event.target.value)} /></label><div className="agent-actions"><button disabled={!actionable || !canPublish} onClick={() => publish(false)}>{tr("发布为未启用版本", "Publish inactive")}</button><button disabled={!actionable || !canPublish} onClick={() => publish(true)}>{tr("发布并启用", "Publish and activate")}</button></div>{publication && <div className="draft-publication-summary"><PublicationProgressSummary value={publication} locale={locale} connectionError={publicationConnectionError} /><div className="agent-actions"><button className="agent-secondary-action" onClick={() => setPublicationDialogOpen(true)}>{tr("查看发布进度", "View publication progress")}</button>{publication.publication_status === "published" && publication.site_refresh_status === "failed" && <button onClick={retrySiteRefresh}>{tr("重试刷新页面", "Retry page refresh")}</button>}{publication.publication_status === "published" && (publication.result?.active === false || publication.activate === false) && onActivatePublished && <button onClick={() => onActivatePublished(publication.result || publication)}>{tr("启用此版本", "Activate this version")}</button>}</div></div>}</section></div>}
      </div>

        <footer className="draft-wizard-footer">
          <button type="button" className="agent-secondary-action" disabled={currentIndex <= 0} onClick={() => move(-1)}>{tr("上一步", "Previous")}</button>
          <span>{currentIndex + 1} / {draftStepNames.length}</span>
          {currentIndex < draftStepNames.length - 1 && <button type="button" disabled={busy || remoteConflict} onClick={() => move(1)}>
            {dirty ? tr("保存并继续", "Save and continue") : tr("继续", "Continue")}<img src={acceptanceIcons["chevron-right"]} width="16" height="16" alt="" />
          </button>}
        </footer>
      </div>
      {assistantOpen && <aside ref={assistantWidth.ref} className="draft-assistant" data-assistant-annotation-ui aria-label={tr("AI 助手", "AI assistant")}>
        <AssistantResize control={assistantWidth} locale={locale} /><header><div className="assistant-heading-tools"><h2>{tr("AI 助手", "AI assistant")}</h2></div><button type="button" className="agent-secondary-action" onClick={() => setAssistantOpen(false)} aria-label={tr("关闭 AI 助手", "Close AI assistant")}>×</button></header>
        {!annotationMode && error && <p className="agent-alert error" role="alert">{error}</p>}
        {!annotationMode && notice && <p className="agent-alert" role="status">{notice}</p>}
        {feedbackTaskActive && <div className="draft-feedback-progress-card"><FeedbackProgressSummary turn={feedbackProgressTurn} operation={feedbackOperation} locale={locale} connectionError={feedbackConnectionError} /><button type="button" className="agent-secondary-action" onClick={() => setFeedbackDialogOpen(true)}>{tr("查看进度", "View progress")}</button></div>}
        <AgentDraftConversation key={draft.draft_id} turns={conversation} locale={locale} currentRevision={draft.revision} pendingClarifications={draft.pending_clarifications} onRetry={retryFeedback} onWithdraw={withdrawFeedback} onLocate={locateObject} diagnostics={runtimeDiagnostics} retryDisabled={!actionable || uncertainFeedback} />
        {currentClarifications.map((question:any)=><div key={question.id}><p>{clarificationLabel(question.state || "pending",locale)} · {localText(question.question,locale)}</p>
          {["pending","deferred",undefined].includes(question.state) && <button type="button" disabled={feedbackTaskActive || uncertainFeedback} onClick={()=>{setReplyToClarificationId(question.id);setClarificationOptionId(undefined);}}>{tr("答复原问题","Answer original question")}</button>}
          {(!question.state || question.state === "pending") && <button type="button" disabled={!assistantCanSubmit || hasLocalEdits || feedbackTaskActive || uncertainFeedback} onClick={()=>submitFeedback("explain",question.id)}>{tr("暂无法确认","I don't know")}</button>}</div>)}
        {replyToClarificationId && currentClarifications.some((q:any)=>q.id===replyToClarificationId) && <div>
          <label>{tr("答复原问题","Answer original question")}<textarea ref={chatRef} value={feedback} onChange={e=>setFeedback(e.target.value)} disabled={busy || uncertainFeedback}/></label>
          {draft.assistant_capabilities?.image_input && <label><input type="checkbox" checked={imageReviewed} onChange={e=>setImageReviewed(e.target.checked)}/>{tr("已核对截图无敏感信息","Screenshot checked for sensitive information")}
            <input type="file" accept="image/png,image/jpeg" disabled={!imageReviewed || feedbackImages.length>=3} onChange={e=>{if(e.target.files?.[0])void uploadFeedbackImage(e.target.files[0]);}}/></label>}
          <button type="button" disabled={!assistantCanSubmit || busy || uncertainFeedback || !feedback.trim()} onClick={()=>submitFeedback("explain")}>{tr("发送答复","Send answer")}</button>
        </div>}
        {feedbackTaskActive && <button type="button" onClick={()=>setFeedbackDialogOpen(true)}>{tr("查看原任务","View original task")}</button>}
        {latestTurn?.decision?.error_code && <p>{feedbackFailureText(latestTurn.decision.error_code, locale)}</p>}
        {draft.metadata?.runtime_snapshot?.provider_id === "workbuddy" && /^runtime_authentication_|^workbuddy_authentication_/.test(String(latestTurn?.decision?.error_code || "")) && <button type="button" disabled={busy || feedbackTaskActive || uncertainFeedback} onClick={recheckWorkbuddyAuthentication}>{tr("重新核对 WorkBuddy 认证", "Recheck WorkBuddy authentication")}</button>}
        <button type="button" aria-haspopup="dialog" onClick={()=>{setAssistantOpen(false);openAssistant(feedback);}}>{tr("在工作助手中继续","Continue in work assistant")}</button>
      </aside>}
    </div>

    <AssistantAnnotationOverlay controller={annotation} finishLabel={tr("完成标注", "Done")} />


    <AgentSampleProgress open={sampleDialogOpen} value={discovery} locale={locale} canRetry={validationActionable} fields={selectingSampleFields ? sampleFields : undefined} selectedFields={selectedSampleFields} onSelection={setSelectedSampleFields} onStart={discover} preflightBusy={samplePreflightBusy} preflightError={samplePreflightError} scopeRequired={sampleScopeMissing} onClose={() => setSampleDialogOpen(false)} onCancel={cancelSample} onRetry={chooseSampleFields} onReview={reviewSample}
      runtimeUsage={sampleReadiness?.runtime_selection}
      onEnterManual={(field) => { sampleManualField.current = field; setSampleDialogOpen(false); }}
      onAfterClose={() => {
        const field = sampleManualField.current; sampleManualField.current = null;
        if (field) window.setTimeout(() => {
          const target = mainEditorRef.current?.querySelector<HTMLElement>(`#${CSS.escape(`draft-input-${field}`)}`);
          target?.scrollIntoView({ block: "center", behavior: "smooth" }); target?.focus({ preventScroll: true });
        }, 0);
        else if (sampleReviewFocus.current) { sampleReviewFocus.current = false; sampleInputsRef.current?.focus(); }
      }} />
    <AgentTrialProgress open={trialDialogOpen} run={run} trial={trial} locale={locale} connectionError={trialConnectionError} errorMessage={error} onClose={() => setTrialDialogOpen(false)} onCancel={cancelTrial} onReview={() => { trialReviewFocus.current = true; setTrialDialogOpen(false); }} onAfterClose={() => { if (trialReviewFocus.current) { trialReviewFocus.current = false; trialResultRef.current?.focus(); } }} />
    <AgentAcceptanceSetup open={acceptanceSetupOpen} locale={locale} schema={schema} mode={manifest.validation?.acceptanceMode || "three_stage"} runtime={acceptanceRuntimeInfo.runtime} runtimeChecking={acceptanceRuntimeInfo.checking} runtimeStartedAt={acceptanceRuntimeInfo.startedAt} runtimeError={acceptanceRuntimeInfo.error} onReadRuntime={readAcceptanceRuntime} cases={acceptanceCases} currentInput={acceptanceDefaultInput} currentSecrets={secrets} sampleInput={discovery?.input} canUseSample={sampleConfirmed} caseErrors={acceptanceCaseErrors} error={acceptanceSetupError} submissionUnknown={Boolean(acceptanceSubmission.current?.uncertain)} disabled={!acceptanceSubmission.current?.uncertain && (!formalAcceptanceReady || !acceptanceRuntimeInfo.ready)} onCases={next => { if (!acceptanceSubmission.current) { setAcceptanceCases(next); setAcceptanceCaseErrors({}); } }} onFindSample={findAcceptanceSample} onClose={() => setAcceptanceSetupOpen(false)} onStart={startAcceptance} />
    <AgentAcceptanceProgress open={acceptanceProgressOpen} locale={locale} campaign={acceptanceCampaign} connectionError={acceptanceConnectionError} apiBase={apiBase} draftId={draft.draft_id} onClose={() => { setAcceptanceProgressOpen(false); window.setTimeout(() => acceptanceResultRef.current?.focus(), 0); }} onCancel={cancelAcceptance} onAdjust={() => { setAcceptanceProgressOpen(false); openAssistant(tr("请根据正式验收结果调整草稿。", "Please revise the draft based on the formal acceptance result."), { acceptanceCampaignId: acceptanceCampaign?.campaign_id }); }} onRetry={() => { setAcceptanceProgressOpen(false); if (draft.trial_review) { setStep("acceptance"); window.setTimeout(() => acceptanceResultRef.current?.focus(), 0); } else window.setTimeout(openAcceptance, 0); }} />
    <AgentFeedbackProgress open={feedbackDialogOpen} turn={feedbackProgressTurn} operation={feedbackOperation} locale={locale} connectionError={feedbackConnectionError} errorMessage={feedbackLaunch?.status === "failed" ? error : ""} onClose={() => setFeedbackDialogOpen(false)} onCancel={cancelFeedback} onRetry={() => { if (!feedbackProgressTurn) return; feedbackAfterClose.current = () => retryFeedback(feedbackProgressTurn); setFeedbackDialogOpen(false); }} onReview={() => { if (!feedbackProgressTurn) return; feedbackAfterClose.current = () => { setCompareFrom(feedbackProgressTurn.base_revision ?? Math.max(1, draft.revision - 1)); setCompareTo(feedbackProgressTurn.result_revision ?? draft.revision); setCompareBaseline("revision"); setStep("publish"); }; setFeedbackDialogOpen(false); }} onAfterClose={() => { const followUp = feedbackAfterClose.current; feedbackAfterClose.current = null; followUp?.(); }} />
    <AgentPublicationProgress open={publicationDialogOpen} value={publication} locale={locale} connectionError={publicationConnectionError} onClose={() => setPublicationDialogOpen(false)} onRetrySite={retrySiteRefresh} onComplete={finishPublication} onActivate={onActivatePublished ? () => { setPublicationDialogOpen(false); onActivatePublished(publication?.result || publication || {}); } : undefined} />
    {leaveDialogOpen && <dialog open className="sample-progress-dialog draft-leave-dialog" aria-labelledby="draft-leave-title"><h2 id="draft-leave-title">{tr("保存当前修改？", "Save current changes?")}</h2><p>{tr("离开前可以保存并自动检查、放弃未保存修改，或继续留在当前页面。", "Before leaving, save and check, discard unsaved changes, or stay on this page.")}</p><div className="agent-actions"><button className="agent-secondary-action" onClick={() => setLeaveDialogOpen(false)}>{tr("留在当前页", "Stay")}</button><button className="agent-secondary-action" onClick={() => { setLeaveDialogOpen(false); void discard(); onBack(); }}>{tr("放弃并离开", "Discard and leave")}</button><button onClick={saveAndLeave}>{tr("保存并离开", "Save and leave")}</button></div></dialog>}
  </main>;
}
