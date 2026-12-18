import { useEffect, useRef, useState } from "react";
import type { Locale } from "../lib/types";
import { diffBusinessLabel, feedbackContextFailureText, localText, reviewRuntimeLabel } from "../lib/agentDraft";
import { acceptanceErrorLabels } from "../lib/acceptancePresentation";
import TrialReviewNarrative from "./TrialReviewNarrative";

type Props = {
  locale: Locale; draft: any; disabled: boolean; acceptance: any;
  send: (body: any) => Promise<any>; refresh: () => Promise<any>; onTrial: () => void;
};
type Action = "start" | "answer" | "exclude" | "save" | "apply";
function remember(key: string, value?: string) {
  try {
    if (value === "") sessionStorage.removeItem(key);
    else if (value) sessionStorage.setItem(key, value);
    return sessionStorage.getItem(key) || "";
  } catch { return ""; }
}
async function bodyDigest(body: any) {
  const hash = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(JSON.stringify(body)));
  return Array.from(new Uint8Array(hash), b => b.toString(16).padStart(2, "0")).join("");
}

const reasons: Record<string, [string, string]> = {
  trial_review_invalid_trial: ["试运行未成功产出通过只读和输出校验的业务结果。", "The trial did not produce a valid, read-only business result."],
  trial_review_unresolved_evidence: ["仍有未被现有结果或草稿定义解释的证据缺口。", "The result and draft do not account for all evidence gaps."],
  trial_review_answer_unresolved: ["尚未确定上一个问题的口径。可保留这个问题，稍后补充依据。", "The previous question remains open. You can leave it unresolved and provide supporting information later."],
  trial_review_source_incomplete: ["数据源读取不完整，不能据此确认覆盖范围。", "The source read is incomplete; it cannot establish coverage."],
  trial_review_output_not_fully_visible: ["审阅未能覆盖全部必要的公开结果。", "Not all necessary public output was available to the reviewer."],
  trial_review_scope_change: ["建议会改变已授权的读取。请先在草稿中确认新范围，再单独试运行。", "The proposal changes the authorized reads. Confirm the new scope in the draft and run a separate trial."],
  trial_review_stale: ["修订、试运行或问题已变化，请重新读取。", "The revision, trial or question changed. Reload its status."],
  trial_review_codex_required: ["该历史审阅要求的 Codex 不可用；没有切换 Runtime。", "Codex was required for this historical review but was unavailable. No other runtime was used."],
  trial_review_runtime_required: ["无法取得审阅所需的 Runtime 和模型，请核对系统配置。不会改用其他 SDK。", "The review runtime and model could not be bound. Check system settings. No other SDK will be used."],
  trial_review_runtime_changed: ["本次审阅绑定的运行环境已变化，不能继续使用原绑定。未切换 SDK 或模型。", "The runtime bound to this review has changed. The original binding cannot be used; the SDK and model were not switched."],
  workbuddy_model_identity_unknown: ["无法确认本次 WorkBuddy 模型的具体身份，请核对系统配置。", "The exact WorkBuddy model could not be identified. Check system settings."],
  workbuddy_model_alias_not_allowed: ["本次审阅需要具体的 WorkBuddy 模型，不能使用路由别名。", "Review requires a specific WorkBuddy model, not a routing alias."],
  trial_review_private_diff: ["这项修改包含不能公开核对的内容，未应用。请在受保护的草稿编辑器中处理。", "This change cannot be previewed safely. It was not applied; use the protected draft editor."],
  runtime_not_selectable: ["审阅 Runtime 不可用，请核对其启用和认证状态。", "The review runtime is unavailable. Check its enabled and authentication status."],
};

