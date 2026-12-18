"""Real component compilation and DOM observation. Only the two SDK clients and the business API are simulated."""
import asyncio
import json
import os
import shutil
import threading
import time
from pathlib import Path
from types import SimpleNamespace
import pytest

from sap_business_agents_platform import work_assistant_tools as web
from tests.test_work_frontend_browser import front_assets, browser_assets

ASTRO="site/src/components/QueryHistorySettings.astro"
TSX="site/src/components/WorkAssistant.tsx"


def test_compile_does_not_block_second_session_and_admission_waits_for_cleanup(tmp_path,monkeypatch):
    """A synchronous native compile must not monopolize the shared browser pool lock."""
    import contextlib
    began,stopping,clean,closed=[threading.Event() for _ in range(4)]
    class Page:
        def perform(self,a,check):
            if a["action"]!="build":return {"read":True}
            began.set()
            try:
                while True:check();time.sleep(.01)
            finally:
                stopping.set()
                if not clean.wait(4):raise RuntimeError("test_cleanup_timeout")
        def close(self):pass
    monkeypatch.setattr(web,"FrontendPage",Page)
    pool=web.BrowserSessions(tmp_path); stack=contextlib.ExitStack();stack.callback(closed.set)
    pool.sessions["one"]=web.Lease(Page(),stack,"first",time.monotonic()+8)
    pool.sessions["two"]=web.Lease(Page(),contextlib.ExitStack(),"other",time.monotonic()+8)
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(2) as workers:
        build=workers.submit(pool.use,"one","first",{"action":"build"})
        try:
            assert began.wait(2)
            assert workers.submit(pool.use,"two","other",{"action":"read"}).result(2)=={"read":True}
            with pytest.raises(ValueError,match="busy"):pool.use("one","first",{"action":"read"})
            pool.finish("one","first",False)
            assert stopping.wait(2) and not closed.is_set()
        finally:clean.set()
        with pytest.raises(ValueError,match="build_interrupted"):build.result(3)
    assert closed.is_set() and "one" not in pool.sessions
    pool.stop()


def test_uncertain_compiler_cleanup_never_releases_admission(tmp_path,monkeypatch):
    import contextlib
    class Broken:
        def perform(self,args,check):raise RuntimeError("work_frontend_build_cleanup_unconfirmed")
        def close(self):pass
    monkeypatch.setattr(web,"FrontendPage",Broken)
    released=threading.Event();guard=contextlib.ExitStack();guard.callback(released.set)
    pool=web.BrowserSessions(tmp_path);pool.sessions[1]=web.Lease(Broken(),guard,"owner",time.monotonic()+10)
    with pytest.raises(RuntimeError,match="cleanup_unconfirmed"):pool.use(1,"owner",{"action":"build"})
    with pytest.raises(RuntimeError,match="cleanup_unconfirmed"):pool.stop()
    assert not released.is_set() and pool.sessions[1].closing


@pytest.fixture(scope="session")
def build_assets(front_assets):
    release=os.environ.get("SAPBA_COMPONENT_BUILD_FIXTURES")
    if not release:
        if os.environ.get("SAPBA_REQUIRE_COMPONENT_BUILD")=="1":pytest.fail("required component compiler fixtures missing")
        pytest.skip("optional native compiler integration requires the offline release packs")
    for kind,sha,name in (("source",web.FRONT_SOURCE_SHA,"build-source.zip"),("compiler",web.FRONT_COMPILER_SHA,"build-tools.zip"),
                          ("broker",web.FRONT_BROKER_SHA,"build-broker.zip")):
        shutil.copyfile(Path(release)/name,front_assets/(kind+"-"+sha+".zip"))
    return front_assets


def test_component_conflict_pending_build_never_opens_baseline(build_assets):
    c=web.FrontCopy(build_assets);route="/zh/settings/?section=history";c.select(route)
    assert {ASTRO,TSX}<=set(c.component({"action":"components"})["files"])
    assert c.component({"action":"components","find":"QueryHistorySettings"})["files"]==[ASTRO]
    with pytest.raises(ValueError,match="not_packaged"):c.component({"action":"component","file":"../.env"})
    old='saved: "保留期限已保存。"';sha=c.component({"action":"component","file":ASTRO,"find":old})["sha256"]
    args=dict(action="component_edit",file=ASTRO,find=old,replace='saved: "需要重新编译"',sha256=sha)
    assert c.component(args)["requires_build"]
    with pytest.raises(ValueError,match="edit_stale"):c.component(args)
    with pytest.raises(ValueError,match="build_required"):c.select(route)
    with pytest.raises(ValueError,match="mixed_edit_modes"):c.code({"action":"code","file":ASTRO})
    assert c.response(web._FRONT_ORIGIN+route,"GET","","Document") is None


