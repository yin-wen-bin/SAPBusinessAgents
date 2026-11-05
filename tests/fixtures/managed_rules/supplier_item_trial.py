"""Deterministic supplier-item review over supplied Provider evidence only.

Local arithmetic is explicitly unverified. No synthetic classification proof,
calculation reference, supplier item, amount, or currency is created here.
"""

import calendar
import datetime
import decimal
import re


KEYS = ("CompanyCode", "FiscalYear", "AccountingDocument", "AccountingDocumentItem")
CANONICAL_KEYS = ("company_code", "fiscal_year", "accounting_document", "accounting_document_item")
OBSERVED_INVOICE_TYPES = ("RE", "Y1")
LIMITATIONS = {
    "source_completeness_not_overstated": {
        "zh": "源完整、证据完整与业务完整分别判断；历史回放不证明本轮结果。",
        "en": "Source, evidence and business completeness are independent; historical replay does not prove this run.",
    },
    "invoice_types_not_exhaustive": {
        "zh": "RE/Y1仅为来源示例观察到的类型；其未清项目数不代表所有发票的未清数量。",
        "en": "RE/Y1 are types observed in the source example; their open-item count is not an exhaustive invoice count.",
    },
    "platform_calculation_proof_required": {
        "zh": "本地算术小计仅解释参与项目；最终净额需要本轮平台金额凭据，缺失时为未知。",
        "en": "Local arithmetic explains contributing items only; a final net requires this run's platform monetary proof and is unknown without it.",
    },
    "separate_amount_currency_bases": {
        "zh": "按公司代码和币种分别列示交易币与公司代码币，不跨公司或币种合计，不重复翻转SAP符号。",
        "en": "Keep transaction and company-code amounts separate by company and currency; never total across companies or currencies or re-sign SAP amounts.",
    },
    "no_payment_or_bank_settlement_conclusion": {
        "zh": "本核查严格只读，不执行付款、清账或过账，也不推断银行扣款或供应商收款。",
        "en": "This review is strictly read-only; it neither pays, clears nor posts, and does not infer bank debit or supplier receipt.",
    },
}

