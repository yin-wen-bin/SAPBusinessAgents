# Shared query and acceptance source semantics

Codex and WorkBuddy use the same platform checks for source scope, true row grain,
economic category and comparable coverage. SDK request parameters, permissions, native
terminal protocols and task budgets remain unchanged. These are new business checks,
not new SDK authentication or model-compatibility probes.

## Responsibilities and binding

- `config/sap-source-semantics.json` declares reviewed source roles, full keys,
  amount/currency pairs, coverage and classification attributes. API explanations live
  under `data/api_skills/`; tenant values are not hardcoded in either place.
- `source_semantics.py` implements generic checks, lossless classification, historical
  state and ledger/category/currency-separated summaries. No model or SAP calls occur there.
- Each Broker session freezes the complete catalog and implementation hash. A changed
  binding blocks reads and late reports. The Provider holds the same immutable catalog.
- The shared Provider validates actual metadata first, then source projection. Identifier
  lookups do not claim item grain. Material detail requires the true key and category
  dimensions. Explicit ledger summaries need confirmed scope; no implicit 0L default.
- Source completeness, business completeness and comparison applicability are distinct.
  Original rows are never corrected, discarded, silently deduplicated or re-signed.

## New financial acceptance contracts

For a new or behavior-changing financial Agent, add the reviewed definition under
`execution.acceptance.sourceSemantics` (Agent schemaVersion does not change):

```json
{
  "version": "1.0",
  "view": "account_items",
  "ledgerScope": null,
  "categories": ["posted_normal", "posted_special", "noted_item"],
  "configurationTime": "posting_date"
}
```

Views are `account_items`, `ledger_lines` or `ledger_account_summary`. This field is a
business requirement, not read authorization. A ledger restriction must also satisfy the
original frozen input scope and provider metadata. `current` configuration applicability
must not be used to claim a historical posting-date conclusion.

`categories` declares required business coverage, not the set of possible output enum
values. The formal-acceptance readiness check compares the declared material sources'
reviewed view and coverage before Runtime preparation or baseline dispatch. For example,
an account-item source without balance-carryforward coverage cannot meet a contract
requiring that category. Identifier-only lookups do not claim material item coverage.
The check reports the missing categories; it never deletes requirements, adds a source,
changes a saved revision or starts a model to repair the definition.

Declare `record_kind` as a schema-typed fact with the reviewed enum. Keep source rows
represented at the declared grain; projection validation rejects dropped rows and category
relabeling. Multi-ledger scalar decimal totals are rejected; keep ledger-separated measures.
Multiple source views or overlapping scopes need a reviewed mapping: the platform does
not invent one or accept "take the last result". Unknown classifications/configuration
time, missing keys, conflicting records and unproved coverage remain explicit blockers.

For a full confirmed scope plus supplementary reads of that **same registered source**,
the shared Broker can produce an owned population receipt. The primary must match the
existing confirmed-scope parser, not simply be the latest or largest response. Every
supplement must preserve the primary predicates, be complete, use the same technical
key, contain only primary keys and agree on all shared raw facts and classification.
Limits, duplicate/missing keys, cross-source joins and conflicts remain blocked. The
receipt binds the original evidence hashes, plans, question, assessments and full key
set. It does not union/deduplicate rows or authorize reads. Validation and final handoff
recompute it; changed evidence requires a new report validation. Historical readers use
only the matching server-owned accepted envelope, without rewriting original calls.

## Canonical null display and repair feedback

Projection null is distinct from a blank string, zero, missing field or translated
"unknown". Legacy unbound acceptance tables must display the literal `null` in both
locales. A v2 source-bound cell retains its exact source display. The host recognizes
an empty display as null **only** when its owned full-key binding proves a source null
or the registered source's absent clearing date; other blank strings get no exception.
The typed projection is never changed. This reconciles value verification and visible
projection checks without dropping either check or repairing model input.

