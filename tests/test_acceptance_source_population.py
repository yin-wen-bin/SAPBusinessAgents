"""Shared real Broker, report handoff and preflight; synthetic owned evidence."""
import asyncio
import copy
from datetime import date
from types import SimpleNamespace

import pytest

from sap_business_agents_platform.acceptance_projection import visible_projection_issues
from sap_business_agents_platform.source_semantics import assess,public_assessment,contexts_from_run,projection_issues,preflight_issues
from sap_business_agents_platform.source_reassessment import effective_assessments
from tests.test_runtime_report_contract import make_broker,report
from tests.test_shared_query_money_chain import plan,row
from tests.test_five_model_unified_repair import offline


def definition():
    return {'version':'1.0','view':'account_items','ledgerScope':None,
            'categories':['posted_normal','posted_special','noted_item'],'configurationTime':'posting_date'}


def main_plan():
    result=plan()
    result['filters'] += [{'field':'CompanyCode','operator':'eq','value':'C1'},
        {'field':'Supplier','operator':'eq','value':'V1'},
        {'field':'FinancialAccountType','operator':'eq','value':'K'}]
    return result


def seed(broker,store,run,call_id,rows,query_plan,complete=True):
    raw={'rows':rows,'source_complete':complete}
    ref=broker._save_evidence(run,'sap_live',raw)
    frozen=store.get_harness_state(run)['source_semantics_catalog']
    sem=[public_assessment(assess(query_plan,rows,frozen,source_complete=complete,definition=definition()))]
    store.begin_harness_tool_call(call_id=call_id,run_id=run,tool_name='sap_query_execute',request_hash=ref,safe_input={'plan':query_plan})
    store.complete_harness_tool_call(call_id,status='completed',output={'ok':True,'evidence_ref':ref,
        'source_type':'sap_live','source_complete':complete,'row_count':len(rows),'source_semantics':sem},evidence_ref=ref)
    return ref


FIELDS=['company_code','fiscal_year','accounting_document','accounting_document_item','record_kind','clearing_date']


def setup_population(tmp_path,provider,variant=None):
    spec={'record_fields':FIELDS,'nullable_fields':['clearing_date'],'source_semantics':definition()}
    broker,store,run,token=make_broker(tmp_path,query='Synthetic supplier invoice review',acceptance=spec,
        runtime={'provider_id':provider,'sdk_id':'synthetic','configuration_digest':'unchanged'})
    broker._read_scopes[run]=SimpleNamespace(constraints=[(['CompanyCode'],['C1']),(['Supplier'],['V1'])],
        bounds=[{'fields':['PostingDate'],'operator':'le','day':date(2020,12,31)}],unresolved=[])
    rows=[row(Supplier='V1',AccountingDocument='D1',AccountingDocumentType='AA'),
          row(Supplier='V1',AccountingDocument='D2',AccountingDocumentType='BB')]
    base=main_plan();ref=seed(broker,store,run,'primary',rows,base)
    aux=copy.deepcopy(base);aux['filters'].append({'field':'AccountingDocumentType','operator':'eq','value':'AA'})
    values=[copy.deepcopy(rows[0])]
    if variant=='conflict':values[0]['AmountInTransactionCurrency']='999'
    if variant=='foreign_key':values[0]['AccountingDocument']='OTHER'
    if variant=='duplicate':values.append(copy.deepcopy(values[0]))
    if variant=='missing_key':values[0].pop('AccountingDocumentItem')
    if variant=='cross_source':
        aux.update(service_name='API_GLACCOUNTLINEITEM',entity_set='GLAccountLineItem')
    if variant=='dropped_filter':aux['filters']=[f for f in aux['filters'] if f['field']!='Supplier']
    if variant=='limited':aux['top']=1
    auxref=seed(broker,store,run,'supplement',values,aux,variant!='partial')
    projection={'records':[dict(zip(FIELDS,['C1','2020',r['AccountingDocument'],'1','posted_normal',None]),evidence_refs=[ref]) for r in rows],
        'metrics':{},'business_status':'needs_evidence','source_complete':True,'evidence_complete':False,
        'business_complete':False,'evidence_gap_codes':['invoice_definition_requires_review'],'evidence_refs':[ref,auxref]}
    text=lambda value:{'zh':value,'en':value}
    candidate=report(blocks=[{'type':'table','evidence_refs':[ref,auxref],
        'columns':[{'key':k,'label':text(k)} for k in FIELDS],
        'rows':[{'values':[text('null' if r[k] is None else r[k]) for k in FIELDS],'evidence_refs':[ref]} for r in projection['records']]},
        {'type':'metrics','metrics':[{'id':k,'label':text(k),'value':text(str(projection[k]).lower()),'evidence_refs':[ref]}
            for k in ('business_status','source_complete','evidence_complete','business_complete')]},
        {'type':'key_value','entries':[{'label':text('gap'),'value':text('invoice_definition_requires_review')}]}])
    return broker,store,run,token,spec,projection,candidate


