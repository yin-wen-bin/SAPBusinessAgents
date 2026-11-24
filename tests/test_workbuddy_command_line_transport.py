"""Offline integration with the installed SDK, never its CLI or any service.

Set SAPBA_TEST_WORKBUDDY_SITE_PACKAGES to an existing isolated SDK site-packages
directory to run these checks. Nothing is installed or written into that runtime.
Only the process/network boundary is fake: argument construction, client/query
initialization, JSON framing, byte/text streams and SDK cleanup are real.
"""
from __future__ import annotations

import asyncio
import copy
import importlib
import json
import os
import socket
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import anyio
import pytest

from sap_business_agents_platform import workbuddy_worker as worker
from sap_business_agents_platform.runtime_harness_contract import terminal_schema
from sap_business_agents_platform.runtime_strict_schema import NativeContract


@pytest.fixture
def offline_event_loop():
    # Windows asyncio uses a loopback socketpair for its self-pipe. Construct
    # that infrastructure before forbidding SDK socket use, not an exception
    # that would allow the SDK to reach arbitrary local services.
    with asyncio.Runner() as runner:
        runner.get_loop()
        yield runner


@pytest.fixture
def installed_sdk(monkeypatch, offline_event_loop):
    """Guard every external edge before importing a separately installed SDK."""
    def forbidden(*_args, **_kwargs):
        raise AssertionError("offline SDK regression attempted an external operation")

    async def forbidden_async(*_args, **_kwargs):
        forbidden()

    monkeypatch.setattr(sys, "dont_write_bytecode", True)
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    monkeypatch.setattr(os, "system", forbidden)
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket.socket, "connect_ex", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)
    monkeypatch.setattr(socket, "getaddrinfo", forbidden)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", forbidden_async)
    monkeypatch.setattr(asyncio, "create_subprocess_shell", forbidden_async)
    monkeypatch.setattr(anyio, "open_process", forbidden_async)
    monkeypatch.setattr(anyio, "connect_tcp", forbidden_async)
    # SDK client construction changes this in-process variable. Restore it too.
    monkeypatch.setenv("CODEBUDDY_CODE_ENTRYPOINT", "offline-regression")
    site_packages = os.environ.get("SAPBA_TEST_WORKBUDDY_SITE_PACKAGES")
    if site_packages:
        monkeypatch.syspath_prepend(site_packages)
    sdk = pytest.importorskip("codebuddy_agent_sdk")
    assert getattr(sdk, "__file__", None), "this test requires the real SDK, not a test fake"
    if site_packages:
        assert Path(sdk.__file__).resolve().is_relative_to(Path(site_packages).resolve())
    transport_module = importlib.import_module("codebuddy_agent_sdk.transport.subprocess")
    # Do not even inspect the installed CLI executable or its neighboring files.
    monkeypatch.setattr(transport_module, "get_cli_version", lambda _path: "offline-test")
    monkeypatch.setattr(transport_module, "get_cli_path", forbidden)
    monkeypatch.setattr(sdk, "authenticate", forbidden_async)
    monkeypatch.setattr(sdk, "logout", forbidden_async)
    return SimpleNamespace(sdk=sdk, transport=transport_module.SubprocessTransport,
                           run=offline_event_loop.run)


class FakeReadBytes:
    def __init__(self, events, name):
        self.send_stream, self.receive_stream = anyio.create_memory_object_stream(10)
        self.events, self.name, self.closed = events, name, False

    async def receive(self, _max_bytes=65536):
        return await self.receive_stream.receive()

    async def aclose(self):
        self.closed = True
        self.events.append(self.name + "_closed")
        await self.receive_stream.aclose()


class FakeWriteBytes:
    def __init__(self, process):
        self.process, self.closed = process, False

    async def send(self, value):
        assert isinstance(value, bytes) and value.endswith(b"\n")
        for line in value.splitlines():
            message = json.loads(line)
            self.process.messages.append(message)
            if message["type"] == "control_request":
                assert message["request"]["subtype"] == "initialize"
                self.process.events.append("initialize")
                self.process.initialize_seen.set()
            elif message["type"] == "user":
                assert self.process.acknowledged, "user prompt preceded initialize acknowledgement"
                self.process.events.append("user")
            else:
                raise AssertionError("unexpected SDK stdin message")

    async def aclose(self):
        self.closed = True
        self.process.events.append("stdin_closed")


