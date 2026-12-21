from __future__ import annotations

import asyncio
import json
import sqlite3
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from sap_business_agents_platform.app import create_app
from sap_business_agents_platform.config import Settings
from sap_business_agents_platform.integrations import (
    CodexAppServerIntegrationAdapter,
    IntegrationError,
    IntegrationGateway,
    IntegrationStateStore,
    UnavailableIntegrationAdapter,
    WorkBuddyIntegrationAdapter,
)


class _LocalPlugins:
    def list(self) -> list[dict[str, Any]]:
        return [
            {
                "plugin_id": "business-agent-catalog",
                "version": "1.0.0",
                "name": {"zh": "Agent 目录", "en": "Agent catalog"},
                "description": {"zh": "本地", "en": "Local"},
                "capabilities": [
                    {"capability": "business_agents.v1", "operations": ["list"]}
                ],
                "enabled": True,
                "status": "ready",
                "health": {"ok": True},
            }
        ]


class _SDKManager:
    def list(self) -> list[dict[str, Any]]:
        return []


class _FakeAdapter:
    backend_id = "codex-app-server"
    provider_id = "codex"

    def __init__(self) -> None:
        self.invocations: list[dict[str, Any]] = []
        self.contract = {
            "native_tool": "send_mail",
            "title": "Send mail",
            "description": "Send one message",
            "input_schema": {
                "type": "object",
                "properties": {
                    "to": {"type": "array", "items": {"type": "string"}},
                    "cc": {"type": "array", "items": {"type": "string"}},
                    "bcc": {"type": "array", "items": {"type": "string"}},
                    "subject": {"type": "string"},
                    "body": {"type": "string"},
                },
                "required": ["to", "cc", "bcc", "subject", "body"],
                "additionalProperties": False,
            },
            "output_schema": {
                "type": "object",
                "properties": {"messageId": {"type": "string"}},
            },
        }

    def describe_capabilities(self) -> dict[str, Any]:
        return {
            "runtime_provider_id": "codex",
            "integration_backend_id": self.backend_id,
            "resource_kinds": ["mcp_server"],
            "features": {
                "catalog": True,
                "configuredDiscovery": True,
                "status": True,
                "authentication": True,
                "configuration": True,
                "directToolCall": True,
            },
            "credential_owner": "runtime",
            "readiness": "production",
            "blockers": [],
        }

    def describe_setup_options(self) -> dict[str, Any]:
        return {
            "configuration_scope": "user",
            "credential_owner": "runtime",
            "modes": [],
            "blockers": [],
        }

    async def read_setup_configuration(
        self, connection: dict[str, Any]
    ) -> dict[str, Any]:
        del connection
        raise IntegrationError(
            "Setup is unavailable in this fake.",
            code="runtime_integration_configuration_unavailable",
        )

    async def validate_setup(self, draft: dict[str, Any]) -> dict[str, Any]:
        del draft
        raise IntegrationError(
            "Setup is unavailable in this fake.",
            code="runtime_integration_configuration_unavailable",
        )

    async def commit_setup(self, draft: dict[str, Any]) -> dict[str, Any]:
        del draft
        raise IntegrationError(
            "Setup is unavailable in this fake.",
            code="runtime_integration_configuration_unavailable",
        )

    async def begin_authentication(
        self, connection: dict[str, Any]
    ) -> dict[str, Any]:
        del connection
        return {
            "outcome": "open_auth_url",
            "url": "https://login.example.test/oauth",
            "status": "authentication_required",
            "auth_status": "not_logged_in",
        }

    async def list_catalog(self, force_refresh: bool = False) -> list[dict[str, Any]]:
        del force_refresh
        tool = deepcopy(self.contract)
        from sap_business_agents_platform.integrations import _tool_schema_hash

        tool["schema_hash"] = _tool_schema_hash(tool)
        return [
            {
                "source_kind": "mcp_server",
                "native_id": "outlook-email",
                "name": "Outlook Email",
                "description": "Mail connector",
                "installed": True,
                "enabled": True,
                "auth_status": "logged_in",
                "health_status": "healthy",
                "capabilities": [
                    {
                        "capability": "mail.v1",
                        "operations": ["search", "read", "draft", "send"],
                    }
                ],
                "tools": [tool],
            }
        ]

    async def begin_connection(self, item: dict[str, Any]) -> dict[str, Any]:
        return {
            "outcome": "ready",
            "status": "ready",
            "auth_status": item["auth_status"],
            "health_status": item["health_status"],
            "native_connection_id": item["native_id"],
        }

    async def refresh_status(self, connection: dict[str, Any]) -> dict[str, Any]:
        del connection
        return {
            "status": "ready",
            "auth_status": "logged_in",
            "health_status": "healthy",
        }

    async def set_enabled(
        self, connection: dict[str, Any], enabled: bool
    ) -> dict[str, Any]:
        del connection
        return {
            "status": "ready" if enabled else "disabled",
            "auth_status": "logged_in",
            "health_status": "healthy",
        }

    async def get_tool_contract(
        self, native_server: str, native_tool: str
    ) -> dict[str, Any]:
        assert native_server == "outlook-email"
        assert native_tool == "send_mail"
        return deepcopy(self.contract)

    async def invoke_exact(
        self,
        connection: dict[str, Any],
        binding: dict[str, Any],
        arguments: dict[str, Any],
        approval_context: dict[str, Any] | None,
    ) -> dict[str, Any]:
        self.invocations.append(
            {
                "connection": connection,
                "binding": binding,
                "arguments": arguments,
                "approval": approval_context,
            }
        )
        return {"messageId": "native-message-1"}

    async def close(self) -> None:
        return None


