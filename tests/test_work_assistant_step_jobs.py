"""Offline: real step routing, job claims, supervised process, terminal and draft gates."""
import asyncio
import json
import shutil
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from sap_business_agents_platform import work_assistant_runtime as native, workbuddy_job_index
from sap_business_agents_platform.codex_planner import CodexPlanner
from sap_business_agents_platform.runtime_contract import RuntimeContractError, current_execution_owner
from sap_business_agents_platform.work_assistant import Assistant
from sap_business_agents_platform.workbuddy_environment import digest, file_hash
from sap_business_agents_platform.workbuddy_planner import WorkBuddyPlanner, WorkBuddyRuntimeError
from tests.test_agent_authoring import _service, create
from tests.test_work_assistant_flow import ask, finish
from tests.test_work_assistant_runtime import Runtime, codex_clients, raw
from tests.test_workbuddy_input_resume import clearance
from tests.test_workbuddy_isolation import supervisor


def indexed_planner(tmp_path, monkeypatch, actions):
    monkeypatch.setenv("SAPBA_WORK_ASSISTANT_WORKBUDDY_NATIVE","1")
    manager, snapshot = supervisor(tmp_path, monkeypatch)
    release = manager.environment.release()
    worker = Path(release["directory"]) / release["worker"]
    shutil.copyfile(Path(__file__).parent / "fixtures/work_assistant_step_worker.py", worker)
    release["files"][release["worker"]] = file_hash(worker)
    release.update(sdk_version="0.3.310", cli_version="2.190.0")
    workbuddy_job_index.rebuild(manager.environment, clearance=clearance)
    run = manager.run

    async def scripted(**kw):
        # Supply only canned model replies, without substituting dispatch or journal checks.
        kw["payload"]["fixture_actions"] = actions.copy()
        return await run(**kw)

    monkeypatch.setattr(manager, "run", scripted)
    return WorkBuddyPlanner(tmp_path, "checked-model", supervisor=manager,
                            runtime_snapshot={**snapshot, "model": "checked-model"})


def state(tmp_path, runtime):
    service, store, settings = _service(tmp_path)
    draft = create(service)
    target = {"kind": "agent", "id": draft["draft_id"], "revision": draft["revision"]}
    return SimpleNamespace(agent_lifecycle=service, store=store, settings=settings,
                           agent_runtime=runtime, sdk_manager=runtime), target


def record(manager, job):
    return manager.environment.root / "jobs" / (digest(job) + ".json")


@pytest.mark.parametrize("provider", ["workbuddy", "codex"])
def test_real_draft_read_then_check_candidate(tmp_path, monkeypatch, provider):
    proposal = {"edits": [{"op": "replace", "path": "/readme", "value": "Updated"}],
                "checks": [{"kind": "field_equals", "path": "/readme", "expected": "Updated"}]}
    actions = [raw("tool", "object_read", '{"owner":"target"}'),
               raw("tool", "object_read", '{"owner":"target","path":"/readme"}'),
               raw("prepare", payload=json.dumps(proposal))]
    if provider == "workbuddy":
        planner = indexed_planner(tmp_path, monkeypatch, actions)
    else:
        clients = codex_clients(monkeypatch, actions)
        planner = CodexPlanner(tmp_path, "checked-model", "high")
    runtime = Runtime(provider, planner)
    app, target = state(tmp_path, runtime)
    assistant = Assistant(app)
    req = ask("仅将说明文档 /readme 改成 Updated", target=target)

    async def scenario():
        result = await finish(assistant, req)
        assert result["status"] == "completed", (result.get("error"), result.get("dispatching"))
        assert (await finish(assistant, req))["turnId"] == result["turnId"]
        return result

    turn = asyncio.run(scenario())
    tid = turn["turnId"]
    assert turn["stepCount"] == 1 and turn["usage"]["tools"] == 3 and turn["editOutcome"] == "candidate_ready"
    assert turn["candidate"]["validation"]["fixture_checks"][0]["status"] == "passed"
    assert app.store.get_agent_authoring_draft(target["id"])["revision"] == target["revision"]
    assert len(runtime.calls) == 1 and len(set(runtime.calls)) == 1
    assert runtime.calls[0][0] == runtime.calls[0][2] == tid
    if provider == "codex":
        assert [c.resumed for c in clients] == [False] and all(c.closed for c in clients)
        return
    manager = planner.supervisor
    assert not manager.active and not manager.pending()
    job = json.loads(record(manager,tid).read_bytes())
    assert job["task_id"]==tid and job["status"]=="completed"
    assert job["cleanup_complete"] and job["last_output_check"]["schema_valid"]
    assert job["structured_wire_contract"]=="data/1"


def test_persisted_owner_is_not_reissued_even_after_cleanup(tmp_path,monkeypatch):
    planner = indexed_planner(tmp_path, monkeypatch, [raw("answer",text="OK")])
    runtime = Runtime("workbuddy",planner)
    app,target = state(tmp_path,runtime)
    first = record(planner.supervisor,"one-turn")
    async def scenario():
        binding = await native.resolve_binding(app,target)
        async def dispatch():
            async with native.work_scope(app,binding,"one-turn") as end:
                return await native.execute_task(app,target,binding,[],{},native.NativeTools({"read":"Read"},None),
                                                 deadline=end,cancelled=lambda:False)
        assert (await dispatch())["text"]=="OK"
        saved = first.read_bytes()
        with pytest.raises(WorkBuddyRuntimeError) as rejected:
            await dispatch()
        assert rejected.value.code=="workbuddy_task_busy"
        assert first.read_bytes()==saved and not planner.supervisor.pending()
    asyncio.run(scenario())


def test_cancel_during_second_step_joins_only_current_worker(tmp_path, monkeypatch):
    planner = indexed_planner(tmp_path, monkeypatch, [raw("tool", "object_read", '{"owner":"target"}'), "wait"])
    manager = planner.supervisor
    app, target = state(tmp_path, Runtime("workbuddy", planner))
    service = Assistant(app)

    async def scenario():
        tid = service.start(ask(target=target))["turnId"]
        task = service.jobs[tid]
        stop = time.monotonic() + 20
        while not manager.active or not service.records.session("sess")[0].get("references"):
            assert not task.done() and time.monotonic() < stop
            await asyncio.sleep(0.02)
        assert tid in manager.active
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        assert not manager.active and not manager.pending() and not manager.queued
        assert json.loads(record(manager, tid).read_bytes())["cleanup_complete"]
        assert service.records.get("sess", tid)["status"] == "interrupted"

    asyncio.run(scenario())