class FakeProcess:
    """In-memory process replacement feeding real SDK stream parsers."""
    def __init__(self):
        self.events, self.messages = ["spawn"], []
        self.initialize_seen = anyio.Event()
        self.acknowledged = False
        self.stdin = FakeWriteBytes(self)
        self.stdout = FakeReadBytes(self.events, "stdout")
        self.stderr = FakeReadBytes(self.events, "stderr")
        self.returncode = None
        self.terminated = self.killed = self.waited = False

    async def acknowledge(self, *, error=False):
        await self.initialize_seen.wait()
        self.acknowledged = not error
        self.events.append("ack_error" if error else "ack")
        response = {"type": "control_response", "response": {
            "request_id": self.messages[0]["request_id"],
            "subtype": "error" if error else "success",
            **({"error": "offline initialize rejected"} if error else {"response": {}}),
        }}
        await self.stdout.send_stream.send(json.dumps(response).encode() + b"\n")

    def terminate(self):
        self.terminated = True
        self.events.append("terminate")

    def kill(self):
        self.killed = True
        self.events.append("kill")

    async def wait(self):
        self.waited, self.returncode = True, 0
        self.events.append("wait")
        return self.returncode


@pytest.fixture
def fake_processes(installed_sdk, monkeypatch):
    processes, launches = [], []

    async def open_process(argv, **kwargs):
        process = FakeProcess()
        processes.append(process)
        launches.append((argv, kwargs))
        return process

    monkeypatch.setattr(anyio, "open_process", open_process)
    return SimpleNamespace(processes=processes, launches=launches)


def options_for(sdk, *, append=False, site="china"):
    schema = NativeContract(terminal_schema(None, version=2)).schema
    prompt = ('Offline policy: preserve every authorization. 引号 " 😀 \\ \n' * 300
              + worker.NATIVE_CAPTURE_INSTRUCTIONS)

    async def permission(*_args):
        return sdk.PermissionResultDeny(message="offline_test_denies_execution")

    server = SimpleNamespace(connect=lambda _transport: None)
    options = sdk.CodeBuddyAgentOptions(
        system_prompt=sdk.AppendSystemPrompt(append=prompt) if append else prompt,
        codebuddy_code_path="C:\\Offline SDK 安全 😀\\" + "nested\\" * 12 + "codebuddy.exe",
        cwd="C:\\Offline workspace 空格\\",
        model="offline-model", permission_mode="default", max_turns=7,
        request_timeout_ms=2000, tools=["StructuredOutput"],
        allowed_tools=["StructuredOutput", "mcp__sapba__read_evidence"],
        disallowed_tools=["Bash", "Write"], setting_sources=[], persist_session=False,
        resume=None, can_use_tool=permission,
        mcp_servers={"sapba": {"type": "sdk", "name": "sapba", "server": server},
                     "offline": {"command": "never-executed", "args": ["quoted \" value"]}},
        env={"CODEBUDDY_CODE_PATH": "frozen-offline-path", "OFFLINE_SENTINEL": "unchanged",
             **({"CODEBUDDY_INTERNET_ENVIRONMENT": "internal"} if site == "china" else {})},
        thinking={"type": "enabled", "budget_tokens": 1024}, effort="high",
        extra_args={"print": None, "strict-mcp-config": None,
                    "max-budget-usd": "0.25",
                    "json-schema": json.dumps(schema, ensure_ascii=False, separators=(",", ":"))},
    )
    return options, schema, prompt


def without_prompt(arguments):
    result = list(arguments)
    for flag in ("--system-prompt", "--append-system-prompt"):
        if flag in result:
            index = result.index(flag)
            del result[index:index + 2]
    return result


