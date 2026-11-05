"""Bounded, value-free contracts for acceptance-only Runtime output.

No arbitrary JSON Schema or baseline values are admitted from a client. The
contract affects reporting only; it never changes tool permissions or evidence.
"""
from __future__ import annotations

import copy
import re
from collections import Counter
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

from jsonschema import Draft202012Validator
from pydantic import BaseModel, ConfigDict, Field, model_validator


class AcceptanceProjectionSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: Literal["1.0"] = "1.0"
    record_fields: list[str] = Field(min_length=1, max_length=100)
    metric_fields: list[str] = Field(default_factory=list, max_length=100)
    decimal_fields: list[str] = Field(default_factory=list, max_length=100)
    decimal_metrics: list[str] = Field(default_factory=list, max_length=100)
    required_metric_values: list[str] = Field(default_factory=list, max_length=100)
    boolean_fields: list[str] = Field(default_factory=list, max_length=100)
    integer_fields: list[str] = Field(default_factory=list, max_length=100)
    enum_values: dict[str, list[str]] = Field(default_factory=dict)
    nullable_fields: list[str] | None = None
    semantic_profile: Literal["none", "checklist_readiness"] = "none"
    required_limitation_codes: list[str] = Field(default_factory=list, max_length=100)
    required_assessments: list[Literal["inventory_fifo"]] | None = Field(
        default=None, max_length=20
    )
    source_semantics: dict[str, Any] | None = None
    business_definition_requirements: list[str] = Field(default_factory=list, max_length=20)
    business_definition_digest: str | None = Field(default=None, pattern=r"^sha256:[0-9a-f]{64}$")
    business_definition_keys: list[str] = Field(default_factory=list, max_length=20)

    @model_validator(mode="after")
    def check_fields(self) -> "AcceptanceProjectionSpec":
        if (len(set(self.business_definition_requirements)) != len(self.business_definition_requirements)
                or any(not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", v) for v in self.business_definition_requirements)
                or self.business_definition_requirements and (not self.business_definition_digest
                    or not self.business_definition_keys or not set(self.business_definition_keys) <= set(self.record_fields))):
            raise ValueError("business_definition_projection_invalid")
        from .source_semantics import definition_issues
        if definition_issues(self.source_semantics):
            raise ValueError("source_scope_definition_invalid")
        for names in (self.record_fields, self.metric_fields, self.decimal_fields,
                       self.decimal_metrics, self.boolean_fields, self.integer_fields,
                       self.required_metric_values):
            if len(names) != len(set(names)) or any(
                not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,99}", name)
                or name == "evidence_refs" for name in names
            ):
                raise ValueError("acceptance fields must be unique canonical identifiers")
        if not set(self.decimal_fields + self.boolean_fields + self.integer_fields) <= set(self.record_fields):
            raise ValueError("typed acceptance fields must be declared record fields")
        if not set(self.decimal_metrics) <= set(self.metric_fields):
            raise ValueError("decimal metrics must be declared metrics")
        if not set(self.required_metric_values) <= set(self.metric_fields):
            raise ValueError("required metric values must be declared metrics")
        if set(self.decimal_fields) & set(self.boolean_fields):
            raise ValueError("acceptance field types conflict")
        if set(self.integer_fields) & set(self.boolean_fields + self.decimal_fields):
            raise ValueError("acceptance field types conflict")
        if not set(self.enum_values) <= set(self.record_fields) or any(not values or len(values) > 100 or any(not v or len(v) > 100 for v in values) for values in self.enum_values.values()):
            raise ValueError("acceptance enums must be bounded declared record fields")
        if self.nullable_fields is not None and not set(self.nullable_fields) <= set(self.record_fields):
            raise ValueError("nullable fields must be declared record fields")
        if len(self.required_limitation_codes) != len(set(self.required_limitation_codes)) or any(
            not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,99}", name)
            for name in self.required_limitation_codes
        ):
            raise ValueError("required limitation codes must be unique canonical identifiers")
        if self.required_assessments is not None and len(self.required_assessments) != len(
            set(self.required_assessments)
        ):
            raise ValueError("required assessments must be unique supported identifiers")
        if self.semantic_profile == "checklist_readiness" and not {
            "checks_total",
            "checks_passed",
            "checks_attention",
            "checks_not_assessed",
            "checks_error",
        } <= set(self.metric_fields):
            raise ValueError("checklist_readiness requires the canonical checklist metrics")
        return self


