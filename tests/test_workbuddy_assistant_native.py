"""WorkBuddy work-assistant native project and attachment ownership."""
import asyncio
import base64
import json
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from sap_business_agents_platform import work_assistant_workbuddy as adapter
from sap_business_agents_platform import workbuddy_worker as worker
from sap_business_agents_platform.runtime_contract import RuntimeContractError
from sap_business_agents_platform.work_assistant_sessions import prior_session, session_scope


def test_project_key_matches_windows_cli():
    assert adapter.project_name(r"C:\Users\dev.profile\Temp\sapba-work-native-abc") == "c-Users-dev.profile-Temp-sapba-work-native-abc"
    assert adapter.project_name(r"D:\应用 数据\case--one") == "d-应用 数据-case-one"
    assert adapter.project_name("/tmp/test_dir/task") == "tmp-test_dir-task"
    assert adapter.project_name("/tmp/" + "a"*268) == "tmp-" + "a"*176 + "-qqjr0h"


def test_resume_only_same_project_scope_and_exact_handle(tmp_path, monkeypatch):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    tools = SimpleNamespace(features={"resume"}, resume=None)
    adapter.select_project(tools, {})
    task = SimpleNamespace(key="test")
    target = {"kind":"agent_draft","id":"a","section":"purpose"}
    scope = session_scope(task, target, "account+model", [], tools.features)
    with adapter.project_directory(tools, tmp_path) as first:
        session = "test-session"
        record = {"project": tools.project, "handle":session, "turn":"u", "scope":scope}
        task.get = lambda name: record
        name = adapter.project_name(first)
        folder = tmp_path / ".codebuddy" / "projects" / name
        folder.mkdir(parents=True)
        path = folder / (session + ".jsonl")
        path.write_text("synthetic", encoding="utf-8")
    assert not first.exists()
    history = [{"turnId":"u","status":"completed"}]
    tools.resume = prior_session(task, history, scope)
    adapter.select_project(tools, record)
    with adapter.project_directory(tools, tmp_path) as second:
        assert second == first and tools.resume == session
        assert not list(second.iterdir())
    for new in (session_scope(task,target,"other account",[],tools.features),
                session_scope(task,{**target,"id":"b"},"account+model",[],tools.features)):
        assert not prior_session(task, history, new)
    assert not prior_session(task, [{"turnId":"u","status":"cancelled"}], scope)
    path.unlink()
    with pytest.raises(RuntimeContractError,match="workbuddy_session_missing"):
        with adapter.project_directory(tools, tmp_path):
            pytest.fail("missing transcript was dispatched")
    adapter.select_project(tools, record)
    assert tools.resume is None and tools.project != record["project"]
    with pytest.raises(RuntimeContractError):
        adapter.project_path("../foreign")


def test_cli_session_error_stops_without_exporting_stderr():
    calls = []
    watch = worker.session_error_observer("owned", lambda kind, **data: calls.append((kind,data)))
    watch("private error: No conversation found with session ID: foreign")
    assert not calls
    watch("No conversation found with ses")
    watch("sion ID: owned\n")
    assert len(calls)==1 and calls[0][1]["code"]=="workbuddy_session_missing"
    assert "private" not in str(calls) and "owned" not in str(calls)


def picture(n):
    content = b"\x89PNG\r\n\x1a\n" + b"\0"*4 + b"IHDR" + b"x"*n
    return "data:image/png;base64," + base64.b64encode(content).decode()


def test_refs_do_not_carry_base64_or_exceed_frame(tmp_path):
    images = [picture(670000),picture(720000)]
    assert len(json.dumps(images)) > worker.FRAME_LIMIT
    with adapter.stage_images("job",tmp_path,images,via_tool=False) as refs:
        assert len(json.dumps(refs)) < 1024 and "base64" not in str(refs)
        bundle = worker.AssistantImages(tmp_path,"job",refs)
        assert [len(bundle.read(item["name"])) for item in refs]==[670016,720016]
        assert not bundle.lookup({"file_path": refs[0]["name"]})
        for bad in ({**refs[0],"name":"../other"}, {**refs[0],"owner":"another"},
                    {**refs[0],"sha256":"0"*64}):
            with pytest.raises(ValueError,match="scope_invalid"):
                worker.AssistantImages(tmp_path,"job",[bad])
    assert not list(tmp_path.iterdir())


def test_view_image_needs_guard_and_success_per_file(tmp_path):
    with adapter.stage_images("job",tmp_path,[picture(20),picture(30)],via_tool=True) as refs:
        bundle = worker.AssistantImages(tmp_path,"job",refs)
        a,b = [x["name"] for x in refs]
        def gate(args):
            return asyncio.run(bundle.guard({"tool_name":"ViewImage","tool_input":args},"id",None))
        for args in [{"file_path":"../"+a},{"file_path":"C:/other/"+a},{"path":a,"file_path":b},
                     {"file_path":b, "url":"other"},{"image_path":a,"query":{"path":"../"}},{}]:
            assert gate(args)["hookSpecificOutput"]["permissionDecision"]=="deny"
        for name in (a,b):
            data={"image_path":str(tmp_path/name), "query":"Read the code."}
            assert not gate(data)
            bundle.observe(SimpleNamespace(id=name,input=data))
            assert not bundle.verified()
            bundle.result(SimpleNamespace(tool_use_id=name,content="answer",is_error=False))
        assert bundle.verified()
        (tmp_path/a).write_bytes(b"replaced")
        assert gate({"path":a})["hookSpecificOutput"]["permissionDecision"]=="deny"
    assert not list(tmp_path.iterdir())