GAP_LABELS = {
    "source_row_invalid": ("来源包含无法解析的项目行。", "The source contains an invalid item row."),
    "source_rows_unavailable": ("来源未返回可读取的完整项目集合。", "The source did not return a readable item collection."),
    "source_row_count_mismatch": ("来源声明数量与实际项目集合不一致。", "The declared source count differs from the returned item collection."),
    "source_incomplete": ("至少一个读取范围不完整或尚有分页、截断及读取失败。", "At least one read is incomplete, paged, truncated or failed."),
    "input_scope_invalid": ("供应商或截止日期缺失或无效，或选填公司代码类型无效。", "The supplier or cutoff date is missing or invalid, or the optional company code has an invalid type."),
    "source_evidence_reference_missing": ("缺少本轮来源证据引用，无法完成追溯。", "Current-run source evidence references are missing."),
    "business_key_missing": ("存在缺少公司代码、年度、凭证或项目键的原始行。", "An original row lacks a company, year, document or item key."),
    "supplier_item_key_conflict": ("同一项目键对应不同事实，已保留各版本并暂停该项目结论。", "Conflicting facts share one item key; all variants are retained and that item's conclusion is withheld."),
    "supplier_item_scope_unproven": ("返回项目的供应商、账户类型、过账日期或已选公司代码范围尚未核实。", "A returned item's supplier, account type, posting date or selected company scope is unproven."),
    "classification_field_missing": ("缺少特别总账分类所需的源字段。", "A source field needed for special G/L classification is missing."),
    "historical_classification_proof_missing": ("缺少与原始项目对应的逐项历史分类证明，不能区分已过账特别总账与备注项目。", "Item-level historical proof is missing; posted special G/L and noted items cannot be distinguished."),
    "posting_or_cutoff_invalid": ("项目过账日期或截止日期无效，无法重建历史状态。", "An invalid posting or cutoff date prevents historical reconstruction."),
    "reversal_evidence_missing": ("冲销或清账重置相关字段缺失或含义不明。", "Reversal or clearing-reset fields are missing or ambiguous."),
    "reversal_history_required": ("存在冲销或清账重置线索，需要历史事件证明截止日状态。", "Reversal or reset indicators require historical event evidence for the key-date state."),
    "clearing_evidence_missing": ("清账日期、凭证或年度字段缺失，当前未清标识不能代替。", "Clearing date, document or year is missing; current open-item flags cannot replace it."),
    "clearing_evidence_conflict": ("清账日期、凭证、年度或当前状态互相矛盾，无法确认截止日状态。", "Conflicting clearing dates, documents, years or current state prevent a key-date conclusion."),
    "open_item_management_evidence_missing": ("缺少明确的未清项目管理标识。", "The open-item management indicator is missing or ambiguous."),
    "document_type_missing": ("缺少凭证类型，发票范围判断未知。", "The document type is missing, so invoice-scope assessment is unknown."),
    "amount_currency_pair_invalid": ("金额或其对应币种缺失或无效，保留未知金额。", "An amount or its paired currency is missing or invalid; the amount remains unknown."),
    "invoice_supplement_not_linked": ("发票补充行未能与原始完整范围的项目键和业务事实一致关联。", "An invoice supplement does not reconcile to an original item key and its facts."),
    "invoice_supplement_coverage_gap": ("发票补充与原始范围内已观察类型的项目集合不一致。", "The supplement does not cover the same observed-type item set as the original scope."),
    "invoice_definition_requires_review": ("尚需业务负责人确认完整发票定义；已观察类型数量不能回答全部发票问题。", "The business owner must confirm the exhaustive invoice definition; observed-type counts do not answer an all-invoice question."),
    "platform_calculation_proof_missing": ("尚未接入本轮平台金额凭据；本地带符号小计可追溯，但最终净额未知。", "This run's platform monetary proof is not connected; local signed subtotals are traceable but final nets remain unknown."),
}


def _day(value):
    if not isinstance(value, str):
        return None
    match = re.fullmatch(r"/Date\((-?\d{1,16})(?:[+-]\d{4})?\)/", value)
    if match:
        ordinal = datetime.date(1970, 1, 1).toordinal() + int(match[1]) // 86400000
        if 1 <= ordinal <= datetime.date.max.toordinal():
            return datetime.date.fromordinal(ordinal).isoformat()
        return None
    match = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})(?:T00:00:00(?:\.0+)?Z?)?", value)
    if not match:
        return None
    year, month, day = (int(part) for part in match.groups())
    if not (1 <= year <= 9999 and 1 <= month <= 12):
        return None
    if not 1 <= day <= calendar.monthrange(year, month)[1]:
        return None
    return value[:10]


def _blank(value):
    return value is None or (isinstance(value, str) and not value.strip())


def _flag(value):
    if value is True or value in ("X", "true", "True"):
        return True
    if value is False or value in ("", "false", "False"):
        return False
    return None


def _text(value):
    return value if isinstance(value, str) else None


def _amount(value):
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return None
    text = str(value)
    if not re.fullmatch(r"-?\d{1,40}(?:\.\d{1,18})?", text):
        return None
    return format(decimal.Decimal(text), "f")


def _refs(payload):
    if not isinstance(payload, dict):
        return []
    values = [payload.get("evidence_ref")]
    values += payload.get("evidence_refs", []) if isinstance(payload.get("evidence_refs"), list) else []
    return sorted({value for value in values if isinstance(value, str) and value.strip()})


