import type { Locale } from "./types";

export function clarificationState(reply: any): string {
  if (!reply) return "pending";
  if (["queued", "running", "waiting", "cleanup_pending"].includes(reply.status)) return "processing";
  if (reply.status !== "completed") return "pending";
  const decision = reply.decision || reply;
  if (decision.clarification_disposition === "defer") return "deferred";
  return decision.action === "clarify" ? "needs_clarification" : "confirmed";
}

export function clarificationLabel(state: string, locale: Locale): string {
  const labels: Record<string, [string, string]> = {
    processing: ["回答处理中，尚未确认", "Answer received; review in progress"],
    confirmed: ["本次口径已确认（不代表事实已获证明）", "Task definition confirmed (not factual proof)"],
    deferred: ["暂无法确认，问题和待办已保留", "Unconfirmed; question and follow-up retained"],
    needs_clarification: ["仍需澄清，请查看后续问题", "Further clarification required; see the follow-up"],
    expired: ["适用范围已变化，请重新核对", "Scope changed; review again"],
    pending: ["待确认问题", "Question to confirm"],
  };
  return (labels[state] || labels.pending)[locale === "zh" ? 0 : 1];
}
