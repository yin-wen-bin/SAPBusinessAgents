"""Shared deterministic result contracts, independent of SDK and business domain.

Inspect only declared result envelopes, never booleans on individual SAP rows.
Explicit incomplete evidence wins over a legacy/default success assertion.
"""
from __future__ import annotations

from typing import Any


def completion(*values: Any) -> dict[str, Any]:
    flags: dict[str, list[bool]] = {k: [] for k in
        ("source_complete", "evidence_complete", "business_complete")}
    gaps: set[str] = set()
    for value in values:
        if not isinstance(value, dict):
            continue
        containers = [value]
        workflow = value.get("workflow_output")
        if isinstance(workflow, dict):
            containers.append(workflow)
        containers += [v["completeness"] for v in list(containers)
                       if isinstance(v.get("completeness"), dict)]
        for envelope in containers:
            for key in flags:
                if key in envelope:
                    flags[key].append(envelope[key] is True)
                    if not isinstance(envelope[key], bool):
                        gaps.add("deterministic_completeness_invalid")
            for key in ("missing_evidence", "evidence_gap_codes"):
                items = envelope.get(key)
                if items is None:
                    continue
                if not isinstance(items, list):
                    gaps.add("deterministic_evidence_gap_invalid")
                    continue
                for item in items:
                    code = item.get("code") if isinstance(item, dict) else item
                    if isinstance(code, str) and code.strip():
                        gaps.add(code[:200])
                    elif item:
                        gaps.add("deterministic_required_evidence_missing")
    result = {k: all(v) if v else None for k, v in flags.items()}
    if gaps or result["source_complete"] is False:
        result["evidence_complete"] = False
    if gaps or result["evidence_complete"] is False or result["source_complete"] is False:
        result["business_complete"] = False
    return {**result, "missing_evidence": sorted(gaps)}


def record_columns(report: dict) -> list[dict]:
    """Read the canonical name or the legacy declared-column alias, not raw rows."""
    columns = report.get("record_columns") if "record_columns" in report else report.get("columns")
    return [c for c in columns if isinstance(c, dict)] if isinstance(columns, list) else []