def _source(payload):
    """Read only Provider row containers, never recursive diagnostic ok flags."""
    if not isinstance(payload, dict):
        return [], False, [], [], []
    rows, problems, assessments, refs = [], [], [], []
    complete = payload.get("ok") is True and payload.get("source_complete") is True
    queue = [payload]
    while queue:
        node = queue.pop(0)
        refs += _refs(node)
        semantics = node.get("source_semantics")
        if isinstance(semantics, list):
            assessments += [item for item in semantics if isinstance(item, dict)]
        elif isinstance(semantics, dict):
            assessments.append(semantics)
        if any(node.get(name) is True for name in ("source_truncated", "truncated", "rows_redacted", "has_more", "bounded")):
            complete = False
        if node.get("restricted_artifact_ref") or node.get("ok") is False:
            complete = False
        if node.get("source_complete") is False or node.get("paging_complete") is False:
            complete = False
        if any(node.get(name) for name in ("__next", "@odata.nextLink", "odata.nextLink", "next_link")):
            complete = False
        container = None
        for name in ("results", "value", "rows"):
            if isinstance(node.get(name), list):
                container = node[name]
                break
        if container is not None:
            if any(not isinstance(row, dict) for row in container):
                problems.append("source_row_invalid")
                complete = False
            rows += [row for row in container if isinstance(row, dict)]
        else:
            children = [node[name] for name in ("data", "d") if isinstance(node.get(name), dict)]
            if isinstance(node.get("step_results"), dict):
                children += [item for item in node["step_results"].values() if isinstance(item, dict)]
            if not children:
                problems.append("source_rows_unavailable")
                complete = False
            queue += children
    row_count = payload.get("row_count")
    if isinstance(row_count, int) and row_count != len(rows):
        problems.append("source_row_count_mismatch")
        complete = False
    return rows, complete, sorted(set(refs)), assessments, problems


def _kind(row, assessments, refs):
    if "SpecialGLCode" not in row:
        return "unknown", [], "classification_field_missing"
    # Consume only the actual Provider source-semantics assessment shape. Counts
    # or current T074U flags do not substitute for an item-level historical proof.
    key = [row.get(name) for name in KEYS]
    matches = []
    for assessment in assessments:
        if (assessment.get("version") != "sapba.source-semantics/1"
                or assessment.get("source_id") != "operational-account-items"
                or assessment.get("view") != "account_items"
                or assessment.get("technical_key") != list(KEYS)
                or not assessment.get("catalog_digest")
                or assessment.get("source_complete") is not True
                or assessment.get("business_complete") is not True
                or assessment.get("issues") or not refs):
            continue
        for item in assessment.get("records") or []:
            if isinstance(item, dict) and item.get("source_key") == key:
                matches.append(item.get("record_kind"))
    if len(matches) == 1 and matches[0] in ("posted_normal", "posted_special", "noted_item", "balance_carryforward"):
        if matches[0] != "posted_normal" or _blank(row["SpecialGLCode"]):
            return matches[0], refs, None
    if _blank(row["SpecialGLCode"]):
        return "posted_normal", refs, None
    return "unknown", [], "historical_classification_proof_missing"


def _invoice_definition(records, original_refs, proofs):
    """Consume only the host-injected proof for the full original population.

    The host verifies registry/review material, tenant, period, source and owned
    raw rows before sandbox entry and again at finalization. Observed RE/Y1
    membership is deliberately a separate, unchanged subset assessment.
    """
    candidates = [p for p in proofs if isinstance(p, dict)
        and p.get("version") == "sapba.business-definition-proof/1"
        and p.get("requirement") == "supplier_invoice" and p.get("source_ref") in original_refs
        and p.get("source_id") == "operational-account-items" and p.get("technical_key") == list(KEYS)
        and p.get("verified") is True and not p.get("evidence_gap_codes")
        and isinstance(p.get("evidence_ref"), str) and p["evidence_ref"].startswith("ev_definition_")]
    known = len(candidates) == 1
    proof = candidates[0] if known else {}
    items = proof.get("records") or []
    keys = [tuple(item.get("source_key") or []) for item in items if isinstance(item, dict)]
    expected = {tuple(record[k] for k in CANONICAL_KEYS) for record in records}
    known = known and len(keys) == len(items) and len(set(keys)) == len(keys) and set(keys) == expected
    for record in records:
        key = tuple(record[k] for k in CANONICAL_KEYS)
        matches = [item for item in items if tuple(item.get("source_key") or []) == key] if known else []
        value = matches[0].get("classification") if len(matches) == 1 else None
        record["invoice_scope_status"] = {"included": "invoice", "excluded": "not_invoice"}.get(value, "unknown")
        record["invoice_definition_evidence_refs"] = [proof["evidence_ref"]] if known and value in ("included", "excluded") else []
        if record["invoice_scope_status"] == "unknown":
            known = False
    return known


