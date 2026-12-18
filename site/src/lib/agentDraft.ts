import type { ExecutionInputProperty, ExecutionInputSchema, Locale } from "./types";

export const draftTerminal = new Set(["completed", "inconclusive", "failed", "cancelled", "expired", "ready", "needs_input", "timed_out", "unavailable", "interrupted"]);
export const draftStepNames = ["purpose", "io", "logic", "trial", "acceptance", "publish"] as const;
export type DraftStep = typeof draftStepNames[number];
export const legacyDraftStep = (value: unknown): DraftStep | undefined => {
  const aliases: Record<string, DraftStep> = {
    compose: "purpose", review: "publish", validate: "acceptance", publish: "publish",
  };
  const key = String(value || "");
  return draftStepNames.includes(key as DraftStep) ? key as DraftStep : aliases[key];
};
export const localText = (value: any, locale: Locale): string => typeof value === "object" && value !== null ? String(value[locale] ?? "") : String(value ?? "");
/** Format only the public identity recorded for this review; never use the current default SDK. */
export function reviewRuntimeLabel(binding?: { provider_id?: string; model?: string } | null): string {
  const provider = binding?.provider_id === "codex" ? "Codex" : binding?.provider_id === "workbuddy" ? "WorkBuddy" : "";
  return [provider, typeof binding?.model === "string" ? binding.model.trim() : ""].filter(Boolean).join(" · ");
}
export const publicInput = (property: ExecutionInputProperty) => property["x-sapba-internal"] !== true && property["x-sapba-workflow-only"] !== true;
export const inputType = (property: ExecutionInputProperty) => Array.isArray(property.type) ? property.type.find((value) => value !== "null") : property.type;
export const parseList = (value: string) => value.split(/[\n,;，；]+/u).map((item) => item.trim()).filter(Boolean);

/** Error details are not trusted business presentation. Render only recognized structure. */
export function trialFailureText(run: any, locale: Locale): string {
  if (run?.status !== "failed") return "";
  const missing = /^Template path is unavailable: input\.([A-Za-z_][A-Za-z0-9_]{0,79})$/.exec(String(run?.error?.message || ""));
  if (missing) return locale === "zh"
    ? `执行定义引用了未提供的输入字段 ${missing[1]}。请修正字段的必填约束或可选条件后重试；本错误不是查询无数据。`
    : `The execution references missing input ${missing[1]}. Correct its required constraint or optional condition and retry; this does not mean the query found no data.`;
  return locale === "zh" ? "本次试运行失败。请查看完整运行记录中的错误与执行阶段，修正后重试。未返回结果不代表没有业务数据。"
    : "The trial failed. Review its error and execution stage in the full run, then correct and retry. A missing result does not mean there is no business data.";
}

export function technicalIdentity(draft: any) {
  const identity = draft?.technical_identity || {};
  const kind = ["new_agent", "version_upgrade"].includes(identity.kind) ? identity.kind : "unknown";
  const locked = identity.locked === true || kind !== "new_agent" || draft?.status === "published";
  return { ...identity, kind, agent_id: String(identity.agent_id || draft?.agent_id || ""), locked, confirmed: identity.confirmed === true && kind !== "unknown", can_rename: identity.can_rename === true && !locked, blockers: Array.isArray(identity.blockers) ? identity.blockers : [] };
}

export function technicalIdError(value: string, locale: Locale): string {
  if (value.length < 3 || value.length > 80 || !/^[a-z0-9]+(?:-[a-z0-9]+)*$/.test(value)) return locale === "zh" ? "使用3–80个小写字母、数字或单个连字符分段；不能含空格或首尾、连续连字符。" : "Use 3–80 lowercase letters or digits, with single hyphens between segments; no spaces, leading, trailing or repeated hyphens.";
  if (/^(con|prn|aux|nul|com[1-9]|lpt[1-9])$/i.test(value)) return locale === "zh" ? "该名称是系统保留名，请换一个技术 ID。" : "This is a reserved system name. Choose another technical ID.";
  return "";
}

const nonnegativeSeconds = (value: unknown): number | null => typeof value === "number" && Number.isFinite(value) && value >= 0 ? value : null;
const timestamp = (value: unknown): number | null => typeof value === "string" && Number.isFinite(Date.parse(value)) ? Date.parse(value) : null;
export function feedbackTiming(turn: any, now = Date.now()) {
  const execution = turn?.decision?.execution || {};
  const active = ["queued", "running", "waiting_input", "cancelling"].includes(turn?.status);
  const started = timestamp(execution.started_at);
  const deadline = timestamp(execution.deadline_at);
  const completed = timestamp(turn?.completed_at);
  const recorded = nonnegativeSeconds(execution.elapsed_seconds);
  const elapsed = active && started !== null ? Math.max(recorded ?? 0, (now - started) / 1000, 0) : recorded ?? (started !== null && completed !== null ? Math.max(0, (completed - started) / 1000) : null);
  const limit = nonnegativeSeconds(execution.timeout_seconds);
  return { active, elapsed_seconds: elapsed, timeout_seconds: limit !== null && limit > 0 ? limit : null, deadline_at: deadline === null ? null : execution.deadline_at as string, deadline_reached: active && deadline !== null && now >= deadline };
}

export function feedbackDuration(seconds: number | null, locale: Locale): string {
  if (seconds === null || !Number.isFinite(seconds) || seconds < 0) return locale === "zh" ? "未记录" : "Not recorded";
  const total = Math.floor(seconds);
  const hours = Math.floor(total / 3600), minutes = Math.floor(total % 3600 / 60), remainder = total % 60;
  return locale === "zh" ? `${hours ? `${hours}小时` : ""}${hours || minutes ? `${minutes}分` : ""}${remainder}秒` : `${hours ? `${hours}h ` : ""}${hours || minutes ? `${minutes}m ` : ""}${remainder}s`;
}

