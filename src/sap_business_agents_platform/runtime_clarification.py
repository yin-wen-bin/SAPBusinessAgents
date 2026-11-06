"""Shared business uncertainty policy; never an evidence or authorization service."""
from __future__ import annotations

VERSION = "business-clarification/1"
POLICY = """
[business-clarification/1]
First inspect applicable saved facts, rules and scoped user decisions. Do not guess
material business intent or rules. Ask through this operation's existing clarification
output/control when uncertainty changes read scope, classification, amounts, date
boundaries, conclusions or executable logic. Describe the material difference, offer
a few neutral alternatives when useful, and allow a free answer or 'I don't know'.
Do not steer users to drop categories/rows or narrow scope just to obtain PASS.
Distinguish (1) user intent, (2) a user-selected analysis definition, and (3) system
facts/coverage requiring evidence. A user answer can define this task's requested
scope, but cannot prove voucher meanings, historical configuration, source coverage,
classification or amounts; it never grants tool permission or an approved enterprise
rule. State 'under the definition selected for this task' where appropriate.
Public references prove only their applicable general meaning, not local/historical
facts. Names, enums and a few samples are not a complete business definition.
Reuse applicable answers only within this session/owned draft; recheck relevant scope
changes, not unrelated display edits. Do not ask for sample numbers/dates that should
remain reusable runtime inputs. Presentation-only edits do not need business approval.
An answer queued for processing is not a resolved question. Ambiguous/conflicting
answers need a targeted follow-up. If the user cannot confirm, retain facts, gaps and
todos and stop dependent work; do not repeatedly ask the same question or invent a
default. Never clear platform evidence blockers on the strength of your own assertion.
Use only the existing response schema and lifecycle. While waiting, do not execute
dependent reads/calculations or apply candidate changes. Non-interactive operations
(including formal acceptance and automatic repair) return their existing blocked,
missing-input or diagnostic outcome; never change frozen scope during execution.
Preserve validated partial facts; if no valid report can be formed, return diagnostics,
not a fabricated partial-success report. No new model call, network access, authority,
budget or global iteration limit is granted by this policy. Normal authorized
investigation, editing and tests remain available.
""".strip()


def prompt(value, operation: str):
    """Only business operations; probes/qualification never inherit authoring policy."""
    from .runtime_policy import OPERATIONS
    if operation not in OPERATIONS:
        return value
    if isinstance(value, str):
        return value if POLICY in value else value + "\n\n" + POLICY
    # Do not guess SDK-specific multimodal envelopes. Their caller must include
    # the policy in its shared text prompt before adding media.
    return value


def reply_state(reply: dict) -> str:
    """Logical question state is distinct from transport/task completion."""
    status = reply.get("status")
    decision = reply.get("decision") or reply
    if status in {"queued", "running", "waiting", "cleanup_pending"}:
        return "processing"
    if status != "completed":
        return "pending"
    if decision.get("clarification_disposition") == "defer":
        return "deferred"
    if decision.get("action") == "clarify":
        return "needs_clarification"
    return "confirmed"  # Only a scoped user decision, never factual evidence.


def explicitly_unknown(value: str) -> bool:
    """Only unambiguous whole answers to an already bound question, not intent NLP."""
    return value.strip().rstrip("。.!！").casefold() in {
        "不知道", "我不知道", "暂无法确认", "无法确认", "不清楚", "我不清楚",
        "i don't know", "i do not know", "unknown", "cannot confirm", "not sure",
    }