@pytest.mark.parametrize("append", [False, True])
@pytest.mark.parametrize("site", ["china", "international"])
def test_full_report_v2_schema_and_policy_use_real_initialize_stdin(
    installed_sdk, fake_processes, append, site,
):
    options, schema, prompt = options_for(installed_sdk.sdk, append=append, site=site)
    snapshot = copy.deepcopy(vars(options))
    original_mcp = copy.copy(options.mcp_servers)
    unadapted = installed_sdk.transport(options=options)
    original_args = unadapted._build_args()
    original_units = worker.windows_command_line_units([unadapted._get_cli_path(), *original_args])
    client = worker.create_sdk_client(options)
    transport = client._custom_transport
    adapted_args = transport._build_args()

    assert original_units > 32767
    assert transport.command_line_utf16_units < 32767
    assert adapted_args == without_prompt(original_args)
    assert client.options is options and vars(options) == snapshot
    assert options.mcp_servers == original_mcp
    assert transport.options is not options and transport.options.system_prompt is None
    assert json.loads(adapted_args[adapted_args.index("--json-schema") + 1]) == schema
    assert schema == NativeContract(terminal_schema(None, version=2)).schema
    assert transport.options.extra_args is options.extra_args
    assert transport.options.can_use_tool is options.can_use_tool
    assert transport._sdk_mcp_servers["sapba"] is original_mcp["sapba"]["server"]
    for name, value in vars(unadapted.options).items():
        if name != "system_prompt":
            assert getattr(transport.options, name) == value, name

    async def run():
        async with client:
            process = fake_processes.processes[0]
            pending = asyncio.create_task(client.query("offline user request 未截断 😀"))
            with anyio.fail_after(5):
                await process.initialize_seen.wait()
                assert not pending.done()
                assert len(process.messages) == 1
                request = process.messages[0]["request"]
                assert request["hasPrompt"] is True
                assert request["sdkMcpServers"] == ["sapba"]
                assert request["systemPrompt"] == (None if append else prompt)
                assert request["appendSystemPrompt"] == (prompt if append else None)
                assert prompt.endswith(worker.NATIVE_CAPTURE_INSTRUCTIONS)
                await process.acknowledge()
                await pending
            assert process.messages[1]["message"]["content"] == "offline user request 未截断 😀"
            # Repeated query must not duplicate or mutate the initialization policy.
            await client.query("second offline request")
            assert [entry["type"] for entry in process.messages] == ["control_request", "user", "user"]
        await asyncio.sleep(0)  # Cleanup must not leave the SDK cancellation scope active.

    installed_sdk.run(run())
    process = fake_processes.processes[0]
    argv, launch = fake_processes.launches[0]
    assert argv == [options.codebuddy_code_path, *adapted_args]
    assert worker.windows_command_line_units(argv) == transport.command_line_utf16_units
    assert launch["cwd"] == options.cwd
    for name, value in options.env.items():
        assert launch["env"][name] == value
    assert launch["env"]["MAX_THINKING_TOKENS"] == "1024"
    assert launch["env"]["DISABLE_AUTOUPDATER"] == "1"
    assert process.events[:4] == ["spawn", "initialize", "ack", "user"]
    assert process.stdin.closed and process.stderr.closed
    assert process.terminated and process.waited and not process.killed
    assert transport.is_closed and transport._process is None
    assert client.options is options and vars(options) == snapshot


@pytest.mark.parametrize("outcome", ["rejected", "cancelled"])
def test_initialization_failure_or_cancel_never_sends_user_and_closes(
    installed_sdk, fake_processes, outcome,
):
    options, _, _ = options_for(installed_sdk.sdk)
    client = worker.create_sdk_client(options)

    async def run():
        async with client:
            process = fake_processes.processes[0]
            pending = asyncio.create_task(client.query("must never reach CLI"))
            with anyio.fail_after(5):
                await process.initialize_seen.wait()
                if outcome == "rejected":
                    await process.acknowledge(error=True)
                    with pytest.raises(installed_sdk.sdk.CLIConnectionError, match="offline initialize rejected"):
                        await pending
                else:
                    pending.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await pending
                assert [item["type"] for item in process.messages] == ["control_request"]
                assert not client._query._initialized
        await asyncio.sleep(0)
        # Cleanup is idempotent and does not leave a cancelled outer task.
        await client.disconnect()

    installed_sdk.run(run())
    process = fake_processes.processes[0]
    assert process.stdin.closed and process.stderr.closed and process.terminated and process.waited
    assert "user" not in process.events
    assert process.events.count("terminate") == process.events.count("wait") == 1