class _FakeCodexTransport:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.config: dict[str, Any] = {"mcp_servers": {}}

    async def request(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        approval_context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        del approval_context
        self.calls.append((method, params or {}))
        if method == "app/list":
            return {
                "data": [
                    {
                        "id": "outlook-app",
                        "name": "Outlook",
                        "installUrl": "https://example.test/install",
                    }
                ],
                "nextCursor": None,
            }
        if method == "app/read":
            assert params == {"appIds": ["outlook-app"], "includeTools": True}
            return {
                "apps": [
                    {
                        "id": "outlook-app",
                        "name": "Outlook",
                        "description": "Outlook app",
                        "installUrl": "https://example.test/install",
                        "oauth": {"access_token": "must-not-leak"},
                        "toolSummaries": [{"name": "search_mail"}],
                    }
                ],
                "missingAppIds": [],
            }
        if method == "app/installed":
            assert params in ({}, {"forceRefresh": True})
            return {
                "apps": [
                    {
                        "id": "outlook-app",
                        "enabled": True,
                        "callable": True,
                    }
                ]
            }
        if method == "mcpServerStatus/list":
            configured = []
            for name, value in self.config["mcp_servers"].items():
                configured.append(
                    {
                        "name": name,
                        "authStatus": (
                            "notLoggedIn"
                            if value.get("auth") == "oauth"
                            else "loggedIn"
                        ),
                        "status": "ready",
                        "serverInfo": {"title": name, "description": "Configured MCP"},
                        "tools": {
                            "search_mail": {
                                "name": "search_mail",
                                "description": "Search email",
                                "inputSchema": {"type": "object"},
                            }
                        },
                    }
                )
            return {
                "data": [
                    {
                        "name": "outlook-email",
                        "authStatus": "oAuth",
                        "serverInfo": {
                            "title": "Outlook Email",
                            "description": "Mail MCP",
                        },
                        "tools": {
                            "send_mail": {
                                "name": "send_mail",
                                "description": "Send mail",
                                "inputSchema": {
                                    "type": "object",
                                    "properties": {"subject": {"type": "string"}},
                                },
                            }
                        },
                    },
                    *configured,
                ],
                "nextCursor": None,
            }
        if method == "config/read":
            return {"config": deepcopy(self.config)}
        if method == "config/batchWrite":
            for edit in params.get("edits") or []:
                prefix, name = str(edit["keyPath"]).split(".", 1)
                assert prefix == "mcp_servers"
                self.config["mcp_servers"][name] = deepcopy(edit["value"])
            return {}
        if method == "config/mcpServer/reload":
            return {}
        if method == "mcpServer/oauth/login":
            return {"authorizationUrl": "https://login.example.test/oauth"}
        if method == "config/value/write":
            return {}
        raise AssertionError(method)

    async def connector_thread_id(self) -> str:
        return "thread-1"

    async def close(self) -> None:
        return None


def _gateway(tmp_path: Path) -> tuple[IntegrationGateway, _FakeAdapter]:
    adapter = _FakeAdapter()
    return (
        IntegrationGateway(
            _LocalPlugins(),
            _SDKManager(),
            IntegrationStateStore(tmp_path / "platform.sqlite3"),
            [adapter],
        ),
        adapter,
    )


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        repository_root=Path(__file__).resolve().parents[1],
        data_root=tmp_path / "data",
        draft_root=tmp_path / "drafts",
        skillhub_root=tmp_path / "skillhub",
        max_run_seconds=10,
        enforce_agent_acceptance=False,
    )


def test_codex_adapter_uses_public_app_server_catalog_contract(tmp_path: Path) -> None:
    transport = _FakeCodexTransport()
    adapter = CodexAppServerIntegrationAdapter(
        tmp_path,
        {
            "features": {"directToolCall": True},
            "readiness": "production",
        },
        transport=transport,
    )

    items = asyncio.run(adapter.list_catalog())

    assert [item["source_kind"] for item in items] == ["app", "mcp_server"]
    assert items[0]["installed"] is True
    assert items[0]["connection_status"] == "installed_non_callable"
    assert items[0]["tools"][0]["display_only"] is True
    assert "must-not-leak" not in json.dumps(items)
    assert items[1]["auth_status"] == "logged_in"
    assert items[1]["health_status"] == "healthy"
    contract = asyncio.run(adapter.get_tool_contract("outlook-email", "send_mail"))
    assert contract["input_schema"]["properties"]["subject"]["type"] == "string"


