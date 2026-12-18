"""Offline only: strict native WorkBuddy delivery and durable source draft progress."""
import asyncio
import json
from types import SimpleNamespace

import pytest
from httpx import ASGITransport, AsyncClient

from sap_business_agents_platform.app import create_app
from sap_business_agents_platform.factory import AgentDraftService, DraftError
from tests.test_free_query_history import seed
from sap_business_agents_platform.workbuddy_environment import WorkBuddyError
from sap_business_agents_platform.workbuddy_supervisor import StructuredDataTransport
from tests.test_agent_authoring import _service
from tests.test_pending_free_query_draft import seed_pending, NoAuthor, refresh_digest
from tests.test_platform_runtime import _settings, FakePlanner, FakeEmbeddedProvider


def check(transport, value, final=False):
    origin = "native_terminal" if final else "formatter_hook"
    phase = "native_terminal" if final else "native_candidate"
    return transport.check(value, phase=phase, origin=origin, submission_id="b"*64)["repair_feedback"]


SCHEMA = {"type": "object", "additionalProperties": False, "required": ["field"],
          "properties": {"field": {"$ref": "#/$defs/item"}}, "$defs": {"item": {"type": "string"}}}


@pytest.mark.parametrize("value", [
    {"field": "text"}, {"data": {"data": {"field": "text"}}}, {"data": "{}"},
    {"data": {"field": "text"}, "extra": None}, {"data": {}}, {"data": {"field": 3}},
    {"data": {"field": "text", "other": True}}, None,
])
def test_never_invent_or_discard_fields(value):
    for final in (False, True):
        bridge = StructuredDataTransport(SCHEMA)
        reply = check(bridge, value, final)
        assert not reply["terminal_validated"] and "data" in reply["instruction"]
        with pytest.raises(WorkBuddyError):
            bridge.result({"text": json.dumps(value), "output_format": "native_json_schema"})


def test_only_owned_native_terminal_can_deliver():
    bridge = StructuredDataTransport(SCHEMA)
    wire = {"data": {"field": "text"}}
    assert check(bridge, wire)["terminal_validated"]
    result = {"output_format": "native_json_schema", "text": json.dumps(wire)}
    with pytest.raises(WorkBuddyError):
        bridge.result(result)
    assert check(bridge, wire, True)["terminal_validated"]
    assert json.loads(bridge.result(result)["text"]) == wire["data"]
    with pytest.raises(WorkBuddyError):
        bridge.result({**result, "text": result["text"].replace("text", "tampered")})
    with pytest.raises(WorkBuddyError):
        bridge.result({**result, "output_format": "text"})
    assert not (bridge.operations & {"free_query", "acceptance_baseline", "acceptance_free_query"})


@pytest.mark.parametrize("dismiss", [False, True])
def test_creation_acknowledged_before_completion_and_retry_is_explicit(tmp_path, dismiss):
    async def scenario():
        management, store, settings = _service(tmp_path)
        seed(store, "synthetic", session="session")
        store.update_run("synthetic", thread_id="synthetic-thread")
        expected = refresh_digest(store)
        payload = SimpleNamespace(expected_iteration=1, expected_result_digest=expected, module="MM")
        gate = asyncio.Event()

        class Author:
            calls = 0

            def supports(self, *_):
                return True

            async def author_draft(self, **kw):
                self.calls += 1
                await gate.wait()
                if self.calls == 1:
                    raise WorkBuddyError("workbuddy_structured_output_invalid")
                return {"content_zh": "测试", "content_en": "test", "rule_notes": []}

        author = Author()
        service = AgentDraftService(settings, store, author)
        management.legacy_factory = service
        def attach(draft):
            return management.import_source_draft(draft.draft_id)

        async def send(tag=None):
            return await asyncio.wait_for(service.start_creation("session", payload, attach, tag), 5)
        def current():
            return store.creation_for_run("synthetic")

        initial = await send()
        source = initial["source_draft_id"]
        assert current()["status"] == "creating" and initial["session_id"] == "session"
        assert not store.dismiss_failed_creation(source, current()["updated_at"])
        gate.set()
        await asyncio.gather(*service._background, return_exceptions=True)
        failed = current()
        assert failed["status"] == "failed" and failed["error_code"] == "workbuddy_structured_output_invalid"
        assert management.list_drafts("unpublished")[0]["metadata"]["source_session_id"] == "session"
        with pytest.raises(DraftError):
            await send()
        with pytest.raises(DraftError):
            await send(source + "@wrong")
        assert not store.dismiss_failed_creation(source, "wrong")
        assert author.calls == 1
        if dismiss:
            assert store.dismiss_failed_creation(source, failed["updated_at"])
            assert not management.list_drafts("unpublished") and current() is None
            assert store.get_free_query_session("session")["status"] == "satisfied"
        else:
            assert (await send(source + "@" + failed["updated_at"]))["source_draft_id"] == source
            await asyncio.gather(*service._background)
            assert store.get_free_query_session("session")["draft_id"] == source
            assert store.get_draft_import(source)["managed_draft_id"]
            assert not store.dismiss_failed_creation(source, failed["updated_at"])
            assert author.calls == 2 and current() is None
    asyncio.run(scenario())


@pytest.mark.parametrize("provider", ["codex", "workbuddy"])
def test_background_scaffold_get_and_duplicate_request(tmp_path, provider):
    app = create_app(_settings(tmp_path), planner=FakePlanner(), embedded_provider=FakeEmbeddedProvider())
    store = app.state.store
    app.state.drafts.author = NoAuthor()
    seed_pending(app.state.drafts.settings, store, provider=provider)
    async def scenario():
        # A 202 acknowledges the reservation, not the management import. Keep
        # one ASGI loop alive for the background job without starting services.
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
            root = "/api/free-query-sessions/session"
            url = root + "/agent-draft?background=true"
            digest = (await client.get(root)).json()["accepted_result_digest"]
            body = {"expectedIteration": 1, "expectedResultDigest": digest, "module": "MM"}
            assert (await client.post(url, json={**body, "expectedResultDigest": "wrong"})).status_code == 409
            response = await client.post(url, json=body)
            assert response.status_code == 202
            async with asyncio.timeout(10):
                while True:
                    saved = (await client.get(root)).json()
                    progress = saved.get("draft_creation") or {}
                    assert progress.get("status") != "failed", progress
                    if saved.get("managed_draft_id"):
                        break
                    await asyncio.sleep(0.02)
            assert saved["draft_id"] == response.json()["source_draft_id"]
            duplicate = await client.post(url, json=body)
            assert duplicate.status_code == 201
            assert duplicate.json()["managed_draft_id"] == saved["managed_draft_id"]
            deletion = await client.delete("/api/authoring/draft-creations/" + saved["draft_id"] + "?expected=wrong")
            assert deletion.status_code == 409

    asyncio.run(scenario())