// Use only server-classified errors and known numeric fields; no SDK text or prompt fragments.
export function feedbackContextFailureText(code: unknown, locale: Locale, diagnostic?: any, review = false): string {
  const zh = locale === "zh";
  let text: string;
  switch (code) {
    case "agent_authoring_context_too_large":
    case "trial_review_context_too_large":
      text = zh ? "当时的平台字符数预检拦截了请求，未发给模型。这不代表模型窗口不足。"
        : "The platform’s former character limit blocked this request before it reached the model. This was not a model context-window error.";
      break;
    case "draft_prompt_capacity_preflight":
      text = zh ? "完整请求超出本次可用的模型窗口，该请求未发送。"
        : "The complete request exceeds the available model window and was not sent.";
      break;
    case "draft_prompt_provider_context_limit":
      text = zh ? "模型服务明确报告：本次请求超出上下文窗口。"
        : "The model service reported that this request exceeds its context window.";
      break;
    case "draft_prompt_transport_limit":
      text = zh ? "本次消息超过平台传输大小限制；这不是模型窗口错误。"
        : "The message exceeds the platform transport size limit, not the model context window.";
      break;
    case "draft_prompt_workspace_limit":
      text = zh ? "本次工作区文件超过平台大小限制；这不是模型窗口错误。"
        : "The workspace exceeds the platform file size limit, not the model context window.";
      break;
    default: return "";
  }
  const label: Record<string, [string, string]> = { draft:["草稿","draft"], history:["对话历史","conversation history"],
    trial:["试运行结果","trial results"], feedback:["本轮消息","current message"], instructions:["指令","instructions"],
    tools:["工具说明","tool definitions"], schema:["输出格式","output schema"], issues:["校验问题","validation issues"], context:["请求上下文","request context"] };
  const sizes = typeof code === "string" && code.startsWith("draft_prompt_") ? diagnostic?.section_chars : undefined;
  if (code === "draft_prompt_capacity_preflight"
      && Number.isSafeInteger(diagnostic?.window_tokens) && diagnostic.window_tokens > 0
      && Number.isSafeInteger(diagnostic?.exact_input_tokens) && diagnostic.exact_input_tokens >= 0) {
    const reserve = diagnostic.reserved_output_tokens;
    const reserved = Number.isSafeInteger(reserve) && reserve >= 0
      ? (zh ? `，预留输出 ${reserve}` : `, reserved output ${reserve}`) : "";
    text += zh ? ` 输入 ${diagnostic.exact_input_tokens}${reserved}，窗口 ${diagnostic.window_tokens} tokens。`
      : ` Input ${diagnostic.exact_input_tokens}${reserved}; window ${diagnostic.window_tokens} tokens.`;
  }
  const parts = Object.keys(label).filter(k => Number.isSafeInteger(sizes?.[k]) && sizes[k] > 0);
  if (parts.length) {
    const k = parts.reduce((a,b) => sizes[a] >= sizes[b] ? a : b);
    const chars = sizes[k].toLocaleString(zh ? "zh-CN" : "en-US");
    text += zh ? ` 已统计部分中，${label[k][0]}最大（${chars} 字符）。` : ` Largest measured section: ${label[k][1]} (${chars} characters).`;
  }
  return text + (review || code === "trial_review_context_too_large"
    ? (zh ? " 本次审阅未产生通过结论，草稿未更改。" : " This review did not grant a pass or change the draft.")
    : (zh ? " 本轮未更改草稿。" : " This turn did not change the draft."));
}

