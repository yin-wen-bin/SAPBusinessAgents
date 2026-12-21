"""Acceptance tests for hot switching with simulated providers and isolated SQLite stores."""
import asyncio
import json
import sqlite3
import statistics
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sap_business_agents_platform import mail_service, mail_routes, mail_transport
from sap_business_agents_platform.app import create_app
from sap_business_agents_platform.integrations import IntegrationGateway, IntegrationError, IntegrationStateStore
from sap_business_agents_platform.models import RunResult, RunCreate
from sap_business_agents_platform.plugins import PluginManager, PluginError, official_plugin_manifests
from sap_business_agents_platform.read_capabilities import CORE_PLUGIN_IDS
from sap_business_agents_platform.workflows import workflow_digest
from tests.test_platform_runtime import _settings, FakePlanner, FakeEmbeddedProvider
from tests.test_integrations import _gateway, _LocalPlugins, _SDKManager, _FakeAdapter
from tests.test_platform_mail import (
    gateway, mock, create, run, workflow_for, app_fixture, pending_action, approval, LETTER,
)


def test_core_three_real_app_restarts_and_rescan_preserve_registry(tmp_path):
    settings=_settings(tmp_path)
    state=settings.plugin_state_path
    state.parent.mkdir(parents=True,exist_ok=True)
    assert not state.exists()
    def write_flags(value):
        payload={"schema_version":2,"enabled":dict.fromkeys(CORE_PLUGIN_IDS,value),"installations":{},"migrated":["quality-eval"]}
        state.write_text(json.dumps(payload),encoding="utf-8")
        return state.stat().st_mtime_ns,state.read_bytes()
    before=write_flags(False)
    def check(plugins):
        assert len(plugins)==4 and {p['plugin_id'] for p in plugins}==CORE_PLUGIN_IDS
        assert all(p['enabled'] and not p['managed'] and not p['can_disable'] and p['version']==app.version for p in plugins)
    for cycle in range(3):
        app=create_app(settings, planner=FakePlanner(),embedded_provider=FakeEmbeddedProvider())
        with TestClient(app) as client:
            check(client.get("/api/plugins").json())
            assert before==(state.stat().st_mtime_ns,state.read_bytes())
            if cycle==1:
                for flag in [True,False]:
                    before=write_flags(flag)
                    result=client.post("/api/plugins/rescan")
                    assert result.status_code==200
                    check(result.json()['items'])
                    assert (state.stat().st_mtime_ns,state.read_bytes())==before
        assert before==(state.stat().st_mtime_ns,state.read_bytes())

def test_old_cache_cannot_promote_non_mail_and_real_binding_survives(tmp_path):
    gateway,adapter=_gateway(tmp_path)
    external=asyncio.run(gateway.list_catalog())[1]
    saved=asyncio.run(gateway.connect(external['catalog_id']))['connection']
    binding=asyncio.run(gateway.bind_tool(saved["connection_id"],"mail.v1","send",native_server="outlook-email", native_tool="send_mail",enabled=True))
    original=saved['metadata']['catalog_snapshot']
    for item in original['tools']:
        item.pop('mail_operation',None)
    original['capabilities']=[{"capability":"mail.v1","operations":["send","read","search"]}]
    gateway.state.upsert_connection(saved)
    bad={**saved,'display_name':'Sites','native_id':'sites','connection_id':'stale','catalog_id':'stale',
         'metadata':{'catalog_snapshot':{**original,'name':'Sites','native_id':'sites','tools':[{'native_tool':'get_page','description':'email message'}]}}}
    gateway.state.upsert_connection(bad)
    restart=IntegrationGateway(_LocalPlugins(), _SDKManager(), gateway.state,[adapter])
    summaries=restart.mail_connections(True)
    assert len(summaries)==1 and summaries[0]['connection_id']==saved['connection_id']
    assert not summaries[0]['bindings'][0]['requires_review']
    assert [b['binding_id'] for b in asyncio.run(restart.workflow_catalog())['bindings']]==[binding['binding_id']]
    assert gateway.state.get_connection("stale")["metadata"]==bad["metadata"]
    assert gateway.state.get_binding(binding["binding_id"])==binding
    assert not adapter.invocations

