"""Safe startup diagnostics through the real owner; no SDK, SAP or model calls."""
import asyncio
import json
import sys
from types import SimpleNamespace

import pytest

from sap_business_agents_platform import workbuddy_worker as worker
from sap_business_agents_platform.workbuddy_diagnostics import safe_native_failure, safe_progress
from sap_business_agents_platform.runtime_diagnostics import safe_stage_diagnostic
from sap_business_agents_platform.workbuddy_environment import WorkBuddyError
from tests.test_workbuddy_isolation import supervisor


@pytest.mark.parametrize("stage", ["sdk_client_create", "sdk_connecting", "query_submitting", "sdk_closing"])
def test_os_failure_keeps_safe_cause_and_stage(stage):
    frames = []
    boundary = worker.FailureBoundary(lambda: None, lambda kind, **data: frames.append(data), {})
    boundary.stage = stage
    error = FileNotFoundError(2, "secret-prompt/credential/private-path")
    error.winerror = 206
    boundary.failed(error)
    detail = safe_native_failure(frames[0]["diagnostic"])
    projected = safe_stage_diagnostic(detail, schema={})
    # WinError 206 also covers file/path length; only the measured argv
    # preflight can attribute it to command-line length.
    assert projected["failure_code"] == "workbuddy_execution_failed"
    assert projected["failure_stage"] == stage
    assert projected["error_class"] == "FileNotFoundError"
    assert projected["windows_error_code"] == 206 and projected["errno"] == 2
    assert "secret" not in json.dumps([frames, detail, projected])


def test_factory_failure_is_reported_before_client_exists():
    frames = []
    def failed_factory():
        raise TypeError("secret option values")
    async def run():
        async with worker.FailureBoundary(failed_factory, lambda kind, **data: frames.append(data), {}):
            pytest.fail("No client can be entered")
    with pytest.raises(TypeError):
        asyncio.run(run())
    assert frames[0]["diagnostic"]["failure_stage"] == "sdk_client_create"
    assert frames[0]["diagnostic"]["error_class"] == "TypeError"
    assert "secret" not in json.dumps(frames)


def test_unknown_transport_api_is_blocked_without_fallback(monkeypatch):
    def forbidden_client(**_kwargs):
        pytest.fail("Unsupported SDK must not create a client or fall back")
    monkeypatch.setitem(sys.modules, "codebuddy_agent_sdk", SimpleNamespace(CodeBuddySDKClient=forbidden_client))
    monkeypatch.setitem(sys.modules, "codebuddy_agent_sdk.transport", SimpleNamespace(SubprocessTransport=type("UnknownTransport", (), {})))
    options = SimpleNamespace(system_prompt="unchanged policy")
    with pytest.raises(worker.NativeTerminalFailure, match="workbuddy_cli_transport_unsupported"):
        worker.create_sdk_client(options)
    assert options.system_prompt == "unchanged policy"


@pytest.mark.parametrize("invalid", [[], {}, True, "credential=private", -1, 2**54])
def test_transport_diagnostic_rejects_untrusted_fields(invalid):
    detail = safe_native_failure({"failure_code": "workbuddy_cli_command_too_long",
        "failure_source": "cli_preflight", "failure_stage": invalid, "error_class": invalid,
        "command_line_utf16_units": invalid, "windows_error_code": invalid,
        "errno": invalid, "argv": ["private"], "system_prompt": "private"})
    assert detail == {"failure_code": "workbuddy_cli_command_too_long", "failure_source": "cli_preflight"}


def test_fake_exception_class_name_cannot_enter_safe_diagnostics():
    frames = []
    boundary = worker.FailureBoundary(lambda: None, lambda kind, **data: frames.append(data), {})
    error = type("FileNotFoundError", (Exception,), {})("private")
    boundary.failed(error)
    assert frames[0]["diagnostic"]["error_class"] == "unknown"


def test_preflight_failure_survives_owner_storage_and_cleanup(tmp_path, monkeypatch):
    owner, binding = supervisor(tmp_path, monkeypatch)
    events = []
    with pytest.raises(WorkBuddyError, match="workbuddy_cli_command_too_long") as caught:
        asyncio.run(owner.run(task_id="cli-preflight", snapshot=binding, operation="review_workflow",
            payload={"scenario": "cli_command_too_long"}, seconds=30,
            emit=lambda kind, data: events.append((kind, data))))
    saved = json.loads(next((owner.environment.root / "jobs").glob("*.json")).read_text())
    detail = saved["failure_diagnostic"]
    assert saved["status"] == "failed" and saved["cleanup_complete"]
    assert not owner.pending() and not owner.active
    assert detail["command_line_utf16_units"] == 34000
    assert detail["command_line_limit_utf16_units"] == 32767
    assert detail["failure_source"] == "cli_preflight"
    assert caught.value.detail["failure_stage"] == "sdk_connecting"
    kind, data = next((kind, data) for kind, data in events if kind == "workbuddy_native_failure")
    public = safe_progress(kind, data)
    assert public["command_line_utf16_units"] == 34000
    projected = safe_stage_diagnostic(public, schema={})
    assert projected["failure_source"] == "cli_preflight"
    assert projected["command_line_utf16_units"] == 34000
    assert "secret-prompt" not in json.dumps([saved, events, projected])
    assert "private-path" not in json.dumps([saved, events, projected])
