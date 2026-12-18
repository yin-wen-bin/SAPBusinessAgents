"""Offline draft scheduler -> saved failed turn -> public GET projection."""
import asyncio
import json

import pytest

from sap_business_agents_platform.agent_feedback_context import public_context_diagnostic
from sap_business_agents_platform.runtime_contract import RuntimeContractError
from tests.test_agent_authoring import Runtime, _service, create, feedback_payload, send_and_wait


@pytest.mark.parametrize("native,code,stage", [
    ("draft_prompt_capacity_preflight", "draft_prompt_capacity_preflight", "preflight"),
    ("contextWindowExceeded", "draft_prompt_provider_context_limit", "provider"),
    ("workbuddy_message_limit", "draft_prompt_transport_limit", "transport"),
    ("agent_harness_source_too_large", "draft_prompt_workspace_limit", "workspace"),
])
def test_context_diagnostic_is_saved_and_projected_once(tmp_path, native, code, stage):
    service, store, _ = _service(tmp_path)
    class Failing(Runtime):
        async def review_agent_feedback(self, **kwargs):
            self.calls.append(1)
            err = RuntimeContractError(native)
            err.detail.update(section_chars={"draft":130, "PRIVATE_TEXT":99}, prompt="PRIVATE_TEXT")
            raise err
    service.runtime = Failing()
    draft = create(service)
    _, observed = asyncio.run(send_and_wait(service, draft, feedback_payload(draft)))
    assert service.runtime.calls == [1]
    turn = observed["conversation"][-1]
    decision = turn["decision"]
    assert turn["status"] == "failed" and turn["result_revision"] is None
    assert observed["revision"] == draft["revision"]
    assert decision["error_code"] == code
    assert decision["context_diagnostic"] == {"stage":stage, "section_chars":{"draft":130}}
    stored = store.list_agent_conversation_turns(draft["draft_id"])[-1]
    assert stored["decision"]["context_diagnostic"] == decision["context_diagnostic"]
    assert "PRIVATE_TEXT" not in json.dumps(stored["decision"])


def test_only_bound_safe_counters_survive_public_get():
    diagnostic = {"stage":"arbitrary", "section_chars":{"draft":23,"history":True,"raw":5},
                  "exact_input_tokens":2**80,"window_tokens":0,"reserved_output_tokens":0,
                  "native_error":"private"}
    assert public_context_diagnostic("draft_prompt_transport_limit", diagnostic) == {
        "stage":"transport","section_chars":{"draft":23},"reserved_output_tokens":0}
    assert not public_context_diagnostic("agent_authoring_context_too_large", diagnostic)
    assert not public_context_diagnostic("runtime_cleanup_incomplete", diagnostic)