const evidenceNeeds: Record<string, [string, string, string, string]> = {
  historical_classification_proof_missing: ["历史项目的分类依据", "How historical items were classified",
    "请提供能说明这些项目在当时应归入哪一类的记录，再核对各类别的数量和金额。",
    "Provide records showing how the items were classified at the time before relying on counts or amounts by category."],
  invoice_definition_requires_review: ["哪些项目算作发票", "Which items count as invoices",
    "请明确本次采用的发票口径，并提供适用于该范围的依据。只数出已识别的项目，不能证明那就是全部发票。",
    "Identify which items count as invoices for this scope and provide the supporting definition. Counting known items does not establish the full invoice count."],
};
const scopeNames: Record<string, [string, string]> = {
  supplier: ["供应商", "Supplier"], company_code: ["公司代码", "Company code"], posting_date_to: ["过账截止日", "Posting date through"],
};
const outcomes: Record<string, [string, string]> = {
  question: ["需要你确认业务口径", "A business decision is needed"],
  needs_evidence: ["依据不足，暂不能通过审阅", "More evidence is needed before the review can pass"],
  proposal: ["建议修改草稿，尚未保存", "Changes to the draft are proposed, not saved"],
  failed: ["审阅未能完成", "The review could not finish"],
  interrupted: ["审阅已中断", "The review was interrupted"],
  cancelled: ["审阅已取消", "The review was cancelled"],
  needs_review: ["需要重新核对审阅状态", "The review status needs checking"],
};
const trialVerdicts: Record<string, [string, string]> = {
  INCONCLUSIVE: ["证据不足", "Inconclusive"], PASS: ["通过", "Passed"], FAIL: ["未通过", "Failed"], NOT_TESTED: ["尚未验证", "Not tested"],
};
function entry<T>(map: Record<string,T>, key: string): T | undefined {
  return Object.hasOwn(map, key) ? map[key] : undefined;
}
const isCode = (v: string) => /^[a-z][a-z0-9]*(?:_[a-z0-9]+)+$/i.test(v);