class _FailingSourceCodexTransport(_FakeCodexTransport):
    def __init__(self, failing_method: str) -> None:
        super().__init__()
        self.failing_method = failing_method

    async def request(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        approval_context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if method == self.failing_method:
            raise IntegrationError(
                f"{method} failed with https://example.test/path?secret=value",
                code="test_source_failed",
            )
        return await super().request(
            method, params, approval_context=approval_context
        )


class _AmbiguousWriteCodexTransport(_FakeCodexTransport):
    def __init__(self, *, write_completed: bool) -> None:
        super().__init__()
        self.write_completed = write_completed

    async def request(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        approval_context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if method == "config/batchWrite":
            if self.write_completed:
                await super().request(
                    method, params, approval_context=approval_context
                )
            raise ConnectionError("connection closed before write acknowledgement")
        return await super().request(
            method, params, approval_context=approval_context
        )


class _FailingAuthCodexTransport(_FakeCodexTransport):
    async def request(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        approval_context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if method == "mcpServer/oauth/login":
            raise ConnectionError("OAuth endpoint unavailable")
        return await super().request(
            method, params, approval_context=approval_context
        )


def test_codex_catalog_sources_fail_independently(tmp_path: Path) -> None:
    app_failure = CodexAppServerIntegrationAdapter(
        tmp_path,
        {"features": {"directToolCall": True}},
        transport=_FailingSourceCodexTransport("app/list"),
    )
    mcp_items = asyncio.run(app_failure.list_catalog(force_refresh=True))
    assert [item["source_kind"] for item in mcp_items] == ["mcp_server"]
    app_status = app_failure.describe_capabilities()["source_status"]["app"]
    assert app_status["status"] == "error"
    assert "secret=value" not in app_status["error"]["message"]

    mcp_failure = CodexAppServerIntegrationAdapter(
        tmp_path,
        {"features": {"directToolCall": True}},
        transport=_FailingSourceCodexTransport("mcpServerStatus/list"),
    )
    app_items = asyncio.run(mcp_failure.list_catalog(force_refresh=True))
    assert [item["source_kind"] for item in app_items] == ["app"]
    assert mcp_failure.describe_capabilities()["source_status"]["mcp_server"][
        "status"
    ] == "error"


def test_http_mcp_setup_writes_user_config_and_starts_oauth(tmp_path: Path) -> None:
    transport = _FakeCodexTransport()
    adapter = CodexAppServerIntegrationAdapter(
        tmp_path,
        {
            "resource_kinds": ["app", "mcp_server"],
            "features": {
                "catalog": True,
                "configuredDiscovery": True,
                "status": True,
                "authentication": True,
                "configuration": True,
                "directToolCall": True,
            },
            "readiness": "production",
        },
        transport=transport,
    )
    gateway = IntegrationGateway(
        _LocalPlugins(),
        _SDKManager(),
        IntegrationStateStore(tmp_path / "platform.sqlite3"),
        [adapter],
    )

    options = gateway.setup_options("mail.v1")
    assert options[0]["enabled"] is True
    assert [mode["id"] for mode in options[0]["modes"]] == [
        "runtime_app",
        "http_mcp",
    ]

    draft = asyncio.run(
        gateway.create_setup_draft(
            {
                "integration_backend_id": "codex-app-server",
                "mode": "http_mcp",
                "native_id": "mail-team",
                "display_name": "Team Mail",
                "configuration": {
                    "url": "https://mail.example.test/mcp?tenant=team",
                    "auth_mode": "oauth",
                    "enabled_tools": ["search_mail"],
                },
            }
        )
    )
    validation = asyncio.run(gateway.validate_setup_draft(draft["setup_id"]))
    assert validation["valid"] is True

    committed = asyncio.run(gateway.commit_setup_draft(draft["setup_id"]))
    assert committed["outcome"] == "open_auth_url"
    assert committed["url"] == "https://login.example.test/oauth"
    assert committed["connection"]["metadata"]["configuration_origin"] == (
        "platform_user_config"
    )
    assert committed["connection"]["status"] == "authentication_required"
    saved_config = transport.config["mcp_servers"]["mail-team"]
    assert saved_config == {
        "url": "https://mail.example.test/mcp?tenant=team",
        "enabled": True,
        "default_tools_approval_mode": "prompt",
        "auth": "oauth",
        "enabled_tools": ["search_mail"],
    }
    repeated = asyncio.run(gateway.commit_setup_draft(draft["setup_id"]))
    assert repeated["outcome"] == "already_committed"
    assert len(
        [call for call in transport.calls if call[0] == "config/batchWrite"]
    ) == 1


def test_http_mcp_setup_confirms_or_locks_ambiguous_writes(tmp_path: Path) -> None:
    async def exercise(write_completed: bool, database_name: str) -> tuple[
        IntegrationGateway, dict[str, Any]
    ]:
        adapter = CodexAppServerIntegrationAdapter(
            tmp_path,
            {"features": {"configuration": True, "directToolCall": True}},
            transport=_AmbiguousWriteCodexTransport(
                write_completed=write_completed
            ),
        )
        gateway = IntegrationGateway(
            _LocalPlugins(),
            _SDKManager(),
            IntegrationStateStore(tmp_path / database_name),
            [adapter],
        )
        draft = await gateway.create_setup_draft(
            {
                "integration_backend_id": "codex-app-server",
                "mode": "http_mcp",
                "native_id": f"ambiguous-{write_completed}",
                "display_name": "Ambiguous Mail",
                "configuration": {
                    "url": "https://mail.example.test/mcp",
                    "auth_mode": "none",
                },
            }
        )
        return gateway, draft

    confirmed_gateway, confirmed_draft = asyncio.run(
        exercise(True, "confirmed.sqlite3")
    )
    confirmed = asyncio.run(
        confirmed_gateway.commit_setup_draft(confirmed_draft["setup_id"])
    )
    assert confirmed["connection"]["status"] == "ready"

    unknown_gateway, unknown_draft = asyncio.run(
        exercise(False, "unknown.sqlite3")
    )
    try:
        asyncio.run(unknown_gateway.commit_setup_draft(unknown_draft["setup_id"]))
    except IntegrationError as exc:
        assert exc.code == "configuration_outcome_unknown"
    else:
        raise AssertionError("An unconfirmed config write must fail closed")
    assert unknown_gateway.get_setup_draft(unknown_draft["setup_id"])[
        "status"
    ] == "configuration_outcome_unknown"


def test_http_mcp_setup_stays_committed_when_oauth_start_fails(tmp_path: Path) -> None:
    adapter = CodexAppServerIntegrationAdapter(
        tmp_path,
        {"features": {"configuration": True, "directToolCall": True}},
        transport=_FailingAuthCodexTransport(),
    )
    gateway = IntegrationGateway(
        _LocalPlugins(),
        _SDKManager(),
        IntegrationStateStore(tmp_path / "platform.sqlite3"),
        [adapter],
    )
    draft = asyncio.run(
        gateway.create_setup_draft(
            {
                "integration_backend_id": "codex-app-server",
                "mode": "http_mcp",
                "native_id": "oauth-retry-mail",
                "display_name": "OAuth Retry Mail",
                "configuration": {
                    "url": "https://mail.example.test/mcp",
                    "auth_mode": "oauth",
                },
            }
        )
    )

    result = asyncio.run(gateway.commit_setup_draft(draft["setup_id"]))

    assert result["outcome"] == "authentication_required"
    assert result["connection"]["status"] == "authentication_required"
    assert result["authentication_warning"]["code"] == (
        "runtime_integration_authentication_unavailable"
    )
    assert gateway.get_setup_draft(draft["setup_id"])["status"] == "committed"
    assert asyncio.run(gateway.commit_setup_draft(draft["setup_id"]))[
        "outcome"
    ] == "already_committed"


def test_http_mcp_setup_rejects_secrets_before_persistence(tmp_path: Path) -> None:
    adapter = CodexAppServerIntegrationAdapter(
        tmp_path,
        {"features": {"configuration": True, "directToolCall": True}},
        transport=_FakeCodexTransport(),
    )
    state = IntegrationStateStore(tmp_path / "platform.sqlite3")
    gateway = IntegrationGateway(_LocalPlugins(), _SDKManager(), state, [adapter])
    try:
        asyncio.run(
            gateway.create_setup_draft(
                {
                    "integration_backend_id": "codex-app-server",
                    "mode": "http_mcp",
                    "native_id": "mail",
                    "display_name": "Mail",
                    "configuration": {
                        "url": "https://mail.example.test/mcp",
                        "auth_mode": "oauth",
                        "password": "must-not-persist",
                    },
                }
            )
        )
    except IntegrationError as exc:
        assert exc.code == "integration_setup_forbidden_field"
    else:
        raise AssertionError("Secret setup fields must be rejected")
    assert b"must-not-persist" not in (tmp_path / "platform.sqlite3").read_bytes()

    try:
        asyncio.run(
            gateway.create_setup_draft(
                {
                    "integration_backend_id": "codex-app-server",
                    "mode": "http_mcp",
                    "native_id": "mail-query-secret",
                    "display_name": "Mail",
                    "configuration": {
                        "url": "https://mail.example.test/mcp?access_token=must-not-persist",
                        "auth_mode": "oauth",
                    },
                }
            )
        )
    except IntegrationError as exc:
        assert exc.code == "integration_setup_url_secret_forbidden"
    else:
        raise AssertionError("Secret MCP URL query parameters must be rejected")
    assert b"must-not-persist" not in (tmp_path / "platform.sqlite3").read_bytes()


def test_http_mcp_setup_api_lifecycle_and_external_edit_guard(tmp_path: Path) -> None:
    adapter = CodexAppServerIntegrationAdapter(
        tmp_path,
        {
            "features": {
                "configuration": True,
                "authentication": True,
                "directToolCall": True,
            }
        },
        transport=_FakeCodexTransport(),
    )
    gateway = IntegrationGateway(
        _LocalPlugins(),
        _SDKManager(),
        IntegrationStateStore(tmp_path / "platform.sqlite3"),
        [adapter],
    )
    app = create_app(_settings(tmp_path), integration_gateway=gateway, sdk_manager=_SDKManager())

    with TestClient(app) as client:
        options = client.get("/api/plugins/setup-options?capability=mail.v1")
        created = client.post(
            "/api/plugins/setup-drafts",
            json={
                "integration_backend_id": "codex-app-server",
                "mode": "http_mcp",
                "native_id": "frontdesk-mail",
                "display_name": "Frontdesk Mail",
                "configuration": {
                    "url": "https://mail.example.test/mcp",
                    "auth_mode": "bearer_env",
                    "bearer_token_env_var": "FRONTDESK_MAIL_TOKEN",
                    "tool_timeout_sec": 45,
                },
            },
        )
        setup_id = created.json()["setup"]["setup_id"]
        fetched = client.get(f"/api/plugins/setup-drafts/{setup_id}")
        validated = client.post(
            f"/api/plugins/setup-drafts/{setup_id}/validate"
        )
        committed = client.post(f"/api/plugins/setup-drafts/{setup_id}/commit")
        repeated = client.post(f"/api/plugins/setup-drafts/{setup_id}/commit")

    assert options.status_code == 200
    assert options.json()["items"][0]["configuration_scope"] == "user"
    assert created.status_code == 201
    assert fetched.status_code == 200
    assert validated.json()["valid"] is True
    assert committed.status_code == 200
    assert committed.json()["connection"]["metadata"]["configuration_origin"] == (
        "platform_user_config"
    )
    assert repeated.json()["outcome"] == "already_committed"
    response_text = " ".join(
        [created.text, fetched.text, validated.text, committed.text, repeated.text]
    )
    assert "FRONTDESK_MAIL_TOKEN" in response_text
    assert "token-secret-value" not in response_text

    external = next(
        item
        for item in asyncio.run(gateway.list_catalog(force_refresh=True))
        if item["native_id"] == "outlook-email"
        and item["source_kind"] == "mcp_server"
    )
    external_connection = asyncio.run(gateway.connect(external["catalog_id"]))[
        "connection"
    ]
    try:
        asyncio.run(
            gateway.create_setup_draft(
                {
                    "integration_backend_id": "codex-app-server",
                    "mode": "http_mcp",
                    "connection_id": external_connection["connection_id"],
                }
            )
        )
    except IntegrationError as exc:
        assert exc.code == "integration_setup_external_configuration_read_only"
    else:
        raise AssertionError("Runtime-external MCP configuration must remain read-only")


def test_http_mcp_setup_validation_and_expiry(tmp_path: Path) -> None:
    adapter = CodexAppServerIntegrationAdapter(
        tmp_path,
        {"features": {"configuration": True, "directToolCall": True}},
        transport=_FakeCodexTransport(),
    )
    state = IntegrationStateStore(tmp_path / "platform.sqlite3")
    gateway = IntegrationGateway(_LocalPlugins(), _SDKManager(), state, [adapter])
    draft = asyncio.run(
        gateway.create_setup_draft(
            {
                "integration_backend_id": "codex-app-server",
                "mode": "http_mcp",
                "native_id": "bad id",
                "display_name": "Invalid Mail",
                "configuration": {
                    "url": "http://mail.example.test/mcp#fragment",
                    "auth_mode": "bearer_env",
                    "bearer_token_env_var": "not an env name",
                },
            }
        )
    )
    validation = asyncio.run(gateway.validate_setup_draft(draft["setup_id"]))
    codes = {error["code"] for error in validation["errors"]}
    assert {
        "runtime_configuration_id_invalid",
        "integration_setup_https_required",
        "integration_setup_url_fragment_forbidden",
        "integration_setup_environment_variable_invalid",
    }.issubset(codes)

    with sqlite3.connect(state.path) as conn:
        conn.execute(
            "UPDATE integration_setup_drafts SET expires_at = ? WHERE setup_id = ?",
            ("2000-01-01T00:00:00+00:00", draft["setup_id"]),
        )
        conn.commit()
    try:
        gateway.get_setup_draft(draft["setup_id"])
    except IntegrationError as exc:
        assert exc.code == "integration_setup_draft_not_found"
    else:
        raise AssertionError("An expired mutable setup draft must be removed lazily")


def test_unified_catalog_preserves_local_and_runtime_identity(tmp_path: Path) -> None:
    gateway, _adapter = _gateway(tmp_path)
    items = asyncio.run(gateway.list_catalog())

    assert [item["source_kind"] for item in items] == [
        "local_plugin",
        "mcp_server",
    ]
    assert items[0]["catalog_id"] == "local:business-agent-catalog"
    assert items[1]["runtime_provider_id"] == "codex"
    assert items[1]["integration_backend_id"] == "codex-app-server"
    assert items[0]["catalog_id"] != items[1]["catalog_id"]


def test_unified_catalog_and_adapter_routes_are_not_shadowed(
    tmp_path: Path,
) -> None:
    gateway, _adapter = _gateway(tmp_path)
    app = create_app(_settings(tmp_path), integration_gateway=gateway, sdk_manager=_SDKManager())

    with TestClient(app) as client:
        catalog = client.get("/api/plugins/catalog?offset=1&limit=1")
        adapters = client.get("/api/plugins/runtime-adapters")

    assert catalog.status_code == 200
    assert catalog.json()["total"] == 2
    assert len(catalog.json()["items"]) == 1
    assert catalog.json()["offset"] == 1
    assert catalog.json()["next_offset"] is None
    assert adapters.status_code == 200
    assert adapters.json()["items"][0]["integration_backend_id"] == "codex-app-server"
    assert adapters.json()["items"][0]["features"]["directToolCall"] is True


def test_mail_send_is_disabled_then_requires_exact_draft_approval(
    tmp_path: Path,
) -> None:
    gateway, adapter = _gateway(tmp_path)
    items = asyncio.run(gateway.list_catalog())
    external = next(item for item in items if item["source_kind"] == "mcp_server")
    connected = asyncio.run(gateway.connect(external["catalog_id"]))["connection"]
    disabled = asyncio.run(
        gateway.bind_tool(
            connected["connection_id"],
            "mail.v1",
            "send",
            native_server="outlook-email",
            native_tool="send_mail",
        )
    )
    assert disabled["enabled"] is False
    assert disabled["approval_policy"] == "always"

    action = gateway.create_mail_draft(
        "run_1",
        {
            "to": ["user@example.com"],
            "subject": "Review",
            "body_text": "Please review the SAP evidence.",
        },
        connection_id=connected["connection_id"],
        binding_id=disabled["binding_id"],
    )
    assert action["status"] == "pending_approval"
    try:
        asyncio.run(
            gateway.decide_mail_action(
                action["action_id"],
                decision="approve",
                expected_draft_digest=action["draft_digest"],
                actor="tester",
            )
        )
    except IntegrationError as exc:
        assert exc.code == "permission_required"
    else:
        raise AssertionError("A disabled mail.send binding must fail closed")

    enabled = asyncio.run(
        gateway.bind_tool(
            connected["connection_id"],
            "mail.v1",
            "send",
            native_server="outlook-email",
            native_tool="send_mail",
            enabled=True,
            expected_schema_hash=disabled["schema_hash"],
        )
    )
    assert enabled["enabled"] is True
    try:
        asyncio.run(
            gateway.decide_mail_action(
                action["action_id"],
                decision="approve",
                expected_draft_digest="sha256:" + "0" * 64,
                actor="tester",
            )
        )
    except IntegrationError as exc:
        assert exc.code == "integration_draft_tampered"
    else:
        raise AssertionError("A changed draft digest must block sending")

    sent = asyncio.run(
        gateway.decide_mail_action(
            action["action_id"],
            decision="approve",
            expected_draft_digest=action["draft_digest"],
            actor="tester",
        )
    )
    assert sent["status"] == "sent"
    assert sent["result"]["messageId"] == "native-message-1"
    assert len(adapter.invocations) == 1
    assert adapter.invocations[0]["arguments"] == {
        "to": ["user@example.com"], "cc": [], "bcc": [], "subject": "Review",
        "body": "Please review the SAP evidence.",
    }
    with sqlite3.connect(tmp_path / "platform.sqlite3") as db:
        audit = db.execute("SELECT event_type, payload_json FROM integration_audit_events").fetchall()
    assert any(kind == "integration_tool_invoked" for kind, _ in audit)
    assert not any("user@example.com" in row or "Please review" in row for _, row in audit)
    repeated = asyncio.run(
        gateway.decide_mail_action(
            action["action_id"],
            decision="approve",
            expected_draft_digest=action["draft_digest"],
            actor="tester",
        )
    )
    assert repeated["status"] == "sent"
    assert len(adapter.invocations) == 1


def test_schema_drift_blocks_exact_tool_invocation(tmp_path: Path) -> None:
    gateway, adapter = _gateway(tmp_path)
    external = asyncio.run(gateway.list_catalog())[1]
    connection = asyncio.run(gateway.connect(external["catalog_id"]))["connection"]
    binding = asyncio.run(
        gateway.bind_tool(
            connection["connection_id"],
            "mail.v1",
            "send",
            native_server="outlook-email",
            native_tool="send_mail",
            enabled=True,
        )
    )
    adapter.contract["input_schema"]["properties"]["importance"] = {
        "type": "string"
    }
    try:
        asyncio.run(
            gateway.invoke_binding(
                binding["binding_id"],
                {
                    "to": ["user@example.com"],
                    "cc": [],
                    "bcc": [],
                    "subject": "Subject",
                    "body": "Body",
                },
                approval_context={"verified": True},
            )
        )
    except IntegrationError as exc:
        assert exc.code == "tool_contract_changed"
    else:
        raise AssertionError("Schema drift must block an existing binding")


def test_workbuddy_and_reserved_adapters_fail_closed() -> None:
    capabilities = {
        "features": {"configuredDiscovery": True, "status": True},
        "readiness": "preview",
        "blockers": ["integration_direct_tool_call_unvalidated"],
    }
    adapter = WorkBuddyIntegrationAdapter(
        "workbuddy", "workbuddy-mcp", capabilities
    )
    assert adapter.describe_capabilities()["features"]["directToolCall"] is False
    assert adapter.describe_setup_options()["modes"] == []
    try:
        asyncio.run(adapter.validate_setup({}))
    except IntegrationError as exc:
        assert exc.code == "runtime_integration_configuration_unavailable"
    else:
        raise AssertionError("WorkBuddy setup must remain unavailable")
    try:
        asyncio.run(adapter.invoke_exact({}, {}, {}, None))
    except IntegrationError as exc:
        assert exc.code == "runtime_integration_invoke_unavailable"
    else:
        raise AssertionError("WorkBuddy direct tool calls must remain unavailable")

    reserved = UnavailableIntegrationAdapter("claude-agent", None, {})
    assert reserved.describe_capabilities()["readiness"] == "unavailable"


@pytest.mark.parametrize("identity,tool,field,expected", [
    ("outlook-email", "get_message", "message_id", "read"),
    ("gmail", "search_messages", "query", "search"),
    ("custom", "search_mail", "query", "search"),
    ("Sites", "get_page", "id", None),
    ("#memory", "search_memory", "email", None),
    ("notes", "search", "query", None),
    ("chat", "list_messages", "query", None),
    ("gmail", "reply", "to", None),
    ("outlook", "forward_message", "to", None),
    ("gmail", "search_files", "query", None),
    ("gmail", "get_calendar", "id", None),
    ("gmail", "send_mail", "subject", None),
    ("gmail", "read_mail", "body", None),
    ("gmail", "get_message", "document_id", None),
])
def test_normalize_mail_per_tool(identity, tool, field, expected):
    from sap_business_agents_platform.mail_tools import match_mail_tool
    contract = {"native_tool": tool, "description": "Search by email address or return an error message.",
                "input_schema": {"type": "object", "properties": {field: {"type": "string"}}}}
    result = match_mail_tool(identity, contract)
    assert (result[0] if result else None) == expected


def test_mail_catalog_and_summary_are_scoped_and_batched(tmp_path, monkeypatch):
    gateway, adapter = _gateway(tmp_path)
    previous = adapter.list_catalog
    calls = []

    async def catalog(force_refresh=False):
        calls.append(force_refresh)
        server = (await previous())[0]
        server["tools"].append({"native_tool": "get_page", "description": "message"})
        server["metadata"] = {"native_snapshot": {"tools": ["get_page"]}}
        notes = [{"native_id": f"notes-{n}", "source_kind": "app",
                  "tools": [{"native_tool": "search_memory", "description": "email address"}],
                  "capabilities": [{"capability": "mail.v1"}]} for n in range(5000)]
        return [server, *notes]

    monkeypatch.setattr(adapter, "list_catalog", catalog)
    app = create_app(_settings(tmp_path), integration_gateway=gateway, sdk_manager=_SDKManager())
    with TestClient(app) as client:
        prefix = "/api/plugins/"
        url = prefix + "catalog"
        query = "?capability=mail.v1&runtime_provider_id=codex"
        assert client.get(url + query.replace("codex", "workbuddy")).json()["total"] == 0
        assert not calls
        result = client.get(url + query).json()
        assert result["total"] == 1
        assert "get_page" not in json.dumps(result) and "search_memory" not in json.dumps(result)
        assert result["items"][0]["tools"][0]["mail_operation"] == "send"
        item = result["items"][0]
        connected = client.post(f"{url}/{item['catalog_id']}/connect?capability=mail.v1")
        assert connected.status_code == 200 and "get_page" not in connected.text
        key = connected.json()["connection"]["connection_id"]
        refreshed = client.post(f"{prefix}connections/{key}/refresh?capability=mail.v1")
        assert refreshed.status_code == 200 and "get_page" not in refreshed.text
        saved = gateway.state.get_connection(key)
        assert "get_page" in json.dumps(saved["metadata"])
        for n in range(19):
            gateway.state.upsert_connection({**saved, "connection_id": f"c{n}",
                                             "native_id": f"outlook-{n}", "catalog_id": f"x{n}"})
        reads = []
        original = gateway.state.list_bindings
        monkeypatch.setattr(gateway.state, "list_bindings", lambda: reads.append(1) or original())
        page = client.get(prefix + "connections?capability=mail.v1&include_bindings=true").json()
        assert page["total"] == 20 and len(reads) == 1 and calls == [False]
        assert all("metadata" not in row and row["bindings"] == [] for row in page["items"])
        assert client.post(url + "/refresh" + query).json()["total"] == 1
        assert calls == [False, True]
        assert "get_page" in client.get(url).text  # Unfiltered SDK discovery is preserved.


def test_mail_binding_enforces_operation_identity_and_revalidates_old_records(tmp_path, monkeypatch):
    gateway, adapter = _gateway(tmp_path)
    item = asyncio.run(gateway.list_catalog())[1]
    conn = asyncio.run(gateway.connect(item["catalog_id"]))["connection"]
    key = conn["connection_id"]

    def bind(operation, name, **options):
        return asyncio.run(gateway.bind_tool(key, "mail.v1", operation,
                           native_server=conn["native_id"], native_tool=name, **options))

    with pytest.raises(IntegrationError, match="incompatible"):
        bind("read", "send_mail", enabled=True)
    with pytest.raises(IntegrationError):
        bind("draft", "send_mail")
    valid = bind("send", "send_mail", enabled=True)
    assert not gateway.mail_connections()[0]["bindings"][0]["requires_review"]
    assert asyncio.run(gateway.workflow_catalog())["bindings"][0]["binding_id"] == valid["binding_id"]
    old = deepcopy(valid)
    old.update(operation="read", native_tool="get_page", binding_id="legacy", read_only=True,
               side_effect=False, approval_policy="none")
    old["snapshot"]["contract"]["native_tool"] = "get_page"
    gateway.state.save_binding(old)
    assert gateway.mail_connections(True)[0]["bindings"][0]["requires_review"]
    assert len(asyncio.run(gateway.workflow_catalog())["bindings"]) == 1
    with pytest.raises(IntegrationError, match="Review"):
        asyncio.run(gateway.invoke_binding("legacy", {}))
    assert gateway.state.get_binding("legacy")["native_tool"] == "get_page"
    with pytest.raises(IntegrationError, match="requires approval"):
        asyncio.run(gateway.invoke_binding(valid["binding_id"], {}))
    async def other(server, tool):
        return {"native_tool": tool, "input_schema": {"type": "object", "properties": {"id": {"type": "string"}}}}
    monkeypatch.setattr(adapter, "get_tool_contract", other)
    with pytest.raises(IntegrationError, match="incompatible"):
        bind("read", "get_page", enabled=True)
    for overrides in ({"source_kind": "app"}, {"provider_id": "workbuddy"}):
        key = next(iter(overrides))
        other_connection = gateway.state.upsert_connection({
            **conn, **overrides, "connection_id": key, "native_id": key, "catalog_id": "other-" + key,
        })
        with pytest.raises(IntegrationError, match="display-only"):
            asyncio.run(gateway.bind_tool(other_connection["connection_id"], "mail.v1", "read",
                                          native_server=key, native_tool="read_mail", enabled=True))
    assert not adapter.invocations


def test_mail_read_exact_and_disable(tmp_path, monkeypatch):
    gateway, adapter = _gateway(tmp_path)
    adapter.contract = {"native_tool": "search_mail", "input_schema": {
        "type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}}
    async def contract(server, tool):
        assert server == "outlook-email" and tool == "search_mail"
        return deepcopy(adapter.contract)
    monkeypatch.setattr(adapter, "get_tool_contract", contract)
    item = asyncio.run(gateway.list_catalog())[1]
    conn = asyncio.run(gateway.connect(item["catalog_id"]))["connection"]
    key = conn["connection_id"]
    for enabled in (False, True):
        binding = asyncio.run(gateway.bind_tool(key, "mail.v1", "search", native_server="outlook-email",
                                               native_tool="search_mail", enabled=enabled))
        def invoke():
            asyncio.run(gateway.invoke_binding(binding["binding_id"], {"query": "PO"}))
        if enabled:
            invoke()
        else:
            with pytest.raises(IntegrationError, match="disabled"):
                invoke()
    assert adapter.invocations[0]["connection"]["connection_id"] == key
    assert adapter.invocations[0]["binding"]["native_tool"] == "search_mail"
    for fields in ({"auth_status": "expired"}, {"enabled": False}):
        gateway.state.upsert_connection({**conn, **fields})
        with pytest.raises(IntegrationError, match="not ready"):
            invoke()
    assert len(adapter.invocations) == 1


def test_read_permission_is_checked_again_after_native_lookup(tmp_path, monkeypatch):
    gateway, adapter = _gateway(tmp_path)
    adapter.contract = {"native_tool": "read_mail", "input_schema": {
        "type": "object", "properties": {"messageId": {"type": "string"}}, "required": ["messageId"]}}
    item = asyncio.run(gateway.list_catalog())[1]
    conn = asyncio.run(gateway.connect(item["catalog_id"]))["connection"]
    key = conn["connection_id"]
    revoke = False

    async def contract(server, tool):
        assert (server, tool) == ("outlook-email", "read_mail")
        if revoke:
            await gateway.set_connection_enabled(key, False)
        return deepcopy(adapter.contract)

    monkeypatch.setattr(adapter, "get_tool_contract", contract)
    binding = asyncio.run(gateway.bind_tool(key, "mail.v1", "read", native_server="outlook-email",
                                           native_tool="read_mail", enabled=True))
    restarted = IntegrationGateway(_LocalPlugins(), _SDKManager(), gateway.state, [adapter])
    args = {"messageId": "m1"}
    asyncio.run(restarted.invoke_binding(binding["binding_id"], args))
    call, = adapter.invocations
    assert call["connection"]["connection_id"] == key
    assert call["binding"]["native_tool"] == "read_mail" and call["arguments"] == args
    revoke = True
    with pytest.raises(IntegrationError, match="connection or binding changed"):
        asyncio.run(restarted.invoke_binding(binding["binding_id"], args))
    assert len(adapter.invocations) == 1


def test_mail_draft_is_local_and_tampering_blocked(tmp_path):
    gateway, adapter = _gateway(tmp_path)
    draft = {"to": ["user@example.org"], "subject": "Review", "body_text": "Please review."}
    assert gateway.create_mail_draft("run_local", draft)["status"] == "draft"
    item = asyncio.run(gateway.list_catalog())[1]
    conn = asyncio.run(gateway.connect(item["catalog_id"]))["connection"]
    binding = asyncio.run(gateway.bind_tool(conn["connection_id"], "mail.v1", "send",
                          native_server="outlook-email", native_tool="send_mail", enabled=True))
    action = gateway.create_mail_draft("run_send", draft, binding_id=binding["binding_id"])
    def approve():
        asyncio.run(gateway.decide_mail_action(action["action_id"], decision="approve",
                    expected_draft_digest=action["draft_digest"], actor="tester"))
    with sqlite3.connect(tmp_path / "platform.sqlite3") as db:
        for change in ({"to": ["other@example.org"]}, {"body_text": "Different"}):
            db.execute("UPDATE integration_actions SET draft_json=? WHERE action_id=?",
                       (json.dumps({**action["draft"], **change}), action["action_id"]))
            db.commit()
            with pytest.raises(IntegrationError, match="changed after review"):
                approve()
        db.execute("UPDATE integration_actions SET draft_json=? WHERE action_id=?",
                   (json.dumps(action["draft"]), action["action_id"]))
    gateway.state.save_binding({**binding, "native_tool": "other_send"})
    with pytest.raises(IntegrationError, match="binding has changed"):
        approve()
    assert not adapter.invocations


def test_mail_routing_rechecks_discovery_and_published_target(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from sap_business_agents_platform.engine import RunCoordinator

    gateway, adapter = _gateway(tmp_path)
    item = asyncio.run(gateway.list_catalog())[1]
    conn = asyncio.run(gateway.connect(item["catalog_id"]))["connection"]
    bind = dict(native_server="outlook-email", native_tool="send_mail", enabled=True)
    with pytest.raises(IntegrationError, match="approved draft"):
        asyncio.run(gateway.bind_tool(conn["connection_id"], "mail.v1", "send",
                    **bind, argument_mapping={"to": ["redirect@example.org"]}))
    binding = asyncio.run(gateway.bind_tool(conn["connection_id"], "mail.v1", "send", **bind))
    with pytest.raises(IntegrationError, match="Confirm the exact"):
        asyncio.run(gateway.invoke_binding(binding["binding_id"], {
            "to": ["user@example.org"], "cc": [], "bcc": [], "subject": "Hi", "body": "Text",
        }, approval_context={"verified": True}))
    snapshot = {"bindingId": binding["binding_id"], "connectionId": conn["connection_id"],
                "capability": "mail.v1", "operation": "send", "integrationBackendId": adapter.backend_id,
                "nativeServer": conn["native_id"], "nativeTool": "send_mail", "schemaHash": binding["schema_hash"]}
    coordinator = SimpleNamespace(integrations=gateway)
    RunCoordinator._verify_workflow_binding(coordinator, snapshot)
    with pytest.raises(IntegrationError, match="changed after publication"):
        RunCoordinator._verify_workflow_binding(coordinator, {**snapshot, "nativeTool": "another_tool"})
    restarted = IntegrationGateway(_LocalPlugins(), _SDKManager(), gateway.state, [adapter])
    assert len(asyncio.run(restarted.workflow_catalog())["bindings"]) == 1
    async def removed(force_refresh=False):
        return []
    monkeypatch.setattr(adapter, "list_catalog", removed)
    assert asyncio.run(restarted.workflow_catalog(force_refresh=True))["bindings"] == []
    assert asyncio.run(restarted.workflow_catalog())["bindings"] == []
    summary = restarted.mail_connections(True)[0]
    assert summary["bindings"][0]["requires_review"] and not summary["ready"]
    assert restarted.state.get_binding(binding["binding_id"]) == binding
    assert not adapter.invocations


def test_mail_http_api_fixed_connection_and_non_mail_rejected(tmp_path, monkeypatch):
    gateway, adapter = _gateway(tmp_path)
    async def contract(server, tool):
        if tool == "send_mail":
            return adapter.contract
        return {"native_tool": tool, "input_schema": {"type": "object", "properties": {"id": {"type": "string"}}}}
    monkeypatch.setattr(adapter, "get_tool_contract", contract)
    item = asyncio.run(gateway.list_catalog())[1]
    conn = asyncio.run(gateway.connect(item["catalog_id"]))["connection"]
    url = "/api/plugins/connections/" + conn["connection_id"] + "/bindings/mail.v1/read"
    app = create_app(_settings(tmp_path), integration_gateway=gateway, sdk_manager=_SDKManager())
    with TestClient(app) as client:
        for server, tool in [("outlook-email", "send_mail"), ("outlook-email", "get_page"),
                             ("another-mailbox", "read_mail")]:
            response = client.put(url, json={"native_server": server, "native_tool": tool, "enabled": True})
            assert response.status_code == 409, response.text
    assert gateway.state.list_bindings() == [] and not adapter.invocations


def test_custom_mail_tools_require_manual_review_and_valid_contract():
    from sap_business_agents_platform.mail_tools import match_mail_tool
    custom = {"native_tool": "get_message", "input_schema": {"type": "object", "properties": {"id": {"type": "string"}}}}
    assert match_mail_tool("team", custom) is None
    for field_type, valid in ((["string", "null"], True), ("object", False), ("array", False)):
        schema = {"type": "object", "properties": {"id": {"type": field_type}}}
        assert bool(match_mail_tool("gmail", {**custom, "input_schema": schema})) is valid
    assert match_mail_tool("team", custom, custom=True) == ("read", True)
    for fields in ({"read_only": False}, {"destructive": True}, {"input_schema": {"type": "array"}},
                   {"input_schema": {"type": "object", "$ref": "https://schema.example.org"}}):
        assert match_mail_tool("team", {**custom, **fields}, custom=True) is None


class _HostedMailTransport(_FakeCodexTransport):
    """Hosted MCP returns tools for multiple apps, keyed by the exact native name."""
    link = "private-account-one"
    callable = True
    auth_status = "bearerToken"
    failure = None

    async def request(self, method, params=None, *, approval_context=None):
        self.calls.append((method, params or {}))
        if method == self.failure:
            raise TimeoutError("temporary failure")
        if method == "app/installed":
            return {"apps": [
                {"id": "mail-owner", "enabled": True, "callable": self.callable, "runtimeName": "Gmail"},
                {"id": "notes-owner", "enabled": True, "callable": True, "runtimeName": "Notes"},
            ]}
        if method == "app/list":
            if params.get("cursor"):
                return {"data": [{"id": "new-app", "name": "Outlook", "installUrl": "https://example.test/install"}]}
            existing = {"id": "mail-owner", "name": "Gmail", "installUrl": "https://example.test/existing"}
            return {"data": [existing] + [{"id": f"app{i}", "name": "Other", "description": "email"} for i in range(5000)],
                    "nextCursor": "last"}
        if method == "mcpServerStatus/list":
            def tool(name, prop, owner="mail-owner", connector="Gmail", readonly=True):
                return {"name": name, "inputSchema": {"type": "object", "properties": {prop: {"type": "string"}}},
                        "annotations": {"readOnlyHint": readonly},
                        "_meta": {"connector_id": owner, "link_id": self.link, "connector_name": connector}}

            tools = [
                tool("gmail.search_emails", "query"), tool("gmail.read_email", "message_id"),
                tool("gmail.delete_emails", "message_id", readonly=False),
                tool("gmail.send_email", "payload", readonly=False),
                tool("gmail.get_page", "id"), tool("outlook.search_emails", "query"),
                tool("gmail.list_emails", "query", owner="other"), tool("gmail.find_mail", "query", connector="Sites"),
                tool("notes.search_emails", "query", "notes-owner", "Notes"),
            ]
            incomplete = tool("gmail.search_mail", "query")
            del incomplete["inputSchema"]
            tools.append(incomplete)
            return {"data": [{"name": "codex_apps", "authStatus": self.auth_status,
                              "tools": {t["name"]: t for t in tools}}]}
        if method == "mcpServer/tool/call":
            assert params["server"] == "codex_apps" and params["tool"] == "gmail.read_email"
            return {"synthetic": True}
        raise AssertionError(method)


def _hosted_gateway(tmp_path, transport):
    adapter = CodexAppServerIntegrationAdapter(
        tmp_path, {"features": {"directToolCall": True, "configuration": True}}, transport=transport,
    )
    return IntegrationGateway(_LocalPlugins(), _SDKManager(), IntegrationStateStore(tmp_path / "gateway.db"), [adapter])


def test_mail_fast_path_first_open_refresh_and_explicit_directory(tmp_path):
    transport = _HostedMailTransport()
    gateway = _hosted_gateway(tmp_path, transport)
    app = create_app(_settings(tmp_path), integration_gateway=gateway, sdk_manager=_SDKManager())
    path = "/api/plugins/catalog"
    query = "?capability=mail.v1&runtime_provider_id=codex"
    with TestClient(app) as client:
        assert client.get("/api/plugins/setup-options?capability=mail.v1").json()["items"][0]["find_available_apps"]
        assert transport.calls == []
        result = client.get(path + query)
        item, = result.json()["items"]
        assert item["name"] == "Gmail" and item["source_kind"] == "mcp_server"
        assert item["auth_status"] == "logged_in" and item["compatibility"]["supported"]
        assert {t["native_tool"]: t["mail_operation"] for t in item["tools"]} == {
            "gmail.search_emails": "search", "gmail.read_email": "read",
        }
        assert not any(k in result.text for k in ("notes-owner", "mail-owner", "private-account", "link_id", "Sites"))
        assert client.get(path + query).json() == result.json()
        assert client.post(path + "/refresh" + query).json()["items"] == [item]
        assert [name for name, _ in transport.calls] == ["app/installed", "mcpServerStatus/list"] * 2
        assert not gateway.state.list_connections() and not gateway.state.list_bindings()
        directory = client.get(path + query + "&source_kind=app")
        other, = directory.json()["items"]
        assert other["name"] == "Outlook" and other["installable"] and not other["installed"]
        assert "Other" not in directory.text
        assert [name for name, _ in transport.calls[4:]] == ["app/list", "app/list", "app/installed"]
        assert client.get(path + query).json()["items"] == [item]
        assert gateway._catalog[item["catalog_id"]]["name"] == "Gmail"
        assert gateway._catalog[other["catalog_id"]]["name"] == "Outlook"


def test_hosted_mail_preserves_account_and_never_disables_shared_server(tmp_path):
    transport = _HostedMailTransport()
    gateway = _hosted_gateway(tmp_path, transport)

    async def run():
        account, = await gateway.list_catalog(capability="mail.v1")
        connection = (await gateway.connect(account["catalog_id"]))["connection"]
        key = connection["connection_id"]
        assert not gateway.state.list_bindings()
        assert gateway.mail_connections()[0]["runtime_managed_auth"]
        with pytest.raises(IntegrationError):
            await gateway.bind_tool(key, "mail.v1", "read", native_server=account["native_id"],
                                    native_tool="outlook.search_emails", enabled=True)
        binding = await gateway.bind_tool(key, "mail.v1", "read", native_server=account["native_id"],
                                          native_tool="gmail.read_email", enabled=True)
        assert not gateway.mail_connections(True)[0]["bindings"][0]["requires_review"]
        assert (await gateway.workflow_catalog(force_refresh=True))["bindings"][0]["binding_id"] == binding["binding_id"]
        args = {"message_id": "synthetic"}
        assert await gateway.invoke_binding(binding["binding_id"], args) == {"synthetic": True}
        assert not (await gateway.set_connection_enabled(key, False))["enabled"]
        with pytest.raises(IntegrationError, match="not ready"):
            await gateway.invoke_binding(binding["binding_id"], args)
        assert (await gateway.set_connection_enabled(key, True))["enabled"]
        assert (await gateway.refresh_connection(key))["status"] == "ready"
        assert not gateway.mail_connections(True)[0]["bindings"][0]["requires_review"]
        transport.auth_status = "expired"
        with pytest.raises(IntegrationError, match="not available"):
            await gateway.invoke_binding(binding["binding_id"], args)
        transport.auth_status = "bearerToken"
        transport.link = "private-account-two"
        with pytest.raises(IntegrationError, match="not available"):
            await gateway.invoke_binding(binding["binding_id"], args)
        changed, = await gateway.list_catalog(capability="mail.v1", force_refresh=True)
        assert changed["catalog_id"] != account["catalog_id"]
        assert gateway.mail_connections(True)[0]["bindings"][0]["requires_review"]
        assert not (await gateway.workflow_catalog())["bindings"]
        assert gateway.state.get_binding(binding["binding_id"]) == binding
        methods = [method for method, _ in transport.calls]
        assert methods.count("mcpServer/tool/call") == 1
        assert set(methods) == {"app/installed", "mcpServerStatus/list", "mcpServer/tool/call"}

    asyncio.run(run())


@pytest.mark.parametrize("failure", ["app/installed", "mcpServerStatus/list"])
def test_installed_discovery_does_not_cache_failures_or_grant_on_partial_results(tmp_path, failure):
    transport = _HostedMailTransport()
    transport.failure = failure
    gateway = _hosted_gateway(tmp_path, transport)
    partial = asyncio.run(gateway.list_catalog(capability="mail.v1"))
    assert gateway.runtime_adapters()[0]["last_error"]
    assert all(item["source_kind"] == "app" and not item["tools"] for item in partial)
    transport.failure = None
    recovered, = asyncio.run(gateway.list_catalog(capability="mail.v1"))
    assert recovered["source_kind"] == "mcp_server" and recovered["tools"]
    assert not gateway.runtime_adapters()[0].get("last_error")
    transport.callable = False
    display, = asyncio.run(gateway.list_catalog(capability="mail.v1", force_refresh=True))
    assert display["connection_status"] == "installed_non_callable" and not display["tools"]
    assert not gateway.state.list_connections() and not gateway.state.list_bindings()


def test_concurrent_mail_discovery_shares_one_load_and_keeps_full_catalog_separate(tmp_path):
    transport = _FakeCodexTransport()
    gateway = _hosted_gateway(tmp_path, transport)

    async def run():
        results = await asyncio.gather(*(gateway.list_catalog(capability="mail.v1") for _ in range(4)))
        assert all([item["name"] for item in items] == ["Outlook", "Outlook Email"] for items in results)
        assert [name for name, _ in transport.calls] == ["app/installed", "app/read", "mcpServerStatus/list"]
        full = await gateway.list_catalog()
        assert [item["source_kind"] for item in full] == ["local_plugin", "app", "mcp_server"]
        assert "app/list" in [name for name, _ in transport.calls]

    asyncio.run(run())