export function feedbackFailureText(code: unknown, locale: Locale, diagnostic?: any, review = false): string {
  const context = feedbackContextFailureText(code, locale, diagnostic, review);
  if (context) return context;
  const labels: Record<string, [string, string]> = {
    agent_feedback_timeout: ["本轮超过记录的处理时限，未应用修改。请核对当前修订后重试。", "This turn exceeded its recorded processing limit; no changes were applied. Review the current revision before retrying."],
    runtime_authentication_check_required: ["Runtime 认证尚未通过，未进入草稿修改。请先重新核对认证；仅凭本提示不能认定账号已退出。", "Runtime authentication is not confirmed; draft editing has not started. Recheck authentication first; this message alone does not mean you signed out."],
    workbuddy_authentication_confirmation_required: ["WorkBuddy 官方初始化未提供完整账号信息，尚不能确认登录；未修改草稿。请重新核对认证，不要反复提交修改。", "Official WorkBuddy initialization did not provide a complete account, so sign-in is unconfirmed. The draft was not changed. Recheck authentication instead of repeatedly submitting edits."],
    runtime_authentication_binding_changed: ["草稿保存的运行绑定与当前认证或worker不一致，不代表账号已退出。需审核原绑定恢复，或明确确认仅为后续编辑绑定当前默认Runtime；不会自动切换账号或模型，也不会自动重发。", "The saved draft binding differs from current authentication or worker; this does not mean sign-out. Audit recovery or explicitly bind the current default for future editing only. Without explicit confirmation, no account or model is switched; requests are not resubmitted automatically."],
    agent_authoring_runtime_changed: ["当前默认运行绑定已变化，本次未保存。请重新核对，草稿内容不会被自动覆盖。", "The default runtime binding changed; nothing was saved. Review it again; draft content is not overwritten automatically."],
    agent_runtime_binding_request_conflict: ["此请求编号对应另一份修改，已阻止重复保存。请核对原请求状态。", "This request ID belongs to different content. Duplicate saving was blocked; inspect the original request."],
    runtime_authentication_operation_active: ["账号认证操作仍在进行，请等待完成；尚未执行草稿修改。", "An account authentication operation is still active. Wait for it to finish; draft editing has not started."],
    runtime_authentication_context_changed: ["认证运行环境发生变化，未应用修改。请在系统配置重新核对原站点认证。", "The authentication context changed; no edits were applied. Recheck the original site's authentication in system settings."],
    runtime_authentication_context_unavailable: ["无法核对认证运行环境，未应用修改。请检查本机运行账户与系统配置。", "The authentication context could not be verified; no edits were applied. Check the local process account and system settings."],
    workbuddy_authentication_required: ["WorkBuddy 认证未通过，尚未执行修改。请核对国内／国际站及原账号认证。", "WorkBuddy authentication is not confirmed; editing has not started. Check the selected service site and original account."],
    workbuddy_authentication_refresh_failed: ["WorkBuddy 认证续期失败，未应用修改。请先核对认证状态，不要重复提交。", "WorkBuddy authentication renewal failed; no edits were applied. Check authentication before submitting again."],
    runtime_model_authentication_failed: ["Runtime 登录已失效或认证失败，请在系统配置中重新登录。", "Runtime authentication failed or expired. Sign in again in system settings."],
    runtime_model_incompatible: ["草稿绑定模型与当前 SDK 不兼容，请检查模型目录；不会自动切换模型。", "The draft model is incompatible with the installed SDK. Check the model catalog; no automatic fallback is used."],
    runtime_model_access_unavailable: ["当前账号无权使用草稿绑定模型，请核对账号与模型权限。", "The current account cannot access this draft's model. Check account and model permissions."],
    runtime_agent_feedback_connection_failed: ["Runtime 连接中断，请检查网络后重试。", "The Runtime connection was interrupted. Check your connection and retry."],
    runtime_agent_feedback_invalid: ["Runtime 返回的修改未通过响应校验，未应用修改；可缩小修改范围后重试。", "The Runtime response failed validation; no changes were applied. Narrow the requested changes and retry."],
    agent_definition_invalid: ["生成的 Agent 定义未通过平台校验，未应用修改。请根据下方原因调整修改意见后重试。", "The generated Agent definition failed platform validation; no changes were applied. Review the details below and revise your feedback before retrying."],
    agent_feedback_cancelled: ["本轮已取消。您可以核对原意见后重新发送。", "This turn was cancelled. You can review the original request and send it again."],
    agent_feedback_interrupted: ["本轮因服务中断而结束。请核对当前修订后重试。", "This turn ended after a service interruption. Review the current revision before retrying."],
    agent_feedback_cleanup_failed: ["本轮后台清理未完成，草稿仍被锁定。请重启 API 服务并确认清理完成后再重试。", "Background cleanup did not finish and the draft remains locked. Restart the API service and confirm cleanup before retrying."],
    agent_feedback_retry_invalid: ["原对话不符合重试条件，请核对历史记录后重新填写意见。", "The original turn cannot be retried. Review the history and enter a new request."],
    runtime_agent_feedback_connection_timeout: ["本轮 Runtime 连接超时，并非本轮总时限已用完。请检查连接后重试。", "The Runtime connection timed out; this does not mean the full turn time limit was reached. Check the connection before retrying."],
    agent_runtime_binding_missing: ["本轮缺少可用的模型绑定，请先检查系统中的 Runtime 配置。", "This turn has no available model binding. Check the system Runtime configuration first."],
    agent_runtime_snapshot_failed: ["平台读取本轮模型配置失败，尚未调用模型或应用修改。这不是推理强度未设置；请更新并重启 API 服务后重试。", "The platform could not load this turn's model configuration; no model call or changes were made. This is not an unset reasoning effort. Update and restart the API service before retrying."],
    runtime_agent_feedback_unavailable: ["当前 Runtime 不支持修改对话，请检查系统配置。", "The current Runtime does not support feedback conversations. Check system settings."],
    runtime_agent_explanation_unavailable: ["当前 Runtime 无法保障只读解释模式，请更换受支持的 Runtime。", "The current Runtime cannot guarantee read-only explanation mode. Select a supported Runtime."],
    agent_explanation_write_rejected: ["解释模式返回了修改内容，服务端已拒绝且未创建修订。", "Explanation mode returned a modification. The server rejected it and created no revision."],
    agent_feedback_context_invalid: ["解释请求引用的字段或运行记录不属于当前草稿，请刷新后重试。", "The referenced field or run record does not belong to this draft. Refresh and retry."],
    agent_feedback_context_stale: ["引用的试运行或验收记录属于旧修订，请重新选择当前报告。", "The referenced trial or acceptance belongs to an old revision. Select the current report."],
    agent_feedback_clarification_required: ["请选择明确选项或说明完整答案；不能用简短确认回答多个或开放问题。", "Choose an explicit option or provide a complete answer; a short confirmation cannot answer multiple or open questions."],
    agent_feedback_clarification_stale: ["该澄清问题已回答或修订已变化，请重新确认当前问题。", "The clarification was answered or its revision changed. Confirm the current question again."],
    agent_feedback_annotation_invalid: ["标注目标已变化或不属于当前修订，请重新定位并标注。", "The annotation target changed or does not belong to the current revision. Locate and annotate it again."],
    agent_feedback_selection_invalid: ["选中文字与保存的对象不一致，请保存并重新选择。", "The selected text does not match the saved object. Save and select again."],
    agent_harness_platform_approval_required: ["草稿助手尝试修改平台源码，控制器已拒绝；本轮未应用修改。", "The draft assistant attempted a platform source edit. The controller rejected it; no changes were applied."],
    agent_business_output_contract_missing: ["草稿缺少完整业务规则或实际业务输出，本轮修改未保存。请先核对下方缺口及修改范围，不要直接重复提交相同意见。", "The draft lacks a complete business rule or business output. No revision was saved. Review the blockers and requested scope before sending the same request again."],
    agent_harness_no_progress: ["连续纠错未解决相同校验问题，已停止本轮且未保存。请核对下方真实原因，不要直接重复相同修改。", "Repeated corrections did not resolve the same validation issues. The turn stopped without saving. Review the causes below before repeating the change."],
    agent_harness_round_limit: ["本轮已达到候选纠错上限，未保存修改。请核对下方仍未解决的问题。", "The candidate correction limit was reached without saving. Review the unresolved issues below."],
    runtime_not_selectable: ["本轮使用的 Runtime 暂不可用，请检查系统配置后重试。", "The Runtime for this turn is unavailable. Check system settings before retrying."],
    runtime_model_check_required: ["草稿绑定模型缺少当前适用的兼容检查或安全承接依据；不会自动切换模型。请到系统配置核对。", "The draft model lacks an applicable compatibility check or verified recovery evidence. Check system settings; the model is not switched automatically."],
    runtime_reasoning_effort_unsupported: ["本轮推理强度不受支持，请检查该模型的配置。", "The reasoning effort for this turn is unsupported. Check this model's settings."],
    runtime_reasoning_effort_invalid: ["本轮推理强度不在该模型的支持列表中，请重新选择并检查兼容性。", "This reasoning effort is not supported by the model. Select another value and check compatibility."],
    runtime_model_catalog_required: ["本轮模型目录尚不可用，请在系统配置中刷新目录并检查兼容性。", "The model catalog is unavailable. Refresh it in system settings and check compatibility."],
    runtime_model_not_registered: ["草稿绑定的模型不在当前目录中。请检查系统配置，不会自动切换模型。", "The draft's bound model is not in the current catalog. Check system settings; the model will not be switched automatically."],
    agent_draft_conflict: ["草稿修订已变化。请核对最新内容后重试。", "The draft revision changed. Review the latest content before retrying."],
    agent_draft_operation_active: ["另一项草稿操作尚未结束，请等待或取消后重试。", "Another draft operation is still active. Wait or cancel it before retrying."],
    agent_harness_sandbox_preflight_failed: ["隔离工作区预检未通过，本轮未开放工具执行。已接受的回环限制不会绕过文件权限检查。", "Workspace isolation preflight failed; tools were not started. The accepted loopback limitation does not waive filesystem checks."],
    agent_harness_sandbox_preflight_timeout: ["隔离命令启动预检超时，尚未进入模型修改阶段，未应用修改。请检查本机 SDK 沙盒状态后重试。", "Sandbox command startup preflight timed out before model editing. No changes were applied. Check the local SDK sandbox and retry."],
    agent_harness_ambiguous_changes: ["本轮同时返回文件修改和 JSON 修改，未应用歧义结果。请重试并采用一种修改方式。", "This turn mixed file edits and JSON edits. Ambiguous changes were not applied; retry using one editing method."],
    agent_harness_policy_invalid: ["本轮编写工具策略无效，未开放工具。", "The authoring tool policy is invalid; tools were not enabled."],
    runtime_sdk_initialization_timeout: ["SDK 初始化超时，尚未执行修改。请检查客户端连接后重试。", "SDK initialization timed out before editing. Check the client connection and retry."],
    runtime_command_preflight_timeout: ["SDK 命令启动预检超时，尚未执行模型修改。", "SDK command startup preflight timed out before model editing."],
    runtime_command_preflight_failed: ["SDK 固定命令预检失败，未应用修改。", "The SDK fixed-command preflight failed. No changes were applied."],
    runtime_changeset_integration_verification_required: ["平台变更集尚未完成独立集成验证与应用，不能发布依赖它的 Agent。", "The platform changeset requires independent integration verification and application before a dependent Agent can be published."],
  };
  return labels[String(code)]?.[locale === "zh" ? 0 : 1] || (locale === "zh" ? "本轮未完成。请核对当前修订和系统配置后重试。" : "This turn did not complete. Review the current revision and system settings before retrying.");
}

