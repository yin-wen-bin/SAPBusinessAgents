"""Storage round trips must preserve a checked definition; no model or SAP calls."""
import copy
import json
from types import SimpleNamespace

import pytest

from sap_business_agents_platform import work_assistant_candidates as wa
from sap_business_agents_platform.work_assistant import Records
from sap_business_agents_platform.work_assistant_tools import dumped, history_page
from sap_business_agents_platform.work_assistant_diagnostics import contract_digest
from tests.test_agent_authoring import _service, create


def setup(tmp_path):
    service,store,_=_service(tmp_path)
    draft=create(service)
    app=SimpleNamespace(agent_lifecycle=service)
    target={"kind":"agent","id":draft["draft_id"],"revision":draft["revision"]}
    package=store.get_agent_authoring_revision(target['id'],target['revision'])['package']
    schema=copy.deepcopy(package['manifest']['execution']['outputSchema'])
    # Intentionally neither lexical nor required-field order.
    props=schema['properties']
    props['z_last']={"type":"string","title":{"zh":"最后","en":"Last"}}
    props['a_first']={"type":"string","title":{"zh":"最先","en":"First"}}
    schema['properties']={k:props[k] for k in ['z_last',*list(package['manifest']['execution']['outputSchema']['properties']),'a_first']}
    labels={lang:[v['title'][lang] for v in schema['properties'].values()] for lang in ['zh','en']}
    proposal={"edits":[{"op":"replace","path":"/manifest/execution/outputSchema","value":schema},
                       {"op":"replace","path":"/manifest/outputs","value":labels}]}
    return app,target,proposal


def test_candidate_database_roundtrip_preserves_checked_schema_order(tmp_path):
    app,obj,p=setup(tmp_path)
    c=wa.prepare(app,obj,p)
    records=Records(app.agent_lifecycle.store)
    turn={'turnId':'storage-proof','sessionId':'s','status':'completed'}
    with records.store._connect() as db:
        db.execute("INSERT INTO work_assistant_turns(session_id,request_id,turn_id,input_hash,status,payload_json) VALUES('s','r','storage-proof','x','completed','{}')")
    records.update(turn,candidate=c)
    stored=json.loads(records.get('s','storage-proof')['candidate_json'])
    before=p['edits'][0]['value']['properties']
    after=stored['proposal']['edits'][0]['value']['properties']
    assert list(after)==list(before)
    saved=wa.apply(app,obj,stored)
    material=app.agent_lifecycle.store.get_agent_authoring_revision(obj['id'],saved['revision'])['package']
    assert list(material['manifest']['execution']['outputSchema']['properties'])==list(before)
    assert material['manifest']['outputs']==p['edits'][1]['value']


def test_output_titles_automatically_follow_schema_after_edit(tmp_path):
    app,obj,p=setup(tmp_path)
    p['edits'].pop()  # Do not require the model to maintain duplicated labels.
    c=wa.prepare(app,obj,p)
    saved=wa.apply(app,obj,c)
    package=app.agent_lifecycle.store.get_agent_authoring_revision(obj['id'],saved['revision'])['package']
    m=package['manifest']
    assert m['outputs']=={lang:[v['title'][lang] for v in m['execution']['outputSchema']['properties'].values()] for lang in ['zh','en']}


def test_changed_schema_order_cannot_reuse_a_verified_candidate(tmp_path):
    app,obj,p=setup(tmp_path)
    c=wa.prepare(app,obj,p)
    changed=json.loads(json.dumps(c,sort_keys=True))
    with pytest.raises(Exception,match='candidate_changed|storage_contract_changed'):
        wa.apply(app,obj,changed)
    assert app.agent_lifecycle.store.get_agent_authoring_draft(obj['id'])['revision']==obj['revision']


def test_history_can_supply_platform_stage_evidence_without_raw_proposals():
    evidence={'version':1,'stages':{'checked':{'status':'passed'},'stored':{'status':'failed'}},'storage_order_changed':True}
    row={'turnId':'t','message':'question','status':'completed','candidateDiagnostics':evidence,'candidate_json':'private-source'}
    page=history_page([row],{})
    result=json.loads(page['text'])[0]
    assert result['candidateDiagnostics']==evidence
    assert 'candidate_json' not in result


