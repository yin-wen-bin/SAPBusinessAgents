"""Synthetic offline tests only: these fixtures are never SAP evidence."""

import copy
from datetime import date
import importlib.util
import json
from pathlib import Path
import sys
import unittest
from unittest import mock


PACKAGE = Path(__file__).resolve().parent / "fixtures" / "managed_rules"
SOURCE = (PACKAGE / "supplier_item_trial.py").read_text(encoding="utf-8")
SPEC = importlib.util.spec_from_file_location("supplier_business_rule_under_test", PACKAGE / "supplier_item_trial.py")
RULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(RULE)


def row(**changes):
    result = {
        "CompanyCode": "C100", "FiscalYear": "2022", "AccountingDocument": "DOC-TEST-1",
        "AccountingDocumentItem": "001", "Supplier": "SUP-TEST", "FinancialAccountType": "K",
        "PostingDate": "2022-01-15", "DocumentDate": "2022-01-14", "AccountingDocumentType": "RE",
        "AccountingDocumentTypeName": "Synthetic observed invoice type", "AccountingDocumentCategory": "",
        "DebitCreditCode": "H", "SpecialGLCode": "", "SpecialGLTransactionType": "",
        "IsOpenItemManaged": True, "IsCleared": False, "ClearingDate": "",
        "ClearingAccountingDocument": "", "ClearingDocFiscalYear": "",
        "AmountInTransactionCurrency": "-0.10", "TransactionCurrency": "USD",
        "AmountInCompanyCodeCurrency": "-0.70", "CompanyCodeCurrency": "CNY",
        "InvoiceReference": "", "InvoiceReferenceFiscalYear": "",
        "ReverseDocument": "", "ReverseDocumentFiscalYear": "0000",
        "IsReversal": False, "IsReversed": False, "ClearingIsReversed": False,
    }
    return {**result, **changes}


def payload(rows, ref):
    return {"ok": True, "source_complete": True, "source_truncated": False,
        "paging_complete": True, "evidence_ref": ref, "row_count": len(rows), "data": {"results": rows}}


def inputs(rows=None, supplement=None):
    rows = [row()] if rows is None else rows
    supplement = [copy.deepcopy(item) for item in rows if item.get("AccountingDocumentType") in ("RE", "Y1")] if supplement is None else supplement
    return {"run_input": {"supplier": "SUP-TEST", "posting_date_to": "2022-12-31"},
        "sap_query_1": payload(rows, "ev_synthetic_original"),
        "sap_query_2": payload(supplement, "ev_synthetic_supplement")}


def semantic_assessment(rows, kinds):
    """Actual Provider assessment shape with explicitly synthetic values."""
    return {"version": "sapba.source-semantics/1", "catalog_digest": "sha256:" + "a" * 64,
        "source_id": "operational-account-items", "view": "account_items", "technical_key": list(RULE.KEYS),
        "source_complete": True, "business_complete": True, "row_count": len(rows), "issues": [],
        "records": [{"row_index": index, "source_key": [item[k] for k in RULE.KEYS],
            "record_kind": kind, "historical_status": "open_at_cutoff", "amounts": {}, "ledger": []}
            for index, (item, kind) in enumerate(zip(rows, kinds))]}


def evaluate(value):
    return RULE.evaluate(value)["workflow_output"]