def test_simultaneous_send_confirmation_and_contract_drift(tmp_path,monkeypatch):
    gateway,adapter=_gateway(tmp_path)
    async def exercise():
        external=(await gateway.list_catalog())[1]
        account=(await gateway.connect(external["catalog_id"]))["connection"]
        binding=await gateway.bind_tool(account["connection_id"],"mail.v1","send", native_server="outlook-email",native_tool="send_mail",enabled=True)
        draft={"to":["simulated@example.invalid"],"subject":"Check","body_text":"Unit test only"}
        action=gateway.create_mail_draft("test",draft,binding_id=binding["binding_id"])
        original=adapter.invoke_exact
        async def slow(*args):
            await asyncio.sleep(.05)
            return await original(*args)
        monkeypatch.setattr(adapter,'invoke_exact',slow)
        async def approve():
            return await gateway.decide_mail_action(action["action_id"],decision="approve",expected_draft_digest=action["draft_digest"],actor="qa")
        results=await asyncio.gather(approve(),approve(),return_exceptions=True)
        assert sum(isinstance(r,dict) and r['status']=='sent' for r in results)==1
        assert sum(isinstance(r,IntegrationError) and r.code=='integration_action_in_progress' for r in results)==1
        assert len(adapter.invocations)==1 and (await approve())["status"]=="sent"
        assert len(adapter.invocations)==1
        adapter.contract['input_schema']['properties']['cc']['minItems']=1
        directory=await gateway.workflow_catalog(force_refresh=True)
        assert not directory['bindings']
        assert gateway.mail_connections(True)[0]['bindings'][0]['requires_review']
        assert gateway.state.get_binding(binding["binding_id"])==binding
    asyncio.run(exercise())


def test_switch_sdk_provider_while_using_same_snapshot(tmp_path,gateway,mock):
    cid=create(gateway)["connection_id"]
    flow=workflow_for(gateway,cid)
    class Adapter(_FakeAdapter):
        def __init__(self,key):
            super().__init__()
            self.provider_id=key
            self.backend_id=key+"-embedded"
        def describe_capabilities(self):
            return {**super().describe_capabilities(),"runtime_provider_id":self.provider_id}
    class Manager:
        def __init__(self,key):self.key=key
        def list(self):return [{"id":self.key,"is_default":True}]
    for key in ("codex","workbuddy","offline"):
        adapter=Adapter(key)
        alternate=IntegrationGateway(_LocalPlugins(),Manager(key),gateway.state,[] if key=="offline" else [adapter])
        assert [item["runtime_provider_id"] for item in alternate.runtime_adapters()]==([] if key=="offline" else [key])
        assert workflow_for(alternate,cid)==flow
        assert alternate.mail.get(cid)["ready"]
        app=app_fixture(tmp_path/key,alternate)
        with TestClient(app) as client:
            rid="stable-"+key
            store=app.state.store
            store.create_run(rid,RunCreate(mode="workflow",workflowId=flow["id"]))
            store.save_workflow_snapshot(rid,flow)
            result=RunResult(run_id=rid,mode="workflow",workflow_id=flow["id"],workflow_revision=workflow_digest(flow))
            inputs=run(app.state.coordinator._execute_workflow_integration_inputs(rid,flow,{},result))
            assert inputs["message"]["purchase_order"]=="4500000001"
        assert not adapter.invocations
    assert [e[0] for e in mock]==["test","search","read","search","read","search","read"]
    assert {e[1] for e in mock}=={"alice@qq.com"}
def test_twenty_platform_accounts_one_summary(tmp_path,gateway,mock,record_property):
    expected={create(gateway,"account"+str(i))["connection_id"] for i in range(20)}
    before=list(mock)
    app=app_fixture(tmp_path,gateway)
    with TestClient(app) as client:
        elapsed=[]
        for _ in range(7):
            start=time.perf_counter()
            resp=client.get("/api/plugins/mail/providers")
            elapsed.append(round((time.perf_counter()-start)*1000,2))
            assert resp.status_code==200 and len(resp.json()["items"])==7
        start=time.perf_counter()
        resp=client.get("/api/plugins/connections?capability=mail.v1&include_bindings=true")
        batch=round((time.perf_counter()-start)*1000,2)
        assert resp.status_code==200,resp.status_code
        items=resp.json()["items"]
        assert {i["connection_id"] for i in items}==expected and len(items)==20
        assert all(len(i["bindings"])==3 and i["origin"]=="platform" and not i["runtime_provider_id"] and i["workflow_reference_count"]==0 for i in items)
        assert "test-pass-" not in resp.text and "encrypted" not in resp.text and "password" not in resp.text
        assert before==mock and len(mock)==20
        record_property('timing', json.dumps({"provider_ms":elapsed,"median":statistics.median(elapsed),"summary_ms":batch,"accounts":len(items),"response_bytes":len(resp.content),"external_calls":0},indent=2))
        assert max(elapsed)<500