def _historical(row, cutoff, posting):
    if not cutoff or not posting or posting > cutoff:
        return "unknown", "posting_or_cutoff_invalid"
    for name in ("IsReversal", "IsReversed", "ClearingIsReversed"):
        if name not in row or _flag(row[name]) is None:
            return "unknown", "reversal_evidence_missing"
        if _flag(row[name]) is True:
            return "unknown", "reversal_history_required"
    if (not _blank(row.get("ReverseDocument")) or
            (not _blank(row.get("ReverseDocumentFiscalYear"))
             and str(row["ReverseDocumentFiscalYear"]) not in ("0", "0000"))):
        return "unknown", "reversal_history_required"
    fields = ("ClearingDate", "ClearingAccountingDocument", "ClearingDocFiscalYear")
    if not all(name in row for name in fields):
        return "unknown", "clearing_evidence_missing"
    clearing = _day(row["ClearingDate"])
    document, year = row[fields[1]], row[fields[2]]
    if clearing:
        if (clearing < posting or _blank(document) or _blank(year)
                or str(year) in ("0", "0000") or _flag(row.get("IsCleared")) is False):
            return "unknown", "clearing_evidence_conflict"
        return ("cleared_at_cutoff" if clearing <= cutoff else "open_at_cutoff"), None
    if (not _blank(row["ClearingDate"]) or not _blank(document)
            or (not _blank(year) and str(year) not in ("0", "0000"))
            or _flag(row.get("IsCleared")) is True):
        return "unknown", "clearing_evidence_conflict"
    return "open_at_cutoff", None


def _key(row):
    values = tuple(row.get(name) for name in KEYS)
    return values if all(isinstance(value, str) and value.strip() for value in values) else None


def _canonical(row, variants, source_refs, assessments, supplier, cutoff, company_code):
    record = dict(zip(CANONICAL_KEYS, _key(row)))
    conflict = len(variants) > 1
    # Retain keys but never select a winning amount or business fact on conflict.
    actual = {} if conflict else row
    gaps = ["supplier_item_key_conflict"] if conflict else []
    mapping = {
        "supplier": "Supplier", "document_type": "AccountingDocumentType",
        "document_type_name": "AccountingDocumentTypeName", "special_gl_code": "SpecialGLCode",
        "debit_credit_code": "DebitCreditCode", "clearing_accounting_document": "ClearingAccountingDocument",
        "clearing_fiscal_year": "ClearingDocFiscalYear", "transaction_currency": "TransactionCurrency",
        "company_code_currency": "CompanyCodeCurrency",
    }
    record.update({target: _text(actual.get(source)) for target, source in mapping.items()})
    record.update({target: _day(actual.get(source)) for target, source in {
        "posting_date": "PostingDate", "document_date": "DocumentDate", "clearing_date": "ClearingDate"}.items()})
    record["transaction_amount"] = _amount(actual.get("AmountInTransactionCurrency"))
    record["company_code_amount"] = _amount(actual.get("AmountInCompanyCodeCurrency"))
    record["is_open_item_managed"] = _flag(actual.get("IsOpenItemManaged"))
    record["scope_assessment"] = "in_scope"
    if (not supplier or actual.get("Supplier") != supplier or actual.get("FinancialAccountType") != "K"
            or (company_code is not None and actual.get("CompanyCode") != company_code)
            or not record["posting_date"] or not cutoff or record["posting_date"] > cutoff):
        record["scope_assessment"] = "unknown"
        gaps.append("supplier_item_scope_unproven")
    kind, classification_refs, kind_gap = _kind(actual, assessments, source_refs)
    record["record_kind"] = kind
    record["classification_evidence_refs"] = classification_refs
    if kind_gap:
        gaps.append(kind_gap)
    historical, historical_gap = _historical(actual, cutoff, record["posting_date"])
    if record["is_open_item_managed"] is False or kind == "balance_carryforward":
        historical, historical_gap = "not_applicable", None
    elif record["is_open_item_managed"] is None:
        historical, historical_gap = "unknown", "open_item_management_evidence_missing"
    record["historical_status"] = historical
    if historical_gap:
        gaps.append(historical_gap)
    record["invoice_assessment"] = (
        "observed_invoice_type" if record["document_type"] in OBSERVED_INVOICE_TYPES
        else "other_type_unassessed" if record["document_type"] else "unknown")
    if not record["document_type"]:
        gaps.append("document_type_missing")
    for amount, currency in (("transaction_amount", "transaction_currency"), ("company_code_amount", "company_code_currency")):
        if record[amount] is None or _blank(record[currency]):
            gaps.append("amount_currency_pair_invalid")
    if record["scope_assessment"] == "unknown" or kind == "unknown" or historical == "unknown":
        record["net_participation"] = "unknown"
    elif kind == "posted_special" and historical == "open_at_cutoff":
        record["net_participation"] = "included"
    else:
        record["net_participation"] = "excluded"
    record["has_conflict"] = conflict
    record["source_records"] = variants
    record["evidence_refs"] = source_refs
    record["evidence_gap_codes"] = sorted(set(gaps))
    return record


