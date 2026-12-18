import assert from "node:assert/strict";
import test from "node:test";
import { validTrialReviewReceipt } from "../scripts/agent-presentation.mjs";
import { statusLabel } from "../src/lib/display.ts";

const receipt = { verdict: "PASS", acceptanceMode: "runtime_trial_review", providers: ["workbuddy-sdk-trial-review"],
  reviewProvider: "workbuddy", reviewModel: "synthetic-glm", freeQueryComparison: "NOT_TESTED", fixedAgentComparison: "NOT_TESTED",
  evidenceScope: "bounded", blockingLimitations: [], reviewDigest: "sha256:" + "a".repeat(64), trialReportDigest: "sha256:" + "b".repeat(64) };

test("review badges and the execution/catalog check use the saved receipt, not today's SDK", () => {
  for (const [provider,model] of [["workbuddy","synthetic-glm"],["codex","synthetic-gpt"]]) {
    const v = {...receipt,providers:[provider + "-sdk-trial-review"],reviewProvider:provider,reviewModel:model};
    assert.equal(validTrialReviewReceipt(v),true);
    for (const locale of ["en","zh"]) assert.match(statusLabel("",locale,v),new RegExp(provider + " · " + model,"i"));
  }
  for (const patch of [{reviewModel:""}, {reviewProvider:"codex"}, {providers:[]}, {providers:["codex-sdk-trial-review","workbuddy-sdk-trial-review"]},
    {fixedAgentComparison:"MATCH"}, {reviewDigest:"short"}, {blockingLimitations:["unresolved"]}, {evidenceScope:"complete"}]) {
    assert.equal(validTrialReviewReceipt({...receipt,...patch}),false);
    assert.equal(statusLabel("","en",{...receipt,...patch}),"Review receipt needs verification");
  }
});
test("old valid Codex receipts remain usable without new fields; contradictory attribution is rejected", () => {
  const {reviewProvider:_,reviewModel:__,...legacy} = {...receipt, acceptanceMode:"codex_trial_review",providers:["codex-sdk-trial-review"]};
  assert.equal(validTrialReviewReceipt(legacy),true);
  assert.equal(statusLabel("","zh",legacy),"试运行审阅通过 · Codex");
  assert.equal(validTrialReviewReceipt({...legacy,reviewProvider:"workbuddy"}),false);
  assert.equal(validTrialReviewReceipt({...legacy,providers:["workbuddy-sdk-trial-review"]}),false);
});
