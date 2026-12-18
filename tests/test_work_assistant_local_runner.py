"""Opt-in local OS proof (the other tests use deterministic doubles). Never an SDK/model/SAP request."""
import os
import asyncio
import hashlib
import json
from types import SimpleNamespace

import pytest

from sap_business_agents_platform.work_assistant_task import WorkTask


def synthetic_task(tmp_path, files):
    settings=SimpleNamespace(data_root=tmp_path/"state", repository_root=tmp_path/"project")
    settings.repository_root.mkdir()
    t=WorkTask(SimpleNamespace(settings=settings),"local-proof",{"kind":"page","id":"engineering"})
    for name,program in files.items():
        p=t.root/"engineering"/"source"/name
        p.parent.mkdir(parents=True,exist_ok=True);p.write_bytes(program.encode())
    t.put("engineering-base.json",{"commit":"synthetic","serving":None,"archived":[],"files":files})
    return t


@pytest.mark.skipif(os.name != "nt" or os.environ.get("SAPBA_OFFLINE_RUNNER_PROBE") != "1",
                    reason="requires the local offline Windows isolation runner")
def test_actual_isolated_python_command(tmp_path):
    program="print('isolated-runner-confirmed')\n"
    task=synthetic_task(tmp_path,{"tests/sanity.py":program})
    result=task.engineering("project_command",{"runner":"python","path":"tests/sanity.py"},lambda:30)
    assert result["exit_code"]==0 and "isolated-runner-confirmed" in result["output"] and not result["changed"]


@pytest.mark.skipif(os.name != "nt" or os.environ.get("SAPBA_OFFLINE_RUNNER_PROBE") != "1",
                    reason="real local Windows boundary; both SDKs are doubles")
@pytest.mark.parametrize("provider",["codex","workbuddy"])
def test_native_provider_fixes_copy_and_reads_real_test_receipts(tmp_path,monkeypatch,provider):
    from sap_business_agents_platform.codex_planner import CodexPlanner
    from sap_business_agents_platform.workbuddy_planner import WorkBuddyPlanner
    from sap_business_agents_platform.work_assistant import Assistant
    from tests.test_work_assistant_continuity import state
    from tests.test_work_assistant_flow import ask,finish,page
    from tests.test_work_assistant_runtime import Runtime,codex_clients,raw
    from tests.test_work_assistant_runtime import sdk_fixture
    s=state(tmp_path)
    node = provider=="workbuddy"
    file="src/rule.cjs" if node else "src/rule.py"
    test="tests/rule.test.cjs" if node else "tests/test_rule.py"
    wrong="module.exports=(a,b)=>a+b-1;\n" if node else "def total(a,b): return a+b-1\n"
    fixed=wrong.replace("a+b-1","a+b")
    spec=("const {test}=require('node:test'), assert=require('node:assert/strict');"
          "const total=require('../src/rule.cjs');test('offline total',()=>assert.equal(total(3,4),7));"
          if node else "from rule import total\ndef test_offline_total(): assert total(3,4)==7\n")
    task=WorkTask(s,"sess",page())
    files={file:wrong,test:spec}
    for n,v in files.items():
        dest=task.root/"engineering"/"source"/n
        dest.parent.mkdir(parents=True,exist_ok=True);dest.write_bytes(v.encode())
    task.put("engineering-base.json",{"commit":"synthetic","serving":None,"archived":[],"files":files})
    def step(name,**args): return raw("tool",name,json.dumps(args))
    mode="node_test" if node else "pytest"
    replies=[step("project_read",path=file),step("project_test",runner=mode,path=test),
             step("project_edit",path=file,expected_sha256=hashlib.sha256(wrong.encode()).hexdigest(),text=fixed),
             step("project_test",runner=mode,path=test),step("project_propose"),
             raw("handoff","engineering_review","{}","Tested only the working copy.")]
    if node:
        clients=sdk_fixture(monkeypatch,replies); planner=WorkBuddyPlanner(tmp_path,"checked-model",runtime_snapshot={"model":"checked-model"})
    else:
        clients=codex_clients(monkeypatch,replies); planner=CodexPlanner(tmp_path,"checked-model","high")
    rt=Runtime(provider,planner)
    s.sdk_manager=s.agent_runtime=rt
    s.agent_lifecycle=SimpleNamespace(feedback_timeout_seconds=120)
    app=Assistant(s)
    t=asyncio.run(finish(app,ask("Reproduce, correct the fixture and verify it in the engineering copy.")))
    assert t["status"]=="completed", (t.get("error"),t.get("lastIssue"))
    results=[json.loads(app.source("sess",t["turnId"],i)["text"]) for i in (1,3)]
    before,after=results
    assert before["exit_code"]==1 and after["exit_code"]==0,after["output"]
    assert ("ERR_ASSERTION" in before["output"] if node else "assert 6 == 7" in before["output"]),before
    assert ("pass 1" in after["output"] or "1 passed" in after["output"]),after
    assert after["candidate"]!=before["candidate"] and after["business_pass"] is False
    assert t["engineeringCandidate"]["test"]["candidate"]==after["candidate"]
    assert "exit_code" in str(clients[0].outputs[1]) and "exit_code" in str(clients[0].outputs[3])
    assert len(rt.calls)==1 and t["usage"]["tools"]==6 and all(c.closed for c in clients)
    assert not (s.settings.repository_root/file).exists()


def test_generic_runner_cannot_open_browser_or_shell(tmp_path,monkeypatch):
    from sap_business_agents_platform import work_assistant_execution as runner
    from sap_business_agents_platform.work_assistant_tools import TOOLS
    task=synthetic_task(tmp_path,{"tests/dom.cjs":"throw new Error('should never run')"})
    monkeypatch.setattr(runner,"identity",lambda:pytest.fail("unapproved mode reached OS"))
    for mode in ("browser_test","powershell","cmd"):
        with pytest.raises(ValueError,match="runner_unavailable"):
            task.engineering("project_test",{"runner":mode,"path":"tests/dom.cjs"},lambda:30)
        with pytest.raises(ValueError,match="runner_unavailable"):
            runner.run_engineering(None,mode,"tests/dom.cjs",[],None)
    assert "test_browser" in TOOLS and "browser_test" not in TOOLS["project_test"]
