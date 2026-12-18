"""No SDK, credentials or external connections; immutable saved input + isolated DB."""
import asyncio
import json
import os
import re
import shutil
from pathlib import Path
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from sap_business_agents_platform import runtime_input_control as controls
from sap_business_agents_platform.numeric_aggregation import stock_decision, saved_quantity_review
from sap_business_agents_platform.engine import RunCoordinator, RunExecutionError
from sap_business_agents_platform.sdk_manager import SDKManagerError
from tests.test_platform_report_delivery import case
from tests.test_workbuddy_post_use_auth_sync import fixture

OLD = 'run_2cf69434745f4e70'

def replay(tmp_path):
    folder = os.environ.get('SAPBA_STOCK_REPLAY_ROOT')
    if not folder:
        pytest.skip('saved local evidence not available')
    source = Path(folder).resolve()
    broker, store, _, _ = case(tmp_path, 'workbuddy', opened=False)
    db = sqlite3.connect((source/'platform.sqlite3').as_uri()+'?mode=ro', uri=True)
    try:
        db.execute("pragma query_only=on")
        db.execute("BEGIN")
        with store._connect() as dest:
            for name in ('runs','events','harness_state','harness_tool_calls'):
                rows = db.execute('SELECT * FROM '+name+' WHERE run_id=? ORDER BY rowid',(OLD,))
                cols = [c[0] for c in rows.description]
                dest.executemany('INSERT INTO '+name+' ('+','.join(cols)+') VALUES ('+','.join('?' for _ in cols)+')',rows)
    finally:
        db.close()
    for c in store.list_harness_tool_calls(OLD):
        if c['tool_name']=='sap_query_execute' and c.get('evidence_ref'):
            ref=c['evidence_ref']
            assert re.fullmatch('ev_[0-9a-f]{24}',ref)
            evidence=broker.settings.data_root/'harness'/OLD/'evidence'
            assert evidence.is_relative_to(tmp_path)
            evidence.mkdir(parents=True,exist_ok=True)
            for suffix in ('.json','.meta.json'):
                shutil.copyfile(source/'harness'/OLD/'evidence'/(ref+suffix),evidence/(ref+suffix))
            broker._read_evidence(OLD,ref)
    shutil.copyfile(source/'harness'/OLD/'report-contract.json',evidence.parent/'report-contract.json')
    return broker,store,store.get_run(OLD),store.get_harness_state(OLD)

def test_auth_resume_saved_review_and_choices(tmp_path):
    broker,store,record,state = replay(tmp_path)
    first = state['clarification_history'][0]
    item=state['input_control']
    assert controls.bind_choices(first['question'], 'A') == []
    chosen=controls.bind_choices(first['question'],'1:A;2:A')
    assert len(chosen)==2
    raw = 'EWMS4-02的库存有多少？\nAdditional user information / 用户补充：1:A;2:A'
    for option,allowed in [('1:A;2:A',True),('1:A;2:B',False),('1:B;2:A',False)]:
        current={**first,'resolution':'processing','answer':option,
                 'selections':controls.bind_choices(first['question'],option)}
        assert bool(stock_decision(SimpleNamespace(run_id=OLD,query=raw.replace('1:A;2:A',option)),
                {'input_control':current},[])) is allowed
    assert controls.bind_choices(item['question'],'A')[0]['key']=='A'
    result=saved_quantity_review(broker,record,item['id'])
    assert result['rows']==[4] and result['blocks'][0]['entries'][0]['value']['zh']=='18384 PC'
    assert store.get_harness_state(OLD)==state and store.get_run(OLD)==record
    with pytest.raises(ValueError):saved_quantity_review(broker,record,'input_old')
    store.update_harness_state(OLD,{'cleanup_incomplete':True})
    with pytest.raises(ValueError):saved_quantity_review(broker,record,item['id'])
    print("Verified saved review without requery", result['rows'], result['blocks'][0]['entries'][0]['value']['zh'])

