# Deterministic trial evidence and result contract

Fixed-Agent trials run the same deterministic pipeline regardless of the SDK
used to author their draft. A completed read/local-rule process is not business
completeness and is not formal acceptance.

## Completion

The coordinator and trial synchronizer inspect explicit completion assertions
on the output envelope and `workflow_output` (including their `completeness`
envelopes). An explicit negative assertion or required evidence gap vetoes an
outer/default success. Individual business rows are not recursively interpreted
as execution assertions. Malformed assertions fail closed. Unresolved evidence
produces INCONCLUSIVE, while schema, authorization and execution failures retain
their original rejection paths. Finalized historical attempts are not rewritten.

## Deterministic read evidence

After the original plan/scope validator accepts a read, the coordinator binds
its returned payload to run, step, call, exact plan and payload digests. These
`ev_fixed_` references locate actual persisted evidence; a hash alone grants no
authority. Rule inputs must match the platform-owned saved read. Cross-run,
modified and self-signed inputs and unowned output references are rejected.
Existing central-rule `case_id` aliases remain valid only when present on an
owned persisted Provider envelope; arbitrary row IDs are not evidence aliases,
and a legacy case alias cannot substitute for item classification proof.

Where the Provider supplies source-semantics summaries, the existing assessor
reconstructs the detailed item classifications from the exact returned rows in
the same scope. Its public projection must equal the Provider summary. Only
then is the item-level assessment handed to the deterministic rule. SDK public
tool schemas are unchanged. Missing historical configuration remains missing;
this adapter neither performs new reads nor creates classification approval,
monetary receipts or business facts.

## Display and metric dependencies

`business_report.record_columns` is the canonical rendering declaration.
Existing schema-valid reports using `columns` are also read. The canonical
field takes precedence. Saved main tables can be projected without rewriting
reports, using declared public record fields and existing paging/grouping.
Unknown metrics are shown as unknown, never blank or zero. Contradictory legacy
completion assertions receive a visible warning, not a rewritten verdict.

Business calculations remain in the sandboxed, revision-bound rule. A metric
must depend on its actual contributor population: unrelated classification
gaps cannot block a proven subset count, but unknown potential contributors,
incomplete scope or broken source linkage still block it. Subset counts do not
prove an exhaustive invoice definition. Rule changes require a new revision;
previous trials and formal acceptance do not certify the new rule.

## Reviewed business definitions

New financial revisions may declare `execution.acceptance.businessDefinitions`
(for example `["supplier_invoice"]`). This is a requirement, never an approval.
The deployment-owned `config/business-definitions.json` is initially empty.
Missing review material blocks formal acceptance but does not prevent saving or
investigating a draft. Neither an SDK, a Skill, a candidate manifest nor a GET can
register an exhaustive definition. Source-category requirements and the full
output enum remain independent; missing carryforward coverage is not removed.

A reviewed entry binds the source, SAP system-context digest, explicit company
codes, historical applicability, exhaustive inclusion/exclusion predicates and
the content hash of a local review artifact. These are reviewed policy facts,
not a copy of observed type counts. Current configuration, a type label or RE/Y1
observations do not establish an exhaustive invoice universe. Review material
and its registry must be part of the frozen deployed source. No production
entry is manufactured by the offline synthetic tests.

The coordinator freezes that catalog and injects `business_definition_proofs`
only after resolving exact persisted read envelopes used by the rule. Candidate
values at that reserved input are rejected. Proofs bind the run, source payload,
full item keys, actual raw facts and review version. Unknown/missing origin facts,
overlapping predicates, foreign companies/systems, incomplete reads and expired
historical applicability stay unproved. The finalizer rechecks the same proofs;
candidate reference hashes or an outer success flag cannot replace ownership.

The supplier rule retains its observed RE/Y1 subset and adds a separately proven
invoice classification/count over the complete original population. The schema,
bilingual labels, metrics and status definition are revised together. Nonempty
results can be `reviewed` only when every required proof is complete; otherwise
they remain `needs_evidence`. This state is not formal PASS, executable status,
or publication permission. Amount receipts and all other evidence gates remain.

Codex and WorkBuddy independent-baseline reports receive the same frozen reviewed
predicates. The host recomputes invoice classifications and the open-invoice count
from the owned full primary population, without using candidate code/results or
issuing reads. Report validation and terminal handoff both check the definition
binding. Original rows, subsets, monetary signs/currencies and technical source
keys remain untouched. Native SDK terminal differences remain unchanged.

## Regression and activation

`tests/test_deterministic_evidence_contract.py` exercises the actual Provider
validator, deterministic coordinator, sandbox, persistence and trial synchronizer
with synthetic in-memory HTTP responses. It covers both authoring Provider labels,
unknown classification, reference ownership, negative completion, historical
immutability and display recovery. Supplier-rule fixtures test contributor-specific
dependencies without supplier/date-specific conclusions. Production saved-evidence
replays stay under ignored task directories, not in the repository fixture set.

Activate only the tested frozen source after the original admission audit and
maintenance/idle/cleanup checks. Keep SDK/CLI/worker, environment and frontend
bindings unchanged when they are unaffected. Never use live SAP or model calls
to compensate for an offline regression failure.
