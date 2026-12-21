from __future__ import annotations

import asyncio
import base64
from contextlib import nullcontext
import hashlib
import json
import re
import sqlite3
import threading
import uuid
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import parse_qsl, urlsplit, urlunsplit

from jsonschema import Draft202012Validator
from pydantic import RootModel


MAIL_CAPABILITY = "mail.v1"


# Native SDK catalog reads must survive an unavailable mail matcher.
def _mail_matcher(name, default):
    def match(*args, **kwargs):
        try:
            from . import mail_tools
        except (ImportError, SyntaxError):
            return default()
        return getattr(mail_tools, name)(*args, **kwargs)
    return match


known_mail_service = _mail_matcher("known_mail_service", bool)
mail_candidates = _mail_matcher("mail_candidates", list)
mail_capabilities = _mail_matcher("mail_capabilities", list)
mail_provider = _mail_matcher("mail_provider", lambda: None)
match_mail_tool = _mail_matcher("match_mail_tool", lambda: None)

MAIL_OPERATIONS = {"search", "read", "draft", "send"}
READ_ONLY_MAIL_OPERATIONS = {"search", "read"}
INTEGRATION_FEATURES = (
    "catalog",
    "configuredDiscovery",
    "status",
    "authentication",
    "configuration",
    "directToolCall",
)
SETUP_DRAFT_TTL_MINUTES = 30
HTTP_MCP_SETUP_MODE = "http_mcp"
HTTP_MCP_AUTH_MODES = {"oauth", "bearer_env", "none"}
HTTP_MCP_CONFIGURATION_KEYS = {
    "url",
    "auth_mode",
    "bearer_token_env_var",
    "startup_timeout_sec",
    "tool_timeout_sec",
    "enabled_tools",
}


class IntegrationError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        code: str = "integration_error",
        detail: Any = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.detail = detail


class RuntimeIntegrationAdapter(Protocol):
    backend_id: str
    provider_id: str

    def describe_capabilities(self) -> dict[str, Any]: ...

    def describe_setup_options(self) -> dict[str, Any]: ...

    async def read_setup_configuration(
        self, connection: dict[str, Any]
    ) -> dict[str, Any]: ...

    async def validate_setup(self, draft: dict[str, Any]) -> dict[str, Any]: ...

    async def commit_setup(self, draft: dict[str, Any]) -> dict[str, Any]: ...

    async def begin_authentication(
        self, connection: dict[str, Any]
    ) -> dict[str, Any]: ...

    async def list_catalog(self, force_refresh: bool = False) -> list[dict[str, Any]]: ...

    async def begin_connection(self, item: dict[str, Any]) -> dict[str, Any]: ...

    async def refresh_status(self, connection: dict[str, Any]) -> dict[str, Any]: ...

    async def set_enabled(
        self, connection: dict[str, Any], enabled: bool
    ) -> dict[str, Any]: ...

    async def get_tool_contract(
        self, native_server: str, native_tool: str
    ) -> dict[str, Any]: ...

    async def invoke_exact(
        self,
        connection: dict[str, Any],
        binding: dict[str, Any],
        arguments: dict[str, Any],
        approval_context: dict[str, Any] | None,
    ) -> dict[str, Any]: ...

    async def close(self) -> None: ...


@dataclass(slots=True)
class _CodexInvocationApproval:
    allowed: bool = False
    draft_digest: str | None = None
    idempotency_key: str | None = None


class _JsonObject(RootModel[dict[str, Any]]):
    pass