@pytest.mark.parametrize("mode", ["success","timeout","revision","cleanup","site"])
def test_user_recheck_only_same_binding(tmp_path,mode):
    async def run():
        auth,adapter,_ = await fixture(tmp_path)
        snap=auth.bind('workbuddy',{'provider_id':'workbuddy'})
        account=auth._account('workbuddy')
        account.update(status='check_failed',authenticated=None,failure_code='runtime_authentication_check_timeout',
            last_check_diagnostic={'phase':'verifying_installation','cleanup_complete':mode!='cleanup'})
        if mode=='revision':snap['authentication_binding_revision']+=1
        if mode=='site':snap['service_site_digest']='other'
        original=adapter.check
        async def timeout(**_):
            adapter.check_diagnostic={'phase':'verifying_installation'}
            raise TimeoutError()
        adapter.check=AsyncMock(side_effect=timeout if mode=='timeout' else original)
        if mode=='success':
            await auth.verify_input_resume(snap)
            await auth.verify_input_resume(snap)
            assert adapter.check.await_count==1 and account['authenticated'] is True
        else:
            with pytest.raises(SDKManagerError) as exc:await auth.verify_input_resume(snap)
            assert adapter.check.await_count==int(mode=='timeout')
            if mode=='timeout':
                assert exc.value.code=='runtime_authentication_check_timeout'
                assert exc.value.detail['phase']=='verifying_installation'
    asyncio.run(run())

def test_coordinator_saved_review_preserves_history(tmp_path):
    from contextlib import asynccontextmanager
    broker, store, record, state = replay(tmp_path)
    item = state['input_control']
    coordinator = RunCoordinator.__new__(RunCoordinator)
    coordinator.store = store
    coordinator._active_execution_tasks = {}
    coordinator._schedule_run = AsyncMock()
    checked = []
    @asynccontextmanager
    async def use(provider, snapshot):
        assert provider == 'workbuddy' and snapshot == record.runtime.model_dump(mode='json')
        yield
    auth = SimpleNamespace(use=use, verify_input_resume=AsyncMock(), assert_binding=lambda p, s: None)
    env = SimpleNamespace(assert_operation=lambda s, op: checked.append(op))
    coordinator.planner = SimpleNamespace(manager=SimpleNamespace(
        authentication_service=auth, workbuddy=SimpleNamespace(environment=env)))
    result = asyncio.run(coordinator.review_saved_quantity(OLD, item['id'], broker))
    assert result['rows'] == [4] and checked == ['free_query']
    auth.verify_input_resume.assert_awaited_once()
    coordinator._schedule_run.assert_not_awaited()
    assert store.get_harness_state(OLD) == state and store.get_run(OLD) == record

def test_timeout_before_consume_preserves_answer_and_remaining_clock(tmp_path):
    broker,store,record,state=replay(tmp_path)
    item=state['input_control']
    waiting={**item,'status':'waiting'}
    clock={**state['execution_clock'],'mode':'waiting','waiting_started_at':item['created_at']}
    store.update_harness_state(OLD,{'input_control':waiting,'execution_clock':clock})
    from sap_business_agents_platform.models import RunStatus
    store.update_run(OLD,status=RunStatus.waiting_input,query=record.query.rsplit('\n',1)[0])
    coordinator=RunCoordinator.__new__(RunCoordinator)
    coordinator.store=store
    coordinator.normalizer=SimpleNamespace(strip_text=str.strip)
    coordinator._require_harness_history=lambda _:None
    coordinator.secret_protector=None
    check=AsyncMock(side_effect=SDKManagerError('timeout',code='runtime_authentication_check_timeout',
                        detail={'phase':'verifying_installation'}))
    coordinator.planner=SimpleNamespace(manager=SimpleNamespace(authentication_service=SimpleNamespace(verify_input_resume=check)))
    coordinator._schedule_run=AsyncMock()
    async def scenario():
        with pytest.raises(RunExecutionError) as error:
            await coordinator.provide_input(OLD,'A',input_request_id=item['id'])
        assert error.value.code=='runtime_authentication_check_timeout'
        assert controls.pending(store,OLD)==waiting and store.get_harness_state(OLD)['execution_clock']==clock
        coordinator._schedule_run.assert_not_awaited()
        check.side_effect=None
        assert await coordinator.provide_input(OLD,'A',input_request_id=item['id'])=='clarification'
        with pytest.raises(RunExecutionError):
            await coordinator.provide_input(OLD,'A',input_request_id=item['id'])
        coordinator._schedule_run.assert_awaited_once()
        now=store.get_harness_state(OLD)
        assert now['execution_clock']['elapsed_seconds']==clock['elapsed_seconds']
        assert now['input_control']['selections'][0]['key']=='A'
    asyncio.run(scenario())
