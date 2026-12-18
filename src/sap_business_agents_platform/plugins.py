from __future__ import annotations

import asyncio
import importlib.util
import inspect
import json
from contextlib import nullcontext
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from threading import RLock
from typing import Any, Callable, Protocol

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .codex_planner import Planner
from .manifests import AgentRepository, is_agent_executable, validate_manifest
from .skills import SkillRegistry


class PluginError(RuntimeError):
    def __init__(self, message: str, *, code: str = "plugin_error", detail: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.detail = detail


class PluginStatus(StrEnum):
    discovered = "discovered"
    disabled = "disabled"
    starting = "starting"
    ready = "ready"
    degraded = "degraded"
    failed = "failed"
    stopped = "stopped"


class PluginCapability(BaseModel):
    model_config = ConfigDict(extra="forbid")

    capability: str = Field(pattern=r"^[a-z][a-z0-9_]*\.v[1-9][0-9]*$")
    operations: list[str] = Field(min_length=1)


class PluginTransport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: str
    endpoint_config_key: str | None = None
    entrypoint: str | None = None
    loopback_only: bool = True


class PluginPermissions(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sap_read: bool = False
    sap_write: bool = False
    arbitrary_shell: bool = False
    arbitrary_code: bool = False
    filesystem_write: bool = False


class PluginManifest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: str = Field(pattern=r"^1\.0$")
    plugin_id: str = Field(pattern=r"^[a-z][a-z0-9-]{1,62}$")
    version: str = Field(pattern=r"^[0-9]+\.[0-9]+\.[0-9]+(?:[-+][0-9A-Za-z.-]+)?$")
    name: dict[str, str]
    publisher: str
    enabled: bool = True
    capabilities: list[PluginCapability] = Field(min_length=1)
    transport: PluginTransport
    permissions: PluginPermissions = Field(default_factory=PluginPermissions)
    health_check: str = "health"

    @model_validator(mode="after")
    def enforce_prototype_boundary(self) -> "PluginManifest":
        if self.permissions.sap_write:
            raise ValueError("SAP write permission is forbidden in the local prototype")
        if self.permissions.arbitrary_shell or self.permissions.arbitrary_code:
            raise ValueError("arbitrary shell or code permission is forbidden")
        if not self.transport.loopback_only:
            raise ValueError("plugin transports must be loopback-only")
        seen: set[str] = set()
        for item in self.capabilities:
            if item.capability in seen:
                raise ValueError(f"duplicate capability: {item.capability}")
            seen.add(item.capability)
            if len(item.operations) != len(set(item.operations)):
                raise ValueError(f"duplicate operations in {item.capability}")
        return self


class PluginProvider(Protocol):
    async def health(self) -> dict[str, Any]: ...


@dataclass(slots=True)
class PluginRegistration:
    manifest: PluginManifest
    source: str
    provider: PluginProvider | None = None
    status: PluginStatus = PluginStatus.discovered
    last_health: dict[str, Any] | None = None
    error: dict[str, Any] | None = None
    health_generation: int = 0


@dataclass(frozen=True, slots=True)
class PluginBinding:
    manifest: PluginManifest
    provider: PluginProvider
    capability: PluginCapability

    def trace(self, operation: str) -> dict[str, Any]:
        return {
            "plugin_id": self.manifest.plugin_id,
            "plugin_version": self.manifest.version,
            "capability": self.capability.capability,
            "operation": operation,
        }


class PluginManager:
    """Trusted local registry. Manifests declare capabilities; code is bound explicitly."""

    def __init__(
        self,
        manifest_root: Path,
        state_path: Path,
        defaults: list[PluginManifest],
        *,
        preferred_plugins: dict[str, str] | None = None,
        runtime_enabled: dict[str, bool] | None = None,
    ) -> None:
        self.manifest_root = manifest_root
        self.state_path = state_path
        self.defaults = {item.plugin_id: item for item in defaults}
        self.preferred_plugins = dict(preferred_plugins or {})
        self.runtime_enabled = dict(runtime_enabled or {})
        self._registrations: dict[str, PluginRegistration] = {}
        self._providers: dict[str, PluginProvider] = {}
        self._lock = RLock()
        self._startup_health: dict[str, asyncio.Task[None]] = {}
        self.rescan()

    def bind_provider(self, plugin_id: str, provider: PluginProvider) -> None:
        with self._lock:
            registration = self._get(plugin_id)
            self._providers[plugin_id] = provider
            if registration.provider is provider:
                return
            registration.provider = provider
            registration.health_generation += 1
            if registration.manifest.enabled:
                registration.status = PluginStatus.discovered
                registration.last_health = None
                registration.error = None

    def rescan(self) -> dict[str, Any]:
        with self._lock:
            return self._rescan()

    def _rescan(self) -> dict[str, Any]:
        manifests = dict(self.defaults)
        sources = {plugin_id: "built-in" for plugin_id in manifests}
        errors: list[dict[str, str]] = []
        if self.manifest_root.is_dir():
            for path in sorted(self.manifest_root.glob("*.json")):
                try:
                    payload = json.loads(path.read_text(encoding="utf-8"))
                    manifest = PluginManifest.model_validate(payload)
                except (OSError, ValueError, json.JSONDecodeError) as exc:
                    errors.append({"source": path.name, "error": str(exc)})
                    continue
                manifests[manifest.plugin_id] = manifest
                sources[manifest.plugin_id] = path.name

        enabled_overrides = self._read_enabled_overrides()
        previous = self._registrations
        registrations: dict[str, PluginRegistration] = {}
        for plugin_id, original in sorted(manifests.items()):
            enabled = enabled_overrides.get(plugin_id, original.enabled)
            enabled = self.runtime_enabled.get(plugin_id, enabled)
            manifest = original.model_copy(update={"enabled": enabled})
            prior = previous.get(plugin_id)
            provider = self._providers.get(plugin_id) or (prior.provider if prior else None)
            if not manifest.enabled:
                status = PluginStatus.disabled
            elif prior and prior.status in {PluginStatus.ready, PluginStatus.degraded}:
                status = prior.status
            else:
                status = PluginStatus.discovered
            registrations[plugin_id] = PluginRegistration(
                manifest=manifest,
                source=sources[plugin_id],
                provider=provider,
                status=status,
                last_health=prior.last_health if prior else None,
                error=prior.error if prior else None,
            )
        self._registrations = registrations
        return {
            "plugins": len(registrations),
            "errors": errors,
        }

    async def start(self, *, startup: bool = False, defer_catalog_health: Callable[[], bool] | None = None) -> None:
        """Defer only the platform's local catalog probes, never arbitrary providers."""
        from .startup_control import startup_phase

        await self._cancel_startup_health()
        local_catalogs = {
            "business-agent-catalog": BusinessAgentPluginProvider,
            "sapskillhub": SkillhubPluginProvider,
        }
        pending = []
        for plugin_id, registration in list(self._registrations.items()):
            if not registration.manifest.enabled:
                continue
            provider = registration.provider
            if defer_catalog_health is not None and type(provider) is local_catalogs.get(plugin_id):
                pending.append((plugin_id, (registration, provider, registration.health_generation)))
                continue
            with startup_phase(f"plugin_health.{plugin_id}") if startup else nullcontext():
                await self.health(plugin_id)
        if pending and defer_catalog_health is not None:
            # Consult recovery state only after the blocking checks. A queued
            # recovery must not dispatch into a capability still being checked.
            if defer_catalog_health():
                self._startup_health = {
                    plugin_id: asyncio.create_task(
                        self._check_startup_catalog(plugin_id, expected, background=True),
                        name=f"sapba-startup-health-{plugin_id}",
                    )
                    for plugin_id, expected in pending
                }
            else:
                for plugin_id, expected in pending:
                    await self._check_startup_catalog(plugin_id, expected, background=False)

    async def _check_startup_catalog(self, plugin_id, expected, *, background: bool) -> None:
        from .startup_control import startup_phase

        prefix = "background_plugin_health" if background else "plugin_health"
        with startup_phase(f"{prefix}.{plugin_id}"):
            await self._check_health(plugin_id, expected=expected)

    async def wait_for_startup_health(self, plugin_id: str) -> None:
        """Preserve the initial catalog GET without making liveness wait."""
        task = self._startup_health.get(plugin_id)
        if task is not None and not task.done():
            # A disconnected GET must not cancel the shared local check.
            await asyncio.gather(asyncio.shield(task), return_exceptions=True)

    async def _cancel_startup_health(self) -> None:
        tasks, self._startup_health = tuple(self._startup_health.values()), {}
        for task in tasks:
            task.cancel()
        # Only local reads run in the workers. Cancellation drops late results.
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def stop(self) -> None:
        await self._cancel_startup_health()
        with self._lock:
            for registration in self._registrations.values():
                if registration.manifest.enabled:
                    registration.status = PluginStatus.stopped
                    registration.health_generation += 1

    async def health(self, plugin_id: str) -> dict[str, Any]:
        return await self._check_health(plugin_id)

    async def _check_health(self, plugin_id: str, *, expected=None) -> dict[str, Any]:
        with self._lock:
            if expected is not None:
                old, provider, generation = expected
                current = self._registrations.get(plugin_id)
                if current is not old or current.provider is not provider or current.health_generation != generation:
                    return {"ok": False, "code": "plugin_health_superseded"}
            registration = self._get(plugin_id)
            if not registration.manifest.enabled:
                registration.status = PluginStatus.disabled
                result = {"ok": False, "code": "plugin_disabled"}
                registration.last_health = result
                return result
            provider = registration.provider
            if provider is None:
                registration.status = PluginStatus.failed
                registration.error = {
                    "code": "plugin_provider_unbound",
                    "message": "The manifest was discovered but no trusted provider was bound.",
                }
                registration.last_health = {"ok": False, "error": registration.error}
                return registration.last_health
            registration.status = PluginStatus.starting
            registration.health_generation += 1
            generation = registration.health_generation
        try:
            result = await provider.health()
            if not isinstance(result, dict):
                raise TypeError("health check did not return an object")
            error = None
            status = PluginStatus.ready if result.get("ok") is True else PluginStatus.degraded
        except Exception as exc:
            status = PluginStatus.failed
            error = {
                "code": str(getattr(exc, "code", "plugin_health_failed")),
                "message": str(exc),
            }
            result = {"ok": False, "error": error}
        with self._lock:
            if (self._registrations.get(plugin_id) is registration
                    and registration.provider is provider
                    and registration.status == PluginStatus.starting
                    and registration.health_generation == generation):
                registration.last_health = result
                registration.error = error
                registration.status = status
        return result

    async def set_enabled(self, plugin_id: str, enabled: bool) -> dict[str, Any]:
        with self._lock:
            registration = self._get(plugin_id)
            registration.manifest = registration.manifest.model_copy(update={"enabled": enabled})
            registration.status = PluginStatus.discovered if enabled else PluginStatus.disabled
            registration.error = None
            registration.health_generation += 1
            overrides = self._read_enabled_overrides()
            overrides[plugin_id] = enabled
            self._write_enabled_overrides(overrides)
        if enabled:
            await self.health(plugin_id)
        return self.get(plugin_id)

    def list(self) -> list[dict[str, Any]]:
        return [self._public(item) for item in self._registrations.values()]

    def get(self, plugin_id: str) -> dict[str, Any]:
        return self._public(self._get(plugin_id))

    def capabilities(self) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for registration in self._registrations.values():
            for capability in registration.manifest.capabilities:
                rows.append(
                    {
                        "capability": capability.capability,
                        "operations": capability.operations,
                        "plugin_id": registration.manifest.plugin_id,
                        "plugin_version": registration.manifest.version,
                        "enabled": registration.manifest.enabled,
                        "status": registration.status.value,
                    }
                )
        return rows

    def resolve(self, capability: str, operation: str) -> PluginBinding:
        candidates: list[PluginBinding] = []
        unavailable: list[dict[str, str]] = []
        for registration in self._registrations.values():
            descriptor = next(
                (item for item in registration.manifest.capabilities if item.capability == capability),
                None,
            )
            if descriptor is None or operation not in descriptor.operations:
                continue
            if (
                registration.manifest.enabled
                and registration.provider is not None
                and registration.status in {PluginStatus.ready, PluginStatus.degraded}
            ):
                candidates.append(
                    PluginBinding(registration.manifest, registration.provider, descriptor)
                )
            else:
                unavailable.append(
                    {
                        "plugin_id": registration.manifest.plugin_id,
                        "status": registration.status.value,
                    }
                )
        preferred_plugin = self.preferred_plugins.get(capability)
        if preferred_plugin:
            selected = [
                item for item in candidates if item.manifest.plugin_id == preferred_plugin
            ]
            if len(selected) == 1:
                return selected[0]
            raise PluginError(
                f"Selected plugin {preferred_plugin} is unavailable for {capability}:{operation}.",
                code="selected_provider_unavailable",
                detail={
                    "selected_plugin": preferred_plugin,
                    "available_plugins": [item.manifest.plugin_id for item in candidates],
                    "unavailable": unavailable,
                },
            )
        if len(candidates) > 1:
            raise PluginError(
                f"Multiple plugins provide {capability}:{operation}.",
                code="capability_conflict",
                detail=[item.manifest.plugin_id for item in candidates],
            )
        if not candidates:
            raise PluginError(
                f"No ready plugin provides {capability}:{operation}.",
                code="capability_unavailable",
                detail=unavailable,
            )
        return candidates[0]

    async def invoke(
        self, capability: str, operation: str, *args: Any, **kwargs: Any
    ) -> Any:
        binding = self.resolve(capability, operation)
        method = getattr(binding.provider, operation, None)
        if not callable(method):
            raise PluginError(
                f"Plugin {binding.manifest.plugin_id} declares but does not implement {operation}.",
                code="plugin_contract_violation",
            )
        result = method(*args, **kwargs)
        return await result if inspect.isawaitable(result) else result

    def invoke_sync(
        self, capability: str, operation: str, *args: Any, **kwargs: Any
    ) -> Any:
        binding = self.resolve(capability, operation)
        method = getattr(binding.provider, operation, None)
        if not callable(method):
            raise PluginError(
                f"Plugin {binding.manifest.plugin_id} declares but does not implement {operation}.",
                code="plugin_contract_violation",
            )
        result = method(*args, **kwargs)
        if inspect.isawaitable(result):
            raise PluginError(
                f"Plugin operation {operation} is asynchronous.",
                code="plugin_contract_violation",
            )
        return result

    def _get(self, plugin_id: str) -> PluginRegistration:
        try:
            return self._registrations[plugin_id]
        except KeyError as exc:
            raise PluginError(f"Unknown plugin: {plugin_id}", code="plugin_not_found") from exc

    def _public(self, registration: PluginRegistration) -> dict[str, Any]:
        manifest = registration.manifest
        return {
            "plugin_id": manifest.plugin_id,
            "version": manifest.version,
            "name": manifest.name,
            "publisher": manifest.publisher,
            "enabled": manifest.enabled,
            "status": registration.status.value,
            "capabilities": [item.model_dump(mode="json") for item in manifest.capabilities],
            "transport": manifest.transport.model_dump(mode="json"),
            "permissions": manifest.permissions.model_dump(mode="json"),
            "health": registration.last_health,
            "error": registration.error,
            "source": registration.source,
        }

    def _read_enabled_overrides(self) -> dict[str, bool]:
        if not self.state_path.is_file():
            return {}
        try:
            payload = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, json.JSONDecodeError):
            return {}
        values = payload.get("enabled") if isinstance(payload, dict) else None
        if not isinstance(values, dict):
            return {}
        return {str(key): value for key, value in values.items() if isinstance(value, bool)}

    def _write_enabled_overrides(self, values: dict[str, bool]) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        self.state_path.write_text(
            json.dumps({"enabled": values}, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )


class SkillhubPluginProvider:
    def __init__(self, registry: SkillRegistry) -> None:
        self.registry = registry

    async def health(self) -> dict[str, Any]:
        skills = await asyncio.to_thread(self.registry.list)
        return {
            "ok": True,
            "data": {
                "root_available": self.registry.skillhub_root.is_dir(),
                "approved_skills": len(skills),
                "read_only": True,
            },
        }

    def list(self) -> list[dict[str, Any]]:
        return self.registry.list()

    def get(self, skill_id: str) -> dict[str, Any]:
        return self.registry.get(skill_id)

    def validate_input(self, skill_id: str, input_payload: dict[str, Any]) -> None:
        self.registry.validate_input(skill_id, input_payload)

    async def execute(self, skill_id: str, input_payload: dict[str, Any]) -> dict[str, Any]:
        return await self.registry.execute(skill_id, input_payload)


class CodexRuntimePluginProvider:
    def __init__(self, planner: Planner) -> None:
        self.planner = planner

    async def health(self) -> dict[str, Any]:
        provider_id = str(getattr(self.planner, "current_provider_id", "codex"))
        manager = getattr(self.planner, "manager", None)
        runtime = None
        if manager is not None:
            installation = getattr(manager, 'installation_status', None)
            if callable(installation):
                runtime = installation(provider_id)
            else:
                runtime = next(
                    (item for item in manager.list() if item.get("provider_id") == provider_id),
                    None,
                )
        installed = (
            bool(runtime.get("installed"))
            if isinstance(runtime, dict)
            else importlib.util.find_spec("openai_codex") is not None
        )
        return {
            "ok": installed,
            "data": {
                "provider_id": provider_id,
                "sdk_installed": installed,
                "runtime": (
                    "codex_app_server" if provider_id == "codex" else "validated_plan"
                ),
                "starts_on_demand": True,
                "read_only_sandbox": True,
                "automatic_fallback": False,
            },
        }

    async def plan(self, *args: Any, **kwargs: Any) -> Any:
        return await self.planner.plan(*args, **kwargs)

    async def ground_plan(self, *args: Any, **kwargs: Any) -> Any:
        method = getattr(self.planner, "ground_plan", None)
        if not callable(method):
            raise PluginError(
                "The selected Agent Runtime does not support schema grounding.",
                code="operation_unavailable",
            )
        return await method(*args, **kwargs)

    async def summarize(self, *args: Any, **kwargs: Any) -> Any:
        method = getattr(self.planner, "summarize", None)
        if not callable(method):
            raise PluginError("The selected Agent Runtime does not support summarization.", code="operation_unavailable")
        return await method(*args, **kwargs)

    async def author_draft(self, *args: Any, **kwargs: Any) -> Any:
        method = getattr(self.planner, "author_draft", None)
        if not callable(method):
            raise PluginError("The selected Agent Runtime does not support authoring.", code="operation_unavailable")
        return await method(*args, **kwargs)

    async def review_agent_feedback(self, *args: Any, **kwargs: Any) -> Any:
        method = getattr(self.planner, "review_agent_feedback", None)
        if not callable(method):
            raise PluginError(
                "The selected Agent Runtime does not support Agent revision feedback.",
                code="operation_unavailable",
            )
        return await method(*args, **kwargs)

    async def compose_workflow(self, *args: Any, **kwargs: Any) -> Any:
        method = getattr(self.planner, "compose_workflow", None)
        if not callable(method):
            raise PluginError(
                "The selected Agent Runtime does not support workflow composition.",
                code="operation_unavailable",
            )
        return await method(*args, **kwargs)

    async def review_workflow(self, *args: Any, **kwargs: Any) -> Any:
        method = getattr(self.planner, "review_workflow", None)
        if not callable(method):
            raise PluginError("The selected Agent Runtime does not support workflow review.", code="operation_unavailable")
        return await method(*args, **kwargs)

    async def repair_workflow(self, *args: Any, **kwargs: Any) -> Any:
        method = getattr(self.planner, "repair_workflow", None)
        if not callable(method):
            raise PluginError("The selected Agent Runtime does not support workflow repair.", code="operation_unavailable")
        return await method(*args, **kwargs)

    async def review_workflow_feedback(self, *args: Any, **kwargs: Any) -> Any:
        method = getattr(self.planner, "review_workflow_feedback", None)
        if not callable(method):
            raise PluginError(
                "The selected Agent Runtime does not support workflow feedback.",
                code="operation_unavailable",
            )
        return await method(*args, **kwargs)

    async def author_workflow_v2(self, *args: Any, **kwargs: Any) -> Any:
        method = getattr(self.planner, "author_workflow_v2", None)
        if not callable(method):
            raise PluginError("Workflow authoring v2 is not implemented.", code="operation_unavailable")
        return await method(*args, **kwargs)

    async def resume_workflow_composition(self, *args: Any, **kwargs: Any) -> Any:
        return await self.review_workflow_feedback(*args, **kwargs)

    async def review_free_query_feedback(self, *args: Any, **kwargs: Any) -> Any:
        method = getattr(self.planner, "review_free_query_feedback", None)
        if not callable(method):
            raise PluginError(
                "The selected Agent Runtime does not support free-query feedback review.",
                code="operation_unavailable",
            )
        return await method(*args, **kwargs)

    async def resume_free_query_session(self, *args: Any, **kwargs: Any) -> Any:
        method = getattr(self.planner, "resume_free_query_session", None)
        if not callable(method):
            raise PluginError(
                "The selected Agent Runtime does not support free-query session resume.",
                code="operation_unavailable",
            )
        return await method(*args, **kwargs)

    async def revise_free_query_presentation(self, *args: Any, **kwargs: Any) -> Any:
        method = getattr(self.planner, "revise_free_query_presentation", None)
        if not callable(method):
            raise PluginError(
                "The selected Agent Runtime does not support evidence-backed presentation revision.",
                code="operation_unavailable",
            )
        return await method(*args, **kwargs)

    async def analyze_role_matching(self, *args: Any, **kwargs: Any) -> Any:
        method = getattr(self.planner, "analyze_role_matching", None)
        if not callable(method):
            raise PluginError("The selected Agent Runtime does not support role matching.", code="operation_unavailable")
        return await method(*args, **kwargs)

    async def review_role_matching_feedback(self, *args: Any, **kwargs: Any) -> Any:
        method = getattr(self.planner, "review_role_matching_feedback", None)
        if not callable(method):
            raise PluginError("The selected Agent Runtime does not support role-matching feedback.", code="operation_unavailable")
        return await method(*args, **kwargs)


class BusinessAgentPluginProvider:
    def __init__(self, repository: AgentRepository) -> None:
        self.repository = repository

    async def health(self) -> dict[str, Any]:
        return await asyncio.to_thread(self._catalog_health)

    def _catalog_health(self) -> dict[str, Any]:
        agents = self.repository.list()
        return {
            "ok": True,
            "data": {"agents": len(agents), "executable": sum(is_agent_executable(item) for item in agents)},
        }

    def list(self) -> list[dict[str, Any]]:
        return [self._catalog_projection(agent) for agent in self.repository.list()]

    def executable(self) -> list[dict[str, Any]]:
        return [self._catalog_projection(agent) for agent in self.repository.executable()]

    def _catalog_projection(self, agent: dict[str, Any]) -> dict[str, Any]:
        """Project mutable discovery metadata without changing execution manifests."""

        agent_id = str(agent.get("slug") or "")
        lifecycle = self.repository.lifecycle(agent_id)
        catalog_module = self.repository.catalog_module(agent_id)
        return {
            **agent,
            "module": catalog_module,
            "catalog_module": catalog_module,
            "catalog_revision": int(lifecycle.get("catalog_revision") or 1),
            "repository_module": self.repository.repository_module(agent_id),
        }

    def get(self, agent_id: str) -> dict[str, Any]:
        return self.repository.get(agent_id)

    def get_version(self, agent_id: str, version: str, digest: str | None = None) -> dict[str, Any]:
        return self.repository.get_version(agent_id, version, digest)

    def package(
        self, agent_id: str, version: str | None = None, digest: str | None = None
    ) -> dict[str, Any]:
        return self.repository.package(agent_id, version, digest)

    def snapshot(
        self, agent_id: str, version: str | None = None, digest: str | None = None
    ) -> dict[str, Any]:
        return self.repository.snapshot(agent_id, version, digest)

    def is_active(self, agent_id: str) -> bool:
        return self.repository.is_active(agent_id)

    def validate(self, agent_id: str) -> dict[str, Any]:
        agent = self.repository.get(agent_id)
        validate_manifest(agent, f"agent:{agent_id}")
        return {"ok": True, "agent_id": agent_id}


class SapReadCapability:
    capability = "sap_read.v2"

    def __init__(self, manager: PluginManager) -> None:
        self.manager = manager

    def plugin_metadata(self, operation: str) -> dict[str, Any]:
        return self.manager.resolve(self.capability, operation).trace(operation)

    async def health(self) -> dict[str, Any]:
        return await self.manager.invoke(self.capability, "health")

    async def catalog(self, query: str = "", skip: int = 0, limit: int = 100) -> dict[str, Any]:
        return await self.manager.invoke(
            self.capability, "catalog", query=query, skip=skip, limit=limit
        )

    async def guidance(self, query: str) -> dict[str, Any]:
        return await self.manager.invoke(self.capability, "guidance", query)

    def metadata_scope(self, scope: str):
        provider = self.manager.resolve(self.capability, "schema").provider
        factory = getattr(provider, "metadata_scope", None)
        return factory(scope) if callable(factory) else nullcontext()

    def clear_schema_scope(self, scope: str) -> None:
        try:
            provider = self.manager.resolve(self.capability, "schema").provider
        except PluginError:
            return
        clear = getattr(provider, "clear_schema_scope", None)
        if callable(clear):
            clear(scope)

    async def schema(
        self,
        service_name: str,
        entity_sets: list[str] | str,
        query: str = "",
        *,
        odata_version: str,
        include_fields: bool = True,
        max_fields: int = 5000,
        mode: str = "fields",
        offset: int = 0,
        limit: int = 100,
        cache_scope: str | None = None,
    ) -> dict[str, Any]:
        options: dict[str, Any] = {
            "odata_version": odata_version,
            "include_fields": include_fields,
            "max_fields": max_fields,
        }
        if mode != "fields" or cache_scope is not None:
            provider = self.manager.resolve(self.capability, "schema").provider
            parameters = inspect.signature(provider.schema).parameters
            if {"mode", "offset", "limit", "cache_scope"}.issubset(parameters):
                options.update(mode=mode, offset=offset, limit=limit, cache_scope=cache_scope)
            elif mode != "fields":
                raise PluginError(
                    "The selected SAP provider does not support entity discovery.",
                    code="schema_entity_discovery_unavailable",
                )
        return await self.manager.invoke(
            self.capability,
            "schema",
            service_name,
            entity_sets,
            query,
            **options,
        )

    async def validate_plan(self, plan: dict[str, Any], query: str = "") -> dict[str, Any]:
        return await self.manager.invoke(self.capability, "validate_plan", plan, query)

    async def execute_plan(
        self,
        plan: dict[str, Any],
        query: str = "",
        conversation_id: str | None = None,
    ) -> dict[str, Any]:
        return await self.manager.invoke(
            self.capability, "execute_plan", plan, query, conversation_id
        )

    async def execute_get(self, request: dict[str, Any]) -> dict[str, Any]:
        return await self.manager.invoke(self.capability, "execute_get", request)

    async def page(self, case_id: str, skip: int = 0) -> dict[str, Any]:
        return await self.manager.invoke(self.capability, "page", case_id, skip)


class BusinessAgentCapability:
    capability = "business_agent.v1"

    def __init__(self, manager: PluginManager) -> None:
        self.manager = manager

    def list(self) -> list[dict[str, Any]]:
        return self.manager.invoke_sync(self.capability, "list")

    def executable(self) -> list[dict[str, Any]]:
        return self.manager.invoke_sync(self.capability, "executable")

    def get(self, agent_id: str) -> dict[str, Any]:
        return self.manager.invoke_sync(self.capability, "get", agent_id)

    def get_version(self, agent_id: str, version: str, digest: str | None = None) -> dict[str, Any]:
        return self.manager.invoke_sync(self.capability, "get_version", agent_id, version, digest)

    def package(
        self, agent_id: str, version: str | None = None, digest: str | None = None
    ) -> dict[str, Any]:
        return self.manager.invoke_sync(self.capability, "package", agent_id, version, digest)

    def snapshot(
        self, agent_id: str, version: str | None = None, digest: str | None = None
    ) -> dict[str, Any]:
        return self.manager.invoke_sync(self.capability, "snapshot", agent_id, version, digest)

    def is_active(self, agent_id: str) -> bool:
        return bool(self.manager.invoke_sync(self.capability, "is_active", agent_id))

    def validate(self, agent_id: str) -> dict[str, Any]:
        return self.manager.invoke_sync(self.capability, "validate", agent_id)


class SkillCapability:
    def __init__(self, manager: PluginManager) -> None:
        self.manager = manager

    def plugin_metadata(self, operation: str) -> dict[str, Any]:
        capability = (
            "skill_execute.v1" if operation in {"validate_input", "execute"} else "skill_catalog.v1"
        )
        return self.manager.resolve(capability, operation).trace(operation)

    def list(self) -> list[dict[str, Any]]:
        return self.manager.invoke_sync("skill_catalog.v1", "list")

    def list_all_approved_skills(self) -> list[dict[str, Any]]:
        return self.list()

    def get(self, skill_id: str) -> dict[str, Any]:
        return self.manager.invoke_sync("skill_catalog.v1", "get", skill_id)

    def validate_input(self, skill_id: str, input_payload: dict[str, Any]) -> None:
        self.manager.invoke_sync(
            "skill_execute.v1", "validate_input", skill_id, input_payload
        )

    async def execute(self, skill_id: str, input_payload: dict[str, Any]) -> dict[str, Any]:
        return await self.manager.invoke("skill_execute.v1", "execute", skill_id, input_payload)


class AgentRuntimeCapability:
    def __init__(self, manager: PluginManager) -> None:
        self.manager = manager

    def prepare_admission(self, request):
        from .runtime_admission import PreparedRuntime
        method = getattr(self._planner(), 'prepare_admission', None)
        if callable(method):
            return method(request)
        value = self.snapshot() if request.provider_id is None else self.snapshot(request.provider_id)
        return PreparedRuntime(value, request.operation, request.permission_mode)

    def feedback_capabilities(self, provider_id: str, model_id: str | None = None) -> dict[str, bool]:
        method = getattr(self._planner(), "feedback_capabilities", None)
        value = method(provider_id, model_id) if callable(method) else {}
        return {name: bool(value.get(name)) for name in
                ("stream_events", "resume", "steer", "image_input")}

    def workbuddy_reservation(self):
        return self._planner().workbuddy_reservation()

    def workbuddy_reserved(self):
        return self._planner().workbuddy_reserved()

    def plugin_metadata(self, operation: str) -> dict[str, Any]:
        capability = (
            "workflow_authoring.v2" if operation == "author_workflow_v2" else
            "workflow_authoring.v1"
            if operation in {"compose_workflow", "review_workflow", "repair_workflow", "review_workflow_feedback", "resume_workflow_composition"}
            else "authoring.v1"
            if operation in {"author_draft", "review_agent_feedback"}
            else "agent_runtime.v1"
        )
        return self.manager.resolve(capability, operation).trace(operation)

    def supports(self, operation: str) -> bool:
        capability = (
            "workflow_authoring.v2" if operation == "author_workflow_v2" else
            "workflow_authoring.v1"
            if operation in {"compose_workflow", "review_workflow", "repair_workflow", "review_workflow_feedback", "resume_workflow_composition"}
            else "authoring.v1"
            if operation in {"author_draft", "review_agent_feedback"}
            else "agent_runtime.v1"
        )
        try:
            binding = self.manager.resolve(capability, operation)
        except PluginError:
            return False
        return callable(getattr(getattr(binding.provider, "planner", None), operation, None))

    @property
    def current_provider_id(self) -> str:
        return str(getattr(self._planner(), "current_provider_id", "codex"))

    def snapshot(self, provider_id: str | None = None) -> dict[str, Any]:
        method = getattr(self._planner(), "snapshot", None)
        if not callable(method):
            return {
                "provider_id": "codex",
                "sdk_id": "codex-python-sdk",
                "version": None,
                "configuration_digest": "legacy-agent-runtime",
                "capabilities": ["planning"],
                "selected_at": None,
            }
        return method(provider_id)

    def trial_review_snapshot(self) -> dict[str, Any]:
        planner = self._planner()
        method = getattr(planner, "trial_review_snapshot", None)
        return method() if callable(method) else self.snapshot()

    def snapshot_for_model(self, provider_id: str, model_id: str) -> dict[str, Any]:
        # This capability owns a PluginManager, not an SDKManager. Resolve model
        # settings through the same router that will execute the feedback turn.
        method = getattr(self._planner(), "snapshot_for_model", None)
        if not callable(method):
            raise PluginError(
                "The Runtime cannot resolve the bound model configuration.",
                code="agent_runtime_snapshot_failed",
            )
        return method(provider_id, model_id)

    def pin(self, provider_id: str | None, model_id: str | None = None, reasoning_effort: str | None = None) -> Any:
        method = getattr(self._planner(), "pin", None)
        if not callable(method):
            from contextlib import nullcontext

            return nullcontext()
        return method(provider_id, model_id, reasoning_effort)

    def pin_snapshot(self, snapshot: dict) -> Any:
        method = getattr(self._planner(), "pin_snapshot", None)
        return method(snapshot) if callable(method) else self.pin(snapshot.get("provider_id"), snapshot.get("model"), snapshot.get("reasoning_effort"))

    def snapshot_for_binding(self, snapshot: dict) -> dict:
        method = getattr(self._planner(), "snapshot_for_binding", None)
        return method(snapshot) if callable(method) else snapshot

    def authoring_snapshot_for_binding(self, snapshot: dict) -> dict:
        # Only a new authoring request may use the router's audited recovery.
        # Existing/in-flight pin_snapshot and snapshot_for_binding stay strict.
        method = getattr(self._planner(), "authoring_snapshot_for_binding", None)
        return method(snapshot) if callable(method) else self.snapshot_for_binding(snapshot)

    def resolve_legacy_snapshot(self, snapshot: dict[str, Any]) -> dict[str, Any]:
        method = getattr(self._planner(), "resolve_legacy_snapshot", None)
        return method(snapshot) if callable(method) else snapshot

    async def abort_agent_feedback(self, operation_id: str) -> bool:
        method = getattr(self._planner(), "abort_agent_feedback", None)
        return bool(await method(operation_id)) if callable(method) else False

    def bind_events(self, sink: Any) -> Any:
        method = getattr(self._planner(), "bind_events", None)
        if not callable(method):
            from contextlib import nullcontext

            return nullcontext()
        return method(sink)

    async def cancel(self, thread_id: str | None = None) -> None:
        method = getattr(self._planner(), "cancel", None)
        if callable(method):
            await method(thread_id)

    async def plan(self, *args: Any, **kwargs: Any) -> Any:
        return await self.manager.invoke("agent_runtime.v1", "plan", *args, **kwargs)

    async def ground_plan(self, *args: Any, **kwargs: Any) -> Any:
        return await self.manager.invoke("agent_runtime.v1", "ground_plan", *args, **kwargs)

    async def summarize(self, *args: Any, **kwargs: Any) -> Any:
        return await self.manager.invoke("agent_runtime.v1", "summarize", *args, **kwargs)

    async def review_free_query_feedback(self, *args: Any, **kwargs: Any) -> Any:
        return await self.manager.invoke(
            "agent_runtime.v1", "review_free_query_feedback", *args, **kwargs
        )

    async def resume_free_query_session(self, *args: Any, **kwargs: Any) -> Any:
        return await self.manager.invoke(
            "agent_runtime.v1", "resume_free_query_session", *args, **kwargs
        )

    async def revise_free_query_presentation(self, *args: Any, **kwargs: Any) -> Any:
        return await self.manager.invoke(
            "agent_runtime.v1", "revise_free_query_presentation", *args, **kwargs
        )

    async def analyze_role_matching(self, *args: Any, **kwargs: Any) -> Any:
        return await self.manager.invoke(
            "agent_runtime.v1", "analyze_role_matching", *args, **kwargs
        )

    async def review_role_matching_feedback(self, *args: Any, **kwargs: Any) -> Any:
        return await self.manager.invoke(
            "agent_runtime.v1", "review_role_matching_feedback", *args, **kwargs
        )

    async def author_draft(self, *args: Any, **kwargs: Any) -> Any:
        return await self.manager.invoke("authoring.v1", "author_draft", *args, **kwargs)

    async def review_agent_feedback(self, *args: Any, **kwargs: Any) -> Any:
        return await self.manager.invoke(
            "authoring.v1", "review_agent_feedback", *args, **kwargs
        )

    async def compose_workflow(self, *args: Any, **kwargs: Any) -> Any:
        return await self.manager.invoke(
            "workflow_authoring.v1", "compose_workflow", *args, **kwargs
        )

    async def review_workflow(self, *args: Any, **kwargs: Any) -> Any:
        return await self.manager.invoke(
            "workflow_authoring.v1", "review_workflow", *args, **kwargs
        )

    async def repair_workflow(self, *args: Any, **kwargs: Any) -> Any:
        return await self.manager.invoke(
            "workflow_authoring.v1", "repair_workflow", *args, **kwargs
        )

    async def review_workflow_feedback(self, *args: Any, **kwargs: Any) -> Any:
        return await self.manager.invoke(
            "workflow_authoring.v1", "review_workflow_feedback", *args, **kwargs
        )

    async def author_workflow_v2(self, *args: Any, **kwargs: Any) -> Any:
        return await self.manager.invoke("workflow_authoring.v2", "author_workflow_v2", *args, **kwargs)

    async def resume_workflow_composition(self, *args: Any, **kwargs: Any) -> Any:
        return await self.manager.invoke(
            "workflow_authoring.v1", "resume_workflow_composition", *args, **kwargs
        )

    def require_harness_available(self) -> None:
        # Resolve only; do not execute a synthetic SDK turn to test availability.
        self.manager.resolve("agent_runtime.v2", "turn")

    def _planner(self) -> Any:
        provider = self.manager._providers.get("codex-runtime")
        if provider is not None:
            return getattr(provider, "planner", provider)
        binding = self.manager.resolve("agent_runtime.v2", "turn")
        return getattr(binding.provider, "planner", binding.provider)


def official_plugin_manifests() -> list[PluginManifest]:
    payloads = [
        {
            "schema_version": "1.0",
            "plugin_id": "embedded-sap-odata",
            "version": "2.0.0",
            "name": {"zh": "内嵌 SAP 只读连接器", "en": "Embedded SAP Read-only Provider"},
            "publisher": "SAPBusinessAgents",
            "enabled": True,
            "capabilities": [
                {
                    "capability": "sap_read.v2",
                    "operations": [
                        "health",
                        "catalog",
                        "guidance",
                        "schema",
                        "validate_plan",
                        "execute_plan",
                        "execute_get",
                        "page",
                    ],
                },
            ],
            "transport": {"type": "builtin", "loopback_only": True},
            "permissions": {"sap_read": True},
        },
        {
            "schema_version": "1.0",
            "plugin_id": "sapskillhub",
            "version": "1.0.0",
            "name": {"zh": "SAPSkillhub 只读技能", "en": "SAPSkillhub Read-only Skills"},
            "publisher": "SAPBusinessAgents",
            "capabilities": [
                {"capability": "skill_catalog.v1", "operations": ["list", "get"]},
                {
                    "capability": "skill_execute.v1",
                    "operations": ["validate_input", "execute"],
                },
            ],
            "transport": {"type": "python_cli", "entrypoint": "python run.py --input input.json --output output.json", "loopback_only": True},
            "permissions": {"sap_read": True},
        },
        {
            "schema_version": "1.0",
            "plugin_id": "codex-runtime",
            "version": "1.0.0",
            "name": {"zh": "Agent Runtime 路由", "en": "Agent Runtime Router"},
            "publisher": "SAPBusinessAgents",
            "capabilities": [
                {
                    "capability": "agent_runtime.v2",
                    "operations": [
                        "thread_start",
                        "thread_resume",
                        "turn",
                        "steer",
                        "interrupt",
                        "web_search",
                        "tool_call",
                    ],
                },
                {
                    "capability": "agent_runtime.v1",
                    "operations": [
                        "review_free_query_feedback",
                        "revise_free_query_presentation",
                        "analyze_role_matching",
                        "review_role_matching_feedback",
                    ],
                },
                {
                    "capability": "authoring.v1",
                    "operations": ["author_draft", "review_agent_feedback"],
                },
                {
                    "capability": "workflow_authoring.v1",
                    "operations": ["compose_workflow", "review_workflow", "repair_workflow", "review_workflow_feedback", "resume_workflow_composition"],
                },
                {
                    "capability": "workflow_authoring.v2",
                    "operations": ["author_workflow_v2"],
                },
            ],
            "transport": {"type": "builtin", "loopback_only": True},
            "permissions": {},
        },
        {
            "schema_version": "1.0",
            "plugin_id": "business-agent-catalog",
            "version": "2.0.0",
            "name": {"zh": "业务 Agent 包", "en": "Business Agent Packages"},
            "publisher": "SAPBusinessAgents",
            "capabilities": [
                {"capability": "business_agent.v1", "operations": ["list", "executable", "get", "get_version", "package", "snapshot", "is_active", "validate"]},
            ],
            "transport": {"type": "builtin", "loopback_only": True},
            "permissions": {},
        },
    ]
    return [PluginManifest.model_validate(item) for item in payloads]