export function feedbackEffort(value: unknown, locale: Locale): string {
  if (value === undefined || value === null || value === "") return locale === "zh" ? "未记录" : "Not recorded";
  const labels: Record<string, [string, string]> = { none: ["无", "None"], minimal: ["最低", "Minimal"], low: ["低", "Low"], medium: ["中", "Medium"], high: ["高", "High"], xhigh: ["超高", "Extra high"], max: ["最高", "Maximum"], ultra: ["极高", "Ultra"] };
  return labels[String(value)] ? `${labels[String(value)][locale === "zh" ? 0 : 1]} (${value})` : String(value);
}

export function canRetryFeedback(turn: any): boolean {
  // A new request can address the blocker; a generic replay of this unchanged
  // scope cannot. Legacy failures without this controller fact stay compatible.
  if (turn?.decision?.authoring_convergence?.stop_reason === "preexisting_blocker_unchanged") return false;
  return turn?.kind === "feedback" && ["failed", "cancelled", "interrupted", "timed_out", "expired"].includes(turn.status) && Number.isInteger(turn.turn ?? turn.turn_number) && (turn.turn ?? turn.turn_number) > 0 && typeof (turn.user_message ?? turn.feedback) === "string" && Boolean((turn.user_message ?? turn.feedback).trim());
}

