import assert from 'node:assert/strict';
import test from 'node:test';
import {readFile} from 'node:fs/promises';
import {clarificationState, clarificationLabel} from '../src/lib/assistantClarification.ts';
import {prepareFeedbackRequest} from '../src/lib/agentDraft.ts';

test('queued answers are not confirmation, including failed and deferred replies', () => {
  for (const [status, action, disposition, expected] of [
    ['queued', '', '', 'processing'], ['running', '', '', 'processing'], ['cleanup_pending', '', '', 'processing'],
    ['failed', '', '', 'pending'], ['completed', 'clarify', '', 'needs_clarification'],
    ['completed', 'reply', 'defer', 'deferred'], ['completed', 'revise_agent', '', 'confirmed'],
  ]) {
    assert.equal(clarificationState({status, decision:{action, clarification_disposition:disposition}}), expected);
    for (const locale of ['zh','en']) assert.ok(clarificationLabel(expected, locale));
  }
});

test('defer is bound to the original request body, not an implicit retry or permission', () => {
  const body={baseTurn:1,baseRevision:1,feedback:'unknown',locale:'en',intent:'explain',replyToClarificationId:'q'};
  const first=prepareFeedbackRequest(null,body,()=> 'one');
  assert.equal(prepareFeedbackRequest(first,body,()=> 'never'),first);
  const deferred=prepareFeedbackRequest(first,{...body,clarificationDisposition:'defer'},()=> 'two');
  assert.equal(deferred.requestId,'two');
  assert.equal(deferred.executionMode,undefined);
});

test('both assistants share clarification labels; query deferral neither reads SAP nor invents a report', async () => {
  for (const component of ['AgentDraftConversation','AgentDraftWorkspace','WorkflowAssistant']) {
    assert.match(await readFile(new URL(`../src/components/${component}.tsx`,import.meta.url),'utf8'),/lib\/assistantClarification/);
  }
  const run=await readFile(new URL('../src/components/RunConsole.astro',import.meta.url),'utf8');
  assert.match(run,/data-input-defer formnovalidate/);
  assert.match(run,/clarificationDisposition: "defer"/);
  const builder=await readFile(new URL('../src/components/WorkflowBuilder.tsx',import.meta.url),'utf8');
  assert.match(builder,/onClick=\{\(\) => continueComposition\(\)\}/);
  assert.doesNotMatch(builder,/onClick=\{continueComposition\}/);
});