class SupplierBusinessRuleTests(unittest.TestCase):
    def test_complete_empty_is_zero_without_invented_currency_or_amount(self):
        output = evaluate(inputs([]))
        self.assertEqual(output["business_status"], "no_items")
        self.assertTrue(output["business_complete"])
        self.assertEqual(output["record_count"], 0)
        self.assertEqual(output["supplier_item_count"], 0)
        self.assertEqual(output["observed_type_open_invoice_count"], 0)
        self.assertEqual(output["special_gl_open_item_count"], 0)
        self.assertEqual(output["special_gl_net_groups"], [])
        self.assertEqual(output["evidence_gap_codes"], [])

    def test_missing_source_is_unknown_never_a_complete_empty_result(self):
        for mutation in (None, {}, {"ok": True}, {"ok": True, "source_complete": True}):
            with self.subTest(mutation=mutation):
                value = inputs([])
                value["sap_query_1"] = mutation
                output = evaluate(value)
                self.assertFalse(output["source_complete"])
                self.assertFalse(output["business_complete"])
                self.assertIsNone(output["supplier_item_count"])
                self.assertIsNone(output["special_gl_open_item_count"])
                self.assertEqual(output["business_status"], "needs_evidence")

    def test_source_paging_limits_and_redaction_prevent_zero(self):
        for field, marker in (("source_truncated", True), ("paging_complete", False),
                ("has_more", True), ("bounded", True), ("rows_redacted", True),
                ("restricted_artifact_ref", "synthetic_restriction"), ("@odata.nextLink", "synthetic-next-page")):
            with self.subTest(field=field):
                value = inputs([])
                value["sap_query_1"][field] = marker
                output = evaluate(value)
                self.assertFalse(output["source_complete"])
                self.assertIsNone(output["supplier_item_count"])

    def test_observed_invoice_count_is_not_exhaustive_business_completeness(self):
        output = evaluate(inputs())
        self.assertEqual(output["observed_type_open_invoice_count"], 1)
        self.assertTrue(output["source_complete"])
        self.assertFalse(output["business_complete"])
        self.assertIn("invoice_definition_requires_review", output["evidence_gap_codes"])
        self.assertEqual(output["records"][0]["transaction_amount"], "-0.10")
        self.assertEqual(output["records"][0]["source_records"], [row()])

    def test_same_day_clearing_is_closed_and_later_clearing_is_open(self):
        for clearing, expected in (("2022-12-30", "cleared_at_cutoff"), ("2022-12-31", "cleared_at_cutoff"), ("2023-01-01", "open_at_cutoff")):
            with self.subTest(clearing=clearing):
                output = evaluate(inputs([row(ClearingDate=clearing, ClearingAccountingDocument="CLR-TEST",
                    ClearingDocFiscalYear=clearing[:4], IsCleared=True)]))
                self.assertEqual(output["records"][0]["historical_status"], expected)

    def test_missing_or_conflicting_clearing_and_reversals_remain_unknown(self):
        cases = [{"ClearingDate": "invalid"}, {"ClearingDate": "2021-01-01"},
            {"IsCleared": True}, {"ClearingAccountingDocument": "CLR-TEST"},
            {"IsReversed": True}, {"ClearingIsReversed": True}, {"IsReversal": True},
            {"ReverseDocument": "REV-TEST"}, {"ReverseDocumentFiscalYear": "2023"}]
        for changes in cases:
            with self.subTest(changes=changes):
                output = evaluate(inputs([row(**changes)]))
                self.assertEqual(output["records"][0]["historical_status"], "unknown")
                self.assertIsNone(output["observed_type_open_invoice_count"])
        for missing in ("ClearingDate", "IsReversed", "IsOpenItemManaged"):
            value = row()
            value.pop(missing)
            self.assertEqual(evaluate(inputs([value]))["records"][0]["historical_status"], "unknown")

    def test_incomplete_ordinary_posting_scope_is_retained_and_not_reported_open(self):
        for changes in ({"Supplier": "OTHER"}, {"FinancialAccountType": "D"}, {"PostingDate": "2023-01-01"}):
            output = evaluate(inputs([row(**changes)]))
            self.assertEqual(len(output["records"]), 1)
            self.assertEqual(output["records"][0]["scope_assessment"], "unknown")
            self.assertIsNone(output["supplier_item_count"])

    def test_selected_company_is_checked_and_out_of_scope_evidence_is_retained(self):
        for company, expected in (("C100", "in_scope"), ("C200", "unknown")):
            with self.subTest(company=company):
                value = inputs()
                value["run_input"]["company_code"] = company
                output = evaluate(value)
                record = output["records"][0]
                self.assertEqual(record["company_code"], "C100")
                self.assertEqual(record["scope_assessment"], expected)
                self.assertEqual(record["source_records"], [row()])
                if expected == "unknown":
                    self.assertIsNone(output["supplier_item_count"])
                    self.assertIsNone(output["special_gl_open_item_count"])
                    self.assertEqual(record["net_participation"], "unknown")
                    self.assertIn("supplier_item_scope_unproven", output["evidence_gap_codes"])
                    self.assertFalse(output["business_complete"])
                else:
                    self.assertEqual(output["supplier_item_count"], 1)

    def test_empty_optional_company_preserves_cross_company_scope(self):
        for company in (None, "", "  \t "):
            with self.subTest(company=company):
                value = inputs([row(), row(CompanyCode="C200")])
                value["run_input"]["company_code"] = company
                output = evaluate(value)
                self.assertEqual(output["supplier_item_count"], 2)
                self.assertEqual({record["company_code"] for record in output["records"]}, {"C100", "C200"})
                self.assertTrue(all(record["scope_assessment"] == "in_scope" for record in output["records"]))

    def test_company_input_never_replaces_a_missing_sap_business_key(self):
        missing_key = row()
        missing_key.pop("CompanyCode")
        value = inputs([missing_key])
        value["run_input"]["company_code"] = "C100"
        output = evaluate(value)
        self.assertEqual(output["records"], [])
        self.assertIsNone(output["supplier_item_count"])
        self.assertEqual(output["unresolved_rows"][0]["source_record"], missing_key)
        self.assertIn("business_key_missing", output["evidence_gap_codes"])

    def test_invalid_company_type_cannot_turn_empty_evidence_into_zero(self):
        for company in (1234, True, [], {}):
            with self.subTest(company=company):
                for rows in ([], [row()]):
                    value = inputs(rows)
                    value["run_input"]["company_code"] = company
                    output = evaluate(value)
                    self.assertFalse(output["business_complete"])
                    self.assertIsNone(output["supplier_item_count"])
                    self.assertIn("input_scope_invalid", output["evidence_gap_codes"])
                    if rows:
                        self.assertEqual(output["records"][0]["scope_assessment"], "unknown")
                        self.assertEqual(output["records"][0]["net_participation"], "unknown")

    def test_original_retransmission_and_invoice_supplement_do_not_inflate_count(self):
        value = inputs([row(), copy.deepcopy(row())], [row(), copy.deepcopy(row())])
        output = evaluate(value)
        self.assertEqual(output["record_count"], 1)
        self.assertEqual(output["supplier_item_count"], 1)
        self.assertEqual(output["observed_type_open_invoice_count"], 1)
        self.assertEqual(output["successful_source_count"], 2)

    def test_all_four_key_components_are_required_and_companies_stay_distinct(self):
        output = evaluate(inputs([row(), row(CompanyCode="C200")]))
        self.assertEqual(output["record_count"], 2)
        for missing in RULE.KEYS:
            value = row()
            value.pop(missing)
            output = evaluate(inputs([value]))
            self.assertEqual(output["records"], [])
            self.assertIsNone(output["supplier_item_count"])
            self.assertEqual(output["unresolved_rows"][0]["source_record"], value)

    def test_same_key_conflict_preserves_all_variants_without_selecting_a_value(self):
        output = evaluate(inputs([row(), row(AmountInTransactionCurrency="-99.99")]))
        self.assertEqual(output["record_count"], 1)
        self.assertTrue(output["records"][0]["has_conflict"])
        self.assertIsNone(output["records"][0]["transaction_amount"])
        self.assertEqual(len(output["records"][0]["source_records"]), 2)
        self.assertEqual(len(output["unresolved_rows"]), 2)
        self.assertIsNone(output["supplier_item_count"])

    def test_invoice_supplement_needs_original_key_facts_and_complete_coverage(self):
        for supplement in ([], [row(AccountingDocument="OTHER")], [row(AmountInTransactionCurrency="8.00")]):
            output = evaluate(inputs(supplement=supplement))
            self.assertIsNone(output["observed_type_open_invoice_count"])
            self.assertTrue(any(code.startswith("invoice_supplement_") for code in output["evidence_gap_codes"]))
            self.assertEqual(output["records"][0]["transaction_amount"], "-0.10")

    def test_a_nonblank_special_code_and_classification_counts_do_not_prove_posted_status(self):
        value = inputs([row(SpecialGLCode="Q")])
        value["sap_query_1"]["source_semantics"] = {"record_kind_counts": {"posted_special": 1}, "business_complete": True}
        output = evaluate(value)
        self.assertEqual(output["records"][0]["record_kind"], "unknown")
        self.assertIsNone(output["special_gl_open_item_count"])
        self.assertEqual(output["special_gl_net_groups"], [])
        self.assertIn("historical_classification_proof_missing", output["evidence_gap_codes"])

    def test_semantics_proof_must_match_current_source_and_full_item_key(self):
        special = row(SpecialGLCode="Q")
        for mutation in ("foreign_key", "wrong_source", "incomplete", "no_item_records"):
            value = inputs([special])
            assessment = semantic_assessment([special], ["posted_special"])
            if mutation == "foreign_key": assessment["records"][0]["source_key"][0] = "OTHER"
            if mutation == "wrong_source": assessment["source_id"] = "other-source"
            if mutation == "incomplete": assessment["business_complete"] = False
            if mutation == "no_item_records": assessment.pop("records")
            value["sap_query_1"]["source_semantics"] = [assessment]
            output = evaluate(value)
            self.assertEqual(output["records"][0]["record_kind"], "unknown")

    def test_signed_decimal_groups_separate_companies_currencies_and_amount_bases(self):
        rows = [row(SpecialGLCode="Q", AmountInTransactionCurrency="-0.10"),
            row(AccountingDocument="DOC-TEST-2", SpecialGLCode="Q", AmountInTransactionCurrency="0.30"),
            row(AccountingDocument="DOC-TEST-3", SpecialGLCode="Q", TransactionCurrency="EUR", AmountInTransactionCurrency="4.50"),
            row(CompanyCode="C200", SpecialGLCode="Q", AmountInTransactionCurrency="9.00")]
        value = inputs(rows)
        value["sap_query_1"]["source_semantics"] = [semantic_assessment(rows, ["posted_special"] * 4)]
        output = evaluate(value)
        groups = {(g["company_code"], g["amount_basis"], g["currency"]): g for g in output["special_gl_net_groups"]}
        self.assertEqual(groups[("C100", "transaction_currency", "USD")]["local_signed_subtotal"], "0.20")
        self.assertEqual(groups[("C100", "transaction_currency", "EUR")]["local_signed_subtotal"], "4.50")
        self.assertEqual(groups[("C200", "transaction_currency", "USD")]["local_signed_subtotal"], "9.00")
        self.assertEqual(groups[("C100", "company_code_currency", "CNY")]["local_signed_subtotal"], "-2.10")
        for group in groups.values():
            self.assertIsNone(group["net_amount"])
            self.assertIsNone(group["calculation_ref"])
            self.assertEqual(group["contributor_count"], len(group["contributor_keys"]))
            for key in group["contributor_keys"]:
                self.assertTrue(any(all(record[k] == v for k, v in key.items()) and record["net_participation"] == "included" for record in output["records"]))
        self.assertFalse(output["business_complete"])
        self.assertIn("platform_calculation_proof_missing", output["evidence_gap_codes"])

    def test_noted_cleared_and_ordinary_items_are_preserved_but_excluded_from_net(self):
        rows = [row(SpecialGLCode="Q"), row(AccountingDocument="DOC-NOTE", SpecialGLCode="N"),
            row(AccountingDocument="DOC-CLOSED", SpecialGLCode="Q", ClearingDate="2022-12-31",
                ClearingAccountingDocument="CLR-TEST", ClearingDocFiscalYear="2022", IsCleared=True),
            row(AccountingDocument="DOC-NORMAL")]
        value = inputs(rows)
        value["sap_query_1"]["source_semantics"] = [semantic_assessment(rows, ["posted_special", "noted_item", "posted_special", "posted_normal"])]
        output = evaluate(value)
        self.assertEqual(len(output["records"]), 4)
        self.assertEqual(output["special_gl_open_item_count"], 1)
        self.assertEqual(output["noted_item_count"], 1)
        self.assertTrue(all(g["contributor_count"] == 1 for g in output["special_gl_net_groups"]))

    def test_invalid_amounts_stay_unknown_and_never_become_zero(self):
        for amount in (0.1, True, "NaN", "Infinity", "1e2", "", None):
            with self.subTest(amount=amount):
                special = row(SpecialGLCode="Q", AmountInTransactionCurrency=amount)
                value = inputs([special])
                value["sap_query_1"]["source_semantics"] = [semantic_assessment([special], ["posted_special"])]
                output = evaluate(value)
                group = next(g for g in output["special_gl_net_groups"] if g["amount_basis"] == "transaction_currency")
                self.assertIsNone(group["local_signed_subtotal"])
                self.assertEqual(group["calculation_status"], "incomplete")
                self.assertIn("amount_currency_pair_invalid", output["evidence_gap_codes"])

    def test_date_formats_are_deterministic_and_invalid_or_missing_cutoff_is_unknown(self):
        self.assertEqual(RULE._day("/Date(0)/"), "1970-01-01")
        self.assertEqual(RULE._day("/Date(-86400000)/"), "1969-12-31")
        self.assertEqual(RULE._day("2022-12-31T00:00:00Z"), "2022-12-31")
        self.assertIsNone(RULE._day("2022-02-30"))
        for cutoff in (None, "2022-02-30", "not-a-date"):
            value = inputs()
            value["run_input"]["posting_date_to"] = cutoff
            output = evaluate(value)
            self.assertFalse(output["business_complete"])
            self.assertIsNone(output["supplier_item_count"])

    def test_blank_supplier_does_not_turn_empty_sources_into_a_complete_zero(self):
        value = inputs([])
        value["run_input"]["supplier"] = "   "
        output = evaluate(value)
        self.assertFalse(output["business_complete"])
        self.assertIsNone(output["supplier_item_count"])
        self.assertIsNone(output["observed_type_open_invoice_count"])
        self.assertEqual(output["business_status"], "needs_evidence")

    def test_explicit_provider_carryforward_and_noted_semantics_override_ordinary_fallback(self):
        for kind in ("balance_carryforward", "noted_item"):
            value = inputs()
            value["sap_query_1"]["source_semantics"] = [semantic_assessment([row()], [kind])]
            output = evaluate(value)
            record = output["records"][0]
            self.assertEqual(record["record_kind"], kind)
            self.assertEqual(record["net_participation"], "excluded")
            self.assertEqual(output["observed_type_open_invoice_count"], 0)

    def test_lower_provider_completeness_assertion_cannot_be_overridden_by_outer_flag(self):
        value = inputs([])
        value["sap_query_1"]["data"]["source_complete"] = False
        output = evaluate(value)
        self.assertFalse(output["source_complete"])
        self.assertIsNone(output["supplier_item_count"])

    def test_report_is_derived_from_canonical_records_and_scalar_metrics(self):
        value = inputs()
        original = copy.deepcopy(value)
        output = evaluate(value)
        self.assertEqual(value, original)
        self.assertEqual(output["business_report"]["records"], output["records"])
        for metric in output["business_report"]["metrics"]:
            self.assertEqual(metric["value"], output[metric["id"]])
        self.assertEqual({finding["code"] for finding in output["business_report"]["findings"]}, set(RULE.LIMITATIONS))