def error(code, f, *args, **kwargs):
    with pytest.raises(IntegrationError) as caught:
        f(*args, **kwargs)
    assert caught.value.code == code


def switch(g, enabled):
    value = g.mail.switch(enabled, g.mail.status()["revision"])
    assert value["enabled"] is enabled
    return value


def test_iso_001_002_015_controls_and_impact(tmp_path, gateway, mock, monkeypatch):
    app = app_fixture(tmp_path, gateway)
    first = pending_action(gateway)
    flow = workflow_for(gateway, first["connection_id"])
    monkeypatch.setattr(app.state.workflows, "list", lambda *, capability=None: [flow])
    with TestClient(app) as client:
        store = app.state.store
        monkeypatch.setattr(store, "list_workflow_drafts",
                            lambda: [SimpleNamespace(status="draft", draft_id="edit", workflow=flow)])
        monkeypatch.setattr(store, "list_recoverable_runs",
                            lambda: [SimpleNamespace(mode="workflow", run_id="active")])
        monkeypatch.setattr(store, "get_workflow_snapshot", lambda rid: flow)
        url = "/api/plugins/mail/state"
        origin = {"Origin": list(app.state.settings.local_ui_origins)[0]}
        token = client.get("/api/security/csrf", headers=origin).json()["csrf_token"]
        headers = {**origin, "X-SAPBA-CSRF": token}
        state = client.get(url).json()
        assert state["available"] and state["enabled"]
        assert {i["kind"] for i in state["impact"]["items"]} == {"draft","running","published","pending_approval"}
        payload = dict(enabled=False, revision=state["revision"], impact_digest=state["impact"]["digest"])
        assert client.put(url, headers=origin, json=payload).status_code == 403
        assert client.put(url, headers={**headers, "Origin": "https://invalid.example"}, json=payload).status_code == 403
        before = workflow_digest(flow)
        assert client.get(url).json() == state
        approval(gateway, first, "reject")
        assert client.put(url, headers=headers, json=payload).status_code == 409
        payload["impact_digest"] = client.get(url).json()["impact"]["digest"]
        with ThreadPoolExecutor(2) as pool:
            codes = list(pool.map(lambda _: client.put(url, headers=headers, json=payload).status_code, range(2)))
        assert sorted(codes) == [200,409]
        assert workflow_digest(flow) == before and not client.get(url).json()["available"]
        assert client.get("/api/plugins/mail/bindings").json()["items"] == []
        assert client.get("/api/plugins/connections?capability=mail.v1").json()["service"]["enabled"] is False
        assert client.get("/api/plugins/mail/providers").status_code == 409
        assert client.post("/api/plugins/mail/accounts/validate", headers=headers, json={}).status_code == 409
        assert client.get("/api/plugins").status_code == 200
        assert len(mock) == 1


def test_iso_003_004_accounts_restart(tmp_path, gateway, mock):
    a,b = (create(gateway, v)["connection_id"] for v in ("a","b"))
    gateway.mail.enable(a, False)
    original = gateway.state.list_connections(), gateway.state.list_bindings()
    switch(gateway, False)
    restart = IntegrationGateway(_LocalPlugins(), _SDKManager(), IntegrationStateStore(gateway.state.path), [])
    assert not restart.mail.status(initialize=True)["available"] and restart.mail._service is None
    assert len(restart.mail_connections()) == 2
    assert switch(restart, True)["available"]
    assert original == (restart.state.list_connections(),restart.state.list_bindings())
    assert not restart.mail.get(a)["enabled"] and restart.mail.get(b)["ready"]
    error("connection_required", run, restart.mail.execute(a,"test",{}))
    error("connection_required", run, restart.mail.execute(a,"read",{"message_id":"found"},{"workflow_run_id":"wf"}))
    assert run(restart.mail.execute(b, "read", {"message_id":"found"},{"workflow_run_id":"wf"}))["message_id"] == "found"
    assert restart.create_mail_draft("wf", {**LETTER,"body_text":"test"})["status"] == "draft"
    assert [entry[:2] for entry in mock] == [("test","a@qq.com"),("test","b@qq.com"),("read","b@qq.com")]


