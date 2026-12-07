"""Procurement open-invoice query over supplied, structured evidence only.

Keep the candidate population for reconciliation. Derive the invoice result
from that population without inventing keys, origin proofs, dates or amounts.
"""

import calendar
import datetime
import decimal
import re


KEYS = ("CompanyCode", "FiscalYear", "AccountingDocument", "AccountingDocumentItem")
CANONICAL_KEYS = ("company_code", "fiscal_year", "accounting_document", "accounting_document_item")
LIMITATIONS = {
    "source_completeness_not_overstated": {
        "zh": "源完整、证据完整与业务完整分别判断；历史回放不证明本轮结果。",
        "en": "Source, evidence and business completeness are independent; historical replay does not prove this run.",
    },
    "invoice_types_not_exhaustive": {
        "zh": "按本次任务选定的发票口径，SAP返回的凭证类型属于所选对象凭证类型列表即认定为发票；结果仅覆盖所选类型。省略参数时默认RE。这是任务分析定义，不证明企业已审核规则、其他类型范围或采购来源。",
        "en": "Under the invoice definition selected for this task, a returned SAP document type belonging to the selected object-document-type array qualifies as an invoice. Results cover only the selected types; omission defaults to RE. This analysis definition establishes neither an approved enterprise policy, other-type coverage nor procurement origin.",
    },
    "procurement_origin_evidence_required": {
        "zh": "采购发票校验来源仍须由SAP实际返回的原始来源类型RMRP及非空原始来源凭证逐项支持；按所选类型认定发票不能替代采购来源、已过账属性或截止日未清状态证据。",
        "en": "Procurement invoice-verification origin still requires returned SAP reference type RMRP and a nonblank original reference document per item. Invoice recognition by the selected types replaces no procurement-origin, posted-item or key-date open-state evidence.",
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
    "input_scope_invalid": ("供应商、对象凭证类型列表或截止日期缺失或无效，或选填公司代码类型无效。", "The supplier, object-document-type array or cutoff is missing or invalid, or the optional company code has an invalid type."),
    "source_evidence_reference_missing": ("缺少本轮来源证据引用，无法完成追溯。", "Current-run source evidence references are missing."),
    "business_key_missing": ("存在缺少公司代码、年度、凭证或项目键的原始行。", "An original row lacks a company, year, document or item key."),
    "supplier_item_key_conflict": ("同一项目键对应不同事实，已保留各版本并暂停该项目结论。", "Conflicting facts share one item key; all variants are retained and that item's conclusion is withheld."),
    "supplier_item_scope_unproven": ("返回项目的供应商、对象凭证类型、账户类型、过账日期或已选公司代码范围尚未核实。", "A returned item's supplier, object document type, account type, posting date or selected company scope is unproven."),
    "object_document_type_scope_unproven": ("返回项目缺少所选对象凭证类型列表的匹配依据；原行单列留证，不进入主表或统计，完整范围结论保持未知。", "A returned row does not establish membership in the selected object-document-type array. Retain it separately as evidence, exclude it from the main table and metrics, and withhold complete-scope conclusions."),
    "procurement_origin_unproven": ("SAP返回的采购发票校验来源类型或原始来源凭证缺失、不匹配，暂不纳入未清采购发票清单。", "Returned SAP invoice-verification reference type or original document is missing/mismatched; withhold the item from procurement open invoices."),
    "invoice_posting_proof_missing": ("候选发票尚缺已过账项目证明，暂不列入未清采购发票清单。", "A candidate invoice lacks posted-item proof and is withheld from the procurement open-invoice list."),
    "invoice_definition_posting_conflict": ("按所选类型认定的发票与来源项目的已过账属性冲突，暂不纳入未清清单。", "The invoice recognized under the selected types conflicts with the source item's posting semantics and is withheld from the open-invoice list."),
    "posting_or_cutoff_invalid": ("项目过账日期或截止日期无效，无法重建历史状态。", "An invalid posting or cutoff date prevents historical reconstruction."),
    "reversal_evidence_missing": ("冲销或清账重置相关字段缺失或含义不明。", "Reversal or clearing-reset fields are missing or ambiguous."),
    "reversal_history_required": ("存在冲销或清账重置线索，需要历史事件证明截止日状态。", "Reversal or reset indicators require historical event evidence for the key-date state."),
    "clearing_evidence_missing": ("清账日期、凭证或年度字段缺失，当前未清标识不能代替。", "Clearing date, document or year is missing; current open-item flags cannot replace it."),
    "clearing_evidence_conflict": ("清账日期、凭证、年度或当前状态互相矛盾，无法确认截止日状态。", "Conflicting clearing dates, documents, years or current state prevent a key-date conclusion."),
    "open_item_management_evidence_missing": ("缺少明确的未清项目管理标识。", "The open-item management indicator is missing or ambiguous."),
    "document_type_missing": ("缺少凭证类型，发票范围判断未知。", "The document type is missing, so invoice-scope assessment is unknown."),
    "amount_currency_pair_invalid": ("金额或其对应币种缺失或无效，保留未知金额。", "An amount or its paired currency is missing or invalid; the amount remains unknown."),
    "invoice_supplement_not_linked": ("发票补充行未能与原始完整范围的项目键和业务事实一致关联。", "An invoice supplement does not reconcile to an original item key and its facts."),
    "invoice_supplement_coverage_gap": ("补充读取与原始范围内所选对象凭证类型的项目集合不一致。", "The supplement does not cover the same selected-object-type item set as the original scope."),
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


def _document_types(value):
    # Preserve scalar compatibility for direct historical rule fixtures.
    # The public input schema requires an array. Only evaluate supplies an
    # omitted-input default; explicit empty or invalid values remain invalid.
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list) or not value:
        return []
    if any(not isinstance(item, str) or re.fullmatch(r"\S+", item) is None for item in value):
        return []
    if len(set(value)) != len(value):
        return []
    return list(value)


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


def _source_kind(row, assessments, refs):
    # Retain Provider item semantics solely for source reconciliation and invoice
    # posting eligibility. There is no separate category review or netting.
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
        if matches[0] != "posted_normal" or ("SpecialGLCode" in row and _blank(row["SpecialGLCode"])):
            return matches[0]
    if not matches and "SpecialGLCode" in row and _blank(row["SpecialGLCode"]):
        return "posted_normal"
    return "unknown"


def _invoice_definition(records, object_document_type):
    """Apply the selected type array without approving SAP policy.

    Match actual returned document types only. Source references support that
    comparison; they are not reviewed-definition receipts. Procurement origin,
    posting eligibility, historical state and completeness remain separate.
    """
    valid_type = bool(object_document_type)
    for record in records:
        document_type = record["document_type"]
        known = valid_type and not record["has_conflict"] and not _blank(document_type)
        record["invoice_scope_status"] = (
            ("invoice" if document_type in object_document_type else "not_invoice") if known else "unknown")
        # This reserved field accepts platform-owned definition-proof references.
        # The selected-type task requires no such proof. Source references stay
        # in evidence_refs; do not promote or rename them as definition proofs.
        record["invoice_definition_evidence_refs"] = []
    return valid_type and all(record["invoice_scope_status"] != "unknown" for record in records)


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


def _matches_object_type(row, object_document_type):
    return bool(object_document_type and row.get("AccountingDocumentType") in object_document_type)


def _canonical(row, variants, source_refs, assessments, supplier, cutoff, company_code, object_document_type, type_conflict):
    record = dict(zip(CANONICAL_KEYS, _key(row)))
    conflict = len(variants) > 1 or type_conflict
    # Retain keys but never select a winning amount or business fact on conflict.
    actual = {} if conflict else row
    gaps = ["supplier_item_key_conflict"] if conflict else []
    mapping = {
        "supplier": "Supplier", "document_type": "AccountingDocumentType",
        "document_type_name": "AccountingDocumentTypeName",
        "reference_document_type": "ReferenceDocumentType", "original_reference_document": "OriginalReferenceDocument",
        "reference_logical_system": "ReferenceDocumentLogicalSystem",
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
            or not _matches_object_type(actual, object_document_type)
            or (company_code is not None and actual.get("CompanyCode") != company_code)
            or not record["posting_date"] or not cutoff or record["posting_date"] > cutoff):
        record["scope_assessment"] = "unknown"
        gaps.append("supplier_item_scope_unproven")
    record["procurement_origin_status"] = ("invoice_verification"
        if record["reference_document_type"] == "RMRP" and not _blank(record["original_reference_document"])
        else "unknown")
    if record["procurement_origin_status"] == "unknown":
        record["scope_assessment"] = "unknown"
        gaps.append("procurement_origin_unproven")
    kind = _source_kind(actual, assessments, source_refs)
    record["record_kind"] = kind
    historical, historical_gap = _historical(actual, cutoff, record["posting_date"])
    if record["is_open_item_managed"] is False or kind == "balance_carryforward":
        historical, historical_gap = "not_applicable", None
    elif record["is_open_item_managed"] is None:
        historical, historical_gap = "unknown", "open_item_management_evidence_missing"
    record["historical_status"] = historical
    if historical_gap:
        gaps.append(historical_gap)
    if not record["document_type"]:
        gaps.append("document_type_missing")
    for amount, currency in (("transaction_amount", "transaction_currency"), ("company_code_amount", "company_code_currency")):
        if record[amount] is None or _blank(record[currency]):
            gaps.append("amount_currency_pair_invalid")
    record["has_conflict"] = conflict
    record["source_records"] = variants
    record["evidence_refs"] = source_refs
    record["evidence_gap_codes"] = sorted(set(gaps))
    return record


def _invoice_result(record):
    """Decide query membership, preserving exclusion and uncertainty evidence."""
    if record["scope_assessment"] != "in_scope" or record["has_conflict"]:
        return "unknown", None
    if record["invoice_scope_status"] == "not_invoice":
        return "excluded", None
    if record["record_kind"] in ("noted_item", "balance_carryforward"):
        return "unknown", "invoice_definition_posting_conflict" if record["invoice_scope_status"] == "invoice" else None
    if record["historical_status"] in ("cleared_at_cutoff", "not_applicable"):
        return "excluded", None
    if record["invoice_scope_status"] == "unknown" or record["historical_status"] == "unknown":
        return "unknown", None
    if record["procurement_origin_status"] != "invoice_verification":
        return "unknown", "procurement_origin_unproven"
    if record["record_kind"] not in ("posted_normal", "posted_special"):
        return "unknown", "invoice_posting_proof_missing"
    return "included", None


def evaluate(inputs):
    run_input = inputs.get("run_input") if isinstance(inputs.get("run_input"), dict) else {}
    supplier, cutoff = _text(run_input.get("supplier")), _day(run_input.get("posting_date_to"))
    object_document_type = _document_types(run_input.get("object_document_type", ["RE"]))
    company_code = run_input.get("company_code")
    company_code = None if _blank(company_code) else company_code
    valid_scope = bool(supplier and supplier.strip() and cutoff
        and object_document_type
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
        if not _matches_object_type(row, object_document_type):
            unresolved.append({"source_step": "sap_query_1", "row_index": index,
                "reason": "object_document_type_scope_unproven", "source_record": row})
            gaps.append("object_document_type_scope_unproven")
            if _blank(row.get("AccountingDocumentType")):
                gaps.append("document_type_missing")
            continue
        key = _key(row)
        if key is None:
            unresolved.append({"source_step": "sap_query_1", "row_index": index,
                "reason": "business_key_missing", "source_record": row})
            gaps.append("business_key_missing")
        else:
            variants = by_key.setdefault(key, [])
            if row not in variants:
                variants.append(row)
    # A rejected type variant can still contradict the very same business key.
    # Keep it in diagnostics and withhold the matching row's canonical facts.
    type_conflict_keys = {_key(row) for row in rows if not _matches_object_type(row, object_document_type)
        and _key(row) is not None}
    records = [_canonical(variants[0], variants, original_refs, assessments, supplier, cutoff,
        company_code, object_document_type, key in type_conflict_keys)
        for key, variants in sorted(by_key.items())]
    for key, variants in sorted(by_key.items()):
        if len(variants) > 1 or key in type_conflict_keys:
            for row in variants:
                unresolved.append({"source_step": "sap_query_1", "row_index": rows.index(row),
                    "reason": "business_key_conflict", "source_record": row})
    invoice_keys = set()
    for index, row in enumerate(invoice_rows):
        if not _matches_object_type(row, object_document_type):
            gaps += ["object_document_type_scope_unproven", "invoice_supplement_not_linked"]
            unresolved.append({"source_step": "sap_query_2", "row_index": index,
                "reason": "object_document_type_scope_unproven", "source_record": row})
            if _blank(row.get("AccountingDocumentType")):
                gaps.append("document_type_missing")
            continue
        key = _key(row)
        if (key is None or key not in by_key
                or not any(all(field in candidate and candidate[field] == value for field, value in row.items())
                    for candidate in by_key.get(key, []))):
            gaps.append("invoice_supplement_not_linked")
            unresolved.append({"source_step": "sap_query_2", "row_index": index,
                "reason": "invoice_supplement_not_linked", "source_record": row})
        else:
            invoice_keys.add(key)
    expected_invoice_keys = set(by_key)
    if invoice_keys != expected_invoice_keys:
        gaps.append("invoice_supplement_coverage_gap")
    scope_complete = source_complete and bool(original_refs and supplement_refs) and not unresolved and not any(
        record["scope_assessment"] != "in_scope" for record in records) and valid_scope
    supplement_linked = not any(code.startswith("invoice_supplement_") for code in gaps)
    definition_complete = _invoice_definition(records, object_document_type) and valid_scope and not unresolved
    for record in records:
        membership, membership_gap = _invoice_result(record)
        record["invoice_query_status"] = membership
        if membership_gap:
            record["evidence_gap_codes"] = sorted(set(record["evidence_gap_codes"] + [membership_gap]))
        # Non-invoices and known closed/non-managed items remain audit evidence,
        # but need no further open-invoice history or amount investigation.
        if membership != "excluded":
            gaps += record["evidence_gap_codes"]
    invoices = [record for record in records if record["invoice_query_status"] == "included"]
    count_known = (scope_complete and supplement_linked and definition_complete
        and all(record["invoice_query_status"] != "unknown" for record in records))
    metrics = {"record_count": len(records),
        "open_invoice_count": len(invoices) if count_known else None}
    gaps = sorted(set(gaps))
    evidence_complete = source_complete and not gaps
    business_complete = evidence_complete
    business_status = ("reviewed" if invoices else "no_items") if business_complete else "needs_evidence"
    columns = [{"key": name, "label": label} for name, label in (
        ("company_code", {"zh": "公司代码", "en": "Company code"}),
        ("fiscal_year", {"zh": "会计年度", "en": "Fiscal year"}),
        ("accounting_document", {"zh": "会计凭证", "en": "Accounting document"}),
        ("accounting_document_item", {"zh": "凭证项目", "en": "Document item"}),
        ("posting_date", {"zh": "过账日期", "en": "Posting date"}),
        ("document_type", {"zh": "对象凭证类型（SAP返回）", "en": "Object document type (SAP value)"}),
        ("historical_status", {"zh": "截止日状态", "en": "Key-date state"}),
        ("invoice_scope_status", {"zh": "发票认定（按所选类型）", "en": "Invoice assessment (selected types)"}),
        ("procurement_origin_status", {"zh": "采购发票校验来源", "en": "Procurement invoice-verification origin"}),
        ("original_reference_document", {"zh": "原始来源凭证", "en": "Original reference document"}),
        ("invoice_query_status", {"zh": "未清发票查询判断", "en": "Open-invoice query decision"}),
        ("transaction_amount", {"zh": "交易币金额", "en": "Transaction amount"}),
        ("transaction_currency", {"zh": "交易币种", "en": "Transaction currency"}),
        ("company_code_amount", {"zh": "公司代码币金额", "en": "Company-code amount"}),
        ("company_code_currency", {"zh": "公司代码币种", "en": "Company-code currency"}))]
    report = {
        "headline": {"zh": "供应商截止日采购未清发票查询", "en": "Supplier Procurement Open Invoices as of Key Date"},
        "overview": {"zh": "按本次选定定义，仅查询对象凭证类型：" + ("、".join(object_document_type) if object_document_type else "未提供或无效") + "。SAP返回类型属于所选列表即按本次口径认定为发票，不再要求额外逐项审核定义证明。采购来源、已过账属性和截止日未清状态另据本轮证据判断；待核实及排除项保留核对依据，不计入未清发票数量。空清单在缺证时不表示没有未清发票。",
            "en": "Under the definition selected for this task, query only object document types: " + (", ".join(object_document_type) if object_document_type else "missing or invalid") + ". A returned type belonging to the selected array qualifies as an invoice under this task definition, without additional item-level reviewed-definition proof. Procurement origin, posting eligibility and key-date open state remain evidence-based. Canonical detail retains uncertain and excluded candidates outside the invoice count. An empty list with missing evidence does not prove absence."},
        "records": records, "columns": columns,
        "metrics": [{"id": name, "value": value} for name, value in metrics.items()],
        "findings": [{"code": code, "text": text} for code, text in LIMITATIONS.items()],
        "limitations": list(LIMITATIONS),
        "missing_evidence": [{"zh": GAP_LABELS[code][0], "en": GAP_LABELS[code][1]} for code in gaps],
        "evidence_tables": [{"id": "open_invoice_records",
            "title": {"zh": "截止日采购未清发票（按本次口径）", "en": "Procurement open invoices at cutoff (task definition)"},
            "columns": columns, "rows": invoices}],
        "next_actions": ([{"zh": "按列示缺口核实本轮来源完整性、范围关联、采购来源、已过账属性及截止日状态；本轮结果须重新试运行及验收评审。",
            "en": "Resolve the listed source-completeness, scope/linkage, procurement-origin, posting-eligibility and key-date gaps; re-trial and review acceptance for this revision."}] if not business_complete else
            [{"zh": "当前结果仅为只读查询结论；本修订仍须平台试运行及验收评审。",
              "en": "This is a read-only query conclusion; the revision still requires platform trial and acceptance review."}]),
    }
    output = {**metrics, "invoice_definition_complete": definition_complete,
        "records": records, "open_invoice_records": invoices,
        "unresolved_rows": unresolved, "business_status": business_status,
        "source_complete": source_complete, "evidence_complete": evidence_complete,
        "business_complete": business_complete, "evidence_gap_codes": gaps,
        "evidence_refs": refs, "status": "complete" if business_complete else "inconclusive",
        "successful_source_count": sum(isinstance(item, dict) and item.get("ok") is True
            for item in (original, supplement)), "business_report": report}
    return {"workflow_output": output, "business_report": report,
        "status": output["status"], "source_complete": source_complete}