@pytest.mark.parametrize("target_units", [32767, 32768])
def test_real_transport_guards_exact_windows_limit_before_spawn(
    installed_sdk, fake_processes, monkeypatch, target_units,
):
    options = installed_sdk.sdk.CodeBuddyAgentOptions(
        codebuddy_code_path="C:\\Offline path 😀\\" + "目录\\" * 80 + "codebuddy.exe",
        system_prompt="must travel through initialize only", extra_args={"offline-padding": "x"},
    )
    baseline = installed_sdk.transport(options=options)
    # Padding is plain ASCII so each added character increases quoted argv by exactly one unit.
    stripped = without_prompt(baseline._build_args())
    base_units = worker.windows_command_line_units([baseline._get_cli_path(), *stripped])
    options.extra_args["offline-padding"] += "x" * (target_units - base_units)
    client = worker.create_sdk_client(options)
    transport = client._custom_transport
    # Test Windows preflight on non-Windows CI too, without replacing global os.name.
    monkeypatch.setattr(worker, "os", SimpleNamespace(name="nt"))

    async def run():
        if target_units > 32767:
            with pytest.raises(worker.NativeTerminalFailure) as error:
                await client.__aenter__()
            assert error.value.code == "workbuddy_cli_command_too_long"
            assert error.value.source == "cli_preflight"
            assert error.value.command_line_utf16_units == target_units
            assert fake_processes.launches == []
        else:
            async with client:
                assert len(fake_processes.launches) == 1
                assert fake_processes.processes[0].messages == []
        assert transport.command_line_utf16_units == target_units

    installed_sdk.run(run())


def test_oversized_complete_schema_is_rejected_without_truncation_or_spawn(
    installed_sdk, fake_processes, monkeypatch,
):
    options, schema, prompt = options_for(installed_sdk.sdk)
    schema["description"] = 'Complete offline schema description 😀 "\\ ' * 1500
    complete_json = json.dumps(schema, ensure_ascii=False, separators=(",", ":"))
    options.extra_args["json-schema"] = complete_json
    client = worker.create_sdk_client(options)
    monkeypatch.setattr(worker, "os", SimpleNamespace(name="nt"))

    async def run():
        with pytest.raises(worker.NativeTerminalFailure, match="workbuddy_cli_command_too_long"):
            await client.__aenter__()

    installed_sdk.run(run())
    assert fake_processes.launches == []
    assert client._custom_transport.command_line_utf16_units > 32767
    assert client.options.system_prompt == prompt
    assert client.options.extra_args["json-schema"] == complete_json
    assert client._custom_transport.options.extra_args["json-schema"] == complete_json
    assert json.loads(complete_json) == schema


@pytest.mark.parametrize("arguments", [
    ["x" * 32766],
    ["x" * 32767],
    ["C:\\Program Files\\工具 😀\\cli.exe", "", 'embedded " quote', "space trailing\\"],
    ["cli.exe", "😀" * 5000, 'slashes\\\\\"quoted"', "C:\\long path\\" * 100],
    ["cli.exe", "unpaired-\ud800-surrogate"],
])
def test_windows_units_include_quoting_surrogate_pairs_and_terminating_nul(arguments):
    serialized = subprocess.list2cmdline(arguments)
    expected = sum(2 if ord(character) > 0xFFFF else 1 for character in serialized) + 1
    assert worker.windows_command_line_units(arguments) == expected
    if len(arguments) == 1:
        assert expected == len(arguments[0]) + 1


def test_real_open_process_error_surfaces_without_sending_a_user(installed_sdk, monkeypatch):
    calls, events = [], []

    async def denied(argv, **_kwargs):
        calls.append(argv)
        error = OSError("offline process denied")
        error.winerror = 206
        raise error

    monkeypatch.setattr(anyio, "open_process", denied)
    options, _, _ = options_for(installed_sdk.sdk)
    client = worker.create_sdk_client(options)
    boundary = worker.FailureBoundary(lambda: client,
        lambda kind, **data: events.append((kind, data)), {"terminal_result_received": False})

    async def run():
        with pytest.raises(OSError) as error:
            async with boundary:
                pytest.fail("failed process creation entered the SDK body")
        assert error.value.winerror == 206
        assert not client._connected and client._query is None
        assert client._custom_transport._process is None

    installed_sdk.run(run())
    assert len(calls) == 1
    assert len(events) == 1 and events[0][0] == "error"
    event = events[0][1]
    # WinError 206 also covers invalid/long paths; only measured argv overflow
    # proves the explicit command-line-limit error.
    assert event["code"] == "workbuddy_execution_failed"
    diagnostic = event["diagnostic"]
    assert diagnostic["windows_error_code"] == 206
    assert diagnostic["error_class"] == "OSError"
    assert diagnostic["failure_stage"] == "sdk_connecting"
    assert diagnostic["command_line_utf16_units"] < 32767
    assert "offline process denied" not in json.dumps(events)
    assert options.codebuddy_code_path not in json.dumps(events)