@pytest.mark.parametrize("mode", ["app", "http_mcp", "hosted"])
def test_iso_005_006_shared_runtime(tmp_path, monkeypatch, mode):
    g, adapter = _gateway(tmp_path)
    external = run(g.list_catalog())[1]
    c = run(g.connect(external["catalog_id"]))["connection"]
    cid = c["connection_id"]
    if mode == "http_mcp":
        c["metadata"].update(setup_mode="http_mcp")
        c["metadata"]["catalog_snapshot"]["tools"].append({"native_tool":"read_file"})
    if mode == "hosted":
        c["metadata"]["runtime_managed_auth"] = True
    g.state.upsert_connection(c)
    binding = run(g.bind_tool(cid, "mail.v1", "send", native_server="outlook-email",native_tool="send_mail",enabled=True))
    def never(*args):
        pytest.fail("Shared SDK setting changed")
    monkeypatch.setattr(adapter, "set_enabled", never)
    for flag in (False,True):
        saved = run(g.set_connection_enabled(cid, flag))
        assert saved["enabled"] is flag and saved["metadata"] == c["metadata"]
    switch(g,False)
    assert not run(g.workflow_catalog(force_refresh=True))["bindings"]
    for call in [g.list_catalog(capability="mail.v1"), g.refresh_connection(cid), g.authenticate_connection(cid),
                 g.invoke_binding(binding["binding_id"],{}), g.create_setup_draft({}),
                 g.connect(external["catalog_id"]),g.set_connection_enabled(cid,False)]:
        error("mail_disabled",run,call)
    assert not adapter.invocations
    switch(g,True)
    assert g.state.get_binding(binding["binding_id"]) == binding
    assert g.state.get_connection(cid)["metadata"] == c["metadata"]


def test_iso_007_008_014_staged_and_readonly(gateway, mock):
    pending = pending_action(gateway)
    data = {"provider":"qq","address":"b@qq.com","password":"test-pass-b"}
    staged = run(gateway.mail.validate(data))
    service = gateway.mail._service
    previous = list(mock)
    switch(gateway,False)
    assert not service.pending and not service.sessions and not service.enabled
    for operation, args in [(gateway.create_mail_draft, ("x", LETTER)), (approval,(gateway,pending)),
          (gateway.state.edit_draft,(pending["action_id"], LETTER,pending["draft_digest"]))]:
        error("mail_disabled", operation, *args)
    assert gateway.state.list_actions("workflow-run")[0]["draft"] == pending["draft"]
    assert approval(gateway,pending,"reject")["status"] == "rejected"
    switch(gateway,True)
    error("mail_session_expired",gateway.mail.save,staged)
    error("mail_disabled",run,service.validate(data))
    assert mock == previous
    for _ in range(5):
        old = gateway.mail._service
        switch(gateway,False)
        assert old.pool._shutdown and not old.pending
        switch(gateway,True)
        assert gateway.mail._service is not old
    assert len(gateway.state.list_connections()) == 1


@pytest.mark.parametrize("boundary", ["before","claimed","submitted","unknown"])
def test_iso_009_010_send_boundaries(gateway, mock, monkeypatch, boundary):
    task = pending_action(gateway)
    claim = gateway.state.claim_mail_send
    calls = []
    def claim_and_disable(*args, **kwargs):
        action = claim(*args, **kwargs)
        switch(gateway, False)
        return action
    def transport(*args):
        calls.append(args[2])
        switch(gateway, False)
        if boundary == "unknown":
            raise OSError
        return {"delivery":"accepted"}
    monkeypatch.setattr(mail_transport,"protocol_call",transport)
    if boundary == "before":
        switch(gateway, False)
    if boundary == "claimed":
        monkeypatch.setattr(gateway.state,"claim_mail_send",claim_and_disable)
    if boundary == "unknown":
        error("integration_send_outcome_unknown",approval,gateway,task)
    elif boundary == "submitted":
        assert approval(gateway,task)["status"] == "accepted"
    else:
        error("mail_disabled",approval,gateway,task)
    assert not gateway.mail.status()["enabled"]
    switch(gateway,True)
    g = IntegrationGateway(_LocalPlugins(),_SDKManager(),gateway.state,[])
    expected = dict(before="pending_approval",claimed="failed",submitted="accepted",unknown="send_outcome_unknown")[boundary]
    assert g.state.get_action(task["action_id"])["status"] == expected
    if boundary == "unknown":
        error("integration_send_outcome_unknown",approval,g,task)
    elif boundary != "before":
        assert approval(g,task)["status"] == expected
    with g.state._connect() as db:
        rows = db.execute("SELECT status FROM mail_delivery_attempts").fetchall()
        assert [row[0] for row in rows] == ([] if boundary=="before" else [expected])
    assert calls == ([] if boundary in {"before","claimed"} else ["send"])