def _groups(records, source_complete):
    groups = {}
    context = decimal.Context(prec=100)
    for record in records:
        if record["net_participation"] != "included":
            continue
        for basis, amount, currency in (
                ("transaction_currency", "transaction_amount", "transaction_currency"),
                ("company_code_currency", "company_code_amount", "company_code_currency")):
            if _blank(record[currency]):
                continue
            group_key = (record["company_code"], basis, record[currency])
            if group_key not in groups:
                groups[group_key] = {"company_code": group_key[0], "amount_basis": basis,
                    "currency": group_key[2], "local_signed_subtotal": "0", "net_amount": None,
                    "contributor_keys": [], "evidence_refs": [], "calculation_ref": None,
                    "calculation_status": "awaiting_platform_proof"}
            group = groups[group_key]
            group["contributor_keys"].append({name: record[name] for name in CANONICAL_KEYS})
            group["evidence_refs"] += record["evidence_refs"]
            if group["local_signed_subtotal"] is not None and record[amount] is not None:
                group["local_signed_subtotal"] = format(context.add(
                    decimal.Decimal(group["local_signed_subtotal"]), decimal.Decimal(record[amount])), "f")
            else:
                group["local_signed_subtotal"] = None
    all_known = source_complete and all(record["net_participation"] != "unknown" for record in records)
    result = []
    for group_key in sorted(groups):
        group = groups[group_key]
        group["contributor_count"] = len(group["contributor_keys"])
        group["evidence_refs"] = sorted(set(group["evidence_refs"]))
        if not all_known or group["local_signed_subtotal"] is None:
            group["calculation_status"] = "incomplete"
        result.append(group)
    return result


