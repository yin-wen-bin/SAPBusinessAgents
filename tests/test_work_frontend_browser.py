"""Real private Chromium and real work planner, synthetic SDK and retention API only."""
import asyncio
import hashlib
import json
import os
import shutil
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from sap_business_agents_platform import work_assistant_tools as web
from tests.test_work_browser import browser_assets


SOURCE="site/src/components/QueryHistorySettings.astro"
ORIGINAL="message.textContent = copy.saved;"


@pytest.fixture(scope="session")
def front_assets(browser_assets):
    src=os.environ.get("SAPBA_FRONTEND_TEST_ZIP")
    if not src:
        if os.environ.get("SAPBA_REQUIRE_TEST_BROWSER")=="1": pytest.fail("verified frontend fixture required")
        pytest.skip("needs immutable offline frontend build")
    dest=browser_assets/("frontend-"+web.FRONTEND_ARCHIVE_SHA+".zip")
    shutil.copyfile(src,dest)
    assert hashlib.sha256(dest.read_bytes()).hexdigest()==web.FRONTEND_ARCHIVE_SHA
    return browser_assets


def test_deny_unknown_targets_paths_and_unsupported_source(front_assets, tmp_path):
    c=web.FrontCopy(front_assets); c.select("/zh/settings/?section=history")
    def edit(find,replace,sha=None):
        return c.code(dict(action="edit",file=SOURCE,sha256=sha or web._front_sha(c.get(SOURCE)),find=find,replace=replace))
    assert SOURCE in c.sources()
    with pytest.raises(ValueError,match="requires_build"): edit("interface Props","interface Other")
    with pytest.raises(ValueError,match="stale"): edit(ORIGINAL,"x","badsha")
    for key in ("C:/",".env","../secrets","dist/../../tokens"):
        with pytest.raises(ValueError): c.code(dict(action="code",file=key))
    for route in ("file:///C:/","http://127.0.0.1:4321/zh/","/zh/../secrets/","/zh/settings/?token=secret"):
        with pytest.raises(ValueError): c.select(route)
    for url in ("file:///C:/","https://example.invalid/","http://127.0.0.1:8765/api/health",web._FRONT_ORIGIN+".else/zh/"):
        assert c.response(url,"GET","","Document") is None
    assert c.response(web._FRONT_ORIGIN+"/api/real","POST","{}","XHR")[0]==503
    assert c.response(web._FRONT_ORIGIN+"/api/system/free-query-history","PUT",'{"retention_days":false}',"Fetch")[0]==400
    assert c.retention==30 and not c.receipts and not c.changed
    with pytest.raises(ValueError,match="unavailable"): web.FrontCopy(tmp_path)
    (tmp_path/("frontend-"+web.FRONTEND_ARCHIVE_SHA+".zip")).write_bytes(b"tampered")
    with pytest.raises(ValueError,match="unverified"): web.FrontCopy(tmp_path)


def test_active_front_mismatch_does_not_start_browser(tmp_path):
    pool=web.BrowserSessions(tmp_path)
    p=tmp_path/"site-builds"/"current.json";p.parent.mkdir();p.write_text('{"fingerprint":"other"}')
    with pytest.raises(ValueError,match="active_build_mismatch"):
        pool.use("s","t",{"action":"open_frontend","route":"/zh/"})
    assert not pool.sessions