def test_actual_staged_manifest_corruption_rolls_back_before_commit(tmp_path,monkeypatch):
    app,obj,p=setup(tmp_path)
    service=app.agent_lifecycle
    c=wa.prepare(app,obj,p)
    draft=service.store.get_agent_authoring_draft(obj['id'])
    from pathlib import Path
    file=Path(draft['path'])/'agent.json'
    original=file.read_bytes()
    write=service._write_package
    def reorder(directory,package,**kwargs):
        write(directory,package,**kwargs)
        q=directory/'agent.json'
        q.write_text(json.dumps(json.loads(q.read_bytes()),sort_keys=True),encoding='utf-8')
    monkeypatch.setattr(service,'_write_package',reorder)
    with pytest.raises(ValueError,match='agent_storage_contract_changed'):
        wa.apply(app,obj,c)
    assert service.store.get_agent_authoring_draft(obj['id'])['revision']==obj['revision']
    assert file.read_bytes()==original


def test_candidate_storage_fault_rolls_back_record_update(tmp_path,monkeypatch):
    app,obj,p=setup(tmp_path)
    c=wa.prepare(app,obj,p);records=Records(app.agent_lifecycle.store)
    with records.store._connect() as db:
        db.execute("INSERT INTO work_assistant_turns(session_id,request_id,turn_id,input_hash,status,payload_json) VALUES('s','r','fault','x','completed','{}')")
    monkeypatch.setattr('sap_business_agents_platform.work_assistant.dumped',lambda v,**kw:dumped(v))
    with pytest.raises(ValueError,match='storage_contract_changed'):
        records.update({'turnId':'fault','status':'completed'},candidate=c)
    assert records.get('s','fault')['candidate_json'] is None
    assert records.get('s','fault')['payload_json']=='{}'


def test_actual_database_revision_corruption_is_not_reported_as_verified_save(tmp_path,monkeypatch):
    from sap_business_agents_platform import database
    from sap_business_agents_platform.work_assistant import Assistant
    app,obj,p=setup(tmp_path)
    c=wa.prepare(app,obj,p);store=app.agent_lifecycle.store
    state=SimpleNamespace(settings=app.agent_lifecycle.settings,store=store,agent_lifecycle=app.agent_lifecycle)
    assistant=Assistant(state,runtime=object())
    turn={'turnId':'post-save','sessionId':'s','target':obj,'status':'running'}
    with store._connect() as db:
        db.execute("INSERT INTO work_assistant_turns(session_id,request_id,turn_id,input_hash,status,payload_json) VALUES('s','r','post-save','x','running','{}')")
    dump=database._dump
    monkeypatch.setattr(database,'_dump',lambda value:json.dumps(value,sort_keys=True) if isinstance(value,dict) and 'manifest' in value else dump(value))
    assistant.commit(turn,'post-save',c)
    assert turn['applied'] and turn['resultRevision']==obj['revision']+1
    assert turn['readback']=='mismatch' and turn['editOutcome']=='verification_incomplete'