export type FeedbackRequest = {
  baseTurn: number; baseRevision: number; feedback: string; locale: Locale;
  intent: "explain" | "revise"; step?: DraftStep; fieldPath?: string;
    runId?: string; acceptanceCampaignId?: string; retryOfTurn?: number; requestId: string;
    annotations?: { kind: "manifest_field" | "readme" | "rules" | "static_issue" | "trial_issue" | "acceptance_issue"; path: string; comment: string; revision: number; sourceId?: string; sourceDigest?: string }[];
    replyToClarificationId?: string; clarificationOptionId?: string; enqueueIfBusy?: boolean;
    clarificationDisposition?: "defer";
    imageIds?: string[];
    executionMode?: "trusted_local" | "restricted"; trustedLocalConfirmed?: boolean;
    selection?: { kind: "manifest_field" | "rules" | "readme" | "trial_report" | "acceptance_report"; path: string; excerpt: string; revision: number; sourceId?: string; sourceDigest?: string };
};
/** An uncertain network response is a retransmission, not a new logical conversation. */
export function prepareFeedbackRequest(previous: FeedbackRequest | null, next: Omit<FeedbackRequest, "requestId">, createId: () => string): FeedbackRequest {
  if (previous && previous.feedback === next.feedback && previous.locale === next.locale
    && previous.intent === next.intent && previous.step === next.step
    && previous.fieldPath === next.fieldPath && previous.runId === next.runId
    && previous.acceptanceCampaignId === next.acceptanceCampaignId
      && previous.retryOfTurn === next.retryOfTurn
      && previous.replyToClarificationId === next.replyToClarificationId
      && previous.clarificationOptionId === next.clarificationOptionId
      && previous.clarificationDisposition === next.clarificationDisposition
      && previous.enqueueIfBusy === next.enqueueIfBusy
      && previous.executionMode === next.executionMode
      && previous.trustedLocalConfirmed === next.trustedLocalConfirmed
      && JSON.stringify(previous.imageIds || []) === JSON.stringify(next.imageIds || [])
      && JSON.stringify(previous.selection || null) === JSON.stringify(next.selection || null)
      && JSON.stringify(previous.annotations || []) === JSON.stringify(next.annotations || [])) return previous;
  return { ...next, requestId: createId() };
}

export type FeedbackObjectReference = {
  revision: number; kind?: string; path?: string; step?: DraftStep;
  sourceId?: string; sourceDigest?: string; resultRevision?: number;
};
/** Navigation derives from the semantic object; selectors/coordinates never travel to the API. */
export function feedbackObjectStep(reference: FeedbackObjectReference): DraftStep {
  if (reference.kind === "revision") return "publish";
  if (reference.kind === "static_issue") return "logic";
  if (reference.kind === "trial_issue" || reference.kind === "trial_report") return "trial";
  if (reference.kind === "acceptance_issue" || reference.kind === "acceptance_report") return "acceptance";
  const path = reference.path || "";
  if (/^\/manifest\/(title|summary|owner|sapModules)(\/|$)/.test(path)) return "purpose";
  if (/^\/manifest\/(inputs|outputs|execution\/(inputSchema|outputSchema))(\/|$)/.test(path)) return "io";
  return reference.step || "logic";
}
export function presentationCell(row: any, index: number, key: string): any {
  if (Array.isArray(row?.values)) return row.values[index];
  if (Array.isArray(row)) return row[index];
  return row?.[key];
}
const supplied = (value: any) => value !== undefined && value !== null && value !== "";

/** Display only platform-authored codes and structural paths, never error payloads. */
export function feedbackValidationIssues(turn: any, locale: Locale): { text: string; path: string }[] {
  const labels: Record<string, [string, string]> = {
    definition_invalid: ["Agent 定义不符合执行契约，请检查定义与静态检查结果。", "The Agent definition does not satisfy its execution contract. Review the definition and static checks."],
    agent_business_output_contract_missing: ["SAP读取草稿必须包含确定性业务规则及至少一个非技术业务输出；仅汇总证据状态不能形成业务结果。", "A SAP-reading draft needs a deterministic business rule and at least one non-technical business output; an evidence summary alone is not a business result."],
    agent_optional_input_unguarded: ["可选输入被执行步骤无条件引用。请添加条件处理，不能只修改前台字段。", "An optional input is referenced unconditionally. Add conditional execution, not just an optional form field."],
    agent_optional_filter_unguarded: ["可选筛选缺少整条条件的省略规则；空值不能作为查询条件发送。", "An optional filter needs whole-filter omission; do not send an empty query condition."],
    agent_optional_filter_invalid: ["可选筛选的省略规则无效，必须引用该筛选值对应的输入字段。", "The filter omission rule must reference the same input as its filter value."],
    agent_input_reference_unknown: ["执行步骤引用了未声明的输入字段。", "An execution step references an undeclared input."],
    input_schema_invalid: ["输入定义必须是包含字段列表的对象 Schema。", "Inputs must be an object Schema with a properties list."],
    json_schema_invalid: ["字段类型或约束不符合 JSON Schema 格式。", "A field type or constraint is not valid JSON Schema."],
    input_title_missing: ["此输入字段缺少中文或英文名称。", "This input field is missing a Chinese or English name."],
    input_title_zh_invalid: ["此输入字段的中文名称必须包含中文业务名称。", "This input field needs a Chinese business name in its Chinese title."],
    input_title_en_invalid: ["此输入字段的英文名称不能包含中文字符。", "This input field's English title must not contain Chinese characters."],
    input_display_mismatch: ["输入展示清单与输入字段名称不一致。", "The input display list does not match the input field titles."],
    output_display_mismatch: ["输出展示清单与输出字段名称不一致。", "The output display list does not match the output field titles."],
    execution_mode_invalid: ["固定 Agent 的执行模式必须为确定性执行。", "A fixed Agent must use deterministic execution."],
  };
  const issues = turn?.decision?.validation_issues;
  if (!Array.isArray(issues)) return [];
  return issues.slice(0, 20).map((issue) => ({
    text: (labels[issue?.code] || labels.definition_invalid)[locale === "zh" ? 0 : 1],
    path: typeof issue?.path === "string" && issue.path.length <= 512 && /^\/manifest(?:\/(?:[A-Za-z_][A-Za-z0-9_-]{0,79}|[0-9]+))*$/.test(issue.path) ? issue.path : "/manifest",
  }));
}