def test_iso_011_recheck_after_reactivation(gateway, mock):
    task = pending_action(gateway)
    cid = task["connection_id"]
    switch(gateway,False)
    c = gateway.state.get_connection(cid)
    gateway.state.upsert_connection({**c, "auth_status":"expired"})
    switch(gateway,True)
    error("connection_required",approval,gateway,task)
    assert not gateway.mail.get(cid)["ready"]
    assert not run(gateway.workflow_catalog())["bindings"] and len(mock)==1


@pytest.mark.parametrize("fault", ["pool", "migration", "routes", "import"])
def test_iso_012_013_014_initialization(tmp_path, gateway, monkeypatch, fault):
    switch(gateway,False)
    def fail(*args,**kwargs):
        raise RuntimeError("sensitive-error-value")
    with monkeypatch.context() as patch:
        if fault=="pool":
            patch.setattr(mail_service,"ThreadPoolExecutor",fail)
        elif fault=="migration":
            patch.setattr(mail_service,"MIGRATION","BEGIN IMMEDIATE; CREATE TABLE fail_example(x); INVALID; COMMIT;")
        elif fault=="import":
            patch.delattr(mail_service,"PlatformMailService")
        else:
            patch.setattr(mail_routes,"register",fail)
        g = IntegrationGateway(_LocalPlugins(),_SDKManager(),IntegrationStateStore(gateway.state.path),[])
        app = app_fixture(tmp_path,g)
        with TestClient(app) as client:
            assert client.get("/api/health").is_success and len(client.get("/api/plugins").json())==4
            assert not client.get("/api/plugins/mail/state").json()["enabled"] and not g.mail._service
            result = switch(g, True)
            assert not result["available"] and "sensitive-error" not in json.dumps(result)
            with g.state._connect() as db:
                assert db.execute("SELECT name FROM sqlite_master WHERE name='fail_example'").fetchone() is None
            assert client.get("/api/plugins").is_success and not run(g.workflow_catalog())["bindings"]
            patch.undo()
            origin = {"Origin":list(app.state.settings.local_ui_origins)[0]}
            token = client.get("/api/security/csrf",headers=origin).json()["csrf_token"]
            retry = client.put("/api/plugins/mail/state",headers={**origin,"X-SAPBA-CSRF":token},
                               json={"enabled":True,"revision":result["revision"]})
            assert retry.json()["available"] and len(client.get("/api/plugins/mail/providers").json()["items"]) == 7


def test_iso_015_unreadable_or_readonly_state(gateway,mock):
    create(gateway)
    with gateway.state._connect() as db:
        db.execute("CREATE TRIGGER locked BEFORE UPDATE ON mail_extension_state BEGIN SELECT RAISE(ABORT, 'disk'); END")
    error("mail_state_write_failed",switch,gateway,False)
    assert gateway.mail.status()["enabled"]
    with gateway.state._connect() as db:
        db.execute("DELETE FROM mail_extension_state")
    error("mail_state_unavailable",gateway.require_mail)
    assert gateway.mail.status()["enabled"] is None
    assert len(mock)==1