@pytest.mark.parametrize('provider',['codex','workbuddy'])
def test_legacy_stage_evidence_explains_the_transition_without_rewriting_history(tmp_path,provider):
    app,obj,p=setup(tmp_path)
    c=wa.prepare(app,obj,p)
    saved=wa.apply(app,obj,c)
    store=app.agent_lifecycle.store
    # Reconstruct a historical record produced by the old canonical serializer.
    original=copy.deepcopy(c);original.pop('storage_diagnostics')
    stored=json.loads(json.dumps(original,sort_keys=True))
    with store._connect() as db:
        row=db.execute('select package_json from agent_authoring_revisions where draft_id=? and revision=?',(obj['id'],saved['revision'])).fetchone()
        historical=json.dumps(json.loads(row[0]),sort_keys=True)
        db.execute('update agent_authoring_revisions set package_json=? where draft_id=? and revision=?',(historical,obj['id'],saved['revision']))
    receipt={'resultRevision':saved['revision'],'target':obj}
    before=store.get_agent_authoring_revision(obj['id'],saved['revision'])
    evidence=wa.candidate_diagnostics(app,stored,original=original,receipt=receipt)
    assert evidence['storage_order_changed'] is True
    assert [evidence['stages'][s]['status'] for s in ['checked','stored','saved']]==['passed','failed','failed']
    assert wa.readback(app,receipt,c)=='mismatch'
    assert store.get_agent_authoring_revision(obj['id'],saved['revision'])==before
    missing=wa.candidate_diagnostics(app,stored,receipt=receipt)
    assert missing['storage_order_changed'] is None
    assert missing['stages']['checked']['available'] is False
    # The existing history tool must deliver the evidence to the next model
    # turn, without turning a historical statement into a validation receipt.
    from sap_business_agents_platform.work_assistant_task import WorkTask
    from sap_business_agents_platform.work_assistant_sessions import relevant_history
    state=SimpleNamespace(settings=app.agent_lifecycle.settings,agent_lifecycle=app.agent_lifecycle,store=store)
    records=Records(store,state)
    parent={'turnId':'legacy','target':obj,'status':'completed','message':'edit','answer':'previously checked'}
    ack={'turnId':'saved','target':obj,'sourceTurnId':'legacy','status':'completed','applied':True,
         'resultRevision':saved['revision'],'readback':'matched'}
    with store._connect() as db:
        for index,(payload,candidate) in enumerate([(parent,stored),(ack,None)]):
            db.execute('insert into work_assistant_turns(session_id,request_id,turn_id,input_hash,status,payload_json,candidate_json) values(?,?,?,?,?,?,?)',
                ('s',str(index),payload['turnId'],'x','completed',dumped(payload),dumped(candidate) if candidate else None))
    WorkTask(state,'s',obj).put('legacy.json',{'candidate':original})
    with store._connect() as db:raw_before=list(db.execute("select payload_json,candidate_json from work_assistant_turns where session_id='s' order by sequence"))
    history=records.session('s')
    actual=history[-1]['candidateDiagnostics']
    assert actual['storage_order_changed'] is True and actual['stages']['saved']['status']=='failed'
    transcript=relevant_history(history,{**obj,'revision':saved['revision']},'How to prevent recurrence?')
    assert transcript[0]['last_save']['diagnostics']['stages']['saved']['status']=='failed'
    public=json.loads(history_page(history,{'turn_id':'saved'})['text'])[0]
    assert public['candidateDiagnostics']['stages']['checked']['status']=='passed'
    with store._connect() as db:assert list(db.execute("select payload_json,candidate_json from work_assistant_turns where session_id='s' order by sequence"))==raw_before
    import asyncio
    from sap_business_agents_platform.work_assistant import Assistant, Message
    from tests.test_work_assistant_flow import Script, finish
    runtime=Script(provider,[{'action':'tool','name':'history_read','arguments':{'turn_id':'saved'}},
        {'action':'answer','text':'The checked representation passed; storage changed the order and the saved representation failed.'}])
    assistant=Assistant(state,runtime=runtime)
    query=Message(sessionId='s',requestId='diagnose',message='How can this recurrence be prevented?',
        context={**obj,'revision':saved['revision']},target={**obj,'revision':saved['revision']})
    reply=asyncio.run(finish(assistant,query))
    assert reply['status']=='completed'
    delivered=json.dumps(runtime.calls[-1][1])
    assert 'candidateDiagnostics' in delivered and 'storage_order_changed' in delivered
    assert 'checked' in delivered and 'stored' in delivered and 'saved' in delivered
    assert store.get_agent_authoring_draft(obj['id'])['revision']==saved['revision']


def test_schema_order_is_semantic_but_ordinary_object_order_is_not():
    schema={'properties':{'z':{'type':'string'},'a':{'type':'integer'}}}
    assert contract_digest(schema)!=contract_digest(json.loads(json.dumps(schema,sort_keys=True)))
    assert contract_digest({'title':{'zh':'标题','en':'Title'}})==contract_digest({'title':{'en':'Title','zh':'标题'}})