export function inputRequirement(schema: ExecutionInputSchema | ExecutionInputProperty, key: string, values: Record<string, any>, locale: Locale): string {
  const definition = schema as ExecutionInputSchema;
  const property = definition.properties?.[key];
  if (property?.["x-sapba-server-default"]) return locale === "zh" ? "可留空 · 服务端默认" : "May be empty · server default";
  const branch = publicBranchRequirements(definition, values);
  if (branch.required.includes(key)) return locale === "zh" ? "必填" : "Required";
  const conditional = ((branch.ambiguous || branch.unavailable) && definition.oneOf?.some((item) => item.required?.includes(key))) || Object.values(definition.dependentRequired || {}).some((names) => names.includes(key));
  if (conditional) return locale === "zh" ? "按条件必填" : "Conditionally required";
  return locale === "zh" ? "可选" : "Optional";
}

/** Read Schema titles, never the redundant manifest.inputs display list. */
export function draftInputLabels(schema: ExecutionInputSchema, locale: Locale, values: Record<string, any> = {}) {
  return Object.entries(schema.properties || {}).filter(([, property]) => property && typeof property === "object" && publicInput(property)).map(([key, property]) => ({
    key, label: localText(property.title, locale) || key, requirement: inputRequirement(schema, key, values, locale),
  }));
}

/** List the same visible inputs as the trial form; unsafe/complex fields stay manual. */
export function sampleFieldOptions(schema: ExecutionInputSchema, locale: Locale, values: Record<string, any> = {}) {
  const privateName = /password|secret|token|payer|bank.*(?:reference|account)|receipt.?reference|iban|account.?number|address|contact|email|phone|name|text|description|note|assignment.?reference|payment.?reference|remittance/i;
  const required = publicBranchRequirements(schema, values).required;
  return draftInputLabels(schema, locale, values).map((item) => {
    const property = schema.properties![item.key];
    const complex = inputType(property) === "object" || (inputType(property) === "array" && inputType(property.items!) === "object");
    const manual = complex || property["x-sapba-sensitive"] || property["x-sapba-secret-kind"] || privateName.test(item.key);
    const filled = supplied(values[item.key]);
    return { ...item, disabled: Boolean(manual || filled), required: required.includes(item.key), filled,
      reason: manual ? (locale === "zh" ? "请手工填写" : "Enter manually") : filled ? (locale === "zh" ? "已填写，保留为查询条件" : "Already entered; kept as query scope") : "" };
  });
}

/** Resolve only branches reachable from public form input; never invent an implicit mode. */
export function publicBranchRequirements(schema: ExecutionInputSchema, values: Record<string, any> = {}): { required: string[]; ambiguous: boolean; unavailable: boolean } {
  const base = (schema.required || []).filter((name) => schema.properties?.[name] && publicInput(schema.properties[name]));
  if (!schema.oneOf?.length) return { required: base, ambiguous: false, unavailable: false };
  const viable = schema.oneOf.filter((branch) => {
    if ((branch.required || []).some((name) => !supplied(values[name]) && (!schema.properties?.[name] || !publicInput(schema.properties[name])))) return false;
    if (branch.not?.required?.every((name) => supplied(values[name]))) return false;
    return Object.entries(branch.properties || {}).every(([name, constraint]) => {
      if (!supplied(values[name])) return true;
      if (Object.prototype.hasOwnProperty.call(constraint, "const") && constraint.const !== values[name]) return false;
      if (constraint.enum && !constraint.enum.includes(values[name])) return false;
      return true;
    });
  });
  const matching = viable.filter((branch) => (branch.required || []).every((name) => supplied(values[name])));
  const selected = matching.length === 1 ? matching[0] : viable.length === 1 ? viable[0] : null;
  const required = selected?.required || (viable.length ? (viable[0].required || []).filter((name) => viable.every((branch) => branch.required?.includes(name))) : []);
  return { required: [...new Set([...base, ...required])].filter((name) => schema.properties?.[name] && publicInput(schema.properties[name])), ambiguous: !selected && viable.length > 1, unavailable: viable.length === 0 };
}

/** Defaults and discovery projections never carry sensitive values into ordinary input. */
export function publicValues(schema: ExecutionInputSchema | ExecutionInputProperty, supplied: Record<string, any> = {}, defaults = false): Record<string, any> {
  const result: Record<string, any> = {};
  Object.entries(schema.properties || {}).forEach(([key, property]) => {
    if (!publicInput(property) || property["x-sapba-sensitive"]) return;
    let value = supplied[key];
    if (value === undefined && defaults && !property["x-sapba-server-default"]) value = property.default;
    if (value === undefined || value === "") return;
    if (inputType(property) === "object") value = publicValues(property, value, defaults);
    if (inputType(property) === "array" && inputType(property.items || {} as ExecutionInputProperty) === "object") value = Array.isArray(value) ? value.map((item) => publicValues(property.items!, item, defaults)) : [];
    else if (inputType(property) === "array" && typeof value === "string") value = parseList(value);
    result[key] = value;
  });
  return result;
}