def _object(properties: dict[str, Any]) -> dict[str, Any]:
    return {"type": "object", "additionalProperties": False,
            "properties": properties, "required": list(properties)}


def projection_schema(spec: AcceptanceProjectionSpec) -> dict[str, Any]:
    refs = {"type": "array", "items": {"type": "string"}, "minItems": 1}
    fields = {
        name: {"type": (["boolean" if name in spec.boolean_fields else "integer" if name in spec.integer_fields else "string"]
                        + (["null"] if spec.nullable_fields is None or name in spec.nullable_fields else []))}
        for name in spec.record_fields
    }
    for name, values in spec.enum_values.items():
        fields[name]["enum"] = list(values) + ([None] if "null" in fields[name]["type"] else [])
    fields["evidence_refs"] = refs
    return _object({
        "records": {"type": "array", "items": _object(fields), "maxItems": 200},
        "metrics": _object({name: {"type": ["string" if name in spec.decimal_metrics
                                               else "integer", "null"]}
                            for name in spec.metric_fields}),
        "business_status": {"type": "string"},
        "source_complete": {"type": "boolean"},
        "evidence_complete": {"type": "boolean"},
        "business_complete": {"type": "boolean"},
        "evidence_gap_codes": {"type": "array", "items": {"type": "string"}},
        "evidence_refs": refs,
    })


def output_schema(base: dict[str, Any], raw_spec: Any) -> dict[str, Any]:
    result = copy.deepcopy(base)
    if raw_spec is not None:
        spec = AcceptanceProjectionSpec.model_validate(raw_spec)
        result["properties"]["acceptance_projection"] = {
            "anyOf": [projection_schema(spec), {"type": "null"}]
        }
    # Strict structured output requires every property in required, including
    # optional nullable fields (not just nested additionalProperties=false).
    result["required"] = list(result["properties"])
    return result