@pytest.mark.parametrize('provider',['codex','workbuddy'])
def test_owned_primary_and_subset_are_shared_and_do_not_promote_business_completeness(tmp_path,provider):
    async def scenario():
        broker,store,run,token,spec,projection,candidate=setup_population(tmp_path,provider)
        originals=copy.deepcopy(store.list_harness_tool_calls(run))
        bad=copy.deepcopy(candidate)
        bad['blocks'][0]['rows'][0]['values'][-1]={'zh':'','en':''}
        failed=await broker.handle(run,token,'sap_final_report_validate',{'report':bad,'acceptance_projection':projection,'tool_call_id':'bad'})
        assert not failed['ok'] and failed['validation_ref'] is None
        null=next(i for i in failed['validation_issues'] if i.get('constraint')=='canonical_null_required')
        assert null['field']=='clearing_date' and null['path'].endswith('/values/5/zh')
        checked=await broker.handle(run,token,'sap_final_report_validate',{'report':candidate,'acceptance_projection':projection,'tool_call_id':'corrected'})
        assert checked['ok'],checked.get('validation_issues')
        assert checked['validated_report']['validation_ref']
        contexts,envelope=broker.source_reassessment(run)
        assert envelope['population']['primary_call_id']=='primary'
        assert len(contexts)==1 and contexts[0]['row_count']==2
        assert not projection_issues(projection,contexts,definition())
        forged=copy.deepcopy(projection);forged['records'][0]['accounting_document']='FORGED'
        assert projection_issues(forged,contexts,definition())[0]['code']=='source_projection_key_mismatch'
        historical=contexts_from_run({'run_id':run,'result':{'tool_calls':broker.snapshot(run)[0]}})
        assert historical==contexts
        broker.assert_source_reassessment_current(run,validation_ref=checked['validation_ref'])
        assert store.list_harness_tool_calls(run)[:2]==originals
        assert projection['business_complete'] is False
        # A new owned source cannot reuse the old accepted mapping on handoff.
        seed(broker,store,run,'later',[row(Supplier='V1',AccountingDocument='D3')],main_plan())
        with pytest.raises(Exception,match='source_reassessment_required'):
            broker.assert_source_reassessment_current(run,validation_ref=checked['validation_ref'])
    asyncio.run(scenario())


@pytest.mark.parametrize('variant',['conflict','foreign_key','duplicate','missing_key','cross_source','dropped_filter','limited','partial'])
def test_unproven_auxiliary_evidence_remains_blocked(tmp_path,variant):
    broker,store,run,token,spec,projection,candidate=setup_population(tmp_path,'codex',variant)
    contexts,envelope=broker.source_reassessment(run)
    assert 'population' not in envelope
    assert projection_issues(projection,contexts,definition())


