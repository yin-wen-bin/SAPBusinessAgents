"""Offline regressions for native context, scoped reads, proposal repair and reported cost."""
import asyncio
import json
from types import SimpleNamespace

import pytest

from sap_business_agents_platform import work_assistant_runtime as native
from sap_business_agents_platform.work_assistant_catalog import references, related_terms
from sap_business_agents_platform.work_assistant_docs import Documents
from sap_business_agents_platform.work_assistant_sessions import relevant_history
from sap_business_agents_platform.work_assistant_tools import Toolbox, bounded, history_page
from tests import test_work_assistant_advice as advice
from tests.test_work_assistant_continuity import state
from tests.test_work_assistant_flow import page


def test_on_demand_history_and_exact_target():
    target = {"kind":"agent","id":"draft","revision":3}
    rows = [
        {"target":{**target,"revision":2},"turnId":"a","applied":True,"resultRevision":3,"readback":"matched"},
        {"target":target,"turnId":"b","editOutcome":"awaiting_input","answer":"Which scope?"},
        {"target":target,"turnId":"c","assistantResponse":"old suggestion "+"x"*5000,"answer":"platform receipt"},
        {"target":{**target,"id":"wrong"},"turnId":"d","answer":"other object"},
    ]
    brief = relevant_history(rows,target,"Set suitable values for all fields")
    assert "old suggestion" not in str(brief) and "other object" not in str(brief)
    assert brief[0]["question"]=="Which scope?" and brief[1]["last_save"]["readback"]=="matched"
    for msg in ["请解释上次建议","continue with your suggestion"]:
        prior = relevant_history(rows,target,msg)[-1]
        assert "old suggestion" in prior["excerpt"] and prior["has_more"] and prior["turnId"]=="c"
    restored = json.loads(history_page(rows,{"turn_id":"c"})["text"])
    assert len(restored)==1 and restored[0]["assistantResponse"]==rows[2]["assistantResponse"]
    assert "not a user decision" in restored[0]["answerRole"]


def test_request_dedup_keeps_one_copy_and_points_to_correct_item():
    current = {"user_message":"调查","work_target":{"id":"a"}}
    prev = {"observation":{"decision":"x"*500}}
    envelope = {"observations":current,"history":[{"message":"调查","target":{"id":"a"}},prev,prev]}
    result = native._wire_context(envelope)
    assert result["history"]==[prev,{"observation_same_as":"/history/0/observation"}]
    assert len(envelope["history"])==3


def test_no_billing_unobserved_calls_or_thread_totals():
    with native.native_context():
        cumulative = {"total":{"input_tokens":118,"cached_input_tokens":10,"output_tokens":17},"last":{"total_tokens":2}}
        native.record_usage(cumulative,resumed=True)
        assert native.consume_usage()=={}
        native.record_usage(cumulative)
        assert native.consume_usage()=={"tokens":135,"inputTokens":118,"outputTokens":17,"cachedInputTokens":10}
        assert native.consume_usage()=={}
    assert native.usage_fields({"total_tokens":False,"input_tokens":-1,"model_calls":0,"api_key":"secret"})=={"modelCalls":0}


def test_source_indexes_are_disjoint_even_after_browsing_both():
    docs = Documents(reader=lambda url: pytest.fail("index searches must stay offline"))
    official = docs.search("")
    general = docs.public_search("")
    assert official and general and docs.search("")==official
    assert not {a["url"] for a in official}.intersection(a["url"] for a in general)
    assert docs.public_search("库存管理")[0]["id"]=="public-inventory"
    assert not docs.search("Inventory")


def test_paged_reference_can_be_narrowed_and_content_guarded(tmp_path):
    ctx = state(tmp_path/"ctx")
    ctx.workflows = SimpleNamespace(
        catalog=lambda _: [{"id":"flow","version":"1.1.0","publication":{"evidence":"published"}}],
        versions=lambda _: [{"version":"1.1.0"}],
        get_version=lambda k,v: {"id":k,"version":v,"nodes":[{"mapping":{"to":"原样"*7600}}]})
    box = Toolbox(ctx,page(),page())
    args = {"id":"flow","kind":"workflow","path":"/definition/nodes/0/mapping/to","limit":10**6}
    first = box.read("catalog_read",args)["material"]
    assert first["reference_only"] and first["next_offset"] and first["path"]==args["path"]
    second = box.read("catalog_read",dict(args,offset=first["next_offset"],expected_sha256=first["sha256"]))["material"]
    assert first["text"]+second["text"]=="原样"*7600 and second["next_offset"] is None
    with pytest.raises(ValueError,match="work_read_content_changed"):
        bounded("new",{"expected_sha256":first["sha256"]})
    for key in ["document_search","public_search"]:
        assert box.read(key,{"query":"unknown-name-xyz"})["material"]["hint"]
        assert box.sources[-1]["readStatus"]=="index_only"