export function validateDraftInput(schema: ExecutionInputSchema, values: Record<string, any>, secrets: Record<string, string>, locale: Locale): Record<string, string> {
  const errors: Record<string, string> = {};
  const visit = (definition: ExecutionInputSchema | ExecutionInputProperty, input: Record<string, any>, prefix = "") => {
    const branch = publicBranchRequirements(definition as ExecutionInputSchema, input);
    Object.entries(definition.properties || {}).forEach(([key, property]) => {
      if (!publicInput(property)) return;
      const path = prefix ? `${prefix}.${key}` : key;
      const label = localText(property.title, locale) || key;
      const value = property["x-sapba-sensitive"] ? secrets[path] : input[key];
      const fail = (zh: string, en: string) => { errors[path] ||= `${label}${locale === "zh" ? zh : ` ${en}`}`; };
      if (value === undefined || value === null || value === "") {
        if (branch.required.includes(key) && !property["x-sapba-server-default"]) fail("为必填项。", "is required.");
        return;
      }
      const type = inputType(property);
      if (type === "array") {
        const items = Array.isArray(value) ? value : parseList(String(value));
        if (items.length < (property.minItems ?? 0)) fail(`至少需要${property.minItems}项。`, `needs at least ${property.minItems} items.`);
        if (property.maxItems !== undefined && items.length > property.maxItems) fail(`最多允许${property.maxItems}项。`, `allows at most ${property.maxItems} items.`);
        if (property.uniqueItems && new Set(items.map((item) => JSON.stringify(item))).size !== items.length) fail("不能包含重复项。", "cannot contain duplicates.");
        items.forEach((item, index) => {
          if (property.items?.type === "object") visit(property.items, item, `${path}.${index}`);
          else if (property.items?.pattern && !new RegExp(property.items.pattern).test(String(item))) fail("包含格式不正确的项目。", "contains an invalid item.");
        });
      } else if (type === "object") visit(property, value, path);
      else if (type === "number" || type === "integer") {
        const numeric = Number(value);
        if (!Number.isFinite(numeric) || (type === "integer" && !Number.isInteger(numeric))) fail("必须为有效数字。", "must be a valid number.");
        if (property.minimum !== undefined && numeric < property.minimum) fail(`不能小于${property.minimum}。`, `must be at least ${property.minimum}.`);
        if (property.maximum !== undefined && numeric > property.maximum) fail(`不能大于${property.maximum}。`, `must not exceed ${property.maximum}.`);
        if (property.exclusiveMinimum !== undefined && numeric <= property.exclusiveMinimum) fail(`必须大于${property.exclusiveMinimum}。`, `must exceed ${property.exclusiveMinimum}.`);
      } else if (type === "string") {
        if (property.minLength !== undefined && String(value).length < property.minLength) fail("长度不足。", "is too short.");
        if (property.maxLength !== undefined && String(value).length > property.maxLength) fail("长度超出限制。", "is too long.");
        if (property.pattern && !new RegExp(property.pattern).test(String(value))) fail("格式无效。", "has an invalid format.");
        if (property.format === "date" && (!/^\d{4}-\d{2}-\d{2}$/.test(value) || !Number.isFinite(Date.parse(`${value}T00:00:00Z`)) || new Date(`${value}T00:00:00Z`).toISOString().slice(0, 10) !== value)) fail("必须是有效日期。", "must be a valid date.");
      }
      if (property.enum && !property.enum.includes(value)) fail("不是允许的选项。", "is not an allowed option.");
    });
    if (branch.ambiguous || branch.unavailable) errors[prefix ? `${prefix}._schema` : "_schema"] = locale === "zh" ? "请补充查询方式对应的参数，当前输入尚不能确定唯一合法的查询方式。" : "Complete the parameters for a single supported query mode; this input does not yet select a unique mode.";
  };
  visit(schema, values);
  (schema.dateRangePairs || []).forEach((pair) => {
    if (!values[pair.from] || !values[pair.to]) return;
    const days = (Date.parse(values[pair.to]) - Date.parse(values[pair.from])) / 86400000;
    if (days < 0 || (pair.maxDays !== undefined && days > pair.maxDays)) errors[pair.to] = locale === "zh" ? "请检查日期先后顺序及允许的日期跨度。" : "Check date order and the allowed date range.";
  });
  (schema.numericOrderPairs || []).forEach((pair) => {
    if (values[pair.lower] !== undefined && values[pair.upper] !== undefined && Number(values[pair.lower]) > Number(values[pair.upper])) errors[pair.upper] = locale === "zh" ? "结束值不能小于起始值。" : "The upper value must not be below the lower value.";
  });
  Object.entries(schema.dependentRequired || {}).forEach(([key, required]) => {
    if (values[key] !== undefined && values[key] !== "") required.forEach((name) => { if (values[name] === undefined || values[name] === "") errors[name] = locale === "zh" ? "填写关联参数后，该项为必填项。" : "This field is required with the related input."; });
  });
  return errors;
}

export function discoveryFingerprint(revision: number, values: Record<string, any>): string {
  const canonical = (value: any): any => Array.isArray(value) ? value.map(canonical) : value && typeof value === "object" ? Object.fromEntries(Object.keys(value).sort().map((key) => [key, canonical(value[key])])) : value;
  return JSON.stringify([revision, canonical(values)]);
}

/** Restoring a sample is never implicit approval to execute it. */
export function restoreDiscoveredInput(schema: ExecutionInputSchema, revision: number, current: Record<string, any>, sample: any, previousAutoFilled: Record<string, any> = {}) {
  if (sample?.revision !== revision || !["ready", "completed", "needs_input"].includes(sample?.status)) return null;
  const projected = publicValues(schema, sample.suggested_inputs || sample.input || {});
  const input = publicValues(schema, current);
  const autoFilled = Object.fromEntries(Object.entries(previousAutoFilled).filter(([key, value]) => discoveryFingerprint(0, { value: input[key] }) === discoveryFingerprint(0, { value })));
  const scopeChanged = Object.entries(input).some(([key, value]) => supplied(value) && discoveryFingerprint(0, { value }) !== discoveryFingerprint(0, { value: projected[key] }));
  if (scopeChanged) return { input, autoFilled, autoDiscover: true, confirmedSample: "", fingerprint: "", scopeChanged: true };
  Object.entries(projected).forEach(([key, value]) => {
    if (supplied(input[key])) return; // Never overwrite a user's scope or manual correction.
    input[key] = value;
    if (sample.field_sources?.[key]) autoFilled[key] = value;
  });
  return { input, autoFilled, autoDiscover: true, confirmedSample: "", fingerprint: discoveryFingerprint(revision, input), scopeChanged: false };
}