def evaluate(inputs):
    run_input = inputs.get("run_input") if isinstance(inputs.get("run_input"), dict) else {}
    supplier, cutoff = _text(run_input.get("supplier")), _day(run_input.get("posting_date_to"))
    company_code = run_input.get("company_code")
    company_code = None if _blank(company_code) else company_code
    valid_scope = bool(supplier and supplier.strip() and cutoff
        and (company_code is None or isinstance(company_code, str)))
    original = inputs.get("sap_query_1")
    supplement = inputs.get("sap_query_2")
    rows, original_complete, original_refs, assessments, original_problems = _source(original)
    invoice_rows, supplement_complete, supplement_refs, _, supplement_problems = _source(supplement)
    source_complete = original_complete and supplement_complete
    refs = sorted(set(original_refs + supplement_refs))
    gaps = original_problems + supplement_problems
    if not source_complete:
        gaps.append("source_incomplete")
    if not valid_scope:
        gaps.append("input_scope_invalid")
    if not original_refs or not supplement_refs:
        gaps.append("source_evidence_reference_missing")
    by_key, unresolved = {}, []
    for index, row in enumerate(rows):
        key = _key(row)
        if key is None:
            unresolved.append({"source_step": "sap_query_1", "row_index": index,
                "reason": "business_key_missing", "source_record": row})
            gaps.append("business_key_missing")
        else:
            variants = by_key.setdefault(key, [])
            if row not in variants:
                variants.append(row)
    records = [_canonical(variants[0], variants, original_refs, assessments, supplier, cutoff, company_code)
        for key, variants in sorted(by_key.items())]
    for key, variants in sorted(by_key.items()):
        if len(variants) > 1:
            for row in variants:
                unresolved.append({"source_step": "sap_query_1", "row_index": rows.index(row),
                    "reason": "business_key_conflict", "source_record": row})
    invoice_keys = set()
    for index, row in enumerate(invoice_rows):
        key = _key(row)
        if (key is None or key not in by_key or row.get("AccountingDocumentType") not in OBSERVED_INVOICE_TYPES
                or not any(all(field in candidate and candidate[field] == value for field, value in row.items())
                    for candidate in by_key.get(key, []))):
            gaps.append("invoice_supplement_not_linked")
            unresolved.append({"source_step": "sap_query_2", "row_index": index,
                "reason": "invoice_supplement_not_linked", "source_record": row})
        else:
            invoice_keys.add(key)
    expected_invoice_keys = {key for key, variants in by_key.items()
        if any(row.get("AccountingDocumentType") in OBSERVED_INVOICE_TYPES for row in variants)}
    if invoice_keys != expected_invoice_keys:
        gaps.append("invoice_supplement_coverage_gap")
    for record in records:
        gaps += record["evidence_gap_codes"]
    scope_complete = source_complete and not unresolved and not any(
        record["scope_assessment"] != "in_scope" for record in records) and valid_scope
    classification_complete = scope_complete and all(record["record_kind"] != "unknown" for record in records)
    history_complete = scope_complete and all(record["historical_status"] != "unknown" for record in records)
    supplement_linked = not any(code.startswith("invoice_supplement_") for code in gaps)
    definition_complete = _invoice_definition(records, original_refs, inputs.get("business_definition_proofs") or [])
    special_count_known = classification_complete and history_complete
    # This metric concerns only observed invoice types. Unknown special G/L
    # items of unrelated types cannot invalidate their ordinary-item count.
    # Every potential contributor still needs proven scope, kind and history.
    observed = [record for record in records if record["invoice_assessment"] == "observed_invoice_type"]
    observed_count_known = (scope_complete and supplement_linked
        and all(record["document_type"] for record in records)
        and all(record["record_kind"] != "unknown" and record["historical_status"] != "unknown"
            for record in observed))
    metrics = {
        "record_count": len(records),
        "supplier_item_count": len(records) if scope_complete else None,
        "observed_type_open_invoice_count": sum(record["invoice_assessment"] == "observed_invoice_type"
            and record["record_kind"] == "posted_normal" and record["historical_status"] == "open_at_cutoff"
            for record in records) if observed_count_known else None,
        "special_gl_open_item_count": sum(record["net_participation"] == "included" for record in records)
            if special_count_known else None,
        "noted_item_count": sum(record["record_kind"] == "noted_item" for record in records)
            if classification_complete else None,
        "open_invoice_count": (0 if scope_complete and not rows else
            sum(record["invoice_scope_status"] == "invoice" and record["historical_status"] == "open_at_cutoff"
            for record in records) if definition_complete and classification_complete and history_complete else None),
    }
    groups = _groups(records, scope_complete)
    # These two reads do not execute the historical-classification or monetary
    # Broker tools. Do not synthesize their receipts or pass a nonempty invoice
    # population as an exhaustive deployment-specific invoice definition.
    if (rows or "business_definition_proofs" in inputs) and not definition_complete:
        gaps.append("invoice_definition_requires_review")
    if groups:
        gaps.append("platform_calculation_proof_missing")
    gaps = sorted(set(gaps))
    evidence_complete = source_complete and not gaps
    business_complete = evidence_complete
    business_status = ("reviewed" if records else "no_items") if business_complete else "needs_evidence"
    report = {
        "headline": {"zh": "供应商截止日项目核查", "en": "Supplier item review at the key date"},
        "overview": {"zh": "主表保留原始项目；示例发票类型、特别总账参与项目与证据缺口分别列示。",
            "en": "The main table retains original items; observed invoice types, special G/L contributors and evidence gaps are shown separately."},
        "records": records,
        "columns": [{"key": name, "label": label} for name, label in (
            ("company_code", {"zh": "公司代码", "en": "Company code"}),
            ("fiscal_year", {"zh": "会计年度", "en": "Fiscal year"}),
            ("accounting_document", {"zh": "会计凭证", "en": "Accounting document"}),
            ("accounting_document_item", {"zh": "凭证项目", "en": "Document item"}),
            ("posting_date", {"zh": "过账日期", "en": "Posting date"}),
            ("historical_status", {"zh": "截止日状态", "en": "Key-date state"}),
            ("record_kind", {"zh": "项目分类", "en": "Item classification"}),
            ("invoice_assessment", {"zh": "发票范围判断", "en": "Invoice scope assessment"}),
            ("invoice_scope_status", {"zh": "经证明的发票分类", "en": "Proven invoice classification"}),
            ("transaction_amount", {"zh": "交易币金额", "en": "Transaction amount"}),
            ("transaction_currency", {"zh": "交易币种", "en": "Transaction currency"}),
            ("company_code_amount", {"zh": "公司代码币金额", "en": "Company-code amount"}),
            ("company_code_currency", {"zh": "公司代码币种", "en": "Company-code currency"}),
            ("net_participation", {"zh": "净额参与判断", "en": "Net participation"}))],
        "metrics": [{"id": name, "value": value} for name, value in metrics.items()],
        "findings": [{"code": code, "text": text} for code, text in LIMITATIONS.items()],
        "limitations": list(LIMITATIONS),
        "missing_evidence": [{"zh": GAP_LABELS[code][0], "en": GAP_LABELS[code][1]} for code in gaps],
        "evidence_tables": [{"id": "special_gl_net_groups",
            "title": {"zh": "特别总账分组：本地小计与待核验净额", "en": "Special G/L groups: local subtotals and unverified nets"},
            "columns": [{"key": name, "label": {"zh": zh, "en": en}} for name, zh, en in (
                ("company_code", "公司代码", "Company code"), ("amount_basis", "金额口径", "Amount basis"),
                ("currency", "币种", "Currency"), ("local_signed_subtotal", "本地小计（未核验）", "Local subtotal (unverified)"),
                ("net_amount", "最终净额（未知）", "Final net (unknown)"),
                ("contributor_count", "本地参与项目数", "Local contributor count"))],
            "rows": groups}],
        "next_actions": [{"zh": "由应付账款负责人确认完整发票定义，并使用本轮同一项目范围的获批只读证据补齐历史分类及金额核验。",
            "en": "Have the Accounts Payable owner confirm the exhaustive invoice definition and complete historical classification and monetary verification with approved read-only evidence for the same current-run item scope."}],
    }
    output = {**metrics, "invoice_definition_complete": definition_complete,
        "records": records, "special_gl_net_groups": groups,
        "unresolved_rows": unresolved, "business_status": business_status,
        "source_complete": source_complete, "evidence_complete": evidence_complete,
        "business_complete": business_complete, "evidence_gap_codes": gaps,
        "evidence_refs": refs, "status": "complete" if business_complete else "inconclusive",
        "successful_source_count": sum(isinstance(item, dict) and item.get("ok") is True
            for item in (original, supplement)), "business_report": report}
    return {"workflow_output": output, "business_report": report,
        "status": output["status"], "source_complete": source_complete}