def test_iso_016_017_independent_extensions(tmp_path):
    class Extension:
        fail = True
        async def health(self):
            if self.fail:
                raise RuntimeError("hidden")
            return {"ok":True}
        async def render(self):
            if self.fail:
                await asyncio.sleep(2)
            return "ok"
        async def close(self):
            if self.fail:
                raise RuntimeError("hidden")
    def manifest(name):
        return official_plugin_manifests()[0].model_copy(update={"plugin_id":name,"enabled":True,
               "capabilities":[official_plugin_manifests()[0].capabilities[0].model_copy(
                   update={"capability":name+".v1","operations":["render"]})]})
    a,b = Extension(), Extension()
    b.fail=False
    manager=PluginManager(tmp_path/"manifests",tmp_path/"registry.json",[manifest("first"),manifest("second")])
    manager.extension_timeout=.1
    manager.bind_provider("first",a)
    manager.bind_provider("second",b)
    run(manager.start())
    assert manager.get("first")["status"]=="failed" and "hidden" not in str(manager.get("first"))
    assert run(manager.invoke("second.v1","render"))=="ok"
    a.fail=False
    assert run(manager.health("first"))["ok"]
    a.fail=True
    with pytest.raises(PluginError,match="operation failed") as exc:
        run(manager.invoke("first.v1","render"))
    assert exc.value.code=="plugin_execution_timeout"
    assert not run(manager.set_enabled("first",False))["enabled"]
    assert manager.get("first")["error"]["code"]=="plugin_shutdown_failed"
    assert run(manager.invoke("second.v1","render"))=="ok"
    a.fail=False
    assert run(manager.set_enabled("first",True))["status"]=="ready"
    assert run(manager.invoke("first.v1","render"))=="ok"


def test_iso_013_lost_delivery_table_and_restore(gateway, mock):
    task = pending_action(gateway)
    with gateway.state._connect() as conn:
        conn.execute("ALTER TABLE mail_delivery_attempts RENAME TO held_ledger")
    error("mail_delivery_log_unavailable", approval, gateway, task)
    assert gateway.state.get_action(task["action_id"])["status"]=="pending_approval"
    assert len(mock)==1
    with gateway.state._connect() as conn:
        conn.execute("ALTER TABLE held_ledger RENAME TO mail_delivery_attempts")
    assert switch(gateway,True)["available"]
    assert approval(gateway,task)["status"]=="accepted"
    assert len(mock)==2


def test_exclusion_and_legacy_data(tmp_path):
    settings = _settings(tmp_path)
    settings.plugin_state_path.parent.mkdir(parents=True, exist_ok=True)
    content = json.dumps({"schema_version":2, "enabled":{"quality-eval":True},
                          "configurations":{"quality-eval":{"mode":"shadow"}}})
    settings.plugin_state_path.write_text(content)
    app = create_app(settings, planner=FakePlanner(), embedded_provider=FakeEmbeddedProvider())
    with TestClient(app) as client:
        for path in ("/api/quality-reviews","/api/quality-evals","/api/plugins/quality-eval/settings"):
            assert client.get(path).status_code == 404
        url = "/api/plugins/quality-eval"
        assert client.put(url+"/enabled",json={"enabled":True}).status_code == 404
        assert client.put(url+"/installation",headers={"X-SAPBA-Action":"plugin-lifecycle"},
                          json={"action":"install","version":"1.0.0"}).status_code==409
        assert client.post("/api/plugins/rescan").is_success
        assert all("quality" not in path for path in app.openapi()["paths"])
        assert len(client.get("/api/plugins").json())==4
        assert settings.plugin_state_path.read_text()==content


def test_legacy_database_backup_and_restore(tmp_path, gateway, mock):
    task = pending_action(gateway)
    first = gateway.state.path
    preview = tmp_path / "synthetic-preview.sqlite"
    with sqlite3.connect(preview) as db:
        db.execute("CREATE TABLE synthetic_preview(address TEXT)")
        db.execute("INSERT INTO synthetic_preview VALUES ('marker@example.test')")
    backup = tmp_path/"backup.sqlite"
    with gateway.state._connect() as source, sqlite3.connect(backup) as copy:
        source.backup(copy)
    assert approval(gateway, task)["status"] == "accepted"
    switch(gateway,False)
    with sqlite3.connect(backup) as db:
        assert db.execute("PRAGMA integrity_check").fetchone()[0]=="ok"
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='synthetic_preview'").fetchone()
    restored = IntegrationStateStore(backup)
    assert restored.get_action(task["action_id"])["status"]=="pending_approval"
    current = IntegrationGateway(_LocalPlugins(),_SDKManager(),IntegrationStateStore(first),[])
    assert not current.mail.status()["enabled"]
    assert current.state.get_action(task["action_id"])["status"]=="accepted"
    assert sum(e[0]=="send" for e in mock)==1