def test_unrelated_unclassified_items_do_not_block_observed_subset_count():
    value = inputs([row(), row(AccountingDocument="UNRELATED", AccountingDocumentType="KZ", SpecialGLCode="Q")])
    output = evaluate(value)
    assert output["observed_type_open_invoice_count"] == 1
    assert output["special_gl_open_item_count"] is None
    assert output["noted_item_count"] is None
    assert output["business_complete"] is False
    assert len(output["records"]) == 2
    assert "historical_classification_proof_missing" in output["evidence_gap_codes"]
    assert "invoice_definition_requires_review" in output["evidence_gap_codes"]

def test_unproven_potential_contributor_still_blocks_observed_metric():
    for changes in ({"SpecialGLCode": "Q"}, {"ClearingDate": "bad"}, {"AccountingDocumentType": None}):
        value = inputs([row(), row(AccountingDocument="POTENTIAL", **changes)])
        assert evaluate(value)["observed_type_open_invoice_count"] is None

def test_shared_sandbox_executes_same_checked_rule_and_keeps_inconclusive():
    from sap_business_agents_platform.managed_rules import execute_managed_rule, source_digest
    value = inputs([row(), row(AccountingDocument="UNRELATED", AccountingDocumentType="KZ", SpecialGLCode="Q")])
    assert execute_managed_rule(SOURCE, value, expected_digest=source_digest(SOURCE))["workflow_output"] == evaluate(value)