def test_mapping_tamper_cross_run_and_missing_source_cannot_recover_population(tmp_path):
    broker,store,run,*_=setup_population(tmp_path,'workbuddy')
    contexts,envelope=broker.source_reassessment(run);calls=broker.snapshot(run)[0]
    for key,value in [('run_id','other'),('binding','changed'),('primary_call_id','supplement'),('sources',{})]:
        changed=copy.deepcopy(envelope['population']);changed[key]=value
        result=effective_assessments(calls,envelope['receipts'],run_id=run,binding=envelope['binding'],population=changed)
        assert any(i['code']=='source_join_mapping_unproven' for c in result for i in c.get('issues',[]))
    assert contexts_from_run({'run_id':'different','result':{'tool_calls':calls}}) != contexts


@pytest.mark.parametrize('key,value',[('primary_call_id',[]),('sources',[]),('technical_key',None),
    ('primary_key_hashes',[None,None]),('question_digest',{}),('primary_key_hashes',['sha256:'+'a'*64]*2)])
def test_malformed_saved_mapping_fails_closed_even_with_recomputed_digest(tmp_path,key,value):
    from sap_business_agents_platform.source_semantics import digest
    broker,store,run,*_=setup_population(tmp_path,'codex')
    _,envelope=broker.source_reassessment(run);calls=broker.snapshot(run)[0]
    changed=copy.deepcopy(envelope['population']);changed[key]=value
    changed['receipt_ref']='population_'+digest({k:v for k,v in changed.items() if k!='receipt_ref'}).split(':')[-1]
    result=effective_assessments(calls,[],run_id=run,binding=envelope['binding'],population=changed)
    assert any(i['code']=='source_join_mapping_unproven' for c in result for i in c.get('issues',[]))


def test_null_feedback_is_value_free_precise_and_never_repairs_inputs(tmp_path):
    broker,store,run,token,spec,projection,candidate=setup_population(tmp_path,'codex')
    candidate['blocks'][0]['rows'][1]['values'][-1]={'zh':'','en':''}
    original=copy.deepcopy((candidate,projection))
    issues=visible_projection_issues(spec,projection,candidate)
    assert issues[0]['constraint']=='canonical_null_required'
    assert issues[0]['expected_type']=='null' and issues[0]['actual_kind']=='blank_string'
    assert 'both locale cells' in issues[0]['repair_action']
    assert (candidate,projection)==original


@pytest.mark.parametrize('provider',['codex','workbuddy'])
def test_v2_null_display_requires_owned_absence_not_a_generic_blank(tmp_path,provider):
    from sap_business_agents_platform.models import RunPresentation
    from sap_business_agents_platform.report_verification import projection_null_cells
    broker,store,run,token,spec,projection,candidate=setup_population(tmp_path,provider)
    candidate['schema_version']='2.0'
    ref=projection['records'][0]['evidence_refs'][0]
    for record,display in zip(projection['records'],candidate['blocks'][0]['rows']):
        display['values'][-1]={'zh':'','en':''}
        display['value_bindings']={'clearing_date':{'kind':'source','evidence_ref':ref,
            'source_key':dict(zip(('CompanyCode','FiscalYear','AccountingDocument','AccountingDocumentItem'),
                [record[k] for k in FIELDS[:4]])),'source_field':'ClearingDate'}}
    parsed=RunPresentation.model_validate(candidate)
    proof=projection_null_cells(broker,run,parsed)
    assert len(proof)==2
    original=copy.deepcopy((candidate,projection))
    assert not visible_projection_issues(spec,projection,candidate,source_null_cells=proof)
    assert visible_projection_issues(spec,projection,candidate)  # no host proof, no exception
    changed=copy.deepcopy(projection);changed['records'][0]['clearing_date']=''
    assert visible_projection_issues(spec,changed,candidate,source_null_cells=proof)
    # Non-null generic source fields cannot establish absence.
    candidate['blocks'][0]['rows'][0]['value_bindings']['clearing_date']['source_field']='AccountingDocumentType'
    assert (0,0,'clearing_date') not in projection_null_cells(broker,run,RunPresentation.model_validate(candidate))
    aliased=copy.deepcopy(original[0])
    aliased['blocks'][0]['columns'][-1]['key']='unrelated_fact'
    for display in aliased['blocks'][0]['rows']:
        display['value_bindings']['unrelated_fact']=display['value_bindings'].pop('clearing_date')
    assert not projection_null_cells(broker,run,RunPresentation.model_validate(aliased))
    candidate=original[0]
    result=asyncio.run(broker.handle(run,token,'sap_final_report_validate',{'report':candidate,'acceptance_projection':projection}))
    assert result['ok'],result.get('validation_issues')
    assert (candidate,projection)==original