def test_compatibility_connection_requires_local_confirmation_regardless_of_query(tmp_path, monkeypatch):
    gateway, adapter = _gateway(tmp_path)
    external = run(gateway.list_catalog())[1]
    cid = run(gateway.connect(external["catalog_id"]))["connection"]["connection_id"]
    run(gateway.bind_tool(cid, "mail.v1", "send", native_server="outlook-email", native_tool="send_mail", enabled=True))
    def never(*args):
        pytest.fail("A local connection must not change the SDK")
    monkeypatch.setattr(adapter, "set_enabled", never)
    app = app_fixture(tmp_path, gateway)
    with TestClient(app) as client:
        url = f"/api/plugins/connections/{cid}/enabled"
        origin = {"Origin": list(app.state.settings.local_ui_origins)[0]}
        token = client.get("/api/security/csrf", headers=origin).json()["csrf_token"]
        headers = {**origin, "X-SAPBA-CSRF": token}
        digest = client.get("/api/plugins/mail/state", params={"connection_id":cid}).json()["impact"]["digest"]
        payload = {"enabled":False, "impact_digest":digest}
        for query in ("", "?capability=mail.v1", "?capability=other"):
            assert client.put(url+query, headers=origin, json=payload).status_code == 403
            assert client.put(url+query, headers={**headers, "Origin":"https://other.example"}, json=payload).status_code == 403
            assert client.put(url+query, headers=headers, json={"enabled":False}).status_code == 409
            assert client.put(url+query, headers=headers, json={**payload,"impact_digest":"outdated"}).status_code == 409
            assert gateway.state.get_connection(cid)["enabled"]
        assert client.put(url, headers=headers, json=payload).status_code == 200
        assert not gateway.state.get_connection(cid)["enabled"]
        assert client.put(url+"?capability=mail.v1", headers=headers, json={"enabled":True}).status_code == 200
        assert gateway.state.get_connection(cid)["enabled"] and not adapter.invocations


@pytest.mark.parametrize("field", ["integrationInputs", "outputActions"])
def test_mail_reference_scan_qualifies_only_matches_and_rechecks_inputs(tmp_path, monkeypatch, field):
    from sap_business_agents_platform import workflows, publication_evidence

    root = tmp_path / "workflows"
    other = root / "scope/alpha/workflow.json"
    target = root / "scope/beta/workflow.json"
    publication = target.with_name("publication.json")
    for path in (target, other):
        path.parent.mkdir(parents=True)
    other.write_text('{"id":"alpha"}')
    flow = {"id": "beta", field: [{"capability": "mail.v1"}]}
    target.write_text(json.dumps(flow))
    drafts = [object()]
    repo = workflows.WorkflowRepository(root, object(), SimpleNamespace(list_workflow_drafts=lambda: drafts), official=True)
    checks = []

    def validate(definition, agents, *, source, require_pins):
        assert agents is repo.agents and require_pins and source == str(target)
        checks.append(definition)

    def status(base, relative, definition, evidence):
        assert base / relative == target and definition == flow and evidence is drafts
        return "published"

    monkeypatch.setattr(workflows, "validate_workflow", validate)
    monkeypatch.setattr(publication_evidence, "workflow_status", status)
    assert repo.list(capability="mail.v1") == [flow]
    assert checks == [flow]
    monkeypatch.setattr(publication_evidence, "workflow_status", lambda *args: "draft")
    assert repo.list(capability="mail.v1") == []
    publication.write_text('{"state":"inactive"}')
    assert repo.list(capability="mail.v1") == []
    assert checks == [flow, flow]
    publication.write_text('{"state":"active"}')
    for path in (publication, other):
        monkeypatch.setattr(publication_evidence, "workflow_status", lambda *args: path.write_text('{}'))
        with pytest.raises(workflows.WorkflowError) as exc:
            repo.list(capability="mail.v1")
        assert exc.value.code == "workflow_catalog_source_changed"
        publication.write_text('{"state":"active"}')
    other.write_text(json.dumps({field: [None]}))
    with pytest.raises(workflows.WorkflowError):
        repo.list(capability="mail.v1")