def validate_projection(raw_spec: Any, value: Any, known: dict[str, Any]) -> list[dict[str, str]]:
    spec = AcceptanceProjectionSpec.model_validate(raw_spec)
    schema = projection_schema(spec)
    schema_errors = sorted(
        Draft202012Validator(schema).iter_errors(value),
        key=lambda item: (list(item.absolute_path), str(item.validator)),
    )
    if schema_errors:
        issues: list[dict[str, str]] = []
        for error in schema_errors[:50]:
            path = "/" + "/".join(str(item) for item in error.absolute_path)
            path = path or "/"
            if error.validator == "required" and isinstance(error.instance, dict):
                missing = [
                    str(item)
                    for item in error.validator_value or []
                    if item not in error.instance
                ]
                for name in missing:
                    issues.append({
                        "code": "acceptance_projection_field_missing",
                        "path": path.rstrip("/") + "/" + name,
                        "constraint": "required",
                        "message": "A required acceptance field is missing.",
                    })
                continue
            if error.validator == "additionalProperties" and isinstance(error.instance, dict):
                allowed = set((error.schema.get("properties") or {}).keys())
                for name in sorted(set(error.instance) - allowed):
                    issues.append({
                        "code": "acceptance_projection_field_unexpected",
                        "path": path.rstrip("/") + "/" + str(name),
                        "constraint": "additionalProperties",
                        "message": "An undeclared acceptance field was returned.",
                    })
                continue
            code = {
                "type": "acceptance_projection_type_invalid",
                "enum": "acceptance_projection_enum_invalid",
            }.get(str(error.validator), "acceptance_projection_schema_invalid")
            issues.append({
                "code": code,
                "path": path,
                "constraint": str(error.validator),
                "message": "The acceptance field does not satisfy its declared constraint.",
            })
        return issues or [{
            "code": "acceptance_projection_schema_invalid",
            "path": "/",
            "constraint": "schema",
            "message": "The acceptance projection does not match its schema.",
        }]
    references = list(value["evidence_refs"])
    for row in value["records"]:
        references.extend(row["evidence_refs"])
    if any(ref not in known or known[ref].get("source_type") not in {"sap_live", "sap_skill"}
           for ref in references):
        return [{"code": "acceptance_projection_evidence_reference_rejected"}]
    for rows, names in ((value["records"], spec.decimal_fields),
                        ([value["metrics"]], spec.decimal_metrics)):
        for row in rows:
            for name in names:
                if row[name] is None:
                    continue
                try:
                    if not Decimal(row[name]).is_finite():
                        raise InvalidOperation
                except InvalidOperation:
                    return [{"code": "acceptance_projection_decimal_invalid"}]
    if value["source_complete"] and any(known[ref].get("source_complete") is not True
                                        for ref in references):
        return [{"code": "acceptance_projection_source_completeness_overstated"}]
    required_limitations = set(spec.required_limitation_codes)
    projected_codes = set(value["evidence_gap_codes"])
    if not required_limitations <= projected_codes:
        return [{"code": "acceptance_projection_required_limitation_missing"}]
    # Nullable transport values permit an honest incomplete report, never a
    # claimed complete result contrary to the declared non-null metric types.
    # Do not repair null to zero or guess the business classification.
    if value["business_complete"]:
        unknown = [name for name in spec.required_metric_values if value["metrics"][name] is None]
        if unknown:
            return [{"code": "acceptance_projection_complete_metric_unknown",
                "path": "/metrics/" + name, "constraint": "completeness",
                "message": "A complete business result requires this declared non-null metric. Establish it from verified evidence or report the result incomplete; never replace unknown with zero."}
                for name in unknown]
    if spec.semantic_profile == "checklist_readiness":
        metrics = value["metrics"]
        metric_names = (
            "checks_total",
            "checks_passed",
            "checks_attention",
            "checks_not_assessed",
            "checks_error",
        )
        if any(not isinstance(metrics[name], int) or isinstance(metrics[name], bool)
               or metrics[name] < 0 for name in metric_names):
            return [{"code": "acceptance_projection_checklist_metrics_invalid"}]
        if metrics["checks_total"] != sum(metrics[name] for name in metric_names[1:]):
            return [{"code": "acceptance_projection_checklist_metrics_inconsistent"}]
        incomplete = metrics["checks_not_assessed"] > 0 or metrics["checks_error"] > 0
        if incomplete and (
            value["business_status"] != "inconclusive"
            or value["business_complete"] is not False
            or value["evidence_complete"] is not False
        ):
            return [{"code": "acceptance_projection_checklist_root_inconsistent"}]
        if (
            not (projected_codes - required_limitations)
            and all(known[ref].get("source_complete") is True for ref in references)
            and value["source_complete"] is not True
        ):
            return [{"code": "acceptance_projection_source_completeness_understated"}]
        for record in value["records"]:
            if record.get("business_status") != value["business_status"]:
                return [{"code": "acceptance_projection_record_status_inconsistent"}]
            if "source_complete" in record and record["source_complete"] != value["source_complete"]:
                return [{"code": "acceptance_projection_record_source_completeness_inconsistent"}]
            if incomplete and (
                record.get("checklist_complete") is not False
                or record.get("evidence_complete") is not False
            ):
                return [{"code": "acceptance_projection_record_checklist_inconsistent"}]
    return []