Record mismatch feedback identifies the locale, report cell, projection field and
expected type, without reflecting customer row values. Gap codes must remain explicit
canonical key-value entries in both locales; prose alone is insufficient. Missing-gap
feedback points to the exact projection entry. Shared instructions and error feedback
give the same rendering requirements to Codex and WorkBuddy. Neither an accepted shape
nor a corrected display is a business PASS or permission to ignore missing coverage.

Existing stored manifests, trials, Campaign reports and PASS are not migrated or rewritten.
An old financial draft without this reviewed definition must be revised and trialled before
a new formal acceptance can start. Merely adding a definition does not establish business
correctness. No source is automatically substituted and no Campaign is automatically retried.

## Evidence, independence and regression

Native transport remains Provider-specific; source validation, report feedback and semantic
comparison are shared. An independent baseline retains its empty candidate-free workspace,
independent reads, anchors, readonly audit and full report checks. A different source's
coverage/grain is BLOCKED, not MATCH, even when its numbers happen to agree. Genuine
same-definition business differences remain MISMATCH/FAIL.

Offline regressions use immutable saved evidence and synthetic source/Runtime adapters.
Synthetic verdicts live only in isolated test databases, never the production qualification
ledger. Real supplier/document identifiers appear only in ignored replay inputs, not generic
code or catalog rules. Never rerun live SAP or models to compensate for a binding difference.

## Deployment

Freeze the tested source/catalog together. Include whole responsibility files and the catalog
in dependency manifests; do not change the digest algorithm or use AST exemptions. Audit
SDK integration, model protocol and business-evaluation applicability separately. Preserve
original PASS even when a current business dependency is different. A missing valid SDK
certificate blocks rollout; offline tests cannot become a new real business PASS.

After tests, require the existing deployment lock, maintenance barrier, idle writers and
confirmed process cleanup. Verify only health/version/configuration GETs. Rollback retains
history and does not downgrade records; do not start acceptance, SAP reads or model probes.

## Document-bound ADT classification

The reviewed operational-account-item adapter uses the existing approved
`sap-adt-table-export` capability and its internally selected default connection.
The host checks the same SAP target/client and TLS policy without exposing or
copying connection values. No new SAP credentials or caller-selected destinations
are accepted. OData catalog, live schema, validation and complete owned evidence
are required before these bounded supplementary reads.

Live DDIC confirms T074U KOART/UMSKZ and MERKP (noted item without balance
update), plus the BKPF full document key and BUDAT/BSTAT. Current T074U is
current-only evidence. Historical classification uses the exact posted document
key and posting date, with the live BSTAT domain confirming blank as normal
document and S as noted items. Other statuses, missing/duplicate keys, incomplete
pages, metadata or client mismatches remain unproved. No validity dates are
invented and no supplier, company, fiscal year or special-GL values are hardcoded.

Raw ADT rows stay in the existing encrypted restricted-artifact store. The
Broker recomputes record-bound proofs from owned immutable evidence at money
calculation, report validation and handoff. Proofs cannot apply to another item,
source or posting date. Reassessment receipts are append-only; original reads,
reports and historical PASS records remain unchanged.

## Supplier invoice scope

For the registered operational account-item source only, a confirmed Supplier identifier and a supplier-invoice question explain an existing FinancialAccountType=K predicate (vendor subledger). This reviewed role mapping preserves the original supplier/date/account scope; it does not create a predicate or admit posting-key, company, fiscal-year, ledger or current-clearing restrictions. Unrelated supplier-dimension queries and other sources retain exact-filter matching.

The live KOART domain review confirms K = Suppliers. Questions without supplier-invoice terms, or an explicit request to retain all account types, do not acquire this role explanation; no general exception for additional filters exists.


完整财务来源跨越多个分组时，sap_money_aggregate 的 row_sets 提供仅含数量与来源主键集合摘要的完整集合证明。报告表使用 calculation/count 型 row_set_binding；不新增跨币种金额。已重算并验证的配置证明引用只作为 configuration 支持证据，不能替代完整业务范围。原生 MCP 与批准的 shell bridge 均从平台持久化的规范报告及配套证明完成收尾，不信任命令输出中的通过标记。
