"""Protected, offline work-assistant boundary regressions."""
import asyncio
import hashlib
import json
import sqlite3
from types import SimpleNamespace

import pytest

from sap_business_agents_platform import work_assistant_goals as goals, work_assistant_tools as tools
from sap_business_agents_platform.work_assistant import Assistant
from tests.test_work_assistant_continuity import state
from tests.test_work_assistant_flow import Script, ask, finish, page
from tests.test_work_assistant_local_runner import synthetic_task


def test_read_whole_source_project_history_and_output(tmp_path,monkeypatch):
    tool = tools.Toolbox(SimpleNamespace(),page(),page())
    p=tmp_path/"one.py"
    program="".join(f"counter={i}\n" for i in range(204))
    p.write_text(program,encoding="utf8")
    tool.source_root=tmp_path.resolve()
    def read(name, **args):
        return tool.read(name,args)["material"]
    def hits(name):
        params={"query":"counter"}
        lines=[]
        while True:
            result=read(name,limit=12000,**params)
            assert not result["next_offset"]
            lines.extend(r["line"] for r in json.loads(result["text"])["matches"])
            if result["next_cursor"] is None: break
            params["cursor"]=result["next_cursor"]
        return lines
    assert hits("source_search")==list(range(1,205))
    assert read("source_read",path="one.py",line=202)["text"].startswith("counter=201")
    task=tool.task=synthetic_task(tmp_path,{"tests/report.py":program})
    assert hits("project_search")==list(range(1,205))
    monkeypatch.setattr("sap_business_agents_platform.work_assistant_execution.run_engineering",
                        lambda *args:(1,b"begin:"+b"b"*12000,b"finished"))
    receipt=read("project_command",runner="python",path="tests/report.py")
    assert len(receipt["output"])==8000 and "begin:" not in receipt["output"]
    output=read("project_output",attempt=receipt["attempt"])
    assert output["text"].startswith("begin:") and output["sha256"]==receipt["output_sha256"]
    assert read("project_output",attempt=receipt["attempt"],offset=12000)["text"].endswith("finished")
    with pytest.raises(ValueError): read("project_output",attempt="../secrets")
    prior=[{"turnId":i,"answer":str(i)} for i in range(29)]
    assert json.loads(tools.history_page(prior,{"cursor":24})["text"])[-1]["turnId"]==0


def test_all_pages_of_business_records():
    con=sqlite3.connect(":memory:")
    con.row_factory=sqlite3.Row
    con.executescript("""
        CREATE TABLE runs(run_id text, status text, created_at integer);
        CREATE TABLE workflow_run_snapshots(run_id text,validation_draft_id text,validation_revision integer);
        CREATE TABLE agent_acceptance_campaigns(campaign_id text,draft_id text,revision integer,status text,phase text,created_at integer);
        CREATE TABLE agent_acceptance_cases(campaign_id text,case_id text,case_order integer,phase text,status text,
            baseline_run_id text,free_query_run_id text,fixed_agent_run_id text);
    """)
    for i in range(113):
        con.execute("INSERT INTO runs VALUES(?, 'ok',?)",(f"run_{i}",i))
        con.execute("INSERT INTO workflow_run_snapshots VALUES(?,'flow',3)",(f"run_{i}",))
        con.execute("INSERT INTO agent_acceptance_campaigns VALUES(?,'case',3,'ok','closed',?)",(str(i),i))
    con.commit()
    state_=SimpleNamespace(store=SimpleNamespace(_connect=lambda:con))
    owner=dict(kind="workflow",id="flow",revision=3)
    box=tools.Toolbox(state_,owner,owner)
    def collect(name,**args):
        rows=[]
        while True:
            response=box.read(name,dict(limit=12000,**args))["material"]
            text=response["text"]
            while response.get("next_offset"):
                response=box.read(name,dict(limit=12000,offset=response["next_offset"],**args))["material"]
                text+=response["text"]
            rows.extend(json.loads(text))
            if response["next_cursor"] is None: return rows
            args["cursor"]=response["next_cursor"]
    assert len({r["id"] for r in collect("object_search",query="run_",kind="run")})==113
    assert len({r["run_id"] for r in collect("related_runs")})==113
    box.discovered["flow"]=owner
    assert len(collect("related_runs",owner_id="flow"))==113
    box.target=dict(kind="agent",id="case",revision=3)
    assert len({r["campaign_id"] for r in collect("related_runs",via="campaign")})==113
    con.close()


def test_full_value_not_preview_and_style_is_advice():
    path="/manifest/title/en"
    goal=dict(scope=[path],fields=[goals._field(path,goals.PURPOSE[path],"prior")],edit=True)
    value="a"*1600+"?"
    c=dict(digest="key",diff=[dict(path=path,after=value[:999]+"…")],proposal={"edits":[]},changed=True)
    actual={"manifest":{"title":{"en":value}}}
    assert not goals.evaluate(dict(goal,expected=value),c,"",actual=actual)["issues"]
    assert "requested_value_mismatch" in goals.evaluate(dict(goal,expected=value[:-1]),c,"",actual=actual)["issues"]
    report=goals.evaluate(goal,c,"",actual=actual)
    assert report["advice"] and not report["issues"]
    token="EWMS4-02"
    goal["sampleHashes"]={"material":"sha256:"+hashlib.sha256(json.dumps(token).encode()).hexdigest()}
    actual["manifest"]["title"]["en"]=token
    assert goals.evaluate(goal,c,"",actual=actual)["items"][0]["status"]=="needs_confirmation"
    assert not goals.evaluate(dict(goal,expected=token),c,"",actual=actual)["issues"]


@pytest.mark.parametrize("provider",["workbuddy","codex"])
def test_project_failures_are_scoped_to_test_and_candidate(tmp_path,provider):
    class Receipts(tools.Toolbox):
        def read(self,name,args,*,stop_check=None):
            if name!="project_test": return super().read(name,args,stop_check=stop_check)
            test=args["path"]
            code,version=results.pop(0)
            return {"source":"isolated_work_copy","material":{"file":test,"exit_code":code,"candidate":version}}
    s=state(tmp_path)
    def run(paths,key):
        rt=Script(provider,[{"action":"tool","name":"project_test","arguments":{"path":p,"runner":"pytest"}}
                         for p in paths]+[{"action":"complete","text":"checked"}])
        return asyncio.run(finish(Assistant(s,runtime=rt,toolbox=Receipts),ask(request=key)))
    results=[(1,"a"),(1,"a"),(0,"a")]
    assert run("ABB","files")["editOutcome"]=="unresolved"
    results=[(1,"a"),(1,"b"),(0,"c")]
    completed=run("AAA","changed")
    assert completed["status"]=="completed" and not completed.get("lastIssue")
    results=[(1,"v"),(1,"v")]
    stopped=run("AA","repeat")
    assert stopped["error"]=="work_repeated_step_without_progress"
    assert stopped["repeatBlocker"]["cause"]=="work_project_test_failed" and stopped["usage"]["tools"]==2
