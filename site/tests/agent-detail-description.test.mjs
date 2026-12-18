import assert from "node:assert/strict";
import test from "node:test";
import { detailDescription, authoredDetailLabel } from "../src/lib/agentManagement.ts";

test("show the saved first sentence and preserve the entire remaining business scope verbatim", () => {
  for (const [locale, lead, rest] of [
    ["zh", "查询截止日未清的发票。", '类型默认 RE。\n仅按 ["RE"] 认定，仍需证据。'],
    ["en", "Review open invoices on the key date. ", "Version 0.1.0 does not change the evidence requirements."],
  ]) {
    assert.deepEqual(detailDescription(lead + rest, locale), [lead, rest]);
  }
});

test("do not truncate single-sentence descriptions, invent a preview, or show an empty disclosure", () => {
  for (const value of ["", "RE", "发票".repeat(140), "Version 0.1.0 is active.  "]) {
    assert.deepEqual(detailDescription(value, "en"), [value, ""]);
  }
});

test("only an authored label becomes a subheading, preserving the exact original wording", () => {
  for (const [text, label] of [
    ["凭证类型：默认 RE。", "凭证类型："], ["Document types: Use the saved choice.", "Document types:"],
    ["Nothing is inferred about the document type.", ""], ["See https://example.test or 12:30.", ""],
    ["https://example.test", ""], ["Company code:", ""],
  ]) {
    const parts = authoredDetailLabel(text);
    assert.equal(parts[0], label);
    assert.equal(parts.join(""), text);
  }
});
