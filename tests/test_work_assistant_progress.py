"""Public progress projection, not a transcript or an authorization."""
import asyncio
import json
from types import SimpleNamespace as Obj

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from sap_business_agents_platform.work_assistant import Assistant, _progress, router
from sap_business_agents_platform.work_assistant_codex import watch
from tests.test_work_assistant_flow import Script, ask, finish
from tests.test_work_assistant_verification import example


def test_codex_research_reply_not_main_reply():
    phases=[]
    tools=Obj(features=set(),notify=phases.append)
    async def messages():
        for kind in ("webSearch","agentMessage"):
            yield Obj(method="item/completed",payload=Obj(item=Obj(type=kind,text="private")))
    async def turn():
        return Obj(stream=messages,interrupt=None,id="fake")
    async def collect(web):
        handle=await watch(Obj(turn=turn,id="mock"),tools,web).turn()
        assert len([event async for event in handle.stream()])==2
    asyncio.run(collect({"events":[]}))
    assert phases==["web"]
    asyncio.run(collect(None))
    assert phases==["web","reply"]


def test_parallel_operations_and_repeated_notification():
    turn={}
    for op in (1,2):
        _progress(turn,"source","running",op)
    _progress(turn,"source","attention",1)
    _progress(turn,"source","done",2)
    _progress(turn,"reply")
    _progress(turn,"reply")
    events=turn["progressEvents"]
    assert [(e["operation"],e["state"]) for e in events[:-1]]==[
        (1,"running"),(2,"running"),(1,"attention"),(2,"done")]
    assert events[-1]["seq"]==5


@pytest.mark.parametrize("provider", ["codex","workbuddy"])
def test_single_get_catches_up_and_does_not_change_receipts(tmp_path,provider):
    state,target,proposal=example(tmp_path)
    class Mock(Script):
        async def execute_task(self,state,target,binding,history,observation,tools,**kwargs):
            assert "progressEvents" not in json.dumps([history,observation])
            tools.notify("connected")
            tools.notify("connected")
            tools.notify("tool")
            return await super().execute_task(state,target,binding,history,observation,tools,**kwargs)
    service=Assistant(state,runtime=Mock(provider,[
        {"action":"tool","name":"object_read","arguments":{}},
        {"action":"prepare","proposal":proposal}]))
    turn=asyncio.run(finish(service,ask("Update English title",target=target,savePolicy="auto",pageGuard=True)))
    assert turn["editOutcome"]=="candidate_ready" and not turn.get("applied")
    api=FastAPI()
    api.include_router(router(service))
    with TestClient(api) as client:
        path="/api/work-assistant/sessions/sess"
        first=client.get(path)
        assert first.status_code==200 and client.get(path).json()==first.json()
        data=first.json()["turns"][0]
        kinds=[e["kind"] for e in data["progressEvents"]]
        assert kinds.count("connected")==1 and "tool" not in kinds
        assert kinds.index("reading")<kinds.index("candidate")<kinds.index("verification")<kinds.index("end")
        print(provider,kinds,"GET bytes",len(first.content),"event bytes",len(json.dumps(data["progressEvents"])),
              "ms",data["usage"]["elapsedMs"])
        assert data["usage"]["tools"]==2 and data["usage"]["calls"]==1
    service.runtime.steps=[{"action":"answer","text":"No change"}]
    follow=asyncio.run(finish(service,ask("why",request="r2",target=target)))
    assert follow["answer"]=="No change" and not follow.get("applied")