def visible_projection_issues(raw_spec: Any, value: dict[str, Any], report: dict[str, Any], *, source_null_cells=()) -> list[dict[str, str]]:
    """Compare exact canonical cells in both languages, never infer from prose.

The acceptance report includes canonical identifiers as column keys/metric IDs.
Localized labels remain user friendly; unknown values use an explicit null.
"""
    spec = AcceptanceProjectionSpec.model_validate(raw_spec)
    blocks = report.get("blocks") or []
    def cell(item: Any, locale: str) -> str:
        return str(item.get(locale, "") if isinstance(item, dict) else item).strip()
    def normalized(value: Any, decimal: bool = False) -> str:
        if value is None:
            return "null"
        if isinstance(value, bool):
            return str(value).lower()
        if decimal:
            try:
                return str(Decimal(str(value)).normalize())
            except InvalidOperation:
                pass
        return str(value).strip()
    for locale in ("zh", "en"):
        actual = []
        positions = []
        for block_index, block in enumerate(blocks):
            keys = [col.get("key") for col in block.get("columns") or []]
            if not set(spec.record_fields) <= set(keys):
                continue
            for row_index, row in enumerate(block.get("rows") or []):
                cells = dict(zip(keys, row.get("values") or []))
                actual.append(tuple('null' if (block_index,row_index,name) in source_null_cells
                                    and cell(cells[name],locale)=='' else
                                    normalized(cell(cells[name], locale), name in spec.decimal_fields)
                                    for name in spec.record_fields))
                positions.append((block_index, row_index, keys, cells))
        expected = [tuple(normalized(row[name], name in spec.decimal_fields)
                          for name in spec.record_fields) for row in value["records"]]
        if sorted(actual) != sorted(expected):
            # Match unchanged records first; row order is not a business key.
            # Diagnose only an unambiguous closest remaining record, without
            # returning customer cell values. This is feedback, never coercion.
            remaining = Counter(expected)
            unmatched = []
            for index, record in enumerate(actual):
                if remaining[record]:
                    remaining[record] -= 1
                else:
                    unmatched.append(index)
            candidates = {record for record, count in remaining.items() if count}
            issues = []
            for index in unmatched:
                if not candidates:
                    break
                scores = {record: sum(a == b for a, b in zip(actual[index], record)) for record in candidates}
                best = max(scores.values())
                matches = [record for record, score in scores.items() if score == best]
                if len(matches) != 1:
                    continue
                record = matches[0]
                expected_index = expected.index(record)
                block_index, row_index, keys, cells = positions[index]
                for field_index, name in enumerate(spec.record_fields):
                    if actual[index][field_index] == record[field_index]:
                        continue
                    canonical = value['records'][expected_index][name]
                    raw = cells[name].get(locale, '') if isinstance(cells[name], dict) else cells[name]
                    null = canonical is None
                    issues.append({'code': 'acceptance_projection_visible_records_mismatch',
                        'field': name, 'locale': locale,
                        'path': f'/report/blocks/{block_index}/rows/{row_index}/values/{keys.index(name)}/{locale}',
                        'projection_path': f'/acceptance_projection/records/{expected_index}/{name}',
                        'constraint': 'canonical_null_required' if null else 'canonical_value_mismatch',
                        'expected_type': 'null' if null else type(canonical).__name__,
                        'actual_type': type(raw).__name__,
                        'actual_kind': 'blank_string' if raw == '' else 'noncanonical_value',
                        'repair_action': ('Render the literal string null in both locale cells for the explicit projection null. '
                            'An empty string, zero or translated unknown is not null. ' if null else
                            'Render exactly the canonical value at projection_path in both locale cells. ')
                            + 'Do not modify the projection, source rows, scope or evidence to make the display agree.'})
                    if len(issues) >= 20:
                        return issues
            return issues or [{'code': 'acceptance_projection_visible_records_mismatch',
                'path': '/report/blocks', 'constraint': 'canonical_record_set_mismatch',
                'visible_record_count': len(actual), 'projection_record_count': len(expected),
                'repair_action': 'Render every canonical record exactly once with all declared field keys and canonical values. '
                    'Keep unknown null distinct from an empty string. Do not add, remove or alter business records or evidence.'}]
        metrics = {item.get("id"): cell(item.get("value"), locale)
                   for block in blocks for item in block.get("metrics") or []}
        expected_metrics = {**value["metrics"], **{name: value[name] for name in (
            "business_status", "source_complete", "evidence_complete", "business_complete")}}
        metric_issues = []
        for name, expected_value in expected_metrics.items():
            if name not in metrics or normalized(metrics[name], name in spec.decimal_metrics) != normalized(expected_value, name in spec.decimal_metrics):
                metric_issues.append({"code": "acceptance_projection_visible_metrics_mismatch",
                    "field": name, "locale": locale, "path": "/report/blocks",
                    "constraint": "missing_metric" if name not in metrics else "canonical_value_mismatch",
                    "repair_action": "Render a metrics item with this exact id and the evidence-validated "
                        "projection value in both value.zh and value.en. Keep raw status identifiers; "
                        "use lowercase true/false, literal null or exact numeric strings. Do not change "
                        "the projection, business scope or evidence to make presentation agree."})
        if metric_issues:
            return metric_issues
        for gap_index,gap in enumerate(value["evidence_gap_codes"]):
            if not any(cell(entry.get("value"), locale) == gap
                       for block in blocks for entry in block.get("entries") or []):
                return [{"code": "acceptance_projection_visible_gap_missing", "path":"/report/blocks",
                    "projection_path":f"/acceptance_projection/evidence_gap_codes/{gap_index}",
                    "locale":locale,"constraint":"missing_gap_entry",
                    "repair_action":"Render this exact projection gap code as a key_value entry value in both locales. "
                        "A translated bullet or prose does not satisfy the canonical gap entry. "
                        "Keep all limitations, source rows, scope and evidence unchanged."}]
    return []