export default function CodexTrialReview({ locale, draft, disabled, acceptance, send, refresh, onTrial }: Props) {
  const zh = locale === "zh";
  const tr = (a: string, b: string) => zh ? a : b;
  const r = draft.trial_review, trial = draft.trial || {};
  const key = "sapba:trial-review:" + draft.draft_id;
  const [message, setMessage] = useState(""), [gap, setGap] = useState("");
  const [busy, setBusy] = useState(false), sending = useRef(false);
  const [error, setError] = useState(""), [unknown, setUnknown] = useState(() => remember(key));
  const pending = useRef<any>(null);
  const [notSeen, setNotSeen] = useState(false);
  const turns: any[] = draft.conversation || [];
  const dialogue = turns.filter(t => t.decision?.intent === "review_trial" && t.base_revision === draft.revision
    && t.decision.review_binding?.run_id === r.run_id && t.status === "completed");
  const answered = unknown && turns.some(t => t.request_id === unknown);
  useEffect(() => {
    if (answered) { remember(key, ""); remember(key + ":digest", ""); setUnknown(""); setMessage(""); setError(""); setNotSeen(false); pending.current = null; }
  }, [answered, key]);
  useEffect(() => { setMessage(""); setGap(""); }, [draft.revision, r.run_id]);
  // If an unknown request survived a reload, permit only an exact reconstruction,
  // after a user GET found no receipt. The answer itself is never stored here.
  const reconstruct = Boolean(unknown && notSeen && !pending.current && remember(key + ":digest"));
  const formDisabled = disabled || busy || Boolean(unknown && !reconstruct);
  const n = zh ? 0 : 1;
  const codeText = (v: string, diagnostic?: any) => feedbackContextFailureText(v, locale, diagnostic, true)
    || entry(reasons, v)?.[n] || entry(acceptanceErrorLabels, v)?.[n]
    || (isCode(v) ? tr("仍有一项检查需要核对。请查看技术详情。", "A check needs attention. See technical details.") : v);
  const issue = ["question", "needs_evidence", "proposal"].includes(r.state);
  const validTrial = r.run_id && r.trial_digest;
  const reviewer = reviewRuntimeLabel(r);
  const terminalFailure = ["failed", "cancelled", "interrupted", "needs_review"].includes(r.state);
  const outcome = entry(outcomes, r.state)?.[n];
  const gaps: string[] = Array.isArray(r.gaps) ? [...new Set<string>(r.gaps.filter((s: unknown) => typeof s === "string" && s))] : [];
  const blockers: string[] = Array.isArray(r.blockers) ? [...new Set<string>(r.blockers)] : [];
  const scope = Object.entries(r.scope || {});
  const titleOfGap = (g: string, i: number) => entry(evidenceNeeds, g)?.[n] || entry(acceptanceErrorLabels, g)?.[n]
    || (isCode(g) ? tr(`第 ${i + 1} 项未记录业务说明，可在技术详情中查看原标识。`, `No business description was recorded for item ${i + 1}. See its identifier in technical details.`) : g);
  async function submit(action: Action) {
    if (sending.current || formDisabled || !validTrial) return;
    const requestId = reconstruct ? unknown : crypto.randomUUID();
    const excludedGap = r.gaps?.includes(gap) ? gap : r.gaps?.[0];
    const body = {intent:"review_trial", step:"acceptance", reviewAction:action, requestId, locale,
        baseRevision:draft.revision, baseTurn:turns.at(-1)?.turn || 0, runId:r.run_id, trialDigest:r.trial_digest,
        ...(action !== "start" ? {reviewTurn:r.turn} : {}), ...(action === "exclude" ? {reviewGap:excludedGap} : {}),
        feedback: action === "answer" ? message.trim() : action === "exclude"
          ? tr("不再需要这项数据：", "This data is no longer needed: ") + excludedGap + (message.trim() ? " — " + message.trim() : "")
          : action === "save" ? tr("仅保存建议，不执行试运行。", "Save changes only, without a trial.")
          : action === "apply" ? tr("应用所示修改并用同一范围试运行。", "Apply the displayed changes and run the same scope.")
          : tr("请审阅本修订的试运行结果。", "Review this revision's saved trial.")};
    await sendOriginal(body, reconstruct);
  }
  async function sendOriginal(body: any, recovering = false) {
    if (sending.current) return;
    sending.current = true; setBusy(true); setError(""); setNotSeen(false);
    let acknowledged = false;
    try {
      const digest = await bodyDigest(body);
      if (recovering && remember(key + ":digest") !== digest) {
        setNotSeen(true); setError(tr("请使用原操作和原答复；未发送不同内容。", "Use the original action and reply; the changed request was not sent.")); return;
      }
      pending.current = body; remember(key + ":digest", digest); remember(key, body.requestId); setUnknown(body.requestId);
      await send(body); acknowledged = true; await refresh();
    } catch (e: any) {
      if (!acknowledged && e.status && e.status < 500 && !e.uncertain) {
        remember(key, ""); remember(key + ":digest", ""); pending.current = null; setUnknown(""); setError(isCode(e.message) ? codeText(e.message) + " (" + e.message + ")" : codeText(e.message));
      }
      else setError(tr("尚未确认是否受理，请读取原请求状态，不要重复提交。", "Submission is unconfirmed. Check the original request instead of submitting again."));
    } finally {sending.current = false; setBusy(false);}
  }
  return <div className="codex-trial-review">
    <h2>{tr("试运行审阅", "Trial review")}</h2>
    {outcome && <p className="review-outcome" role="status">{outcome}</p>}
    {acceptance?.verdict === "PASS" && <p role="status">{["runtime_trial_review", "codex_trial_review"].includes(acceptance.acceptanceMode)
      ? tr("试运行审阅通过。可前往发布；不会自动发布或启用。", "Trial review passed. Continue to publication when ready; nothing is published or enabled automatically.")
      : tr("此修订已有有效验收，可沿用原结果。", "An existing acceptance remains valid for this revision.")}</p>}
    {r.summary && <TrialReviewNarrative text={localText(r.summary, locale)} locale={locale} question={r.state === "question"} />}
    <p className="review-context">{tr("修订", "Revision")} {draft.revision} · {r.run_id ? <>{tr("试运行", "Trial")}: {entry(trialVerdicts, r.trial_verdict)?.[n] || r.trial_verdict || tr("未记录", "Not recorded")}
      {validTrial && <> · <button type="button" className="agent-secondary-action" onClick={onTrial}>{tr("查看运行结果", "View trial result")}</button></>}</> : tr("尚无试运行", "No trial yet")}</p>
    {reviewer ? <p>{tr("审阅 Runtime", "Review runtime")}: {reviewer}</p>
      : r.state === "ready" && acceptance?.verdict !== "PASS" ? <p>{tr("开始时使用系统默认 Runtime 和模型。", "Starting a review uses the system default runtime and model.")}</p>
      : r.turn ? <p>{tr("审阅 Runtime 未记录。", "The review runtime was not recorded.")}</p> : null}
    {!validTrial && <><p>{trial.status === "running" ? tr("试运行进行中。", "Trial in progress.") : tr("先取得这版草稿的运行结果，再开始审阅。", "Run this revision before starting its review.")}</p>
      <button type="button" className="agent-secondary-action" onClick={onTrial}>{tr("查看试运行", "View trial")}</button></>}
    {scope.length > 0 && <div className="review-scope"><h3>{tr("本次范围", "Trial scope")}</h3><dl>{scope.map(([k,v]) =>
      <div key={k}><dt>{localText(draft.package?.manifest?.execution?.inputSchema?.properties?.[k]?.title, locale) || entry(scopeNames, k)?.[n] || k}</dt>
        <dd>{typeof v === "object" && v !== null ? JSON.stringify(v) : v == null || v === "" ? tr("未填写", "Not supplied") : String(v)}</dd></div>)}</dl></div>}
    {r.state === "needs_evidence" && !!gaps.length && <section className="review-evidence">
      <h3>{tr("需要补的依据", "Evidence needed")}</h3><ul>{gaps.map((g, i) =>
        <li key={g}><strong>{titleOfGap(g, i)}</strong>{entry(evidenceNeeds, g) && <p>{evidenceNeeds[g][n + 2]}</p>}</li>)}</ul></section>}
    {r.state === "passed" && <details><summary>{tr("本次通过的范围与限制", "Reviewed scope and limitations")}</summary>
      {!r.dispositions?.length && <p>{tr("通过结论只适用于本修订和本次试运行。", "This conclusion applies only to this revision and saved trial.")}</p>}
      {!!r.dispositions?.length && <ul>{r.dispositions.map((d: any) => <li key={d.gap}>{d.gap} · <code>{d.field}</code> · {d.basis === "excluded"
        ? tr("用户明确排除，未作为事实验证", "Explicitly excluded, not a verified fact")
        : tr("按本次口径保留未知", "Remains unknown within this scope")}</li>)}</ul>}
    </details>}
    {dialogue.length > 1 && <details><summary>{tr("审阅对话", "Review conversation")} ({dialogue.length})</summary>
      <ol>{dialogue.map(t => <li key={t.turn}>{t.decision.review_action !== "start" && <p>{t.user_message}</p>}
        <TrialReviewNarrative text={localText(t.decision.review?.summary, locale)} locale={locale} question={t.decision.review?.state === "question"} /></li>)}</ol></details>}
    {!!blockers.length && <section className="review-evidence"><h3>{tr("未通过的检查", "Outstanding checks")}</h3>
      <ul>{blockers.map(code => <li key={code}>{codeText(code)}</li>)}</ul></section>}
    {r.error_code && <p role="alert">{codeText(r.error_code, r.context_diagnostic)}</p>}
    {["queued","running"].includes(r.state) && <p role="status">{tr("正在处理本次审阅…", "Processing this review…")}</p>}
    {validTrial && (r.state === "ready" || terminalFailure) && acceptance?.verdict !== "PASS" &&
      <button type="button" disabled={formDisabled} onClick={() => submit("start")}>{tr("开始审阅", "Start review")}</button>}
    {issue && <div>
      {r.state === "proposal" && <><h3>{tr("建议修改（尚未保存）", "Proposed changes (not saved)")}</h3>
        <ul>{r.changes?.map((x: any) => <li key={x.path}>{diffBusinessLabel(x, draft.package?.manifest || {}, locale)}
          <details><summary>{tr("查看差异", "View difference")}</summary><code>{x.path}</code>
          <pre>{x.before_exists === false ? "—" : JSON.stringify(x.before, null, 2)} → {x.after_exists === false ? "—" : JSON.stringify(x.after, null, 2)}</pre></details></li>)}</ul>
        <button type="button" disabled={formDisabled} onClick={() => submit("save")}>{tr("仅保存修改", "Save changes only")}</button>
        {r.save_only ? <p>{tr("读取范围有变化。保存后请单独确认试运行。", "Read scope changed. Confirm a new trial separately after saving.")}</p> :
          <button type="button" disabled={formDisabled} onClick={() => submit("apply")}>{tr("应用修改并试运行", "Apply changes and run trial")}</button>}</>}
      <label>{tr("回复审阅意见", "Reply to review")}<textarea value={message} onChange={e => setMessage(e.target.value)} /></label>
      <button type="button" disabled={formDisabled || !message.trim()} onClick={() => submit("answer")}>{tr("发送答复", "Send reply")}</button>
      {!!r.gaps?.length && <details><summary>{tr("有数据不再需要？", "No longer need a data item?")}</summary>
        <label>{tr("要排除的缺口", "Gap to exclude")}<select value={r.gaps.includes(gap) ? gap : r.gaps[0]} onChange={e => setGap(e.target.value)}>
          {r.gaps.map((g: string) => <option key={g} value={g}>{entry(evidenceNeeds, g)?.[n] || g}</option>)}</select></label>
        <button type="button" className="agent-secondary-action" disabled={formDisabled} onClick={() => submit("exclude")}>{tr("这项数据不再需要", "This data is no longer needed")}</button>
      </details>}
    </div>}
    {error && <p role="alert">{error}</p>}
    {unknown && !answered && <p role="status">{tr("正在核对原请求。", "Checking the original request.")} <button type="button" className="agent-secondary-action" disabled={busy} onClick={() => refresh().then(d => setNotSeen(Array.isArray(d?.conversation) && !d.conversation.some((t: any) => t.request_id === unknown))).catch(() => setError(tr("读取失败，请再次核对。", "Read failed. Check again.")))}>{tr("读取状态", "Check status")}</button>
      {notSeen && pending.current && !disabled && pending.current.baseRevision === draft.revision && pending.current.runId === r.run_id &&
        <button type="button" disabled={busy} onClick={() => sendOriginal(pending.current)}>{tr("以原编号重送相同请求", "Resend the same request with its original ID")}</button>}
      {notSeen && !pending.current && <span>{tr("尚未查到受理记录。可重新选择原操作、填写原答复；将沿用原编号：", "No receipt yet. Re-enter the original action and reply to use its original ID: ")}<code>{unknown}</code></span>}</p>}
    {(r.run_id || r.error_code || blockers.length > 0 || gaps.length > 0) && <details className="review-technical"><summary>{tr("技术详情", "Technical details")}</summary>
      {r.run_id && <p>{tr("试运行编号", "Trial ID")}: <code>{r.run_id}</code></p>}
      {r.error_code && <p>{tr("错误代码", "Error code")}: <code>{r.error_code}</code></p>}
      {!!blockers.length && <p>{tr("检查项", "Checks")}: {blockers.join(" · ")}</p>}
      {!!gaps.length && <ol>{gaps.map(g => <li key={g}>{g}</li>)}</ol>}
    </details>}
  </div>;
}