def test_preflight_does_not_copy_all_output_enums_into_required_categories():
    manifest={'execution':{'steps':[{'executor':'sap_read','inputMapping':{'plan':main_plan()}}],
        'acceptance':{'sourceSemantics':definition()},'outputSchema':{'enum':['balance_carryforward','unknown']}}}
    assert not preflight_issues(manifest)
    manifest['execution']['acceptance']['sourceSemantics']['categories'].append('balance_carryforward')
    original=copy.deepcopy(manifest)
    issues=preflight_issues(manifest)
    assert issues[0]['required_categories']==['balance_carryforward']
    assert issues[0]['path'].endswith('/sourceSemantics/categories') and manifest==original


def test_campaign_preflight_rejects_incompatible_coverage_before_runtime_or_dispatch(tmp_path):
    from tests.test_agent_acceptance_campaigns import _seed_runnable,_Lifecycle,_Coordinator
    from sap_business_agents_platform.agent_acceptance_campaigns import AgentAcceptanceJobs
    from sap_business_agents_platform.agent_lifecycle import AgentLifecycleError
    from sap_business_agents_platform.config import Settings
    from sap_business_agents_platform.database import RunStore
    from sap_business_agents_platform.models import AgentAcceptanceCampaignRequest
    from sap_business_agents_platform.acceptance import agent_execution_digest,canonical_hash
    settings=Settings(repository_root=__import__('pathlib').Path(__file__).parents[1],data_root=tmp_path/'data')
    store=RunStore(settings.database_path);draft=_seed_runnable(store,tmp_path)
    package=store.get_agent_authoring_revision(draft['draft_id'],4)['package']
    package['manifest']['execution']['steps']=[{'executor':'sap_read','inputMapping':{'plan':main_plan()}}]
    package['manifest']['execution']['acceptance']['sourceSemantics']={**definition(),'categories':['balance_carryforward']}
    for key in ('trial','effective_trial'):
        draft['metadata'][key]['revision']=5
        draft['metadata'][key]['execution_digest']=agent_execution_digest(package['manifest'])
        draft['metadata'][key]['acceptance_contract_digest']=canonical_hash(package['manifest']['execution']['acceptance'])
    draft['revision']=5
    store.save_agent_authoring_draft(draft,package=package)
    class NoRuntime:
        def __getattr__(self,name):pytest.fail('Contract failure must precede Runtime access: '+name)
    jobs=AgentAcceptanceJobs(settings,store,_Lifecycle(),_Coordinator(),NoRuntime())
    request=AgentAcceptanceCampaignRequest(expectedRevision=5,requestId='incompatible-source',cases=[{'caseId':'one','input':{'company_code':'1710'}}])
    with pytest.raises(AgentLifecycleError) as error:jobs.start(draft['draft_id'],request)
    assert error.value.code=='agent_acceptance_contract_not_ready'
    assert any(i.get('required_categories')==['balance_carryforward'] for i in error.value.detail['issues'])
    assert store.list_agent_acceptance_campaigns(draft['draft_id'])==[] and jobs.tasks=={}