def test_same_interface_preferred_but_not_required():
    entries = [{"slug":slug,"title":"物料库存","version":"1.2.0","execution":{"api":api}}
               for slug,api in [("a","API_A"),("b","API_B")]]
    ctx = SimpleNamespace(agents=SimpleNamespace(list_all=lambda:entries,publication_store=None))
    hits = list(references(ctx,{"query":"库存"},related=related_terms(entries[1])))
    assert [r["id"] for r in hits]==["b","a"]
    assert "interface" in hits[0]["shared"] and "execution" not in hits[0]
    assert hits[0]["publication"]=="needs_review"


def test_native_schema_pinpoints_bad_recommendation_without_echoing_values():
    async def check():
        called = []
        async def apply(name,args):
            called.append(args)
            return {"ok":True}
        tools = native.NativeTools({"prepare":"stage"},apply)
        wrong = {"edits":[],"recommendations":{advice.SLUG:{"value":"private-draft"}}}
        issue = await tools.invoke("prepare",wrong,call_id="a")
        assert issue["field"]==["recommendations",advice.SLUG] and issue["expected"]["type"]=="string"
        assert not called and "private-draft" not in str(issue)
        assert await tools.invoke("prepare",wrong,call_id="a")==issue
        assert (await tools.invoke("prepare",advice.suggestion(),call_id="b"))["ok"]
        assert len(called)==1
    asyncio.run(check())


@pytest.mark.parametrize("provider",["workbuddy","codex"])
def test_failed_format_then_keep_all_without_extra_turn(tmp_path,provider):
    keep = ["/manifest/"+x.replace("_","/") for x in advice.values]
    malformed = {"edits":[],"recommendations":[{"value":"do-not-echo"}]}
    app,obj,send = advice.scenario(tmp_path,[("prepare",malformed),("prepare",advice.suggestion(keep=keep))],provider)
    result = asyncio.run(advice.finish(app,send(savePolicy="auto")))
    assert result["editOutcome"]=="unchanged" and not result.get("applied")
    assert result["verification"]["total"]==0 and not result.get("candidate")
    usage = result["usage"]
    assert usage["calls"]==1 and usage["tools"]==2 and usage["changedFields"]==0
    totals = usage["toolStats"]["prepare"]
    assert totals["formatErrors"]==totals["verified"]==1
    assert usage["toolResultBytes"]==totals["bytes"]>0 and "do-not-echo" not in str(usage)
    issue = app.runtime.results[0]
    assert issue["validation"]["validation_issues"][0]["field"]=="recommendations" and "do-not-echo" not in str(issue)
    assert app.state.store.get_agent_authoring_draft(obj["id"])["revision"]==obj["revision"]


@pytest.mark.parametrize("provider",["workbuddy","codex"])
@pytest.mark.parametrize("bad",[{"edits":"x"},{"arguments_json":"{"}])
def test_bad_replacement_cannot_save_an_older_proposal(tmp_path,provider,bad):
    class Typed(advice.Callbacks):
        async def execute_task(self,state,target,binding,history,observation,tools,**kw):
            native._dispatch_notice.get()(binding)
            result = await tools.invoke("prepare",advice.proposal(owner="Materials"),call_id="1")
            assert not result["review"]["issues"]
            failure = await tools.invoke("prepare",bad,call_id="2")
            assert failure["code"]=="work_tool_invalid_arguments"
            assert await tools.invoke("prepare",bad,call_id="2")==failure
            return {"outcome":"complete","text":"Done"}

    app,obj,send = advice.scenario(tmp_path,[],provider)
    app.runtime = Typed(provider,[])
    result = asyncio.run(advice.finish(app,send("将业务域改为 Materials",savePolicy="auto")))
    assert result["usage"]["tools"]==2 and result["usage"]["toolStats"]["prepare"]["formatErrors"]==1
    assert not result.get("applied") and result.get("editOutcome")=="verification_incomplete"
    assert app.state.store.get_agent_authoring_draft(obj["id"])["revision"]==obj["revision"]


def test_workbuddy_partial_usage_not_guessed_or_counted_as_requests():
    with native.native_context():
        native._native.get()["provider"] = "workbuddy"
        native.record_usage({"input_tokens":12,"output_tokens":8,"num_turns":3,
                             "cache_read_input_tokens":49,"cache_creation_input_tokens":5})
        assert native.consume_usage()=={"inputTokens":12,"outputTokens":8,"cachedInputTokens":49,
                                        "cacheWriteTokens":5,"sdkTurns":3}
        native.record_usage({"total_tokens":40,"model_calls":False})
        assert native.consume_usage()=={"tokens":40}
