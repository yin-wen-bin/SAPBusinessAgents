"""Bind actual deterministic SAP reads to their run and local rule inputs.

No reads, credentials, approval or SDK calls. Classification uses the existing
assessor in the caller's frozen scope; unavailable historical proof stays absent.
Public SDK responses and source-semantics summaries are not changed.
"""
from __future__ import annotations

import copy
from typing import Any

from .source_semantics import assess, catalog, digest, public_assessment, steps

VERSION = "sapba.deterministic-evidence/1"
RESERVED = {"evidence_ref", "evidence_refs", "evidence_binding"}


def bind_read(output: dict, *, run_id: str, step_id: str, call_id: str, plan: dict) -> dict:
    if not all(isinstance(v, str) and v for v in (run_id, step_id, call_id)):
        raise ValueError("deterministic_evidence_owner_missing")
    if RESERVED.intersection(output):
        raise ValueError("deterministic_evidence_reserved_field")
    result = copy.deepcopy(output)
    summaries = result.get("source_semantics")
    if summaries:
        # Reconstruct the private, complete assessment only from this call's
        # exact original rows. Never upgrade a summary using model-supplied proof.
        frozen = catalog()
        detailed = []
        for index, step in enumerate(steps(plan), start=1):
            actual = (result.get("step_results") or {}).get(str(step.get("step_id") or f"step_{index}"))
            if not isinstance(actual, dict) and len(steps(plan)) == 1:
                actual = result.get("data")
            if not isinstance(actual, dict) or not isinstance(actual.get("results"), list):
                raise ValueError("deterministic_classification_rows_unavailable")
            value = assess(step, actual["results"], frozen,
                           source_complete=actual.get("source_complete") is True)
            if value is not None:
                detailed.append(value)
        if [public_assessment(v) for v in detailed] != summaries:
            raise ValueError("deterministic_classification_binding_mismatch")
        result["source_semantics"] = detailed
    binding = {"version": VERSION, "run_id": run_id, "step_id": step_id,
               "call_id": call_id, "plan_digest": digest(plan), "source_plan": copy.deepcopy(plan),
               "payload_digest": digest(result)}
    ref = "ev_fixed_" + digest(binding).split(":", 1)[1]
    return {**result, "evidence_binding": binding, "evidence_ref": ref, "evidence_refs": [ref]}


def verify(value: dict, *, run_id: str) -> None:
    binding = value.get("evidence_binding")
    if (not isinstance(binding, dict) or binding.get("version") != VERSION
            or binding.get("run_id") != run_id or not binding.get("call_id") or not binding.get("step_id")
            or binding.get("payload_digest") != digest({k:v for k,v in value.items() if k not in RESERVED})):
        raise ValueError("deterministic_evidence_binding_mismatch")
    if "source_plan" in binding and digest(binding["source_plan"]) != binding.get("plan_digest"):
        raise ValueError("deterministic_evidence_plan_mismatch")
    ref = "ev_fixed_" + digest(binding).split(":", 1)[1]
    if value.get("evidence_ref") != ref or value.get("evidence_refs") != [ref]:
        raise ValueError("deterministic_evidence_reference_mismatch")


def owned_reads(evidence: list[dict], *, run_id: str) -> dict[str, dict]:
    """Resolve only platform-persisted read envelopes, not self-signed inputs."""
    owned = {}
    for item in evidence:
        payload = item.get("payload") or {}
        if isinstance(payload, dict) and "evidence_binding" in payload:
            verify(payload, run_id=run_id)
            binding = payload["evidence_binding"]
            if (binding["call_id"] != item.get("call_id") or binding["step_id"] != item.get("step_id")
                    or item.get("source") != "sap_read"):
                raise ValueError("deterministic_evidence_owner_mismatch")
            owned[payload["evidence_ref"]] = payload
    return owned


def verify_inputs(value: Any, *, run_id: str, owned: dict[str, dict]) -> None:
    if isinstance(value, dict):
        if "evidence_binding" in value:
            verify(value, run_id=run_id)
            if owned.get(value["evidence_ref"]) != value:
                raise ValueError("deterministic_evidence_unowned")
            return
        if value.get("source_semantics"):
            raise ValueError("deterministic_classification_unowned")
        for child in value.values():
            verify_inputs(child, run_id=run_id, owned=owned)
    elif isinstance(value, list):
        for child in value:
            verify_inputs(child, run_id=run_id, owned=owned)


def legacy_case_refs(owned: dict[str, dict]) -> set[str]:
    """Existing central rules cite Provider case IDs, not the new read IDs.

    Accept only case IDs on the verified, persisted transport envelope. Do not
    harvest identifiers from business rows, rule outputs or candidate inputs.
    These aliases cannot serve as per-item classification proof.
    """
    return {payload["case_id"] for payload in owned.values()
            if isinstance(payload.get("case_id"), str) and payload["case_id"]}


def verify_references(value: Any, owned: set[str], *, case_refs: set[str] | None = None,
                      definition_refs: set[str] | None = None) -> None:
    if isinstance(value, dict):
        for key, child in value.items():
            if key in {"evidence_refs", "classification_evidence_refs", "invoice_definition_evidence_refs"}:
                allowed = ((definition_refs or set()) if key == "invoice_definition_evidence_refs" else
                           owned | (case_refs or set()) if key == "evidence_refs" else owned)
                if not isinstance(child, list) or any(not isinstance(ref, str) or ref not in allowed for ref in child):
                    raise ValueError("deterministic_result_reference_unowned")
            else:
                verify_references(child, owned, case_refs=case_refs, definition_refs=definition_refs)
    elif isinstance(value, list):
        for child in value:
            verify_references(child, owned, case_refs=case_refs, definition_refs=definition_refs)