/** Switching to manual mode removes unedited discovered values, not user-provided scope. */
export function clearDiscoveredInput(input: Record<string, any>, autoFilled: Record<string, any>): Record<string, any> {
  const manual = { ...input };
  Object.entries(autoFilled).forEach(([key, value]) => {
    if (discoveryFingerprint(0, { value: manual[key] }) === discoveryFingerprint(0, { value })) delete manual[key];
  });
  return manual;
}

export function changedDefinition(draft: any, manifestText: string, readme: string, rules: string): boolean {
  try { return JSON.stringify(JSON.parse(manifestText)) !== JSON.stringify(draft.package.manifest) || readme !== (draft.package.readme || "") || rules !== (draft.package.rules || ""); }
  catch { return true; }
}

export function retainCompatibleInput(previousSchema: ExecutionInputSchema, nextSchema: ExecutionInputSchema, values: Record<string, any>): Record<string, any> {
  const compatible = Object.fromEntries(Object.entries(values).filter(([key, value]) => {
    const before = previousSchema.properties?.[key];
    const after = nextSchema.properties?.[key];
    return before && after && JSON.stringify(before.type) === JSON.stringify(after.type) && (!after.enum || after.enum.includes(value));
  }));
  return publicValues(nextSchema, compatible);
}

export function diffBusinessLabel(change: any, manifest: any, locale: Locale): string {
  const groups: Record<string, [string, string]> = { basic: ["基础信息", "Basic information"], inputs_outputs: ["输入与输出", "Inputs and outputs"], steps: ["业务处理步骤", "Business steps"], data_sources: ["SAP数据源", "SAP data sources"], rules: ["受控业务规则", "Managed business rules"], documentation: ["说明文档", "Documentation"] };
  const path = String(change.path || "");
  const key = path.split("/").filter(Boolean);
  const name = key[key.length - 1];
  const fields: Record<string, [string, string]> = { title: ["名称", "Name"], summary: ["说明", "Summary"], owner: ["负责人", "Owner"], version: ["目标版本", "Target version"], required: ["必填约束", "Required fields"], readme: ["使用说明", "README"], rules: ["规则源码", "Rule source"] };
  const field = fields[name] || fields[key[key.length - 2]];
  const inputIndex = key.indexOf("properties");
  const schema = path.includes("inputSchema") ? manifest.execution?.inputSchema : manifest.execution?.outputSchema;
  const input = inputIndex >= 0 ? schema?.properties?.[key[inputIndex + 1]] : null;
  const main = localText(change.label || change.title, locale) || (input ? localText(input.title, locale) : "") || field?.[locale === "zh" ? 0 : 1] || groups[change.group]?.[locale === "zh" ? 0 : 1] || (locale === "zh" ? "定义内容" : "Definition");
  return `${main}${name === "zh" ? locale === "zh" ? "（中文）" : " (Chinese)" : name === "en" ? locale === "zh" ? "（英文）" : " (English)" : ""}`;
}

export function draftStatus(value: unknown, locale: Locale): string {
  const labels: Record<string, [string, string]> = {
    draft: ["编辑中", "Editing"], queued: ["等待执行", "Queued"], waiting: ["消息排队中", "Message queued"], needs_review: ["待核对后重发", "Review before resending"], withdrawn: ["已撤回", "Withdrawn"], running: ["执行中", "Running"], cancelling: ["正在取消并清理", "Cancelling and cleaning up"], finalizing: ["生成结果", "Finalizing"], waiting_input: ["等待补充", "Waiting for input"],
    received: ["已接收请求", "Request received"], preparing: ["准备查询", "Preparing query"], reading_sap: ["读取SAP证据", "Reading SAP evidence"], validating_evidence: ["核验证据", "Checking evidence"], preparing_result: ["生成业务结果", "Preparing business result"],
    completed: ["执行完成", "Completed"], passed: ["验收通过", "Passed"], blocked: ["验收受阻", "Blocked"], superseded: ["不适用于当前修订", "Not applicable to the current revision"], interrupted: ["任务已中断", "Interrupted"], ready: ["样本已找到，请核对", "Sample ready for review"], needs_input: ["需要补充参数", "More input needed"], timed_out: ["任务超时", "Timed out"], unavailable: ["暂不可用", "Unavailable"], inconclusive: ["证据不足", "Inconclusive"], failed: ["执行失败", "Failed"], cancelled: ["已取消", "Cancelled"], expired: ["已过期", "Expired"],
    normal: ["正常", "Normal"], attention: ["需要处理", "Needs attention"], unknown: ["无法确认", "Unknown"], PASS: ["验收通过", "Passed"], FAIL: ["验收失败", "Failed"], BLOCKED: ["受阻", "Blocked"], NOT_TESTED: ["尚未验收", "Not tested"], MATCH: ["一致", "Match"], MISMATCH: ["不一致", "Mismatch"], UNAVAILABLE: ["无法核对", "Unavailable"], CHANGED: ["验收期间数据发生变化", "Data changed during acceptance"],
    metadata_only: ["仅文案修改", "Documentation only"], behavior_change: ["执行行为变化", "Behavior changed"], clarify: ["需要澄清", "Clarification needed"], answer: ["说明与回答", "Explanation"], revise: ["已修改草稿", "Draft revised"],
  };
  return labels[String(value)]?.[locale === "zh" ? 0 : 1] || (value ? (locale === "zh" ? "待确认" : "Pending review") : "—");
}