def test_stage_cleanup_on_interruption_and_no_links(tmp_path):
    with pytest.raises(asyncio.CancelledError):
        with adapter.stage_images("job",tmp_path,[picture(32)],via_tool=True) as refs:
            (tmp_path/"alias").hardlink_to(tmp_path/refs[0]["name"])
            with pytest.raises(ValueError,match="scope_invalid"):
                worker.AssistantImages(tmp_path,"job",refs)
            raise asyncio.CancelledError
    assert list(tmp_path.iterdir())==[tmp_path/"alias"]


def fixture_binding(ctx, binding, *features):
    """Test-double receipts in a disposable pytest root, never in the application ledger."""
    from sap_business_agents_platform import work_assistant_runtime as runtime
    from sap_business_agents_platform.work_assistant_sessions import review_case
    from sap_business_agents_platform.runtime_validation import digest
    from sap_business_agents_platform.runtime_validation_store import artifact
    root=Path(ctx.settings.data_root)/"runtime-validation-audit"
    batch=root/"fixture"
    (batch/"attempts").mkdir(exist_ok=True,parents=True)
    pins={}
    for name in features:
        case=review_case(binding["provider_id"],name)
        proof=batch/(case.id+".txt")
        proof.write_text("synthetic")
        head={"binding_digest":digest({"work_binding":runtime.binding_key(binding)}),
              "job_id":"synthetic","status":"passed"}
        record={**head,"result":{**head,"case_id":case.id,"case_digest":case.digest,"mode":"bounded",
                 "artifacts":[artifact(batch,proof)],"checks":{k:True for k in case.assertions}}}
        if name=="image_input":
            record["result"]["checks"]["direct_image"]=True
        attempt=batch/"attempts"/(case.id+".json")
        attempt.write_text(json.dumps(record))
        pins[name]=artifact(root,attempt)
    binding["work_assistant_reviews"]=pins
    return binding


@pytest.mark.parametrize("aliased_temp", [False, True])
def test_workbuddy_verified_multimodal_and_private_resume(tmp_path,monkeypatch,aliased_temp):
    import hashlib
    if aliased_temp:
        # Exercise a non-canonical TEMP on every OS, including Windows volumes
        # with 8.3 names disabled. The worker must still receive a canonical root.
        child = tmp_path / "long-directory-name"
        child.mkdir()
        alias = str(child / "..")
        if sys.platform == "win32":
            import ctypes
            buf = ctypes.create_unicode_buffer(32768)
            size = ctypes.windll.kernel32.GetShortPathNameW(str(child), buf, len(buf))
            if 0 < size < len(buf) and buf.value != str(child):
                alias = buf.value
        monkeypatch.setattr(tempfile, "tempdir", alias)
    from sap_business_agents_platform.work_assistant import Assistant
    from tests.test_work_assistant_continuity import state
    from tests.test_work_assistant_flow import ask, finish
    monkeypatch.setattr(adapter, "transcript_exists", lambda key, session: True)
    from tests.test_work_assistant_runtime import Runtime, sdk_fixture, raw, WorkBuddyPlanner
    clients=sdk_fixture(monkeypatch,[raw("answer",text="checked") for _ in range(4)])
    route=Runtime("workbuddy",WorkBuddyPlanner(tmp_path,"checked-model",runtime_snapshot={"model":"checked-model"}))
    ctx=state(tmp_path/"test-data")
    ctx.agent_runtime=ctx.sdk_manager=route
    fixture_binding(ctx,route.binding,"resume","image_input")
    saved={}
    def store(scope,value):
        key="feedback_image_"+hashlib.sha256(value.encode()).hexdigest()[:32]
        saved[scope,key]=value
        return {"image_id":key}
    ctx.agent_lifecycle=SimpleNamespace(feedback_timeout_seconds=40,store_assistant_image=store,
                                       _feedback_image_data=lambda ns,key:saved[ns,key])
    app=Assistant(ctx)
    async def run():
        await finish(app,ask("first"))
        second=await finish(app,ask("continue","r2"))
        assert second.get("continuedSession") and clients[1].options.resume=="workbuddy-owned-session",second
        assert clients[0].options.cwd == clients[1].options.cwd
        images=[picture(610000),picture(600000)]
        third=await finish(app,ask("images","r3",screenshots=images))
        assert third["status"] == "completed" and len(clients) == 3, third.get("error")
        assert third.get("imageStatus")=="included" and not third["continuedSession"] and not clients[2].options.resume
        assert "base64" not in str(third)
        packet=await anext(clients[2].prompt)
        assert [x["source"]["data"] for x in packet["message"]["content"][1:]]==[img.split(",")[1] for img in images]
        route.binding["authentication_binding_revision"]+=1
        final=await finish(app,ask("after credential change","r4"))
        assert not final["nativeCapabilities"] and not clients[3].options.resume
    asyncio.run(run())