def test_installed_compiler_metadata_is_local_and_exact(tmp_path,build_assets):
    import zipfile
    import io
    pack=(build_assets/("broker-"+web.FRONT_BROKER_SHA+".zip")).read_bytes()
    assert web._front_sha(pack)==web.FRONT_BROKER_SHA
    ns={}
    with zipfile.ZipFile(io.BytesIO(pack)) as z:exec(compile(z.read("broker.py"),"<sealed-build-broker>","exec"),ns)
    site=tmp_path/"site";site.mkdir()
    names=["astro","@astrojs/react","esbuild","@esbuild/win32-x64"]
    records={"node_modules/"+n:{"version":"1.0","integrity":"synthetic"} for n in [*names,"absent-os-option"]}
    project=json.dumps({"name":"offline","lockfileVersion":3,"packages":{"":{},**records}})
    (site/"package-lock.json").write_text(project)
    for n in names:
        d=site/"node_modules"/n;d.mkdir(parents=True);(d/"package.json").write_text('{"version":"1.0"}')
    (site/"node_modules/astro/package.json").write_text('{"version":"2.0"}')
    with pytest.raises(ValueError,match="lock_unverified"):ns["installed_lock"](site)
    local=site/"node_modules/.package-lock.json"
    assert not local.exists()
    (site/"node_modules/astro/package.json").write_text('{"version":"1.0"}')
    ns["installed_lock"](site)
    assert json.loads(local.read_bytes())["packages"]=={"node_modules/"+n:records["node_modules/"+n] for n in names}
    assert (site/"package-lock.json").read_text()==project


@pytest.mark.skipif(os.name!="nt",reason="Windows native job")
@pytest.mark.parametrize(("provider","lang","file"),[("codex","zh",ASTRO),("workbuddy","en",TSX)])
def test_source_to_new_astro_build_to_native_ui(provider,lang,file,tmp_path,build_assets,monkeypatch,record_property):
    from sap_business_agents_platform.codex_planner import CodexPlanner
    from sap_business_agents_platform.workbuddy_planner import WorkBuddyPlanner
    from sap_business_agents_platform.work_assistant import Assistant
    from tests.test_work_assistant_flow import ask,finish,workflow_fixture
    from tests.test_work_assistant_runtime import codex_clients,Runtime,raw
    from tests.test_work_assistant_runtime import sdk_fixture
    copy=web.FrontCopy(build_assets); route=f"/{lang}/settings/?section=history"
    marker=provider+"-compiled-"+os.urandom(6).hex()
    if provider=="codex":
        old='saved: "保留期限已保存。"';new=f'saved: "{marker}"'
        field,button,value="input:history-retention-days","button:保存保留期限","47"
    else:
        old='onSubmit={e=>{e.preventDefault();void send();}}'
        new='onSubmit={e=>{e.preventDefault();setNotice("'+marker+':" + local.text);}}'
        field,button,value="textarea:work-assistant-message","button:Send","hello from the isolated form"
    sha=web._front_sha(copy.inputs_for_build()[file])
    def step(a,**kwargs):return raw("tool","test_browser",json.dumps(dict(action=a,**kwargs)))
    end=raw("answer",text="Completed this offline UI step.")
    prep=[step("open_frontend",route=route),step("component",file=file,find=old),
          step("component_edit",file=file,sha256=sha,find=old,replace=new),step("build"),step("open_frontend",route=route),step("handoff"),end]
    act=([step("press",control="button:Open work assistant")] if provider=="workbuddy" else [])+[
         step("input",control=field,text=value),step("press",control=button),step("read"),step("close"),end]
    clients=(codex_clients if provider=="codex" else sdk_fixture)(monkeypatch,prep+act)
    plan=CodexPlanner(tmp_path,"checked-model","high") if provider=="codex" else WorkBuddyPlanner(tmp_path,"offline-model",runtime_snapshot={"model":"offline-model"})
    service,_,_=workflow_fixture(tmp_path); runtime=Runtime(provider,plan)
    if provider=="workbuddy":runtime.binding.update(model="offline-model")
    state=SimpleNamespace(settings=service.settings,store=service.store,agent_runtime=runtime,sdk_manager=runtime,agent_lifecycle=SimpleNamespace(feedback_timeout_seconds=180))
    app=Assistant(state);app.browsers=web.BrowserSessions(state.settings.data_root,asset_root=build_assets)
    async def run():
        rows=[]
        try:
            for idx in range(2):
                req=ask("Modify the isolated component, rebuild and read its displayed result",request=f"source-build-{idx}")
                # Use the real turn executor; its own deadline/cancellation still governs.
                turn=await finish(app,req)
                assert turn["status"]=="completed" and not turn.get("lastIssue"),(turn["status"],turn.get("error"),turn.get("lastIssue"))
                assert turn["provider"]==provider
                rows.append([json.loads(app.source(req.sessionId,turn["turnId"],i)["text"]) for i in range(len(turn["references"]))])
            return rows
        finally:await app.stop()
    before,after=asyncio.run(run());receipt=before[3];seen=after[-2]
    assert before[1]["sha256"]==sha and marker not in str(before[0])
    assert receipt["exit_code"]==0 and receipt["cleanup"]=="confirmed" and receipt["isolation"]=="windows_lpac"
    assert receipt["generated_pages"]>=receipt["pages"]>=80 and receipt["changed"]==[file]
    assert before[4]["compiled"]==receipt==seen["compiled"] and before[4]["revision"]!=before[0]["revision"]
    assert seen["route"]==route and (marker if provider=="codex" else marker+":"+value) in seen["status"]
    assert any(i["control"]==field and i.get("value")==value for i in seen["controls"])
    assert seen["events"]["inputsKey"]==field and seen["events"]["clicksKey"]==button
    assert seen["synthetic_history_writes"]==([47] if provider=="codex" else [])
    assert all(client.closed for client in clients) and not app.browsers.sessions
    for k,v in {"provider":provider,"file":file,"route":route,"marker":marker,"value":value,"dom":seen["status"][-1],
                "build_source":receipt["source_digest"],"build_output":receipt["output_digest"],
                "pages":receipt["pages"],"generated_pages":receipt["generated_pages"]}.items():
        record_property(k,v)
