import React, { useState } from "react";
import { createRoot } from "react-dom/client";
import Review from "../../src/components/CodexTrialReview";
import Conversation from "../../src/components/AgentDraftConversation";
import "../../src/styles/global.css";
import "../../src/styles/agent-draft.css";

const params = new URLSearchParams(location.search);
const locale = params.has("en") ? "en" : "zh";
const provider = params.get("provider") === "workbuddy" ? "workbuddy" : "codex";
const identity = {provider_id:provider, model:provider === "codex" ? "synthetic-gpt" : "synthetic-glm"};
const fixture = (window as any).reviewFixture = { writes: [] as any[], reads: 0, loseOnce: false, dropBefore: false, viewed:false, originalSummary:"" };
const initial = { draft_id: "synthetic", revision: 2, conversation: [] as any[], trial_review: {
  state: "ready", run_id: "saved-trial-A", trial_digest: "digest-A", trial_verdict: "INCONCLUSIVE", turn: 0,
  gaps: ["optional_label_missing"], changes: [], scope: { company: "1710" } }, acceptance: { verdict: "NOT_TESTED" } };
let saved: any = structuredClone(initial);
// The authoring default intentionally disagrees with a saved review. It must never label the reviewer.
saved.metadata = {runtime_snapshot:{provider_id:provider === "codex" ? "workbuddy" : "codex",model:"WRONG-DRAFT-MODEL"}};
const businessLines = {
  zh: ["结论：公司 1710 的两笔收货已匹配采购订单；其余收货尚不能确认。",
    "依据：本次结果列出了两笔已匹配收货。", "待确认：另一页收货记录尚未返回。", "下一步：补齐收货记录后重新核对。"],
  en: ["Conclusion: Two goods receipts matched purchase orders for company 1710. Other receipts remain unconfirmed.",
    "Evidence: This result lists the two matched receipts.", "To confirm: Another page of receipts is missing.", "Next step: Read the remaining receipts and check again."],
};
const scenario = params.get("sample");
if (scenario) {
  const legacy = {
    zh: "本次在指定公司和供应商范围检查了截止日未清项目。" + "已返回项目可以核对，但历史项目的分类缺少依据；业务上哪些项目算作发票也没有确定。".repeat(8) + "原始说明结束。",
    en: "This review covers supplier open items at the key date for the agreed company. " + "The returned items can be checked, but the historical classification and which items count as invoices are not established. ".repeat(8) + "End of the original review.",
  };
  const summary: Record<string,string> = {};
  for (const lang of ["zh", "en"] as const) {
    const lines = businessLines[lang];
    summary[lang] = scenario === "legacy" ? legacy[lang]
      : scenario === "legacy-action" ? [legacy[lang],lang === "zh" ? "请补充历史分类记录。" : "Please provide the historical classification records."].join("\n\n")
      : scenario === "partial" ? [lines[0], lines[3]].join("\n")
      : scenario === "overclaim" ? (lang === "zh" ? "结论：所有项目均已核对。" : "Conclusion: All items have been checked.")
      : scenario === "long-reference" ? [lines[0] + " " + "Reference123".repeat(18), ...lines.slice(1)].join("\n")
      : scenario === "literal" ? lines[0] + " <strong data-fixture-marker>PLAIN TEXT</strong>"
      : lines.join("\n");
  }
  saved.trial_review = {...saved.trial_review, ...identity, state:"needs_evidence", turn:1,
    summary, blockers:["trial_review_source_incomplete"]};
  fixture.originalSummary = summary[locale];
  if (scenario.startsWith("legacy")) Object.assign(saved.trial_review, {
    gaps:["historical_classification_proof_missing","invoice_definition_requires_review"],
    scope:{supplier:"0000009001",company_code:"1710",posting_date_to:"2025-12-31"},
  });
}
if (params.has("history")) {
  saved.trial_review = {...saved.trial_review,state:"question",turn:2,...identity};
  saved.conversation = [{kind:"feedback",turn:1,status:"completed",base_revision:1,user_message:"Original review",decision:{intent:"review_trial"}},
    {kind:"feedback",turn:2,status:"completed",base_revision:2,user_message:"Current review",decision:{intent:"review_trial",runtime_snapshot:identity,
      review:{state:"needs_evidence",summary:{zh:businessLines.zh.join("\n"),en:businessLines.en.join("\n")}}}}];
}
const capacityCode = params.get("capacity");
if (capacityCode) {
  // The fixture never contacts an SDK. Exercise both real response renderers.
  const diagnostic = {section_chars:{trial:9081, draft:23, PRIVATE_RAW:999999}, raw:"PRIVATE_RAW"};
  saved.trial_review = {...saved.trial_review, state:"failed", error_code:capacityCode, context_diagnostic:diagnostic};
  saved.conversation = [{kind:"feedback", turn:1, status:"failed", base_revision:2,
    user_message:"fixture", decision:{intent:"revise", error_code:capacityCode, context_diagnostic:diagnostic}}];
}
function App() {
  const [draft, setDraft] = useState(saved);
  const read = async () => { fixture.reads++; setDraft(structuredClone(saved)); return saved; };
  const send = async (body: any) => {
    fixture.writes.push(body);
    if (fixture.dropBefore) {fixture.dropBefore=false; throw new Error("connection lost before receipt");}
    const turn = saved.conversation.length + 1;
    const state = ({start:"question", answer:"proposal", apply:"passed", exclude:"needs_evidence"} as Record<string,string>)[body.reviewAction];
    const r = { ...saved.trial_review, ...identity, state, turn,
      summary: {zh: "核对此次公司范围？", en: "Review this company's scope?"},
      changes: state === "proposal" ? [{path:"/manifest/execution/acceptance/scopeDefinition", before:"A", after:"B"}] : [] };
    if (state === "passed") { saved.revision++; r.run_id = "saved-trial-B"; r.trial_digest = "digest-B"; saved.acceptance = {verdict:"PASS", acceptanceMode:"runtime_trial_review"}; }
    saved = {...saved, trial_review:r, conversation:[...saved.conversation, {turn, request_id:body.requestId, base_revision:body.baseRevision,
      status:"completed", user_message:body.feedback, decision:{intent:"review_trial",review_action:body.reviewAction,review_binding:{run_id:body.runId},runtime_snapshot:identity,review:r}}]};
    if (fixture.loseOnce) { fixture.loseOnce=false; throw new Error("lost response"); }
  };
  return <>{(capacityCode || params.has("history")) && <Conversation locale={locale} turns={draft.conversation}/>}
    <section className="agent-panel acceptance-overview-panel"><Review locale={locale} draft={draft} acceptance={draft.acceptance} disabled={false}
    send={send} refresh={read} onTrial={()=>{fixture.viewed=true;}}/></section></>;
}
createRoot(document.querySelector("main")!).render(<App />);