@pytest.mark.skipif(os.name!="nt",reason="native Windows Chromium job")
def test_native_front_does_not_contact_loopback_or_share_fixture(tmp_path,front_assets):
    hits=[]
    class Canary(BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(True); self.send_response(200);self.end_headers()
        def log_message(self,*args): pass
    server=ThreadingHTTPServer(("127.0.0.1",0),Canary)
    t=threading.Thread(target=server.serve_forever,daemon=True);t.start()
    pool=web.BrowserSessions(tmp_path,asset_root=front_assets)
    def go(action,s="a",**args):return pool.use(s,"turn",dict(action=action,**args))
    route="/en/settings/?section=history"
    try:
        got=go("open_frontend",route=route)
        assert got["source_type"]=="isolated_sapba_frontend"
        assert go("scroll",delta=80)["source_type"]=="isolated_sapba_frontend"
        picture = go("screenshot")
        import base64, hashlib
        image = base64.b64decode(picture["_viewport"].split(",")[1],validate=True)
        assert image.startswith(b"\xff\xd8\xff") and hashlib.sha256(image).hexdigest()==picture["image_sha256"]
        code=go("code",file=SOURCE)
        sha=code["sha256"]
        assert go("code",file=SOURCE,offset=1)["text"][:20]==code["text"][1:21]
        changed=go("edit",file=SOURCE,sha256=sha,find=ORIGINAL,replace=(
            "try { await fetch('http://127.0.0.1:"+str(server.server_port)+"/canary'); message.textContent='UNEXPECTED'; } "
            "catch { message.textContent='OFFLINE CONFIRMED'; }"))
        with pytest.raises(ValueError,match="reopen_after_edit"): go("read")
        assert go("open_frontend",route=route)["revision"]==changed["revision"]
        expires=pool.sessions["a"].expires
        for i in range(66):
            go("input",control="input:history-retention-days",text=str(i+1))
        assert pool.sessions["a"].expires > expires
        go("input",control="input:history-retention-days",text="62")
        go("press",control="button:Save retention")
        import time
        until=time.monotonic()+3
        while "OFFLINE CONFIRMED" not in (snap:=go("read"))["status"] and time.monotonic()<until:time.sleep(.02)
        assert "OFFLINE CONFIRMED" in snap["status"] and not hits and snap["synthetic_history_writes"]==[62]
        other=go("open_frontend","b",route=route)
        assert other["revision"]==got["revision"] and not other["synthetic_history_writes"]
        assert {"control":"input:history-retention-days","value":"30","disabled":False} in other["controls"]
        # A different, real catalog page comes from the same verified site, not the form template.
        catalog=go("open_frontend","b",route="/zh/")
        assert catalog["title"]!=got["title"] and any(c["control"]=="input:agent-search" for c in catalog["controls"])
        assert not hits
    finally:
        pool.stop();server.shutdown();server.server_close();t.join()
    assert not pool.sessions


@pytest.mark.skipif(os.name!="nt",reason="native Windows Chromium job")
@pytest.mark.parametrize(("provider","lang","second"),[("codex","zh","workbuddy"),("workbuddy","en","codex")])
def test_each_sdk_changes_real_frontend_and_operates_it(provider,lang,second,tmp_path,front_assets,monkeypatch,record_property):
    from sap_business_agents_platform.codex_planner import CodexPlanner
    from sap_business_agents_platform.workbuddy_planner import WorkBuddyPlanner
    from sap_business_agents_platform.work_assistant import Assistant
    from tests.test_work_assistant_flow import ask, finish, workflow_fixture
    from tests.test_work_assistant_runtime import codex_clients, Runtime, raw
    from tests.test_work_assistant_runtime import sdk_fixture
    manual=web.FrontCopy(front_assets)
    sha=web._front_sha(manual.base[SOURCE])
    tag=provider+"-ui-"+os.urandom(4).hex()
    route="/"+lang+"/settings/?section=history"
    field="input:history-retention-days"
    button="button:"+("保存保留期限" if lang=="zh" else "Save retention")
    saved="保留期限已保存。" if lang=="zh" else "Retention saved."
    def steps(*actions):
        return [*(raw("tool","test_browser",json.dumps(args)) for args in actions),raw("answer",text="Offline UI step observed.")]
    open_=dict(action="open_frontend",route=route); read=dict(action="read"); keep=dict(action="handoff")
    click=dict(action="press",control=button)
    def fill(x): return dict(action="input",control=field,text=x)
    base=steps(open_,fill("41"),click,read,keep)
    patch=steps(dict(action="code",file=SOURCE,find=ORIGINAL),
                dict(action="edit",file=SOURCE,sha256=sha,find=ORIGINAL,
                     replace="message.textContent = copy.saved + ' "+tag+":' + input.value;"),
                open_,fill("47"),click,read,keep)
    peer=steps(read,fill("53"),click,read,dict(action="close"))
    queues={provider:base+patch, second:peer}
    codex=codex_clients(monkeypatch,queues["codex"]);buddy=sdk_fixture(monkeypatch,queues["workbuddy"])
    planners={"codex":CodexPlanner(tmp_path,"checked-model","high"),"workbuddy":WorkBuddyPlanner(tmp_path,"offline-model",runtime_snapshot={"model":"offline-model"})}
    service,_,_=workflow_fixture(tmp_path)
    state=SimpleNamespace(settings=service.settings,store=service.store,agent_lifecycle=SimpleNamespace(feedback_timeout_seconds=90))
    app=Assistant(state);app.browsers=web.BrowserSessions(state.settings.data_root,asset_root=front_assets)
    async def run():
        rows=[]
        try:
            for n,p in enumerate((provider,provider,second)):
                state.sdk_manager=state.agent_runtime=Runtime(p,planners[p])
                if p=="workbuddy": state.agent_runtime.binding.update(model="offline-model")
                req=ask("Edit and exercise the isolated frontend, never live settings",request="front-"+str(n))
                turn=await finish(app,req)
                refs=[json.loads(app.source(req.sessionId,turn["turnId"],i)["text"]) for i in range(len(turn["references"]))]
                assert turn["status"]=="completed" and not turn.get("lastIssue"), (turn["status"],turn.get("lastIssue"),[v.get("route") for v in refs])
                rows.append(refs)
            assert not app.browsers.sessions
            return rows
        finally: await app.stop()
    first,modified,shared=asyncio.run(run())
    assert sha==modified[0]["sha256"] and manual.get(SOURCE)==manual.base[SOURCE]
    assert first[0]["route"]==route and SOURCE in first[0]["files"] and tag not in str(first)
    assert first[0]["rendered_route"] == route+"&provider=codex"
    assert saved in first[3]["status"] and first[3]["synthetic_history_writes"]==[41]
    assert modified[1]["reopen_required"] and modified[1]["revision"]==modified[2]["revision"]!=first[0]["revision"]
    for row,value,receipts in ((modified[5],47,[41,47]),(shared[3],53,[41,47,53])):
        assert (saved+" "+tag+":"+str(value)) in row["status"] and row["synthetic_history_writes"]==receipts
        assert row["events"]["inputsKey"]==field and row["events"]["clicksKey"]==button
        assert any(v.get("control")==field and v.get("value")==str(value) for v in row["controls"])
    assert shared[0]["revision"]==modified[1]["revision"] and shared[4]["closed"]
    assert all(c.closed for c in (*codex,*buddy))
    for k,v in dict(provider=provider,peer=second,route=route,token=tag,base=sha,revision=shared[0]["revision"],
                    before=saved,after=modified[5]["status"][-1],peer_result=shared[3]["status"][-1],
                    writes="41,47,53").items(): record_property(k,v)
