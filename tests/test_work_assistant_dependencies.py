"""A host-prompt or evidence/candidate behavior change cannot reuse a stale manifest."""
from hashlib import sha256
from pathlib import Path

from sap_business_agents_platform import runtime_policy, workbuddy_integration, workbuddy_qualification


def test_work_assistant_execution_boundaries_are_in_real_operation_manifests():
    root = Path(runtime_policy.__file__).parent
    files = {p.name for p in root.glob("work_assistant*.py")} | {
        "plugin_api.py", "startup_control.py", "database.py", "agent_authoring.py",
        "workflow_assistant.py", "workflow_candidate.py", "runtime_agent_authoring.py", "workbuddy_driver.py"}
    assert {"work_assistant_runtime.py", "codex_driver.py", "codex_planner.py", "workflow_context_boundary.py",
            "runtime_agent_authoring.py", "workbuddy_driver.py"} <= set(runtime_policy.ORCHESTRATION_FILES)
    assert {"work_assistant_runtime.py", "database.py", "workbuddy_driver.py"} <= set(workbuddy_integration.INFRASTRUCTURE_FILES)
    # Static site and app mounting are covered by the ordinary release freeze;
    # do not couple unrelated business operations to every route/document change.
    assert not {"app.py", "work_assistant_tools.py", "work_assistant_docs.py"}.intersection(
        set(workbuddy_integration.INFRASTRUCTURE_FILES) | set(runtime_policy.ORCHESTRATION_FILES))
    manifests = workbuddy_qualification.dependency_manifests()
    components = manifests["review_agent_feedback"]["components"].values()
    actual = {key: value for component in components for key, value in component["files"].items()}
    assert "work_assistant_codex.py" not in actual
    assert "work_assistant_codex.py" in runtime_policy.ORCHESTRATION_FILES
    for file in files - {"work_assistant_codex.py"}:
        assert actual[file] == sha256((root / file).read_bytes().replace(b"\r\n", b"\n")).hexdigest()
    assert "work_assistant" not in manifests["free_query"]["components"]
    assert not files.intersection(workbuddy_integration.PROTOCOL_FILES)


def test_workbuddy_native_transport_change_invalidates_only_its_sdk_proof(tmp_path, monkeypatch):
    """A changed MCP dispatch must block even when the model check is still valid."""
    import pytest
    from tests.test_workbuddy_three_layers import fixture
    from sap_business_agents_platform.workbuddy_environment import WorkBuddyError

    operation = "review_agent_feedback"
    manager, _ = fixture(tmp_path, monkeypatch, {operation: ["bounded"]})
    env = manager.environment
    release, state = env.release(), env.state()
    protocol = workbuddy_integration.protocol_digest()
    original_hash = workbuddy_integration.file_hash
    changed = set()

    def hash_in_copy(path):
        if path.name in changed:
            return sha256(path.read_bytes() + b"\n# modified adapter\n").hexdigest()
        return original_hash(path)

    monkeypatch.setattr(workbuddy_integration, "file_hash", hash_in_copy)
    changed.add("work_assistant_codex.py")
    workbuddy_integration.require_operation(env, state, release, operation, "bounded")
    changed.add("work_assistant_workbuddy.py")
    with pytest.raises(WorkBuddyError, match="workbuddy_sdk_integration_required"):
        workbuddy_integration.require_operation(env, state, release, operation, "bounded")
    assert workbuddy_integration.protocol_digest() == protocol