class CodexAppServerTransport:
    """Small public-SDK wrapper around the Codex App Server JSON-RPC API."""

    def __init__(self, repository_root: Path) -> None:
        self.repository_root = repository_root.resolve()
        self._client: Any = None
        self._lock = asyncio.Lock()
        self._approval = _CodexInvocationApproval()
        self._thread_id: str | None = None

    async def request(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        approval_context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        async with self._lock:
            client = await self._client_instance()
            self._approval = _CodexInvocationApproval(
                allowed=bool((approval_context or {}).get("verified")),
                draft_digest=str((approval_context or {}).get("draft_digest") or "")
                or None,
                idempotency_key=str((approval_context or {}).get("idempotency_key") or "")
                or None,
            )
            try:
                response = await asyncio.to_thread(
                    client.request,
                    method,
                    params,
                    response_model=_JsonObject,
                )
            finally:
                self._approval = _CodexInvocationApproval()
            return deepcopy(response.root)

    async def connector_thread_id(self) -> str:
        async with self._lock:
            if self._thread_id:
                return self._thread_id
            client = await self._client_instance()
            response = await asyncio.to_thread(
                client.thread_start,
                {
                    "cwd": str(self.repository_root),
                    "ephemeral": True,
                    "approvalPolicy": "never",
                    "sandbox": "read-only",
                    "developerInstructions": (
                        "This thread is reserved for the platform Integration Gateway. "
                        "Do not inspect SAP credentials, use shell tools, or call any tool "
                        "except the exact MCP tool requested by the gateway."
                    ),
                },
            )
            payload = response.model_dump(mode="json")
            thread = payload.get("thread") or payload
            self._thread_id = str(thread.get("id") or thread.get("threadId") or "")
            if not self._thread_id:
                raise IntegrationError(
                    "Codex App Server did not return a connector thread id.",
                    code="runtime_integration_thread_unavailable",
                )
            return self._thread_id

    async def close(self) -> None:
        async with self._lock:
            client, self._client = self._client, None
            self._thread_id = None
            if client is not None:
                try:
                    await asyncio.to_thread(client.close)
                except OSError:
                    # The SDK may already have closed its stdin after a cancelled
                    # request; shutdown must remain idempotent.
                    pass

    async def _client_instance(self) -> Any:
        if self._client is not None:
            return self._client
        try:
            from openai_codex.client import CodexClient, CodexConfig
        except ImportError as exc:
            raise IntegrationError(
                "The Codex Python SDK is not installed.",
                code="runtime_integration_sdk_not_installed",
            ) from exc
        client = CodexClient(
            CodexConfig(cwd=str(self.repository_root), experimental_api=True),
            approval_handler=self._approval_handler,
        )
        await asyncio.to_thread(client.start)
        try:
            await asyncio.to_thread(client.initialize)
        except Exception:
            await asyncio.to_thread(client.close)
            raise
        self._client = client
        return client

    def _approval_handler(
        self, method: str, params: dict[str, Any] | None
    ) -> dict[str, Any]:
        # External integrations never inherit command, filesystem, or arbitrary
        # MCP permissions from the host Codex session.
        if method == "tool/requestUserInput" and self._approval.allowed:
            answers: dict[str, Any] = {}
            for question in (params or {}).get("questions") or []:
                if not isinstance(question, dict):
                    continue
                question_id = str(question.get("id") or "")
                options = question.get("options") or []
                accepted = next(
                    (
                        str(item.get("label") or "")
                        for item in options
                        if isinstance(item, dict)
                        and str(item.get("label") or "").strip().lower()
                        in {"accept", "approve", "allow"}
                    ),
                    "",
                )
                if question_id and accepted:
                    answers[question_id] = {"answers": [accepted]}
            return {"answers": answers}
        if "approval" in method.lower():
            return {"decision": "decline"}
        if "elicitation" in method.lower():
            return {"action": "decline"}
        return {}


class CodexAppServerIntegrationAdapter:
    backend_id = "codex-app-server"
    provider_id = "codex"

    def __init__(
        self,
        repository_root: Path,
        capabilities: dict[str, Any],
        *,
        transport: CodexAppServerTransport | Any | None = None,
    ) -> None:
        self.repository_root = repository_root.resolve()
        self.capabilities = deepcopy(capabilities)
        self.transport = transport or CodexAppServerTransport(self.repository_root)
        self._catalog: list[dict[str, Any]] | None = None
        self._mail_catalog: list[dict[str, Any]] | None = None
        self._discovery_lock = asyncio.Lock()
        self._source_status: dict[str, dict[str, Any]] = {
            "app": {"status": "unknown"},
            "mcp_server": {"status": "unknown"},
        }

    def describe_capabilities(self) -> dict[str, Any]:
        value = _adapter_description(
            self.provider_id, self.backend_id, self.capabilities
        )
        value["source_status"] = deepcopy(self._source_status)
        first_error = next(
            (
                status.get("error")
                for status in self._source_status.values()
                if status.get("status") == "error" and status.get("error")
            ),
            None,
        )
        if first_error:
            value["last_error"] = deepcopy(first_error)
        return value

    def describe_setup_options(self) -> dict[str, Any]:
        return {
            "configuration_scope": "user",
            "credential_owner": "runtime",
            "find_available_apps": True,
            "modes": [
                {
                    "id": "runtime_app",
                    "resource_kind": "app",
                    "enabled": True,
                },
                {
                    "id": HTTP_MCP_SETUP_MODE,
                    "resource_kind": "mcp_server",
                    "enabled": True,
                    "transport": "streamable_http",
                    "auth_modes": sorted(HTTP_MCP_AUTH_MODES),
                },
            ],
            "blockers": [],
        }

    async def read_setup_configuration(
        self, connection: dict[str, Any]
    ) -> dict[str, Any]:
        if connection.get("source_kind") != "mcp_server":
            raise IntegrationError(
                "Only MCP server connections expose editable configuration.",
                code="runtime_integration_configuration_unavailable",
            )
        native_id = _safe_config_segment(str(connection.get("native_id") or ""))
        try:
            configured = await self._read_configured_server(native_id)
        except Exception as exc:
            raise IntegrationError(
                "The Runtime MCP configuration could not be read.",
                code="runtime_integration_configuration_unavailable",
                detail={"error": _public_error(exc)},
            ) from exc
        if configured is None or not isinstance(configured.get("url"), str):
            raise IntegrationError(
                "The MCP server is not an editable HTTP configuration.",
                code="runtime_integration_configuration_unavailable",
            )
        auth_mode = "none"
        if configured.get("bearer_token_env_var"):
            auth_mode = "bearer_env"
        elif configured.get("auth") == "oauth":
            auth_mode = "oauth"
        return {
            "url": configured["url"],
            "auth_mode": auth_mode,
            "bearer_token_env_var": str(
                configured.get("bearer_token_env_var") or ""
            ),
            "startup_timeout_sec": configured.get("startup_timeout_sec"),
            "tool_timeout_sec": configured.get("tool_timeout_sec"),
            "enabled_tools": deepcopy(configured.get("enabled_tools") or []),
        }

    async def validate_setup(self, draft: dict[str, Any]) -> dict[str, Any]:
        errors, normalized = _validate_http_mcp_setup(draft)
        if not errors and not draft.get("connection_id"):
            try:
                configured = await self._read_configured_server(
                    str(draft.get("native_id") or "")
                )
            except Exception as exc:
                raise IntegrationError(
                    "The Runtime MCP configuration could not be checked.",
                    code="runtime_integration_configuration_unavailable",
                    detail={"error": _public_error(exc)},
                ) from exc
            if configured is not None:
                errors.append(
                    _setup_error(
                        "native_id",
                        "integration_setup_server_exists",
                        "An MCP server with this id already exists.",
                    )
                )
        return {"valid": not errors, "errors": errors, "configuration": normalized}

    async def commit_setup(self, draft: dict[str, Any]) -> dict[str, Any]:
        validation = await self.validate_setup(draft)
        if not validation["valid"]:
            raise IntegrationError(
                "The MCP server configuration is invalid.",
                code="integration_setup_invalid",
                detail={"errors": validation["errors"]},
            )
        native_id = _safe_config_segment(str(draft["native_id"]))
        configuration = deepcopy(validation["configuration"])
        runtime_value: dict[str, Any] = {
            "url": configuration["url"],
            "enabled": True,
            "default_tools_approval_mode": "prompt",
        }
        if configuration["auth_mode"] == "oauth":
            runtime_value["auth"] = "oauth"
        elif configuration["auth_mode"] == "bearer_env":
            runtime_value["bearer_token_env_var"] = configuration[
                "bearer_token_env_var"
            ]
        for key in ("startup_timeout_sec", "tool_timeout_sec", "enabled_tools"):
            if configuration.get(key) not in (None, [], ""):
                runtime_value[key] = deepcopy(configuration[key])

        edits = [
            {
                "keyPath": f"mcp_servers.{native_id}",
                "value": runtime_value,
                "mergeStrategy": "replace",
            }
        ]
        try:
            await self.transport.request("config/batchWrite", {"edits": edits})
        except Exception as exc:
            if not await self._configuration_matches(native_id, runtime_value):
                raise IntegrationError(
                    "The Runtime did not confirm whether the MCP configuration was written.",
                    code="configuration_outcome_unknown",
                    detail={"error": _public_error(exc)},
                ) from exc

        reload_warning: dict[str, Any] | None = None
        try:
            await self.transport.request("config/mcpServer/reload", {})
        except Exception as exc:
            reload_warning = _public_error(exc)
        self._catalog = self._mail_catalog = None
        servers = await self._load_source("mcp_server", self._list_mcp_servers)
        item = next(
            (value for value in servers if value.get("native_id") == native_id),
            None,
        )
        if item is None:
            item = {
                "source_kind": "mcp_server",
                "native_id": native_id,
                "name": str(draft.get("display_name") or native_id),
                "description": "",
                "installed": True,
                "enabled": True,
                "auth_status": "unknown",
                "health_status": "unavailable",
                "capabilities": [],
                "tools": [],
                "metadata": {},
            }
        item["name"] = str(draft.get("display_name") or item.get("name") or native_id)
        item.setdefault("metadata", {})["configuration_origin"] = "platform_user_config"
        item["metadata"]["configuration_digest"] = _digest(runtime_value)
        return {
            "item": item,
            "configuration_digest": _digest(runtime_value),
            "reload_warning": reload_warning,
        }

    async def begin_authentication(
        self, connection: dict[str, Any]
    ) -> dict[str, Any]:
        if connection.get("source_kind") != "mcp_server" or _hosted_mail(connection):
            raise IntegrationError(
                "This connection does not support MCP OAuth.",
                code="runtime_integration_authentication_unavailable",
            )
        try:
            response = await self.transport.request(
                "mcpServer/oauth/login", {"name": connection["native_id"]}
            )
        except Exception as exc:
            raise IntegrationError(
                "The Runtime could not start MCP OAuth.",
                code="runtime_integration_authentication_unavailable",
                detail={"error": _public_error(exc)},
            ) from exc
        url = str(response.get("authorizationUrl") or response.get("url") or "")
        if not url:
            raise IntegrationError(
                "The Runtime did not return an OAuth authorization URL.",
                code="runtime_integration_authentication_url_unavailable",
            )
        return {
            "outcome": "open_auth_url",
            "url": url,
            "status": "authentication_required",
            "auth_status": "not_logged_in",
        }

    async def list_catalog(self, force_refresh: bool = False) -> list[dict[str, Any]]:
        if self._catalog is not None and not force_refresh:
            return deepcopy(self._catalog)
        self._mail_catalog = None
        if force_refresh:
            try:
                await self.transport.request("config/mcpServer/reload", {})
            except Exception as exc:
                self._source_status["mcp_server"] = {
                    "status": "warning",
                    "warning": _public_error(exc),
                }
        apps = await self._load_source(
            "app", lambda: self._list_apps(force_refresh=force_refresh)
        )
        servers = await self._load_source("mcp_server", self._list_mcp_servers)
        self._catalog = [*apps, *servers]
        return deepcopy(self._catalog)

    async def list_mail_catalog(
        self, force_refresh: bool = False, *, available_apps: bool = False,
    ) -> list[dict[str, Any]]:
        """Discover installed mail services without paging the public app directory."""
        if available_apps:
            # A slow directory search must not hold the SDK lock used by connected mailboxes.
            directory = (CodexAppServerTransport(self.repository_root)
                         if isinstance(self.transport, CodexAppServerTransport) else self.transport)
            try:
                return await self._list_apps(force_refresh=force_refresh, directory=directory)
            finally:
                if directory is not self.transport:
                    await directory.close()
        async with self._discovery_lock:
            if self._mail_catalog is not None and not force_refresh:
                return deepcopy(self._mail_catalog)
            if force_refresh:
                self._catalog = self._mail_catalog = None
            apps = await self._load_source("app", self._installed_mail_apps)
            servers = await self._load_source("mcp_server", self._list_mcp_servers)
            items = _mail_services(apps, servers)
            if all(source["status"] == "ready" for source in self._source_status.values()):
                self._mail_catalog = items
            return deepcopy(items)

    async def _installed_mail_apps(self) -> list[dict[str, Any]]:
        result = await self.transport.request("app/installed", {})
        installed = {app["id"]: app for app in result.get("apps", []) if isinstance(app, dict) and app.get("id")}
        # Older clients only return an opaque app ID. Resolve just the missing labels.
        missing = [key for key, app in installed.items() if not (app.get("runtimeName") or app.get("name"))]
        labels = {}
        for start in range(0, len(missing), 100):
            response = await self.transport.request(
                "app/read", {"appIds": missing[start:start + 100], "includeTools": True}
            )
            labels.update({app["id"]: app.get("name") for app in response.get("apps", []) if app.get("id")})
        items = []
        for key, app in installed.items():
            name = app.get("runtimeName") or app.get("name") or labels.get(key) or key
            if known_mail_service(name) or known_mail_service(key):
                items.append({
                    "source_kind": "app", "native_id": key, "name": name, "installed": True,
                    "enabled": app.get("enabled") is not False, "callable": app.get("callable") is True,
                    "connection_status": "installed_non_callable", "auth_status": "runtime_managed",
                    "tools": [], "capabilities": [{"capability": MAIL_CAPABILITY, "operations": []}],
                })
        return items

    async def _load_source(self, source_kind: str, loader: Any) -> list[dict[str, Any]]:
        try:
            items = await loader()
        except Exception as exc:
            self._source_status[source_kind] = {
                "status": "error",
                "error": _public_error(exc),
            }
            return []
        previous = self._source_status.get(source_kind) or {}
        self._source_status[source_kind] = {
            "status": "ready",
            "item_count": len(items),
        }
        if previous.get("status") == "warning" and previous.get("warning"):
            self._source_status[source_kind]["warning"] = previous["warning"]
        return items

    async def _read_configured_server(self, native_id: str) -> dict[str, Any] | None:
        response = await self.transport.request(
            "config/read", {"includeLayers": False}
        )
        config = response.get("config") or response
        servers = config.get("mcp_servers") or config.get("mcpServers") or {}
        value = servers.get(native_id) if isinstance(servers, dict) else None
        return deepcopy(value) if isinstance(value, dict) else None

    async def _configuration_matches(
        self, native_id: str, expected: dict[str, Any]
    ) -> bool:
        try:
            current = await self._read_configured_server(native_id)
        except Exception:
            return False
        return current is not None and all(
            current.get(key) == value for key, value in expected.items()
        )

    async def begin_connection(self, item: dict[str, Any]) -> dict[str, Any]:
        if item.get("source_kind") == "app":
            if item.get("installed"):
                callable_app = item.get("connection_status") != "installed_non_callable"
                return {
                    "outcome": "ready" if callable_app else "installed_non_callable",
                    "status": "ready" if callable_app else "installed_non_callable",
                    "auth_status": item.get("auth_status") or "unknown",
                    "health_status": item.get("health_status") or "unknown",
                    "native_connection_id": item["native_id"],
                }
            install_url = str(item.get("install_url") or "")
            if not install_url:
                raise IntegrationError(
                    "This Codex App does not expose an installation URL.",
                    code="runtime_integration_install_url_unavailable",
                )
            return {
                "outcome": "open_install_url",
                "url": install_url,
                "status": "installation_required",
                "auth_status": "unknown",
                "health_status": "unknown",
                "native_connection_id": item["native_id"],
            }

        auth_status = str(item.get("auth_status") or "unknown")
        if auth_status in {"not_logged_in", "expired", "reauthentication_required"}:
            result = await self.begin_authentication(item)
            return {
                **result,
                "auth_status": auth_status,
                "health_status": item.get("health_status") or "unknown",
                "native_connection_id": item["native_id"],
            }
        status = _catalog_connection_status(item)
        return {
            "outcome": "ready" if status == "available" else status,
            "status": "ready" if status == "available" else status,
            "auth_status": auth_status,
            "health_status": item.get("health_status") or "unknown",
            "native_connection_id": item["native_id"],
        }

    async def refresh_status(self, connection: dict[str, Any]) -> dict[str, Any]:
        native_id = str(connection.get("native_id") or "")
        source_kind = str(connection.get("source_kind") or "")
        if source_kind == "mcp_server":
            self._catalog = self._mail_catalog = None
            if _hosted_mail(connection):
                items = await self.list_mail_catalog(force_refresh=True)
            else:
                items = await self._load_source("mcp_server", self._list_mcp_servers)
        elif known_mail_service(connection.get("display_name") or native_id):
            self._catalog = self._mail_catalog = None
            items = await self._load_source("app", self._installed_mail_apps)
        else:
            items = await self.list_catalog(force_refresh=True)
        item = next(
            (
                value
                for value in items
                if value.get("native_id") == native_id
                and value.get("source_kind") == source_kind
            ),
            None,
        )
        if item is None:
            if source_kind == "app" and connection.get("status") == "installation_required":
                return {"status": "installation_required"}
            return {
                "status": "unavailable",
                "auth_status": "unknown",
                "health_status": "unavailable",
                "blocker": "runtime_catalog_item_unavailable",
            }
        status = _catalog_connection_status(item)
        if status == "available":
            status = "ready"
        return {
            "status": status,
            "auth_status": item.get("auth_status") or "unknown",
            "health_status": item.get("health_status") or "unknown",
            "metadata": {"catalog_snapshot": _safe_catalog_snapshot(item)},
        }

    async def set_enabled(
        self, connection: dict[str, Any], enabled: bool
    ) -> dict[str, Any]:
        if _hosted_mail(connection):
            # Disabling a mailbox must not disable every connector on the shared server.
            return await self.refresh_status(connection) if enabled else {"status": "disabled"}
        native_id = _safe_config_segment(str(connection.get("native_id") or ""))
        source_kind = str(connection.get("source_kind") or "")
        prefix = "apps" if source_kind == "app" else "mcp_servers"
        await self.transport.request(
            "config/value/write",
            {
                "keyPath": f"{prefix}.{native_id}.enabled",
                "value": bool(enabled),
                "mergeStrategy": "replace",
            },
        )
        self._catalog = self._mail_catalog = None
        return await self.refresh_status(connection)

    async def get_tool_contract(
        self, native_server: str, native_tool: str
    ) -> dict[str, Any]:
        # Revalidate the exact tool at grant and invocation time, never a cached summary.
        if native_server.startswith("codex_apps:"):
            servers = await self.list_mail_catalog(force_refresh=True)
        else:
            servers = await self._load_source("mcp_server", self._list_mcp_servers)
        contract = next((tool for item in servers
                         if item["source_kind"] == "mcp_server" and item["native_id"] == native_server
                         for tool in item["tools"] if tool["native_tool"] == native_tool), None)
        if contract is None:
            raise IntegrationError(
                "The selected Runtime tool is not available.",
                code="runtime_integration_tool_unavailable",
                detail={"server": native_server, "tool": native_tool},
            )
        return deepcopy(contract)

    async def invoke_exact(
        self,
        connection: dict[str, Any],
        binding: dict[str, Any],
        arguments: dict[str, Any],
        approval_context: dict[str, Any] | None,
    ) -> dict[str, Any]:
        thread_id = await self.transport.connector_thread_id()
        response = await self.transport.request(
            "mcpServer/tool/call",
            {
                "threadId": thread_id,
                "server": "codex_apps" if _hosted_mail(connection) else str(binding["native_server"]),
                "tool": str(binding["native_tool"]),
                "arguments": deepcopy(arguments),
            },
            approval_context=approval_context,
        )
        return response

    async def close(self) -> None:
        await self.transport.close()

    async def _list_apps(self, *, force_refresh: bool = False, directory: Any = None) -> list[dict[str, Any]]:
        mail_only = directory is not None
        transport = directory if mail_only else self.transport
        raw_apps: list[dict[str, Any]] = []
        cursor: str | None = None
        while True:
            params: dict[str, Any] = {"limit": 1000 if mail_only else 100}
            if force_refresh and not cursor:
                params["forceRefetch"] = True
            if cursor:
                params["cursor"] = cursor
            response = await transport.request("app/list", params)
            page = response.get("data") or response.get("items") or []
            raw_apps.extend(item for item in page if isinstance(item, dict) and (
                not mail_only or known_mail_service(str(item.get("name") or ""))
                or known_mail_service(str(item.get("id") or ""))
            ))
            cursor = str(response.get("nextCursor") or response.get("next_cursor") or "")
            if not cursor:
                break
        details: dict[str, dict[str, Any]] = {}
        app_ids = [str(item.get("id") or "") for item in raw_apps if item.get("id")
                   and (not mail_only or not item.get("installUrl"))]
        for start in range(0, len(app_ids), 100):
            try:
                response = await transport.request(
                    "app/read",
                    {"appIds": app_ids[start : start + 100], "includeTools": True},
                )
                for item in response.get("apps") or []:
                    if isinstance(item, dict) and item.get("id"):
                        details[str(item["id"])] = item
            except Exception:
                continue
        installed: dict[str, dict[str, Any]] = {}
        try:
            response = await transport.request(
                "app/installed",
                {"forceRefresh": True} if force_refresh else {},
            )
            installed = {
                str(item.get("id") or ""): item
                for item in response.get("apps") or []
                if isinstance(item, dict) and item.get("id")
            }
        except Exception:
            if mail_only:
                raise
            installed = {}
        apps: list[dict[str, Any]] = []
        for raw in raw_apps:
            app_id = str(raw.get("id") or "")
            if not app_id or (mail_only and app_id in installed):
                continue
            detail = details.get(app_id) or raw
            installed_item = installed.get(app_id)
            tools = _normalize_native_tools(
                detail.get("toolSummaries") or detail.get("tools") or []
            )
            for tool in tools:
                tool["display_only"] = True
            apps.append(
                {
                    "source_kind": "app",
                    "native_id": app_id,
                    "name": str(detail.get("name") or app_id),
                    "description": str(detail.get("description") or ""),
                    "icon_url": detail.get("iconUrl") or raw.get("logoUrl"),
                    "install_url": detail.get("installUrl") or raw.get("installUrl"),
                    "installed": installed_item is not None,
                    "enabled": bool(
                        installed_item.get("enabled")
                        if installed_item is not None
                        else raw.get("isEnabled", True)
                    ),
                    "auth_status": "runtime_managed",
                    "health_status": "unknown",
                    "connection_status": (
                        "installed_non_callable" if installed_item is not None else None
                    ),
                    "capabilities": _infer_capabilities(app_id, tools),
                    "tools": tools,
                    "metadata": {"native_snapshot": _safe_metadata(detail)},
                }
            )
        return apps

    async def _list_mcp_servers(self) -> list[dict[str, Any]]:
        servers: list[dict[str, Any]] = []
        cursor: str | None = None
        while True:
            params: dict[str, Any] = {"limit": 100, "detail": "toolsAndAuthOnly"}
            if cursor:
                params["cursor"] = cursor
            response = await self.transport.request("mcpServerStatus/list", params)
            page = response.get("data") or response.get("items") or []
            for raw in page:
                if not isinstance(raw, dict):
                    continue
                server_id = str(
                    raw.get("name") or raw.get("id") or raw.get("serverName") or ""
                )
                if not server_id or server_id.startswith("codex_apps:"):
                    continue
                tools = _normalize_native_tools(raw.get("tools") or {})
                servers.append(
                    {
                        "source_kind": "mcp_server",
                        "native_id": server_id,
                        "name": str(
                            (raw.get("serverInfo") or {}).get("title")
                            or raw.get("displayName")
                            or server_id
                        ),
                        "description": str(
                            (raw.get("serverInfo") or {}).get("description")
                            or raw.get("description")
                            or ""
                        ),
                        "installed": True,
                        "enabled": raw.get("enabled") is not False,
                        "auth_status": _normalize_auth_status(raw),
                        "health_status": (
                            _normalize_health_status(raw)
                            if _normalize_health_status(raw) != "unknown"
                            else ("healthy" if tools else "unknown")
                        ),
                        "capabilities": _infer_capabilities(server_id, tools),
                        "tools": tools,
                        "metadata": {"native_snapshot": _safe_metadata(raw)},
                    }
                )
            cursor = str(response.get("nextCursor") or response.get("next_cursor") or "")
            if not cursor:
                break
        return servers


class UnavailableIntegrationAdapter:
    def __init__(
        self, provider_id: str, backend_id: str | None, capabilities: dict[str, Any]
    ) -> None:
        self.provider_id = provider_id
        self.backend_id = backend_id or f"{provider_id}-unavailable"
        self.capabilities = deepcopy(capabilities)

    def describe_capabilities(self) -> dict[str, Any]:
        return _adapter_description(
            self.provider_id, self.backend_id, self.capabilities
        )

    def describe_setup_options(self) -> dict[str, Any]:
        return {
            "configuration_scope": None,
            "credential_owner": self.capabilities.get("credential_owner")
            or "runtime",
            "modes": [],
            "blockers": deepcopy(
                self.capabilities.get("blockers")
                or ["runtime_integration_configuration_unavailable"]
            ),
        }

    async def read_setup_configuration(
        self, connection: dict[str, Any]
    ) -> dict[str, Any]:
        del connection
        self._configuration_unavailable()

    async def validate_setup(self, draft: dict[str, Any]) -> dict[str, Any]:
        del draft
        self._configuration_unavailable()

    async def commit_setup(self, draft: dict[str, Any]) -> dict[str, Any]:
        del draft
        self._configuration_unavailable()

    async def begin_authentication(
        self, connection: dict[str, Any]
    ) -> dict[str, Any]:
        del connection
        self._configuration_unavailable()

    async def list_catalog(self, force_refresh: bool = False) -> list[dict[str, Any]]:
        del force_refresh
        return []

    async def begin_connection(self, item: dict[str, Any]) -> dict[str, Any]:
        del item
        self._unavailable()

    async def refresh_status(self, connection: dict[str, Any]) -> dict[str, Any]:
        del connection
        return {
            "status": "unavailable",
            "auth_status": "unknown",
            "health_status": "unavailable",
            "blocker": self._blocker(),
        }

    async def set_enabled(
        self, connection: dict[str, Any], enabled: bool
    ) -> dict[str, Any]:
        del connection, enabled
        self._unavailable()

    async def get_tool_contract(
        self, native_server: str, native_tool: str
    ) -> dict[str, Any]:
        del native_server, native_tool
        self._unavailable()

    async def invoke_exact(
        self,
        connection: dict[str, Any],
        binding: dict[str, Any],
        arguments: dict[str, Any],
        approval_context: dict[str, Any] | None,
    ) -> dict[str, Any]:
        del connection, binding, arguments, approval_context
        self._unavailable()

    async def close(self) -> None:
        return None

    def _blocker(self) -> str:
        blockers = self.capabilities.get("blockers") or []
        return str(blockers[0] if blockers else "runtime_integration_invoke_unavailable")

    def _unavailable(self) -> None:
        raise IntegrationError(
            "This Runtime Integration adapter cannot call tools.",
            code="runtime_integration_invoke_unavailable",
            detail={"provider_id": self.provider_id, "blockers": self.capabilities.get("blockers") or []},
        )

    def _configuration_unavailable(self) -> None:
        raise IntegrationError(
            "This Runtime Integration adapter cannot configure MCP servers.",
            code="runtime_integration_configuration_unavailable",
            detail={
                "provider_id": self.provider_id,
                "blockers": self.capabilities.get("blockers") or [],
            },
        )


class WorkBuddyIntegrationAdapter(UnavailableIntegrationAdapter):
    pass


def _protected_draft(value):
    from .security import LocalSecretProtector
    data = _json({"draft": value["draft"], "revision": value.get("revision", 1)}).encode()
    blob = LocalSecretProtector.protect(data, purpose="mail-draft:" + value["action_id"])
    return _json({"protected": base64.b64encode(blob).decode()})


def _draft_digest(action):
    version = action.get("revision", 1)
    return _digest(action["draft"] if version == 1 else [version, action["draft"]])


class IntegrationStateStore:
    def __init__(self, path: Path) -> None:
        self.path = path.resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._initialize()

    def list_connections(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM integration_connections ORDER BY backend_id, native_id"
            ).fetchall()
        return [self._connection(row) for row in rows]

    def get_connection(self, connection_id: str) -> dict[str, Any]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM integration_connections WHERE connection_id = ?",
                (connection_id,),
            ).fetchone()
        if row is None:
            raise IntegrationError("Integration connection not found.", code="integration_connection_not_found")
        return self._connection(row)

    def upsert_connection(self, value: dict[str, Any], *, db=None) -> dict[str, Any]:
        now = _timestamp()
        with self._lock, (nullcontext(db) if db is not None else self._connect()) as conn:
            conn.execute(
                """
                INSERT INTO integration_connections (
                    connection_id, catalog_id, backend_id, provider_id, source_kind,
                    native_id, native_connection_id, display_name, status,
                    auth_status, health_status, enabled, metadata_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(connection_id) DO UPDATE SET
                    native_connection_id=excluded.native_connection_id,
                    display_name=excluded.display_name,
                    status=excluded.status,
                    auth_status=excluded.auth_status,
                    health_status=excluded.health_status,
                    enabled=excluded.enabled,
                    metadata_json=excluded.metadata_json,
                    updated_at=excluded.updated_at
                """,
                (
                    value["connection_id"],
                    value["catalog_id"],
                    value["backend_id"],
                    value["provider_id"],
                    value["source_kind"],
                    value["native_id"],
                    value.get("native_connection_id") or value["native_id"],
                    value.get("display_name") or value["native_id"],
                    value.get("status") or "unknown",
                    value.get("auth_status") or "unknown",
                    value.get("health_status") or "unknown",
                    1 if value.get("enabled", True) else 0,
                    _json(value.get("metadata") or {}),
                    value.get("created_at") or now,
                    now,
                ),
            )
            if db is not None:
                return value
            conn.commit()
        return self.get_connection(str(value["connection_id"]))

    def save_setup_draft(self, value: dict[str, Any]) -> dict[str, Any]:
        now = _timestamp()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO integration_setup_drafts (
                    setup_id, backend_id, provider_id, mode, connection_id,
                    native_id, display_name, configuration_json, status,
                    errors_json, result_json, created_at, updated_at, expires_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(setup_id) DO UPDATE SET
                    connection_id=excluded.connection_id,
                    native_id=excluded.native_id,
                    display_name=excluded.display_name,
                    configuration_json=excluded.configuration_json,
                    status=excluded.status,
                    errors_json=excluded.errors_json,
                    result_json=excluded.result_json,
                    updated_at=excluded.updated_at,
                    expires_at=excluded.expires_at
                """,
                (
                    value["setup_id"],
                    value["backend_id"],
                    value["provider_id"],
                    value["mode"],
                    value.get("connection_id"),
                    value["native_id"],
                    value.get("display_name") or value["native_id"],
                    _json(value.get("configuration") or {}),
                    value.get("status") or "draft",
                    _json(value.get("errors") or []),
                    (
                        _json(value.get("result"))
                        if value.get("result") is not None
                        else None
                    ),
                    value.get("created_at") or now,
                    now,
                    value.get("expires_at")
                    or _timestamp_after(minutes=SETUP_DRAFT_TTL_MINUTES),
                ),
            )
            conn.commit()
        return self.get_setup_draft(str(value["setup_id"]))

    def get_setup_draft(self, setup_id: str) -> dict[str, Any]:
        self.purge_expired_setup_drafts()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM integration_setup_drafts WHERE setup_id = ?",
                (setup_id,),
            ).fetchone()
        if row is None:
            raise IntegrationError(
                "Integration setup draft not found or expired.",
                code="integration_setup_draft_not_found",
            )
        return self._setup_draft(row)

    def purge_expired_setup_drafts(self) -> int:
        with self._lock, self._connect() as conn:
            cursor = conn.execute(
                """
                DELETE FROM integration_setup_drafts
                WHERE expires_at <= ?
                  AND status IN ('draft', 'validated', 'invalid')
                """,
                (_timestamp(),),
            )
            conn.commit()
            return int(cursor.rowcount)

    def save_binding(self, value: dict[str, Any], *, db=None) -> dict[str, Any]:
        now = _timestamp()
        with self._lock, (nullcontext(db) if db is not None else self._connect()) as conn:
            conn.execute(
                """
                INSERT INTO integration_bindings (
                    binding_id, connection_id, capability, operation, native_server,
                    native_tool, input_schema_json, output_schema_json, schema_hash,
                    read_only, side_effect, approval_policy, enabled, snapshot_json,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(connection_id, capability, operation) DO UPDATE SET
                    binding_id=excluded.binding_id,
                    native_server=excluded.native_server,
                    native_tool=excluded.native_tool,
                    input_schema_json=excluded.input_schema_json,
                    output_schema_json=excluded.output_schema_json,
                    schema_hash=excluded.schema_hash,
                    read_only=excluded.read_only,
                    side_effect=excluded.side_effect,
                    approval_policy=excluded.approval_policy,
                    enabled=excluded.enabled,
                    snapshot_json=excluded.snapshot_json,
                    updated_at=excluded.updated_at
                """,
                (
                    value["binding_id"], value["connection_id"], value["capability"],
                    value["operation"], value["native_server"], value["native_tool"],
                    _json(value["input_schema"]), _json(value.get("output_schema") or {}),
                    value["schema_hash"], 1 if value.get("read_only") else 0,
                    1 if value.get("side_effect") else 0,
                    value.get("approval_policy") or "none",
                    1 if value.get("enabled") else 0,
                    _json(value.get("snapshot") or {}), now, now,
                ),
            )
            if db is not None:
                return value
            conn.commit()
        return self.get_binding(str(value["binding_id"]))

    def get_binding(self, binding_id: str) -> dict[str, Any]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM integration_bindings WHERE binding_id = ?", (binding_id,)
            ).fetchone()
        if row is None:
            raise IntegrationError("Integration binding not found.", code="integration_binding_not_found")
        return self._binding(row)

    def list_bindings(self, connection_id: str | None = None) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if connection_id:
                rows = conn.execute(
                    "SELECT * FROM integration_bindings WHERE connection_id = ? ORDER BY capability, operation",
                    (connection_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM integration_bindings ORDER BY connection_id, capability, operation"
                ).fetchall()
        return [self._binding(row) for row in rows]

    def save_action(self, value: dict[str, Any]) -> dict[str, Any]:
        now = _timestamp()
        with self._lock, self._connect() as conn:
            if value.get("status") in {"draft", "pending_approval"}:
                from .mail_control import require_current
                conn.execute("BEGIN IMMEDIATE")
                require_current(conn)
            conn.execute(
                """
                INSERT INTO integration_actions (
                    action_id, run_id, action_type, status, connection_id, binding_id,
                    draft_json, draft_digest, idempotency_key, result_json,
                    approved_by, approved_at, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(action_id) DO UPDATE SET
                    status=excluded.status, result_json=excluded.result_json,
                    approved_by=excluded.approved_by, approved_at=excluded.approved_at,
                    updated_at=excluded.updated_at
                """,
                (
                    value["action_id"], value["run_id"], value["action_type"], value["status"],
                    value.get("connection_id"), value.get("binding_id"), _protected_draft(value),
                    value["draft_digest"], value["idempotency_key"],
                    _json(value.get("result")) if value.get("result") is not None else None,
                    value.get("approved_by"), value.get("approved_at"),
                    value.get("created_at") or now, now,
                ),
            )
            if value["status"] not in {"draft", "pending_approval"}:
                conn.execute("UPDATE mail_delivery_attempts SET status=? WHERE action_id=?",
                             (value["status"], value["action_id"]))
            conn.commit()
        return self.get_action(str(value["action_id"]))

    def get_action(self, action_id: str) -> dict[str, Any]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM integration_actions WHERE action_id = ?", (action_id,)
            ).fetchone()
        if row is None:
            raise IntegrationError("Integration action not found.", code="integration_action_not_found")
        return self._action(row)

    def list_actions(self, run_id: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM integration_actions WHERE run_id = ? ORDER BY created_at",
                (run_id,),
            ).fetchall()
        return [self._action(row) for row in rows]

    def find_action_by_idempotency(self, key: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM integration_actions WHERE idempotency_key = ?", (key,)
            ).fetchone()
        return self._action(row) if row is not None else None

    def edit_draft(self, action_id, draft, expected):
        from .mail_control import require_current
        with self._lock, self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            require_current(db)
            action = self.get_action(action_id)
            if action["status"] not in {"pending_approval", "draft"} or (
                action["draft_digest"] != expected or _draft_digest(action) != expected
            ):
                raise IntegrationError("Review the latest draft.", code="integration_draft_tampered")
            action.update(draft=_validate_mail_draft(draft), revision=action.get("revision", 1) + 1)
            db.execute("UPDATE integration_actions SET draft_json=?, draft_digest=?, updated_at=? WHERE action_id=?",
                       (_protected_draft(action), _draft_digest(action), _timestamp(), action_id))
        self.audit("mail_draft_edited", action_id, {"revision": action["revision"]})
        return self.get_action(action_id)

    def claim_mail_send(
        self, action_id: str, expected_draft_digest: str, actor: str = "local", *, revision=None
    ) -> dict[str, Any]:
        from .mail_control import require_current
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            require_current(conn, revision)
            row = conn.execute(
                "SELECT * FROM integration_actions WHERE action_id = ?", (action_id,)
            ).fetchone()
            if row is None:
                raise IntegrationError(
                    "Integration action not found.",
                    code="integration_action_not_found",
                )
            action = self._action(row)
            if action["draft_digest"] != expected_draft_digest or _draft_digest(action) != action["draft_digest"]:
                raise IntegrationError(
                    "The mail draft changed after review.",
                    code="integration_draft_tampered",
                )
            if action["status"] in {"sent", "rejected", "accepted", "partial", "failed"}:
                return action
            if action["status"] == "sending":
                raise IntegrationError(
                    "This mail send is already in progress.",
                    code="integration_action_in_progress",
                )
            if action["status"] == "send_outcome_unknown":
                raise IntegrationError(
                    "The previous send outcome is unknown; automatic retry is blocked.",
                    code="integration_send_outcome_unknown",
                )
            if action["status"] != "pending_approval":
                raise IntegrationError(
                    "This action is not awaiting send approval.",
                    code="integration_action_not_approvable",
                )
            conn.execute(
                "UPDATE integration_actions SET status=?,approved_by=?,approved_at=?,updated_at=? WHERE action_id=?",
                ("sending", actor, _timestamp(), _timestamp(), action_id),
            )
            conn.execute(
                "INSERT INTO mail_delivery_attempts VALUES (?,?,?,?,?,?,?)",
                (action["idempotency_key"], action_id, action["run_id"], expected_draft_digest,
                 actor, _timestamp(), "sending"),
            )
            conn.commit()
        return self.get_action(action_id)

    def reject_mail_send(
        self, action_id: str, expected_draft_digest: str, actor: str
    ) -> dict[str, Any]:
        now = _timestamp()
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM integration_actions WHERE action_id = ?", (action_id,)
            ).fetchone()
            if row is None:
                raise IntegrationError(
                    "Integration action not found.",
                    code="integration_action_not_found",
                )
            action = self._action(row)
            if action["draft_digest"] != expected_draft_digest or _draft_digest(action) != action["draft_digest"]:
                raise IntegrationError(
                    "The mail draft changed after review.",
                    code="integration_draft_tampered",
                )
            if action["status"] in {"sent", "rejected", "accepted", "partial", "failed"}:
                return action
            if action["status"] != "pending_approval":
                raise IntegrationError(
                    "This action can no longer be rejected safely.",
                    code="integration_action_in_progress",
                )
            conn.execute(
                "UPDATE integration_actions SET status = ?, approved_by = ?, approved_at = ?, updated_at = ? WHERE action_id = ?",
                ("rejected", actor, now, now, action_id),
            )
            conn.commit()
        return self.get_action(action_id)

    def audit(self, event_type: str, subject_id: str, payload: dict[str, Any]) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO integration_audit_events (event_id, event_type, subject_id, payload_json, created_at) VALUES (?, ?, ?, ?, ?)",
                (f"integration_event_{uuid.uuid4().hex}", event_type, subject_id, _json(payload), _timestamp()),
            )
            conn.commit()

    def _initialize(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS integration_connections (
                    connection_id TEXT PRIMARY KEY,
                    catalog_id TEXT NOT NULL,
                    backend_id TEXT NOT NULL,
                    provider_id TEXT NOT NULL,
                    source_kind TEXT NOT NULL,
                    native_id TEXT NOT NULL,
                    native_connection_id TEXT NOT NULL,
                    display_name TEXT NOT NULL,
                    status TEXT NOT NULL,
                    auth_status TEXT NOT NULL,
                    health_status TEXT NOT NULL,
                    enabled INTEGER NOT NULL,
                    metadata_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(backend_id, source_kind, native_id)
                );
                CREATE TABLE IF NOT EXISTS integration_setup_drafts (
                    setup_id TEXT PRIMARY KEY,
                    backend_id TEXT NOT NULL,
                    provider_id TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    connection_id TEXT,
                    native_id TEXT NOT NULL,
                    display_name TEXT NOT NULL,
                    configuration_json TEXT NOT NULL,
                    status TEXT NOT NULL,
                    errors_json TEXT NOT NULL,
                    result_json TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS integration_bindings (
                    binding_id TEXT PRIMARY KEY,
                    connection_id TEXT NOT NULL REFERENCES integration_connections(connection_id),
                    capability TEXT NOT NULL,
                    operation TEXT NOT NULL,
                    native_server TEXT NOT NULL,
                    native_tool TEXT NOT NULL,
                    input_schema_json TEXT NOT NULL,
                    output_schema_json TEXT NOT NULL,
                    schema_hash TEXT NOT NULL,
                    read_only INTEGER NOT NULL,
                    side_effect INTEGER NOT NULL,
                    approval_policy TEXT NOT NULL,
                    enabled INTEGER NOT NULL,
                    snapshot_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(connection_id, capability, operation)
                );
                CREATE TABLE IF NOT EXISTS integration_actions (
                    action_id TEXT PRIMARY KEY,
                    run_id TEXT NOT NULL,
                    action_type TEXT NOT NULL,
                    status TEXT NOT NULL,
                    connection_id TEXT,
                    binding_id TEXT,
                    draft_json TEXT NOT NULL,
                    draft_digest TEXT NOT NULL,
                    idempotency_key TEXT NOT NULL UNIQUE,
                    result_json TEXT,
                    approved_by TEXT,
                    approved_at TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS integration_audit_events (
                    event_id TEXT PRIMARY KEY,
                    event_type TEXT NOT NULL,
                    subject_id TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                """
            )
            conn.commit()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    @staticmethod
    def _connection(row: sqlite3.Row) -> dict[str, Any]:
        value = dict(row)
        value["enabled"] = bool(value["enabled"])
        value["metadata"] = _loads(value.pop("metadata_json"), {})
        return value

    @staticmethod
    def _setup_draft(row: sqlite3.Row) -> dict[str, Any]:
        value = dict(row)
        value["configuration"] = _loads(value.pop("configuration_json"), {})
        value["errors"] = _loads(value.pop("errors_json"), [])
        raw_result = value.pop("result_json")
        value["result"] = _loads(raw_result, None) if raw_result else None
        return value

    @staticmethod
    def _binding(row: sqlite3.Row) -> dict[str, Any]:
        value = dict(row)
        value["read_only"] = bool(value["read_only"])
        value["side_effect"] = bool(value["side_effect"])
        value["enabled"] = bool(value["enabled"])
        value["input_schema"] = _loads(value.pop("input_schema_json"), {})
        value["output_schema"] = _loads(value.pop("output_schema_json"), {})
        value["snapshot"] = _loads(value.pop("snapshot_json"), {})
        return value

    @staticmethod
    def _action(row: sqlite3.Row) -> dict[str, Any]:
        value = dict(row)
        value["draft"] = _loads(value.pop("draft_json"), {})
        if "protected" in value["draft"]:
            from .security import LocalSecretProtector
            try:
                raw = LocalSecretProtector.unprotect(base64.b64decode(value["draft"]["protected"]),
                                                     purpose="mail-draft:" + value["action_id"])
                value.update(json.loads(raw))
            except Exception:
                raise IntegrationError("Cannot verify this draft.", code="integration_draft_tampered") from None
        raw_result = value.pop("result_json")
        value["result"] = _loads(raw_result, None) if raw_result else None
        return value


class IntegrationGateway:
    def __init__(
        self,
        local_plugins: Any,
        sdk_manager: Any,
        state: IntegrationStateStore,
        adapters: list[RuntimeIntegrationAdapter],
    ) -> None:
        from .mail_control import MailController
        self.mail = MailController(state)
        self.local_plugins = local_plugins
        self.sdk_manager = sdk_manager
        self.state = state
        self.adapters = {adapter.backend_id: adapter for adapter in adapters}
        self._catalog: dict[str, dict[str, Any]] = {}
        self._adapter_errors: dict[str, dict[str, str]] = {}
        self._missing_catalog_items: set[str] = set()
        self._setup_commit_locks: dict[str, asyncio.Lock] = {}

    def require_mail(self, revision=None):
        return self.mail.require(revision)

    def runtime_adapters(self) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        for adapter in sorted(self.adapters.values(), key=lambda item: item.provider_id):
            value = adapter.describe_capabilities()
            if adapter.backend_id in self._adapter_errors:
                value["last_error"] = deepcopy(self._adapter_errors[adapter.backend_id])
            result.append(value)
        return result

    def setup_options(self, capability: str | None = None) -> list[dict[str, Any]]:
        self.require_mail()
        if capability and capability != MAIL_CAPABILITY:
            raise IntegrationError(
                "Unsupported integration setup capability.",
                code="integration_setup_capability_unsupported",
            )
        result: list[dict[str, Any]] = []
        for adapter in sorted(self.adapters.values(), key=lambda item: item.provider_id):
            description = adapter.describe_capabilities()
            setup = adapter.describe_setup_options()
            result.append(
                {
                    "runtime_provider_id": adapter.provider_id,
                    "integration_backend_id": adapter.backend_id,
                    "capability": capability or MAIL_CAPABILITY,
                    "find_available_apps": bool(setup.get("find_available_apps")),
                    "configuration_scope": setup.get("configuration_scope"),
                    "credential_owner": setup.get("credential_owner") or "runtime",
                    "modes": deepcopy(setup.get("modes") or []),
                    "enabled": bool(
                        description.get("features", {}).get("configuration")
                        and setup.get("modes")
                    ),
                    "blockers": deepcopy(
                        setup.get("blockers") or description.get("blockers") or []
                    ),
                }
            )
        return result

    async def create_setup_draft(self, value: dict[str, Any]) -> dict[str, Any]:
        revision = self.require_mail()
        backend_id = str(value.get("integration_backend_id") or "")
        adapter = self._adapter(backend_id)
        self._assert_setup_supported(adapter)
        mode = str(value.get("mode") or HTTP_MCP_SETUP_MODE)
        if mode != HTTP_MCP_SETUP_MODE:
            raise IntegrationError(
                "Only Streamable HTTP MCP setup is supported.",
                code="integration_setup_mode_unsupported",
            )

        connection_id = str(value.get("connection_id") or "") or None
        native_id = str(value.get("native_id") or "").strip()
        display_name = str(value.get("display_name") or "").strip()
        configuration = deepcopy(value.get("configuration") or {})
        if connection_id:
            connection = self.state.get_connection(connection_id)
            if connection["backend_id"] != backend_id:
                raise IntegrationError(
                    "The setup Backend does not match the connection.",
                    code="integration_setup_connection_mismatch",
                )
            if connection.get("source_kind") != "mcp_server" or (
                connection.get("metadata") or {}
            ).get("configuration_origin") != "platform_user_config":
                raise IntegrationError(
                    "This Runtime-owned configuration is read-only in the platform.",
                    code="integration_setup_external_configuration_read_only",
                )
            native_id = connection["native_id"]
            display_name = display_name or connection["display_name"]
            if not configuration:
                configuration = await adapter.read_setup_configuration(connection)
                self.require_mail(revision)

        _ensure_setup_payload_storage_safe(configuration)
        draft = self.state.save_setup_draft(
            {
                "setup_id": f"integration_setup_{uuid.uuid4().hex}",
                "backend_id": backend_id,
                "provider_id": adapter.provider_id,
                "mode": mode,
                "connection_id": connection_id,
                "native_id": native_id,
                "display_name": display_name or native_id,
                "configuration": configuration,
                "status": "draft",
                "errors": [],
                "result": None,
            }
        )
        self.state.audit(
            "integration_setup_draft_created",
            draft["setup_id"],
            {
                "backend_id": backend_id,
                "native_id": native_id,
                "mode": mode,
                "editing": bool(connection_id),
            },
        )
        return draft

    def get_setup_draft(self, setup_id: str) -> dict[str, Any]:
        return self.state.get_setup_draft(setup_id)

    def update_setup_draft(
        self, setup_id: str, value: dict[str, Any]
    ) -> dict[str, Any]:
        self.require_mail()
        draft = self.state.get_setup_draft(setup_id)
        if draft["status"] in {"committed", "configuration_outcome_unknown"}:
            raise IntegrationError(
                "This setup draft can no longer be edited.",
                code="integration_setup_draft_locked",
            )
        if "configuration" in value and value["configuration"] is not None:
            _ensure_setup_payload_storage_safe(value["configuration"])
            draft["configuration"] = deepcopy(value["configuration"])
        if "native_id" in value and value["native_id"] is not None:
            if draft.get("connection_id") and value["native_id"] != draft["native_id"]:
                raise IntegrationError(
                    "An existing MCP server id cannot be renamed.",
                    code="integration_setup_server_rename_unavailable",
                )
            draft["native_id"] = str(value["native_id"]).strip()
        if "display_name" in value and value["display_name"] is not None:
            draft["display_name"] = str(value["display_name"]).strip()
        draft.update(status="draft", errors=[], result=None)
        return self.state.save_setup_draft(draft)

    async def validate_setup_draft(self, setup_id: str) -> dict[str, Any]:
        revision = self.require_mail()
        draft = self.state.get_setup_draft(setup_id)
        adapter = self._adapter(draft["backend_id"])
        self._assert_setup_supported(adapter)
        validation = await adapter.validate_setup(draft)
        self.require_mail(revision)
        if validation.get("configuration"):
            draft["configuration"] = deepcopy(validation["configuration"])
        draft["errors"] = deepcopy(validation.get("errors") or [])
        draft["status"] = "validated" if validation.get("valid") else "invalid"
        saved = self.state.save_setup_draft(draft)
        self.state.audit(
            "integration_setup_validated",
            setup_id,
            {"valid": bool(validation.get("valid")), "error_count": len(draft["errors"])},
        )
        return {"valid": bool(validation.get("valid")), "errors": draft["errors"], "setup": saved}

    async def commit_setup_draft(self, setup_id: str) -> dict[str, Any]:
        lock = self._setup_commit_locks.setdefault(setup_id, asyncio.Lock())
        async with lock:
            return await self._commit_setup_draft_once(setup_id)

    async def _commit_setup_draft_once(self, setup_id: str) -> dict[str, Any]:
        revision = self.require_mail()
        draft = self.state.get_setup_draft(setup_id)
        if draft["status"] == "committed":
            result = deepcopy(draft.get("result") or {})
            connection_id = str(result.get("connection_id") or "")
            return {
                "outcome": "already_committed",
                "setup": draft,
                "connection": (
                    self.state.get_connection(connection_id) if connection_id else None
                ),
            }
        if draft["status"] == "configuration_outcome_unknown":
            raise IntegrationError(
                "The previous configuration write outcome is unknown.",
                code="configuration_outcome_unknown",
            )

        validation = await self.validate_setup_draft(setup_id)
        self.require_mail(revision)
        draft = validation["setup"]
        if not validation["valid"]:
            raise IntegrationError(
                "The MCP server configuration is invalid.",
                code="integration_setup_invalid",
                detail={"errors": validation["errors"]},
            )
        adapter = self._adapter(draft["backend_id"])
        try:
            committed = await adapter.commit_setup(draft)
            self.require_mail(revision)
        except IntegrationError as exc:
            if exc.code == "configuration_outcome_unknown":
                draft.update(
                    status="configuration_outcome_unknown",
                    errors=[{"field": "configuration", "code": exc.code, "message": str(exc)}],
                )
                self.state.save_setup_draft(draft)
            raise

        raw_item = deepcopy(committed["item"])
        catalog_id = _catalog_id(
            adapter.backend_id,
            str(raw_item["source_kind"]),
            str(raw_item["native_id"]),
        )
        connection = (
            self.state.get_connection(draft["connection_id"])
            if draft.get("connection_id")
            else None
        )
        normalized = self._normalize_runtime_item(adapter, raw_item, connection, [])
        normalized["catalog_id"] = catalog_id
        self._catalog[catalog_id] = normalized
        self._missing_catalog_items.discard(catalog_id)
        status = str(normalized.get("connection_status") or "unknown")
        if status == "available":
            status = "ready"
        auth_mode = str(draft["configuration"].get("auth_mode") or "oauth")
        needs_oauth = auth_mode == "oauth" and normalized.get("auth_status") != "logged_in"
        if needs_oauth:
            status = "authentication_required"
        connection_id = (
            connection["connection_id"]
            if connection
            else _stable_id(
                "connection",
                adapter.backend_id,
                str(normalized["source_kind"]),
                str(normalized["native_id"]),
            )
        )
        connection = self.state.upsert_connection(
            {
                "connection_id": connection_id,
                "catalog_id": catalog_id,
                "backend_id": adapter.backend_id,
                "provider_id": adapter.provider_id,
                "source_kind": normalized["source_kind"],
                "native_id": normalized["native_id"],
                "native_connection_id": normalized["native_id"],
                "display_name": draft["display_name"] or draft["native_id"],
                "status": status,
                "auth_status": normalized.get("auth_status") or "unknown",
                "health_status": normalized.get("health_status") or "unknown",
                "enabled": normalized.get("enabled", True),
                "metadata": {
                    **deepcopy((connection or {}).get("metadata") or {}),
                    "catalog_snapshot": _safe_catalog_snapshot(normalized),
                    "configuration_origin": "platform_user_config",
                    "configuration_digest": committed["configuration_digest"],
                    "setup_mode": HTTP_MCP_SETUP_MODE,
                },
                "created_at": (connection or {}).get("created_at"),
            }
        )
        outcome = "ready" if status == "ready" else status
        authentication_warning: dict[str, str] | None = None
        auth_result: dict[str, Any] = {}
        if needs_oauth:
            try:
                auth_result = await adapter.begin_authentication(connection)
                self.require_mail(revision)
            except Exception as exc:
                authentication_warning = _public_error(exc)
            else:
                connection.update(
                    status=auth_result.get("status") or "authentication_required",
                    auth_status=auth_result.get("auth_status") or "not_logged_in",
                )
                connection = self.state.upsert_connection(connection)
                outcome = str(auth_result.get("outcome") or outcome)
                self.state.audit(
                    "connection_authentication_started",
                    connection_id,
                    {"backend_id": adapter.backend_id, "native_id": draft["native_id"]},
                )
        self.state.audit(
            "connection_started",
            connection_id,
            {"outcome": outcome, "status": connection["status"]},
        )
        stored_result = {
            "connection_id": connection["connection_id"],
            "outcome": outcome,
            "status": connection["status"],
            "configuration_digest": committed["configuration_digest"],
        }
        draft.update(status="committed", errors=[], result=stored_result)
        saved_setup = self.state.save_setup_draft(draft)
        self.state.audit(
            "integration_setup_committed",
            setup_id,
            {
                "backend_id": adapter.backend_id,
                "native_id": draft["native_id"],
                "auth_mode": draft["configuration"].get("auth_mode"),
                "configuration_digest": committed["configuration_digest"],
                "status": connection["status"],
            },
        )
        return {
            **auth_result,
            "outcome": outcome,
            "setup": saved_setup,
            "connection": connection,
            "reload_warning": committed.get("reload_warning"),
            "authentication_warning": authentication_warning,
        }

    async def authenticate_connection(self, connection_id: str) -> dict[str, Any]:
        revision = self.require_mail()
        connection = self.state.get_connection(connection_id)
        if connection["backend_id"] == self.mail.backend_id:
            raise IntegrationError("Use platform mail settings.", code="mail_managed_account")
        adapter = self._adapter(connection["backend_id"])
        result = await adapter.begin_authentication(connection)
        self.require_mail(revision)
        connection.update(
            status=result.get("status") or "authentication_required",
            auth_status=result.get("auth_status") or connection["auth_status"],
        )
        saved = self.state.upsert_connection(connection)
        self.state.audit(
            "connection_authentication_started",
            connection_id,
            {"backend_id": connection["backend_id"], "native_id": connection["native_id"]},
        )
        return {**result, "connection": saved}

    @staticmethod
    def _assert_setup_supported(adapter: RuntimeIntegrationAdapter) -> None:
        description = adapter.describe_capabilities()
        if not description.get("features", {}).get("configuration"):
            raise IntegrationError(
                "This Runtime Integration adapter cannot configure MCP servers.",
                code="runtime_integration_configuration_unavailable",
                detail={"provider_id": adapter.provider_id, "blockers": description.get("blockers") or []},
            )

    def _supports_binding(self, connection: dict) -> bool:
        if connection["backend_id"] == self.mail.backend_id:
            return self.mail.enabled
        adapter = self.adapters.get(connection["backend_id"])
        return bool(adapter and adapter.provider_id == connection["provider_id"]
                    and connection["source_kind"] == "mcp_server"
                    and adapter.describe_capabilities().get("features", {}).get("directToolCall"))

    def _current_tools(self, connection: dict) -> list[dict]:
        if connection["catalog_id"] in self._missing_catalog_items:
            return []
        cached = self._catalog.get(connection["catalog_id"])
        snapshot = (connection.get("metadata") or {}).get("catalog_snapshot") or {}
        return (cached or snapshot).get("tools") or []

    def _compatible_binding(self, connection: dict, binding: dict) -> bool:
        if connection["backend_id"] == self.mail.backend_id:
            return self.mail.compatible(connection, binding)
        contract = binding["snapshot"].get("contract") or {}
        operation = binding["operation"]
        send = operation == "send"
        match = match_mail_tool(connection["native_id"], contract, custom=_custom_mail(connection))
        if not (match and match[0] == operation and not contract.get("display_only")
                and binding["native_server"] == connection["native_id"]
                and binding["native_tool"] == contract.get("native_tool")
                and binding["schema_hash"] == _tool_schema_hash(contract) == _tool_schema_hash(binding)
                and binding["side_effect"] == send and binding["read_only"] != send
                and binding["approval_policy"] == ("always" if send else "none")
                and binding["snapshot"].get("provider_id") == connection["provider_id"]
                and binding["snapshot"].get("backend_id") == connection["backend_id"]):
            return False
        tools = self._current_tools(connection)
        return any(
            t.get("native_tool") == binding["native_tool"] and not t.get("display_only")
            and t.get("schema_hash", _tool_schema_hash(t)) == binding["schema_hash"]
            and match_mail_tool(connection["native_id"], {**contract, **t}, custom=_custom_mail(connection)) == match
            for t in tools
        )

    def mail_connections(self, include_bindings: bool = False) -> list[dict]:
        """Batch projection from saved data. This path never discovers or starts a Runtime."""
        by_connection: dict[str, list[dict]] = {}
        for binding in self.state.list_bindings():
            if binding["capability"] == MAIL_CAPABILITY:
                by_connection.setdefault(binding["connection_id"], []).append(binding)
        items = []
        for connection in self.state.list_connections():
            bindings = by_connection.get(connection["connection_id"], [])
            if connection["backend_id"] == self.mail.backend_id:
                if connection["status"] != "disconnected":
                    items.append(self.mail.summary(connection, bindings))
                continue
            native_id = connection["native_id"]
            if not (bindings or _custom_mail(connection) or known_mail_service(native_id)
                    or (connection["source_kind"] == "app" and known_mail_service(connection["display_name"]))
                    or any(t.get("mail_operation") for t in self._current_tools(connection))
                    or mail_candidates(native_id, self._current_tools(connection))):
                continue
            item = {k: v for k, v in connection.items() if k != "metadata"}
            item["origin"] = "runtime"
            item["runtime_provider_id"] = connection["provider_id"]
            item["available_operations"] = sorted({match[0] for tool in self._current_tools(connection)
                if (match := match_mail_tool(native_id, tool, custom=_custom_mail(connection))) and not tool.get("display_only")})
            item["custom_mail"] = _custom_mail(connection)
            item["runtime_managed_auth"] = _hosted_mail(connection)
            item["ready"] = _ready(connection) and connection["catalog_id"] not in self._missing_catalog_items
            item["callable"] = self._supports_binding(connection)
            summaries = []
            for binding in bindings:
                valid = self._compatible_binding(connection, binding) and item["callable"]
                summary = {"operation": binding["operation"], "enabled": binding["enabled"],
                           "requires_review": not valid}
                if valid and include_bindings:
                    summary.update(native_tool=binding["native_tool"], schema_hash=binding["schema_hash"])
                summaries.append(summary)
            item["bindings"] = summaries
            items.append(item)
        return items

    async def workflow_catalog(self, *, force_refresh: bool = False) -> dict[str, Any]:
        if not self.mail.status(initialize=True)["available"]:
            value = {"items": [], "bindings": []}
            return {**value, "digest": _digest(value)}
        connections = {
            item["connection_id"]: item for item in self.state.list_connections()
        }
        if force_refresh:
            catalog = await self.list_catalog(
                force_refresh=True, capability=MAIL_CAPABILITY
            )
        else:
            items = self._catalog.copy()
            for connection in connections.values():
                if connection["catalog_id"] in self._missing_catalog_items:
                    continue
                snapshot = connection.get("metadata", {}).get("catalog_snapshot") or {}
                item = items.get(connection["catalog_id"], snapshot)
                items[connection["catalog_id"]] = {
                    **item, "tools": item.get("tools", []), "catalog_id": connection["catalog_id"],
                    "source_kind": connection["source_kind"], "integration_backend_id": connection["backend_id"],
                    "runtime_provider_id": connection["provider_id"], "native_id": connection["native_id"],
                    "name": connection["display_name"], "connection": connection,
                    "connection_status": connection["status"], "auth_status": connection["auth_status"],
                }
            catalog = [projected for item in items.values() if (projected := _mail_projection(item))]
        catalog.extend(self.mail.catalog(c) for c in connections.values()
                       if c["backend_id"] == self.mail.backend_id and c["status"] != "disconnected" and self.mail.enabled)
        bindings: list[dict[str, Any]] = []
        for binding in self.state.list_bindings():
            connection = connections.get(binding["connection_id"])
            if binding["capability"] == MAIL_CAPABILITY and not (
                connection and self._supports_binding(connection) and self._compatible_binding(connection, binding)
                and _ready(connection) and (not force_refresh or connection["backend_id"] == self.mail.backend_id
                                            or connection["catalog_id"] in self._catalog)
            ):
                continue
            bindings.append(
                {
                    "binding_id": binding["binding_id"],
                    "capability": binding["capability"],
                    "operation": binding["operation"],
                    "integration_backend_id": (
                        connection.get("backend_id") if connection else None
                    ),
                    "runtime_provider_id": (connection["provider_id"] if connection and
                                            connection["backend_id"] != self.mail.backend_id else None),
                    "adapter_version": (connection.get("metadata", {}).get("adapter_version") if connection else None),
                    "connection_id": binding["connection_id"],
                    "connection_status": (
                        connection.get("status") if connection else "unavailable"
                    ),
                    "connection_enabled": bool(
                        connection and connection.get("enabled")
                    ),
                    "native_server": binding["native_server"],
                    "native_tool": binding["native_tool"],
                    "schema_hash": binding["schema_hash"],
                    "input_schema": deepcopy(binding["input_schema"]),
                    "output_schema": deepcopy(binding["output_schema"]),
                    "read_only": binding["read_only"],
                    "side_effect": binding["side_effect"],
                    "approval_policy": binding["approval_policy"],
                    "enabled": binding["enabled"],
                }
            )
        safe_items = [
            {
                "catalog_id": item["catalog_id"],
                "source_kind": item["source_kind"],
                "integration_backend_id": item["integration_backend_id"],
                "runtime_provider_id": item["runtime_provider_id"],
                "native_id": item["native_id"],
                "name": item["name"],
                "capabilities": deepcopy(item.get("capabilities") or []),
                "connection_id": (item.get("connection") or {}).get("connection_id"),
                "connection_status": item.get("connection_status"),
                "auth_status": item.get("auth_status"),
                "compatibility": deepcopy(item.get("compatibility") or {}),
            }
            for item in catalog
            if item.get("source_kind") != "local_plugin"
        ]
        value = {"items": safe_items, "bindings": bindings}
        value["digest"] = _digest(value)
        return value

    async def list_catalog(
        self,
        *,
        force_refresh: bool = False,
        provider_id: str | None = None,
        source_kind: str | None = None,
        status: str | None = None,
        capability: str | None = None,
    ) -> list[dict[str, Any]]:
        if capability == MAIL_CAPABILITY:
            revision = self.require_mail()
        items: list[dict[str, Any]] = []
        for plugin in (() if capability == MAIL_CAPABILITY else self.local_plugins.list()):
            catalog_id = f"local:{plugin['plugin_id']}"
            item = {
                "catalog_id": catalog_id,
                "source_kind": "local_plugin",
                "integration_backend_id": "platform-local",
                "runtime_provider_id": None,
                "native_id": plugin["plugin_id"],
                "name": (plugin.get("name") or {}).get("zh")
                or (plugin.get("name") or {}).get("en")
                or plugin["plugin_id"],
                "display": deepcopy(plugin.get("name") or {}),
                "description": deepcopy(plugin.get("description") or {}),
                "capabilities": deepcopy(plugin.get("capabilities") or []),
                "tools": [],
                "installed": True,
                "enabled": bool(plugin.get("enabled")),
                "connection_status": plugin.get("status") or "unknown",
                "auth_status": "runtime_managed",
                "health_status": "healthy" if (plugin.get("health") or {}).get("ok") else "unknown",
                "connection": None,
                "bindings": [],
                "compatibility": {"supported": True, "blockers": []},
                "metadata": {"local_plugin": plugin},
            }
            self._catalog[catalog_id] = item
            items.append(item)
        connections = {
            (item["backend_id"], item["source_kind"], item["native_id"]): item
            for item in self.state.list_connections()
        }
        bindings_by_connection: dict[str, list[dict[str, Any]]] = {}
        for binding in self.state.list_bindings():
            bindings_by_connection.setdefault(binding["connection_id"], []).append(
                binding
            )
        for adapter in self.adapters.values():
            if provider_id and adapter.provider_id != provider_id:
                continue
            mail_loader = getattr(adapter, "list_mail_catalog", None) if capability == MAIL_CAPABILITY else None
            apps_only = bool(mail_loader and source_kind == "app")
            try:
                if mail_loader:
                    native_items = await mail_loader(force_refresh=force_refresh, available_apps=apps_only)
                else:
                    native_items = await adapter.list_catalog(force_refresh=force_refresh)
                self._adapter_errors.pop(adapter.backend_id, None)
            except Exception as exc:
                if apps_only:
                    raise IntegrationError("Cannot load available mail apps.", code="mail_catalog_unavailable") from exc
                native_items = []
                # Adapter discovery failures are returned through capability status;
                # they never make local plugins disappear.
                self._adapter_errors[adapter.backend_id] = {
                    "code": str(getattr(exc, "code", "runtime_catalog_unavailable")),
                    "message": _public_error(exc)["message"],
                }
            # A directory search is not a refresh of connected servers. Likewise an
            # installed-only scan cannot invalidate previously found installation links.
            def in_scope(entry: dict) -> bool:
                if apps_only:
                    return entry["source_kind"] == "app" and not entry.get("installed", True)
                if mail_loader:
                    return entry["source_kind"] == "mcp_server" or (
                        entry.get("installed", True) and entry.get("status") != "installation_required"
                        and known_mail_service(entry.get("name") or entry.get("display_name") or entry["native_id"])
                    )
                return not _hosted_mail(entry)

            self._catalog = {key: value for key, value in self._catalog.items()
                             if value["integration_backend_id"] != adapter.backend_id or not in_scope(value)}
            self._missing_catalog_items.update(
                c["catalog_id"] for c in connections.values() if c["backend_id"] == adapter.backend_id and in_scope(c)
            )
            for raw in native_items:
                catalog_id = _catalog_id(adapter.backend_id, str(raw["source_kind"]), str(raw["native_id"]))
                connection = connections.get(
                    (adapter.backend_id, str(raw["source_kind"]), str(raw["native_id"]))
                )
                normalized = self._normalize_runtime_item(
                    adapter,
                    raw,
                    connection,
                    bindings_by_connection.get(
                        str((connection or {}).get("connection_id") or ""), []
                    ),
                )
                normalized["catalog_id"] = catalog_id
                self._catalog[catalog_id] = normalized
                self._missing_catalog_items.discard(catalog_id)
                items.append(normalized)
        if capability == MAIL_CAPABILITY:
            self.require_mail(revision)
            items = [projected for item in items if (projected := _mail_projection(item))]
        return [
            deepcopy(item)
            for item in items
            if (not provider_id or item.get("runtime_provider_id") == provider_id)
            and (not source_kind or item.get("source_kind") == source_kind)
            and (not status or item.get("connection_status") == status)
            and (not capability or _has_capability(item, capability))
        ]

    @staticmethod
    def _normalize_runtime_item(
        adapter: RuntimeIntegrationAdapter,
        raw: dict[str, Any],
        connection: dict[str, Any] | None,
        bindings: list[dict[str, Any]],
    ) -> dict[str, Any]:
        description = adapter.describe_capabilities()
        direct_call = bool(description.get("features", {}).get("directToolCall"))
        source_kind = str(raw["source_kind"])
        supported = direct_call if source_kind == "mcp_server" else True
        blockers = deepcopy(description.get("blockers") or [])
        if source_kind == "app":
            blockers.append("runtime_app_tools_display_only")
        return {
            "source_kind": source_kind,
            "integration_backend_id": adapter.backend_id,
            "runtime_provider_id": adapter.provider_id,
            "native_id": raw["native_id"],
            "name": raw.get("name") or raw["native_id"],
            "display": {
                "zh": raw.get("name") or raw["native_id"],
                "en": raw.get("name") or raw["native_id"],
            },
            "description": {
                "zh": raw.get("description") or "",
                "en": raw.get("description") or "",
            },
            "icon_url": raw.get("icon_url"),
            "install_url": raw.get("install_url"),
            "capabilities": deepcopy(raw.get("capabilities") or []),
            "tools": deepcopy(raw.get("tools") or []),
            "installed": bool(raw.get("installed", True)),
            "enabled": bool(
                connection["enabled"] if connection else raw.get("enabled", True)
            ),
            "connection_status": (
                connection["status"]
                if connection
                else _catalog_connection_status(raw)
            ),
            "auth_status": (
                connection["auth_status"]
                if connection
                else raw.get("auth_status", "unknown")
            ),
            "health_status": (
                connection["health_status"]
                if connection
                else raw.get("health_status", "unknown")
            ),
            "connection": deepcopy(connection),
            "bindings": deepcopy(bindings),
            "compatibility": {"supported": supported, "blockers": blockers},
            "metadata": deepcopy(raw.get("metadata") or {}),
        }

    async def connect(self, catalog_id: str) -> dict[str, Any]:
        if catalog_id not in self._catalog:
            self.require_mail()
            await self.list_catalog()
        item = self._catalog.get(catalog_id)
        if item is None or item.get("source_kind") == "local_plugin":
            raise IntegrationError("Plugin catalog item not found.", code="plugin_catalog_item_not_found")
        adapter = self._adapter(str(item["integration_backend_id"]))
        is_mail = bool(_mail_projection(item))
        revision = self.require_mail() if is_mail else None
        result = await adapter.begin_connection(item)
        if is_mail:
            self.require_mail(revision)
        connection_id = _stable_id(
            "connection", adapter.backend_id, str(item["source_kind"]), str(item["native_id"])
        )
        connection = self.state.upsert_connection(
            {
                "connection_id": connection_id,
                "catalog_id": catalog_id,
                "backend_id": adapter.backend_id,
                "provider_id": adapter.provider_id,
                "source_kind": item["source_kind"],
                "native_id": item["native_id"],
                "native_connection_id": result.get("native_connection_id") or item["native_id"],
                "display_name": item["name"],
                "status": result.get("status") or "unknown",
                "auth_status": result.get("auth_status") or "unknown",
                "health_status": result.get("health_status") or "unknown",
                "enabled": item.get("enabled", True),
                "metadata": {
                    "catalog_snapshot": _safe_catalog_snapshot(item),
                    "configuration_origin": (
                        (item.get("metadata") or {}).get("configuration_origin")
                        or "runtime_external"
                    ),
                    **(
                        {
                            "configuration_digest": (
                                item.get("metadata") or {}
                            ).get("configuration_digest")
                        }
                        if (item.get("metadata") or {}).get("configuration_digest")
                        else {}
                    ),
                },
            }
        )
        self.state.audit("connection_started", connection_id, {"outcome": result.get("outcome"), "status": connection["status"]})
        return {**result, "connection": connection}

    async def refresh_connection(self, connection_id: str) -> dict[str, Any]:
        revision = self.require_mail()
        connection = self.state.get_connection(connection_id)
        if connection["backend_id"] == self.mail.backend_id:
            raise IntegrationError("Use platform mail settings.", code="mail_managed_account")
        result = await self._adapter(connection["backend_id"]).refresh_status(connection)
        self.require_mail(revision)
        connection.update(
            status=result.get("status") or connection["status"],
            auth_status=result.get("auth_status") or connection["auth_status"],
            health_status=result.get("health_status") or connection["health_status"],
            metadata={**connection.get("metadata", {}), **(result.get("metadata") or {})},
        )
        saved = self.state.upsert_connection(connection)
        self._catalog.pop(connection["catalog_id"], None)
        if result.get("metadata", {}).get("catalog_snapshot"):
            self._missing_catalog_items.discard(connection["catalog_id"])
        self.state.audit("connection_refreshed", connection_id, {"status": saved["status"], "auth_status": saved["auth_status"]})
        return saved

    async def set_connection_enabled(
        self, connection_id: str, enabled: bool
    ) -> dict[str, Any]:
        connection = self.state.get_connection(connection_id)
        if connection["backend_id"] == self.mail.backend_id:
            raise IntegrationError("Use platform mail settings.", code="mail_managed_account")
        if any(item["connection_id"] == connection_id for item in self.mail_connections()):
            # A mixed MCP server may be shared with files and other SDK tools.
            # The switch belongs to this platform connection only.
            self.require_mail()
            saved = self.state.upsert_connection({**connection, "enabled": enabled})
            self.state.audit("connection_enabled_changed", connection_id, {"enabled": enabled})
            return saved
        result = await self._adapter(connection["backend_id"]).set_enabled(connection, enabled)
        connection.update(
            enabled=enabled,
            status=result.get("status") or ("ready" if enabled else "disabled"),
            auth_status=result.get("auth_status") or connection["auth_status"],
            health_status=result.get("health_status") or connection["health_status"],
            metadata={**connection["metadata"], **(result.get("metadata") or {})},
        )
        saved = self.state.upsert_connection(connection)
        self._catalog.pop(connection["catalog_id"], None)
        if result.get("metadata", {}).get("catalog_snapshot"):
            self._missing_catalog_items.discard(connection["catalog_id"])
        self.state.audit("connection_enabled_changed", connection_id, {"enabled": enabled})
        return saved

    async def bind_tool(
        self,
        connection_id: str,
        capability: str,
        operation: str,
        *,
        native_server: str,
        native_tool: str,
        enabled: bool = False,
        expected_schema_hash: str | None = None,
        argument_mapping: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        revision = self.require_mail()
        _validate_capability_operation(capability, operation)
        connection = self.state.get_connection(connection_id)
        if connection["backend_id"] == self.mail.backend_id:
            raise IntegrationError("Use platform mail settings.", code="mail_managed_account")
        if native_server != connection["native_id"]:
            raise IntegrationError(
                "The native server must match the fixed connection.",
                code="integration_binding_connection_mismatch",
            )
        adapter = self._adapter(connection["backend_id"])
        if not self._supports_binding(connection):
            raise IntegrationError("This connection is display-only.", code="integration_binding_unsupported")
        if enabled and not _ready(connection):
            raise IntegrationError("The integration connection is not ready.", code="connection_required")
        contract = await adapter.get_tool_contract(native_server, native_tool)
        self.require_mail(revision)
        match = match_mail_tool(native_server, contract, custom=_custom_mail(connection))
        if not match or match[0] != operation or contract.get("display_only") or contract.get("native_tool") != native_tool:
            raise IntegrationError("Tool is incompatible with this mail operation.", code="integration_tool_incompatible")
        schema_hash = _tool_schema_hash(contract)
        if expected_schema_hash and expected_schema_hash != schema_hash:
            raise IntegrationError(
                "The Runtime tool contract changed.",
                code="tool_contract_changed",
                detail={"expected": expected_schema_hash, "actual": schema_hash},
            )
        existing = next((item for item in self.state.list_bindings(connection_id)
                         if item["capability"] == capability and item["operation"] == operation), None)
        if existing and existing["native_tool"] == native_tool and argument_mapping is None:
            argument_mapping = existing["snapshot"].get("argument_mapping")
        if operation == "send" and argument_mapping:
            fields = {"to", "cc", "bcc", "subject", "body"}
            if set(argument_mapping) - fields - {"reply_to_message_id"}:
                raise IntegrationError("Send mapping must preserve the approved draft.", code="integration_tool_incompatible")
            for field in fields.union(argument_mapping):
                if not re.fullmatch(r"\{\{\s*draft\." + field + r"\s*\}\}", str(argument_mapping.get(field, ""))):
                    raise IntegrationError("Send mapping must preserve the approved draft.", code="integration_tool_incompatible")
        is_send = capability == MAIL_CAPABILITY and operation == "send"
        binding = self.state.save_binding(
            {
                "binding_id": _stable_id("binding", connection_id, capability, operation),
                "connection_id": connection_id,
                "capability": capability,
                "operation": operation,
                "native_server": native_server,
                "native_tool": native_tool,
                "input_schema": contract.get("input_schema") or {"type": "object"},
                "output_schema": contract.get("output_schema") or {},
                "schema_hash": schema_hash,
                "read_only": operation in READ_ONLY_MAIL_OPERATIONS,
                "side_effect": is_send,
                "approval_policy": "always" if is_send else "none",
                # Sending remains off until the user explicitly enables this exact binding.
                "enabled": bool(enabled),
                "snapshot": {
                    "contract": contract,
                    "backend_id": connection["backend_id"],
                    "provider_id": connection["provider_id"],
                    "argument_mapping": deepcopy(argument_mapping or {}),
                },
            }
        )
        self.state.audit("tool_binding_saved", binding["binding_id"], {"capability": capability, "operation": operation, "schema_hash": schema_hash, "enabled": binding["enabled"]})
        return binding

    async def invoke_binding(
        self,
        binding_id: str,
        arguments: dict[str, Any],
        *,
        approval_context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        revision = self.require_mail()
        binding, connection, adapter = await self._prepare_invocation(
            binding_id, arguments, approval_context=approval_context
        )
        if adapter is self.mail and not (approval_context or {}).get("workflow_run_id"):
            raise IntegrationError("A published workflow is required.", code="mail_workflow_required")
        # Only decide_mail_action owns the atomic approval/claim transition.
        if binding["side_effect"]:
            raise IntegrationError("Confirm the exact pending message.", code="integration_approval_required")
        self.require_mail(revision)
        if not _ready(self.state.get_connection(connection["connection_id"])):
            raise IntegrationError("The integration connection is not ready.", code="connection_required")
        result = await adapter.invoke_exact(
            connection, binding, arguments, approval_context
        )
        self.state.audit("integration_tool_invoked", binding_id, {"operation": binding["operation"], "argument_digest": _digest(arguments), "result_digest": _digest(result)})
        return result

    async def _prepare_invocation(
        self,
        binding_id: str,
        arguments: dict[str, Any],
        *,
        approval_context: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any], RuntimeIntegrationAdapter]:
        revision = self.require_mail()
        binding = self.state.get_binding(binding_id)
        connection = self.state.get_connection(binding["connection_id"])
        if not _ready(connection):
            raise IntegrationError("The integration connection is not ready.", code="connection_required")
        if not binding["enabled"]:
            raise IntegrationError("The integration tool binding is disabled.", code="permission_required")
        if binding["capability"] == MAIL_CAPABILITY and (
            not self._supports_binding(connection) or not self._compatible_binding(connection, binding)
        ):
            raise IntegrationError("Review this mail binding before use.", code="integration_binding_review_required")
        if binding["side_effect"] and not (approval_context or {}).get("verified"):
            raise IntegrationError("This integration action requires approval.", code="integration_approval_required")
        adapter = self.mail if connection["backend_id"] == self.mail.backend_id else self._adapter(connection["backend_id"])
        current = await adapter.get_tool_contract(binding["native_server"], binding["native_tool"])
        self.require_mail(revision)
        current_hash = _tool_schema_hash(current)
        if current_hash != binding["schema_hash"]:
            raise IntegrationError(
                "The Runtime tool contract changed after the workflow was published.",
                code="tool_contract_changed",
                detail={"expected": binding["schema_hash"], "actual": current_hash},
            )
        match = match_mail_tool(connection["native_id"], current, custom=_custom_mail(connection))
        if (adapter is not self.mail and (not match or match[0] != binding["operation"])) or current.get("display_only") or current.get("native_tool") != binding["native_tool"]:
            raise IntegrationError("Review this mail binding before use.", code="integration_binding_review_required")
        # Permission may have been revoked while awaiting native tool discovery.
        latest = self.state.get_binding(binding_id)
        account = self.state.get_connection(connection["connection_id"])
        if not _ready(account) or not latest["enabled"] or _binding_identity(latest) != _binding_identity(binding):
            raise IntegrationError("The connection or binding changed.", code="integration_binding_review_required")
        errors = sorted(Draft202012Validator(binding["input_schema"]).iter_errors(arguments), key=lambda item: list(item.path))
        if errors:
            raise IntegrationError(
                "Integration arguments do not match the bound tool contract.",
                code="integration_arguments_invalid",
                detail={"paths": ["/" + "/".join(str(part) for part in error.path) for error in errors[:10]]},
            )
        return binding, connection, adapter

    def create_mail_draft(
        self,
        run_id: str,
        draft: dict[str, Any],
        *,
        connection_id: str | None = None,
        binding_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        self.require_mail()
        normalized = _validate_mail_draft(draft)
        digest = _digest(normalized)
        key = idempotency_key or _stable_id("mail", run_id, digest, binding_id or "draft")
        existing = self.state.find_action_by_idempotency(key)
        if existing is not None:
            if existing["draft_digest"] != digest:
                raise IntegrationError("The idempotency key was reused with another draft.", code="integration_idempotency_conflict")
            return existing
        binding = self.state.get_binding(binding_id) if binding_id else None
        if binding and (binding["capability"] != MAIL_CAPABILITY or binding["operation"] != "send"
                        or (connection_id and connection_id != binding["connection_id"])):
            raise IntegrationError("A matching send binding is required.", code="integration_send_binding_required")
        action = self.state.save_action(
            {
                "result": {"binding_digest": _binding_identity(binding)} if binding else None,
                "action_id": f"integration_action_{uuid.uuid4().hex[:16]}",
                "run_id": run_id,
                "action_type": "mail.send" if binding_id else "mail.draft",
                "status": "pending_approval" if binding_id else "draft",
                "connection_id": connection_id,
                "binding_id": binding_id,
                "draft": normalized,
                "draft_digest": digest,
                "idempotency_key": key,
            }
        )
        self.state.audit("mail_draft_created", action["action_id"], {"run_id": run_id, "draft_digest": digest, "recipient_count": len(normalized["to"]) + len(normalized["cc"]) + len(normalized["bcc"])})
        return action

    async def decide_mail_action(
        self,
        action_id: str,
        *,
        decision: str,
        expected_draft_digest: str,
        actor: str,
    ) -> dict[str, Any]:
        action = self.state.get_action(action_id)
        if action["draft_digest"] != expected_draft_digest or _draft_digest(action) != action["draft_digest"]:
            raise IntegrationError("The mail draft changed after review.", code="integration_draft_tampered")
        if action["status"] in {"sent", "rejected", "accepted", "partial", "failed"}:
            return action
        if decision == "reject":
            saved = self.state.reject_mail_send(
                action_id, expected_draft_digest, actor
            )
            self.state.audit("mail_send_rejected", action_id, {"actor": actor})
            return saved
        revision = self.require_mail()
        if decision != "approve":
            raise IntegrationError("Mail decision must be approve or reject.", code="integration_decision_invalid")
        if action["action_type"] != "mail.send" or not action.get("binding_id"):
            raise IntegrationError("This draft has no send action.", code="integration_send_binding_required")
        binding = self.state.get_binding(str(action["binding_id"]))
        target = (action.get("result") or {}).get("binding_digest")
        if binding["operation"] != "send" or (target and _binding_identity(binding) != target):
            raise IntegrationError("The send binding has changed.", code="integration_binding_review_required")
        canonical_arguments = _mail_send_arguments(action["draft"])
        mapping = (binding.get("snapshot") or {}).get("argument_mapping") or {}
        arguments = (
            _render_binding_mapping(mapping, {"draft": canonical_arguments})
            if mapping
            else canonical_arguments
        )
        # A native mapping must not redirect recipients or replace the approved text.
        if arguments != canonical_arguments:
            raise IntegrationError("The mail arguments differ from the approved draft.", code="integration_draft_tampered")
        approval_context = {
            "verified": True,
            "draft_digest": action["draft_digest"],
            "action_id": action_id,
            "workflow_run_id": action["run_id"],
            "idempotency_key": action["idempotency_key"],
        }
        prepared_binding, connection, adapter = await self._prepare_invocation(
            action["binding_id"],
            arguments,
            approval_context=approval_context,
        )
        if _binding_identity(prepared_binding) != _binding_identity(binding):
            raise IntegrationError("The send binding has changed.", code="integration_binding_review_required")
        self.require_mail(revision)
        try:
            action = self.state.claim_mail_send(action_id, expected_draft_digest, actor, revision=revision)
        except sqlite3.Error:
            raise IntegrationError("Mail delivery log unavailable.", code="mail_delivery_log_unavailable") from None
        if action["status"] in {"sent", "rejected", "accepted", "partial", "failed"}:
            return action
        submitted = False
        try:
            self.require_mail(revision)
            latest = self.state.get_binding(action["binding_id"])
            if not latest["enabled"] or _binding_identity(latest) != _binding_identity(prepared_binding):
                raise IntegrationError("Review send permissions.", code="permission_required")
            if not _ready(self.state.get_connection(connection["connection_id"])):
                raise IntegrationError("The integration connection is not ready.", code="connection_required")
            submitted = True
            result = await adapter.invoke_exact(
                connection,
                prepared_binding,
                arguments,
                approval_context,
            )
            self.state.audit(
                "integration_tool_invoked",
                action["binding_id"],
                {
                    "operation": prepared_binding["operation"],
                    "argument_digest": _digest(arguments),
                    "result_digest": _digest(result),
                },
            )
        except Exception as exc:
            action.update(
                status="failed" if not submitted or (adapter is self.mail and isinstance(exc, IntegrationError)) else "send_outcome_unknown",
                result={
                    "error_code": str(getattr(exc, "code", "integration_send_failed")),
                    "error_type": type(exc).__name__,
                },
            )
            self.state.save_action(action)
            self.state.audit(
                "mail_send_failed" if action["status"] == "failed" else "mail_send_outcome_unknown",
                action_id,
                {
                    "actor": actor,
                    "draft_digest": action["draft_digest"],
                    "error_code": str(
                        getattr(exc, "code", "integration_send_failed")
                    ),
                },
            )
            if adapter is self.mail and not isinstance(exc, IntegrationError):
                raise IntegrationError("Delivery status unknown. Check the provider before taking action.",
                                       code="integration_send_outcome_unknown") from None
            raise
        action.update(status=result["delivery"] if adapter is self.mail else "sent", result=result)
        saved = self.state.save_action(action)
        self.state.audit("mail_send_completed", action_id, {"actor": actor, "draft_digest": action["draft_digest"], "native_message_id": _native_message_id(result)})
        return saved

    async def close(self) -> None:
        await self.mail.close()
        for adapter in self.adapters.values():
            await adapter.close()

    def _adapter(self, backend_id: str) -> RuntimeIntegrationAdapter:
        adapter = self.adapters.get(backend_id)
        if adapter is None:
            raise IntegrationError("Integration backend is unavailable.", code="runtime_adapter_unavailable")
        return adapter


def build_integration_adapters(
    repository_root: Path, sdk_manager: Any
) -> list[RuntimeIntegrationAdapter]:
    adapters: list[RuntimeIntegrationAdapter] = []
    # Adapter construction consumes static IDs/contracts only. A status list
    # also checks every installed Provider's qualification and must not delay
    # application startup or unrelated Codex integrations. Execution readiness
    # and authorization remain in their existing per-call services.
    definitions = getattr(sdk_manager, 'definitions', None)
    if definitions is None:
        runtimes = sdk_manager.list()
    else:
        runtimes = ({'provider_id': definition.provider_id,
            'integration_runtime': definition.integration_runtime} for definition in definitions)
    for runtime in runtimes:
        provider_id = str(runtime.get("provider_id") or "")
        integration = deepcopy(runtime.get("integration_runtime") or {})
        backend_id = integration.get("adapter_id")
        if provider_id == "codex" and backend_id == "codex-app-server":
            adapters.append(CodexAppServerIntegrationAdapter(repository_root, integration))
        elif provider_id == "workbuddy":
            adapters.append(WorkBuddyIntegrationAdapter(provider_id, backend_id, integration))
        else:
            adapters.append(UnavailableIntegrationAdapter(provider_id, backend_id, integration))
    return adapters


def _setup_error(field: str, code: str, message: str) -> dict[str, str]:
    return {"field": field, "code": code, "message": message}


def _ensure_setup_payload_storage_safe(configuration: Any) -> None:
    if not isinstance(configuration, dict):
        raise IntegrationError(
            "MCP configuration must be an object.",
            code="integration_setup_invalid",
        )
    unexpected = sorted(set(configuration) - HTTP_MCP_CONFIGURATION_KEYS)
    if unexpected:
        raise IntegrationError(
            "The setup contains unsupported or sensitive fields.",
            code="integration_setup_forbidden_field",
            detail={"fields": unexpected},
        )
    lowered = {str(key).lower() for key in configuration}
    if lowered & {
        "password",
        "token",
        "access_token",
        "refresh_token",
        "cookie",
        "secret",
        "http_headers",
        "headers",
    }:
        raise IntegrationError(
            "Secrets and static authentication headers are not accepted.",
            code="integration_setup_forbidden_field",
        )
    raw_url = configuration.get("url")
    if isinstance(raw_url, str) and raw_url:
        parsed = urlsplit(raw_url)
        if parsed.username or parsed.password:
            raise IntegrationError(
                "Credentials must not be embedded in the MCP URL.",
                code="integration_setup_url_credentials_forbidden",
            )
        sensitive_query_keys = {
            "access_token",
            "api_key",
            "apikey",
            "auth",
            "authorization",
            "cookie",
            "password",
            "refresh_token",
            "secret",
            "token",
        }
        if any(
            key.strip().lower() in sensitive_query_keys
            or key.strip().lower().endswith(("_token", "_secret", "_password"))
            for key, _value in parse_qsl(parsed.query, keep_blank_values=True)
        ):
            raise IntegrationError(
                "Secrets must not be embedded in MCP URL query parameters.",
                code="integration_setup_url_secret_forbidden",
            )


def _validate_http_mcp_setup(
    draft: dict[str, Any],
) -> tuple[list[dict[str, str]], dict[str, Any]]:
    errors: list[dict[str, str]] = []
    native_id = str(draft.get("native_id") or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", native_id):
        errors.append(
            _setup_error(
                "native_id",
                "runtime_configuration_id_invalid",
                "Use 1-64 letters, numbers, dots, underscores, or hyphens.",
            )
        )
    display_name = str(draft.get("display_name") or "").strip()
    if not display_name or len(display_name) > 120:
        errors.append(
            _setup_error(
                "display_name",
                "integration_setup_display_name_invalid",
                "Display name is required and must be at most 120 characters.",
            )
        )
    if str(draft.get("mode") or "") != HTTP_MCP_SETUP_MODE:
        errors.append(
            _setup_error(
                "mode",
                "integration_setup_mode_unsupported",
                "Only Streamable HTTP MCP is supported.",
            )
        )

    configuration = deepcopy(draft.get("configuration") or {})
    try:
        _ensure_setup_payload_storage_safe(configuration)
    except IntegrationError as exc:
        errors.append(
            _setup_error("configuration", exc.code, str(exc))
        )
    normalized: dict[str, Any] = {
        "url": str(configuration.get("url") or "").strip(),
        "auth_mode": str(configuration.get("auth_mode") or "oauth").strip().lower(),
        "bearer_token_env_var": str(
            configuration.get("bearer_token_env_var") or ""
        ).strip(),
        "startup_timeout_sec": configuration.get("startup_timeout_sec"),
        "tool_timeout_sec": configuration.get("tool_timeout_sec"),
        "enabled_tools": deepcopy(configuration.get("enabled_tools") or []),
    }
    parsed = urlsplit(normalized["url"])
    hostname = str(parsed.hostname or "").lower()
    if not parsed.scheme or not hostname:
        errors.append(
            _setup_error(
                "configuration.url",
                "integration_setup_url_invalid",
                "Enter a complete MCP server URL.",
            )
        )
    elif parsed.scheme not in {"https", "http"}:
        errors.append(
            _setup_error(
                "configuration.url",
                "integration_setup_url_scheme_invalid",
                "Only HTTPS URLs are allowed, except HTTP on localhost.",
            )
        )
    elif parsed.scheme == "http" and hostname not in {"localhost", "127.0.0.1"}:
        errors.append(
            _setup_error(
                "configuration.url",
                "integration_setup_https_required",
                "Remote MCP servers must use HTTPS.",
            )
        )
    if parsed.fragment:
        errors.append(
            _setup_error(
                "configuration.url",
                "integration_setup_url_fragment_forbidden",
                "MCP URLs must not include a fragment.",
            )
        )
    if parsed.username or parsed.password:
        errors.append(
            _setup_error(
                "configuration.url",
                "integration_setup_url_credentials_forbidden",
                "Credentials must not be embedded in the MCP URL.",
            )
        )
    if normalized["auth_mode"] not in HTTP_MCP_AUTH_MODES:
        errors.append(
            _setup_error(
                "configuration.auth_mode",
                "integration_setup_auth_mode_invalid",
                "Authentication must be OAuth, bearer environment variable, or none.",
            )
        )
    if normalized["auth_mode"] == "bearer_env":
        if not re.fullmatch(
            r"[A-Za-z_][A-Za-z0-9_]{0,127}",
            normalized["bearer_token_env_var"],
        ):
            errors.append(
                _setup_error(
                    "configuration.bearer_token_env_var",
                    "integration_setup_environment_variable_invalid",
                    "Enter a valid environment variable name; do not enter the token value.",
                )
            )
    else:
        normalized["bearer_token_env_var"] = ""

    for field, minimum, maximum in (
        ("startup_timeout_sec", 1, 600),
        ("tool_timeout_sec", 1, 3600),
    ):
        value = normalized[field]
        if value in (None, ""):
            normalized[field] = None
            continue
        if isinstance(value, bool):
            valid_number = False
        else:
            try:
                value = int(value)
                valid_number = minimum <= value <= maximum
            except (TypeError, ValueError):
                valid_number = False
        if not valid_number:
            errors.append(
                _setup_error(
                    f"configuration.{field}",
                    "integration_setup_timeout_invalid",
                    f"Enter a whole number from {minimum} to {maximum}.",
                )
            )
        else:
            normalized[field] = value

    tools = normalized["enabled_tools"]
    if not isinstance(tools, list) or len(tools) > 100 or any(
        not isinstance(tool, str)
        or not tool.strip()
        or len(tool.strip()) > 128
        for tool in (tools if isinstance(tools, list) else [])
    ):
        errors.append(
            _setup_error(
                "configuration.enabled_tools",
                "integration_setup_tools_invalid",
                "Provide at most 100 non-empty tool names.",
            )
        )
        normalized["enabled_tools"] = []
    else:
        normalized["enabled_tools"] = sorted(
            {str(tool).strip() for tool in tools}
        )
    return errors, normalized


def _public_error(exc: Exception) -> dict[str, str]:
    message = re.sub(r"<[^>]+>", " ", str(exc))

    def redact_url(match: re.Match[str]) -> str:
        try:
            parsed = urlsplit(match.group(0))
            return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))
        except ValueError:
            return "[url]"

    message = re.sub(r"https?://[^\s\"'<>]+", redact_url, message)
    message = re.sub(r"\s+", " ", message).strip()
    return {
        "code": str(getattr(exc, "code", "runtime_integration_error")),
        "message": message[:500],
    }


def _adapter_description(
    provider_id: str, backend_id: str, capabilities: dict[str, Any]
) -> dict[str, Any]:
    features = capabilities.get("features") or {}
    aliases = {
        "catalog": "catalog",
        "configuredDiscovery": "configured_discovery",
        "status": "status",
        "authentication": "authentication",
        "configuration": "configuration",
        "directToolCall": "direct_tool_call",
    }
    return {
        "runtime_provider_id": provider_id,
        "integration_backend_id": backend_id,
        "resource_kinds": deepcopy(capabilities.get("resource_kinds") or []),
        "features": {
            name: bool(features.get(name, features.get(aliases[name])))
            for name in INTEGRATION_FEATURES
        },
        "credential_owner": capabilities.get("credential_owner") or "runtime",
        "readiness": capabilities.get("readiness") or "unavailable",
        "blockers": deepcopy(capabilities.get("blockers") or []),
    }


def _normalize_native_tools(raw_tools: Any) -> list[dict[str, Any]]:
    tools: list[dict[str, Any]] = []
    if isinstance(raw_tools, dict):
        iterable = [
            {"name": name, **value}
            if isinstance(value, dict)
            else {"name": name}
            for name, value in raw_tools.items()
        ]
    elif isinstance(raw_tools, list):
        iterable = raw_tools
    else:
        iterable = []
    for raw in iterable:
        if not isinstance(raw, dict):
            continue
        name = str(raw.get("name") or raw.get("id") or "")
        if not name:
            continue
        contract = {
            "native_tool": name,
            "title": str(raw.get("title") or raw.get("displayName") or name),
            "description": str(raw.get("description") or ""),
            "input_schema": deepcopy(raw.get("inputSchema") or raw.get("input_schema") or {"type": "object"}),
            "output_schema": deepcopy(raw.get("outputSchema") or raw.get("output_schema") or {}),
        }
        annotations = raw.get("annotations") or {}
        if isinstance(annotations, dict):
            if isinstance(annotations.get("readOnlyHint"), bool):
                contract["read_only"] = annotations["readOnlyHint"]
            if annotations.get("destructiveHint") is True:
                contract["destructive"] = True
        contract["schema_hash"] = _tool_schema_hash(contract)
        tools.append(contract)
    return tools


def _infer_capabilities(native_id: str, tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return mail_capabilities(native_id, mail_candidates(native_id, tools))


def _hosted_mail(item: dict) -> bool:
    return item.get("source_kind") == "mcp_server" and str(item.get("native_id", "")).startswith("codex_apps:")


def _mail_services(apps: list[dict], servers: list[dict]) -> list[dict]:
    """Group verified hosted tools by connector and account, keeping real MCP servers intact."""
    installed = {app["native_id"]: app for app in apps}
    connected = set()
    services = []
    for server in servers:
        if server["native_id"] != "codex_apps":
            services.append(server)
            continue
        if (not server.get("enabled") or server.get("health_status") in {"failed", "unavailable"}
                or server.get("auth_status") != "logged_in"):
            continue
        snapshot = server["metadata"]["native_snapshot"]
        raw_tools = snapshot.get("tools") or {}
        if isinstance(raw_tools, list):
            raw_tools = {tool.get("name"): tool for tool in raw_tools if isinstance(tool, dict)}
        if not isinstance(raw_tools, dict):
            continue
        groups = {}
        for tool in server["tools"]:
            raw = raw_tools.get(tool["native_tool"]) or {}
            if not isinstance(raw, dict) or not (raw.get("inputSchema") or raw.get("input_schema")):
                continue
            meta = raw.get("_meta") or {}
            if not isinstance(meta, dict):
                continue
            app_id, link = meta.get("connector_id"), meta.get("link_id")
            app = installed.get(app_id) if isinstance(app_id, str) else None
            if not app or not app["enabled"] or not app["callable"] or not isinstance(link, str) or not link:
                continue
            provider = mail_provider(app["name"])
            if not provider or mail_provider(str(meta.get("connector_name") or "")) != provider:
                continue
            # Never expose the link ID or change an existing binding to a different account.
            native_id = f"codex_apps:{provider}:" + _stable_id("mail", app_id, link)
            if not match_mail_tool(native_id, tool):
                continue
            group = groups.setdefault(native_id, {
                "source_kind": "mcp_server", "native_id": native_id, "name": app["name"],
                "installed": True, "enabled": True, "auth_status": server["auth_status"],
                "health_status": server["health_status"], "tools": [],
            })
            group["tools"].append(tool)
            connected.add(app_id)
        for group in groups.values():
            group["capabilities"] = _infer_capabilities(group["native_id"], group["tools"])
            services.append(group)
    return [app for app in apps if app["native_id"] not in connected] + services


def _custom_mail(connection: dict) -> bool:
    return (connection.get("metadata") or {}).get("setup_mode") == HTTP_MCP_SETUP_MODE


def _ready(connection: dict) -> bool:
    return (connection["enabled"] and connection["status"] == "ready"
            and connection["auth_status"] not in {"not_logged_in", "required", "expired", "reauthentication_required"}
            and connection["health_status"] not in {"failed", "unavailable", "unhealthy"})


def _mail_projection(item: dict) -> dict | None:
    if item["source_kind"] == "local_plugin":
        return None
    connection = item.get("connection") or {}
    custom = _custom_mail(connection)
    candidates = mail_candidates(item["native_id"], item["tools"], custom=custom)
    # Saved summaries contain previously verified operation names, never the full input schema.
    candidates.extend(t for t in item["tools"] if isinstance(t, dict) and "input_schema" not in t
                      and t.get("mail_operation") in {"search", "read", "send"} and t not in candidates)
    capabilities = mail_capabilities(item["native_id"], candidates)
    if not capabilities and item["source_kind"] == "app" and known_mail_service(str(item.get("name") or "")):
        capabilities = [{"capability": MAIL_CAPABILITY, "operations": []}]
    if not capabilities and not custom:
        return None
    # Never return raw native metadata, sibling tools or previous directory snapshots.
    result = {key: value for key, value in item.items()
              if key not in {"metadata", "connection", "bindings", "tools", "install_url", "icon_url", "description"}}
    result["capabilities"] = capabilities or [{"capability": MAIL_CAPABILITY, "operations": []}]
    if item["source_kind"] == "app":
        result["installable"] = bool(item.get("install_url"))
    result["tools"] = [
        {key: tool[key] for key in ("native_tool", "title", "schema_hash", "mail_operation", "manual_selection", "display_only")
         if key in tool} for tool in candidates
    ]
    result["connection"] = ({"connection_id": connection["connection_id"]} if connection else None)
    return result


def _binding_identity(binding: dict) -> str:
    return _digest([binding["connection_id"], binding["native_server"], binding["native_tool"],
                    binding["schema_hash"], (binding.get("snapshot") or {}).get("argument_mapping") or {}])


def _normalize_auth_status(raw: dict[str, Any]) -> str:
    value = raw.get("authStatus") or raw.get("auth_status") or raw.get("auth")
    if isinstance(value, dict):
        value = value.get("status") or value.get("state")
    normalized = str(value or "unknown").strip().lower().replace("-", "_")
    aliases = {
        "loggedin": "logged_in",
        "notloggedin": "not_logged_in",
        "authenticated": "logged_in",
        "unauthenticated": "not_logged_in",
        "oauth": "logged_in",
        "bearertoken": "logged_in",
    }
    return aliases.get(normalized.replace("_", ""), normalized)


def _normalize_health_status(raw: dict[str, Any]) -> str:
    value = raw.get("healthStatus") or raw.get("health_status") or raw.get("status")
    if isinstance(value, dict):
        value = value.get("status") or value.get("state")
    normalized = str(value or "unknown").strip().lower().replace("-", "_")
    if normalized in {"ok", "ready", "connected", "healthy"}:
        return "healthy"
    if normalized in {"error", "failed", "unhealthy"}:
        return "failed"
    return normalized


def _catalog_connection_status(raw: dict[str, Any]) -> str:
    if raw.get("connection_status"):
        return str(raw["connection_status"])
    if not raw.get("installed", True):
        return "installation_required"
    if not raw.get("enabled", True):
        return "disabled"
    if raw.get("auth_status") in {"not_logged_in", "expired", "reauthentication_required"}:
        return "authentication_required"
    if raw.get("health_status") in {"failed", "unavailable"}:
        return "unhealthy"
    return "available"


def _validate_capability_operation(capability: str, operation: str) -> None:
    if capability != MAIL_CAPABILITY or operation not in MAIL_OPERATIONS - {"draft"}:
        raise IntegrationError("Unsupported normalized integration operation.", code="integration_operation_unsupported")


def _tool_schema_hash(contract: dict[str, Any]) -> str:
    return _digest(
        {
            "input_schema": contract.get("input_schema") or {"type": "object"},
            "output_schema": contract.get("output_schema") or {},
        }
    )


def _validate_mail_draft(draft: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(draft, dict):
        raise IntegrationError("Mail draft must be an object.", code="mail_draft_invalid")
    result = {
        "to": _email_list(draft.get("to"), required=True),
        "cc": _email_list(draft.get("cc") or []),
        "bcc": _email_list(draft.get("bcc") or []),
        "subject": str(draft.get("subject") or "").strip(),
        "body_text": str(draft.get("body_text") or draft.get("bodyText") or ""),
        "reply_to_message_id": str(draft.get("reply_to_message_id") or draft.get("replyToMessageId") or "") or None,
    }
    if not result["subject"] or len(result["subject"]) > 998 or any(
        re.search(r"[\x00-\x1f\x7f]", v or "") for v in (result["subject"], result["reply_to_message_id"])
    ):
        raise IntegrationError("Mail subject is required and must be at most 998 characters.", code="mail_draft_invalid")
    if not result["body_text"] or len(result["body_text"]) > 1_000_000:
        raise IntegrationError("Mail body is required and is too large.", code="mail_draft_invalid")
    return result


def _email_list(value: Any, *, required: bool = False) -> list[str]:
    if not isinstance(value, list):
        raise IntegrationError("Mail recipients must be an array.", code="mail_draft_invalid")
    emails: list[str] = []
    for item in value:
        email = str(item or "").strip().lower()
        if not re.fullmatch(r'[^\s@<>:;,"\x00-\x1f]+@[\w.-]+\.[\w-]+', email):
            raise IntegrationError("Mail draft contains an invalid recipient.", code="mail_draft_invalid")
        if email not in emails:
            emails.append(email)
    if required and not emails:
        raise IntegrationError("Mail draft requires at least one recipient.", code="mail_draft_invalid")
    return emails


def _mail_send_arguments(draft: dict[str, Any]) -> dict[str, Any]:
    # This canonical shape must be bound to a native tool with a compatible schema.
    # Runtime-specific reshaping is intentionally not guessed at send time.
    return {
        "to": deepcopy(draft["to"]),
        "cc": deepcopy(draft["cc"]),
        "bcc": deepcopy(draft["bcc"]),
        "subject": draft["subject"],
        "body": draft["body_text"],
        **(
            {"reply_to_message_id": draft["reply_to_message_id"]}
            if draft.get("reply_to_message_id")
            else {}
        ),
    }


_BINDING_TEMPLATE = re.compile(r"\{\{\s*([^{}]+?)\s*\}\}")


def _render_binding_mapping(value: Any, context: dict[str, Any]) -> Any:
    if isinstance(value, dict):
        return {
            str(key): _render_binding_mapping(item, context)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_render_binding_mapping(item, context) for item in value]
    if not isinstance(value, str):
        return value
    exact = _BINDING_TEMPLATE.fullmatch(value)
    if exact:
        return _binding_lookup(context, exact.group(1))
    return _BINDING_TEMPLATE.sub(
        lambda match: str(_binding_lookup(context, match.group(1))), value
    )


def _binding_lookup(context: dict[str, Any], path: str) -> Any:
    current: Any = context
    for part in path.split("."):
        if not isinstance(current, dict) or part not in current:
            raise IntegrationError(
                "Integration argument mapping references an unavailable value.",
                code="integration_argument_mapping_invalid",
                detail={"path": path},
            )
        current = current[part]
    return current


def _native_message_id(result: dict[str, Any]) -> str | None:
    for key in ("messageId", "message_id", "id"):
        if result.get(key):
            return str(result[key])
    structured = result.get("structuredContent") or result.get("structured_content")
    if isinstance(structured, dict):
        for key in ("messageId", "message_id", "id"):
            if structured.get(key):
                return str(structured[key])
    return None


def _has_capability(item: dict[str, Any], capability: str) -> bool:
    return any(
        str(value.get("capability") or "") == capability
        for value in item.get("capabilities") or []
        if isinstance(value, dict)
    )


def _safe_config_segment(value: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", value):
        raise IntegrationError("Runtime configuration id is invalid.", code="runtime_configuration_id_invalid")
    return value


def _safe_metadata(value: dict[str, Any]) -> dict[str, Any]:
    # Native catalog metadata is not an authentication store. Drop common token
    # fields defensively before persisting a catalog snapshot.
    sensitive_keys = {
        "access_token",
        "authorization",
        "cookie",
        "password",
        "refresh_token",
        "refreshtoken",
        "secret",
        "token",
    }

    def sanitize(item: Any) -> Any:
        if isinstance(item, dict):
            return {
                str(key): sanitize(child)
                for key, child in item.items()
                if str(key).lower() not in sensitive_keys
            }
        if isinstance(item, list):
            return [sanitize(child) for child in item]
        return deepcopy(item)

    return sanitize(value)


def _safe_catalog_snapshot(value: dict[str, Any]) -> dict[str, Any]:
    """Persist discovery metadata without install URLs or native auth payloads."""
    snapshot = {
        key: deepcopy(value[key])
        for key in (
            "source_kind",
            "integration_backend_id",
            "runtime_provider_id",
            "native_id",
            "name",
            "display",
            "description",
            "capabilities",
            "installed",
            "enabled",
            "connection_status",
            "auth_status",
            "health_status",
            "compatibility",
        )
        if key in value
    }
    snapshot["tools"] = [
        {
            key: deepcopy(tool[key])
            for key in (
                "native_tool",
                "title",
                "description",
                "schema_hash",
                "read_only",
                "destructive",
                "display_only",
            )
            if key in tool
        }
        for tool in value.get("tools") or []
        if isinstance(tool, dict)
    ]
    # Do not persist native defaults, examples or credentials alongside discovery metadata.
    for tool, original in zip(snapshot["tools"], (t for t in value.get("tools") or [] if isinstance(t, dict))):
        match = match_mail_tool(str(value.get("native_id") or ""), original)
        if match:
            tool["mail_operation"] = match[0]
    return snapshot


def _catalog_id(backend_id: str, source_kind: str, native_id: str) -> str:
    return _stable_id("catalog", backend_id, source_kind, native_id)


def _stable_id(prefix: str, *parts: str) -> str:
    digest = hashlib.sha256("\0".join(parts).encode("utf-8")).hexdigest()[:24]
    return f"{prefix}_{digest}"


def _digest(value: Any) -> str:
    canonical = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _loads(value: str | None, default: Any) -> Any:
    return json.loads(value) if value else default


def _timestamp() -> str:
    return datetime.now(timezone.utc).isoformat()


def _timestamp_after(*, minutes: int) -> str:
    return (datetime.now(timezone.utc) + timedelta(minutes=minutes)).isoformat()
