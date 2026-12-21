from __future__ import annotations

import asyncio
import importlib.util
import inspect
import json
import os
import tempfile
from copy import deepcopy
from contextlib import nullcontext, suppress
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from threading import RLock
from typing import Any, Callable, Protocol

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .codex_planner import Planner
from .manifests import AgentRepository, is_agent_executable, validate_manifest
from .skills import SkillRegistry
from .plugin_packages import BUNDLED_RELEASES, MANAGED_PLUGIN_IDS, PACKAGE_SETTINGS, PackageCatalog, PackageError, version_key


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
        platform_version: str | None = None,
    ) -> None:
        self.manifest_root = manifest_root
        self.state_path = state_path
        self.defaults = {item.plugin_id: item for item in defaults}
        self.preferred_plugins = dict(preferred_plugins or {})
        self.runtime_enabled = dict(runtime_enabled or {})
        self.platform_version = platform_version
        self._registrations: dict[str, PluginRegistration] = {}
        self._providers: dict[str, PluginProvider] = {}
        self._lock = RLock()
        self._startup_health: dict[str, asyncio.Task[None]] = {}
        self._usage_guards: dict[str, Callable[[], bool]] = {}
        self._inflight: dict[str, int] = {}
        self._packages = PackageCatalog(state_path.parent)
        self._state: dict[str, Any] = {"schema_version": 2, "enabled": {}, "installations": {}, "migrated": []}
        self._state_error: PluginError | None = None
        self.rescan()

    extension_timeout = 10.0

    async def _extension_call(self, method, *args, **kwargs):
        async def call():
            value = (method(*args, **kwargs) if inspect.iscoroutinefunction(method)
                     else await asyncio.to_thread(method, *args, **kwargs))
            return await value if inspect.isawaitable(value) else value
        return await asyncio.wait_for(call(), self.extension_timeout)

    async def _stop_extension(self, registration):
        if registration.manifest.plugin_id in self.runtime_enabled:
            return
        close = getattr(registration.provider, "close", None)
        if close:
            try:
                await self._extension_call(close)
            except Exception:
                registration.error = {"code": "plugin_shutdown_failed", "message": "Extension shutdown failed."}

    def bind_provider(self, plugin_id: str, provider: PluginProvider) -> None:
        with self._lock:
            registration = self._registrations.get(plugin_id)
            if registration is None and not (plugin_id in MANAGED_PLUGIN_IDS and plugin_id in self.defaults):
                raise PluginError(f"Unknown plugin: {plugin_id}", code="plugin_not_found")
            self._providers[plugin_id] = provider
            if registration is None or registration.provider is provider:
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
        manifests = {key: value for key, value in self.defaults.items() if key not in MANAGED_PLUGIN_IDS}
        sources = {plugin_id: "built-in" for plugin_id in manifests}
        errors: list[dict[str, str]] = []
        try:
            self._state = self._read_state()
            self._state_error = None
        except PluginError as exc:
            self._state_error = exc
            errors.append({"source": self.state_path.name, "code": exc.code, "error": str(exc)})
        if self.manifest_root.is_dir():
            for path in sorted(self.manifest_root.glob("*.json")):
                try:
                    payload = json.loads(path.read_text(encoding="utf-8"))
                    manifest = PluginManifest.model_validate(payload)
                    if manifest.plugin_id in {"quality-eval", "mail.v1", "platform-mail"}:
                        raise ValueError("Reserved platform capability")
                    if manifest.plugin_id in MANAGED_PLUGIN_IDS:
                        raise ValueError("Managed plugins require an approved installed package")
                    if manifest.plugin_id in self.runtime_enabled and manifest != self.defaults.get(manifest.plugin_id):
                        raise ValueError("Protected plugin manifest cannot be replaced")
                except (OSError, ValueError, json.JSONDecodeError) as exc:
                    errors.append({"source": path.name, "error": str(exc)})
                    continue
                manifests[manifest.plugin_id] = manifest
                sources[manifest.plugin_id] = path.name

        package_errors: dict[str, dict[str, str]] = {}
        for plugin_id, installation in self._state["installations"].items():
            original = self.defaults.get(plugin_id)
            if original is None or plugin_id not in MANAGED_PLUGIN_IDS:
                continue
            try:
                release = self._packages.cached(installation["current"], self._packages.approvals())
                if release["package"]["plugin_id"] != plugin_id:
                    raise PackageError("Installed package identity has changed")
                self._settings(plugin_id, release["package"]["defaults"],
                               self._state.get("configurations", {}).get(plugin_id, {}))
                manifests[plugin_id] = original.model_copy(update={"version": release["package"]["version"]})
            except (PackageError, PluginError, KeyError) as exc:
                manifests[plugin_id] = original
                package_errors[plugin_id] = {"code": getattr(exc, "code", "plugin_package_invalid"), "message": str(exc)}
                errors.append({"source": plugin_id, "code": package_errors[plugin_id]["code"], "error": str(exc)})
            sources[plugin_id] = "local-package"

        enabled_overrides = self._state["enabled"]
        previous = self._registrations
        registrations: dict[str, PluginRegistration] = {}
        for plugin_id, original in sorted(manifests.items()):
            enabled = enabled_overrides.get(plugin_id, original.enabled)
            enabled = self.runtime_enabled.get(plugin_id, enabled)
            if self._state_error is not None and plugin_id not in self.runtime_enabled:
                enabled = False
                package_errors[plugin_id] = {"code": self._state_error.code, "message": str(self._state_error)}
            if plugin_id in package_errors:
                enabled = False
            manifest = original.model_copy(update={"enabled": enabled})
            if self.platform_version and plugin_id in self.runtime_enabled:
                manifest = manifest.model_copy(update={"version": self.platform_version})
            prior = previous.get(plugin_id)
            provider = self._providers.get(plugin_id) or (prior.provider if prior else None)
            if plugin_id in package_errors:
                status = PluginStatus.failed
            elif not manifest.enabled:
                status = PluginStatus.disabled
            elif prior and prior.manifest == manifest and prior.status in {PluginStatus.ready, PluginStatus.degraded}:
                status = prior.status
            else:
                status = PluginStatus.discovered
            registrations[plugin_id] = PluginRegistration(
                manifest=manifest,
                source=sources[plugin_id],
                provider=provider,
                status=status,
                last_health=prior.last_health if prior and prior.manifest == manifest else None,
                error=package_errors.get(plugin_id) or (prior.error if prior and prior.manifest == manifest else None),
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
            active = [r for r in self._registrations.values() if r.manifest.enabled]
            for registration in active:
                if registration.manifest.enabled:
                    registration.status = PluginStatus.stopped
                    registration.health_generation += 1
        await asyncio.gather(*(self._stop_extension(r) for r in active))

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
                return {"ok": False, "code": "plugin_disabled"}
            if plugin_id in MANAGED_PLUGIN_IDS and not self.is_enabled(plugin_id):
                return {"ok": False, "error": registration.error}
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
            if plugin_id in self.runtime_enabled:
                result = await provider.health()
            else:
                result = await self._extension_call(provider.health)
            if not isinstance(result, dict):
                raise TypeError("health check did not return an object")
            error = None
            status = PluginStatus.ready if result.get("ok") is True else PluginStatus.degraded
        except Exception as exc:
            status = PluginStatus.failed
            error = {
                "code": "plugin_health_timeout" if isinstance(exc, TimeoutError) else str(getattr(exc, "code", "plugin_health_failed")),
                "message": str(exc) if plugin_id in self.runtime_enabled else "Extension health check failed.",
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
            if plugin_id in self.runtime_enabled and enabled != self.runtime_enabled[plugin_id]:
                raise PluginError("Core plugin state is required by the platform", code="plugin_protected")
            if plugin_id in self.runtime_enabled:
                return self._public(registration)
            changed = registration.manifest.enabled != enabled
            if changed and (self._busy(plugin_id) if enabled else self._external_busy(plugin_id)):
                raise PluginError("The plugin has active tasks", code="plugin_busy")
            if enabled and plugin_id in MANAGED_PLUGIN_IDS:
                self.configuration(plugin_id)
            state = self._mutable_state()
            state["enabled"][plugin_id] = enabled
            self._write_state(state)
            registration.manifest = registration.manifest.model_copy(update={"enabled": enabled})
            registration.status = PluginStatus.discovered if enabled else PluginStatus.disabled
            registration.error = None
            registration.health_generation += 1
        if enabled:
            await self.health(plugin_id)
        elif changed and plugin_id not in self._inflight:
            await self._stop_extension(registration)
        return self.get(plugin_id)

    def list(self) -> list[dict[str, Any]]:
        return [self._public(item) for item in self._registrations.values()]

    def get(self, plugin_id: str) -> dict[str, Any]:
        return self._public(self._get(plugin_id))

    def set_usage_guard(self, plugin_id: str, callback: Callable[[], bool]) -> None:
        self._usage_guards[plugin_id] = callback

    def _busy(self, plugin_id: str) -> bool:
        return bool(self._inflight.get(plugin_id)) or self._external_busy(plugin_id)

    def _external_busy(self, plugin_id: str) -> bool:
        callback = self._usage_guards.get(plugin_id)
        return bool(callback()) if callback is not None else False

    def is_installed(self, plugin_id: str) -> bool:
        return plugin_id in self._registrations

    def is_enabled(self, plugin_id: str) -> bool:
        registration = self._registrations.get(plugin_id)
        if registration is None or not registration.manifest.enabled:
            return False
        if plugin_id in MANAGED_PLUGIN_IDS:
            try:
                self.configuration(plugin_id)
            except PluginError as exc:
                registration.manifest = registration.manifest.model_copy(update={"enabled": False})
                registration.status = PluginStatus.failed
                registration.error = {"code": exc.code, "message": str(exc)}
                return False
        return True

    def installed_version(self, plugin_id: str) -> str | None:
        registration = self._registrations.get(plugin_id)
        return registration.manifest.version if registration is not None else None

    def package_defaults(self, plugin_id: str) -> dict[str, Any]:
        with self._lock:
            if plugin_id not in MANAGED_PLUGIN_IDS:
                self._get(plugin_id)
                return {}
            installation = self._state["installations"].get(plugin_id)
            if installation is None:
                raise PluginError("Plugin is not installed", code="plugin_not_installed")
            if self._state_error is not None:
                raise self._state_error
            try:
                release = self._packages.cached(installation["current"], self._packages.approvals())
            except PackageError as exc:
                raise PluginError(str(exc), code=exc.code) from exc
            if release["package"]["plugin_id"] != plugin_id:
                raise PluginError("Unexpected package identity", code="plugin_package_invalid")
            return deepcopy(release["package"]["defaults"])

    def local_releases(self) -> dict[str, Any]:
        with self._lock:
            releases, errors = self._packages.scan()
            for installed_id, installation in self._state["installations"].items():
                if installed_id not in MANAGED_PLUGIN_IDS:
                    continue
                for key in ("current", "previous"):
                    cached = installation.get(key)
                    if cached is None:
                        continue
                    try:
                        release = self._packages.cached(cached, self._packages.approvals())
                        package = release["package"]
                        if package["plugin_id"] != installed_id:
                            raise PackageError("Installed package identity has changed")
                        releases[(installed_id, package["version"])] = release
                    except PackageError as exc:
                        errors.append({"source": "installed-package", "code": exc.code, "error": str(exc)})
            rows = []
            for (plugin_id, version), release in sorted(releases.items(), key=lambda item: (item[0][0], version_key(item[0][1]))):
                manifest = self.defaults.get(plugin_id)
                if manifest is None:
                    continue
                installed = self.installed_version(plugin_id) == version
                rows.append({
                    "plugin_id": plugin_id, "version": version, "name": manifest.name,
                    "publisher": manifest.publisher, "managed": True, "installed": installed,
                    "source": "bundled-package" if (plugin_id, version) in BUNDLED_RELEASES else "local-package",
                    "capabilities": [item.model_dump(mode="json") for item in manifest.capabilities],
                    "permissions": manifest.permissions.model_dump(mode="json"),
                    "defaults": deepcopy(release["package"]["defaults"]), "sha256": release["sha256"],
                })
            if self._state_error is not None:
                errors.append({"source": self.state_path.name, "code": self._state_error.code,
                               "error": str(self._state_error)})
            return {"items": rows, "errors": errors}

    def _managed(self, plugin_id: str) -> None:
        if plugin_id not in MANAGED_PLUGIN_IDS or plugin_id not in self.defaults:
            raise PluginError("This plugin is managed by the platform release", code="plugin_protected")

    def _idle_disabled(self, plugin_id: str) -> None:
        if self._get(plugin_id).manifest.enabled:
            raise PluginError("Disable the plugin before changing its installation", code="plugin_disable_required")
        if self._busy(plugin_id):
            raise PluginError("The plugin has active tasks", code="plugin_busy")

    async def change_installation(self, plugin_id: str, action: str, version: str) -> dict[str, Any]:
        with self._lock:
            self._managed(plugin_id)
            if action not in {"install", "upgrade", "rollback"}:
                raise PluginError("Unknown installation action", code="plugin_action_invalid")
            state = self._mutable_state()
            installation = state["installations"].get(plugin_id)
            if installation and installation["current"]["package"]["version"] == version:
                self.package_defaults(plugin_id)
                return self.get(plugin_id)
            if action == "install" and installation is not None:
                raise PluginError("Plugin is already installed", code="plugin_already_installed")
            if action != "install":
                if installation is None:
                    raise PluginError("Plugin is not installed", code="plugin_not_installed")
                self._idle_disabled(plugin_id)
                self.package_defaults(plugin_id)
            try:
                if action == "rollback":
                    previous = installation.get("previous")
                    if previous is None or previous["package"]["version"] != version:
                        raise PluginError("Requested rollback version is unavailable", code="plugin_rollback_unavailable")
                    release = self._packages.cached(previous, self._packages.approvals())
                else:
                    releases, errors = self._packages.scan(require_valid_approvals=True)
                    release = releases.get((plugin_id, version))
                    if release is None:
                        raise PluginError("Approved local release was not found", code="plugin_release_not_found", detail=errors)
                if action == "upgrade" and version_key(version) <= version_key(installation["current"]["package"]["version"]):
                    raise PluginError("Upgrade requires a newer version", code="plugin_upgrade_required")
            except PackageError as exc:
                raise PluginError(str(exc), code=exc.code) from exc
            if release["package"]["plugin_id"] != plugin_id:
                raise PluginError("Unexpected package identity", code="plugin_package_invalid")
            self._settings(plugin_id, release["package"]["defaults"], state.get("configurations", {}).get(plugin_id, {}))
            state["installations"][plugin_id] = {
                "current": release, "previous": installation["current"] if installation is not None else None,
            }
            state["enabled"][plugin_id] = False
            if plugin_id not in state["migrated"]:
                state["migrated"].append(plugin_id)
            self._write_state(state)
            self._rescan()
            return self.get(plugin_id)

    async def uninstall(self, plugin_id: str) -> dict[str, Any]:
        with self._lock:
            self._managed(plugin_id)
            state = self._mutable_state()
            if plugin_id in state["installations"]:
                self._idle_disabled(plugin_id)
                del state["installations"][plugin_id]
            state["enabled"].pop(plugin_id, None)
            if plugin_id not in state["migrated"]:
                state["migrated"].append(plugin_id)
            self._write_state(state)
            self._rescan()
            return {"plugin_id": plugin_id, "installed": False}

    @staticmethod
    def _settings(plugin_id: str, defaults: dict[str, Any], overrides: dict[str, Any]) -> dict[str, Any]:
        try:
            if not isinstance(overrides, dict):
                raise ValueError
            model = PACKAGE_SETTINGS[plugin_id].model_validate({**defaults, **overrides}, strict=True)
            return model.model_dump(mode="json")
        except (ValueError, KeyError) as exc:
            raise PluginError("Settings do not match this release", code="plugin_configuration_invalid") from exc

    def configuration(self, plugin_id: str) -> dict[str, Any]:
        with self._lock:
            self._managed(plugin_id)
            defaults = self.package_defaults(plugin_id)
            changes = self._state.get("configurations", {}).get(plugin_id, {})
            return {"plugin_id": plugin_id, "version": self.installed_version(plugin_id),
                    "values": self._settings(plugin_id, defaults, changes), "overrides": deepcopy(changes)}

    def configure(self, plugin_id: str, version: str, values: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            self._managed(plugin_id)
            self._idle_disabled(plugin_id)
            state = self._mutable_state()
            if version != self.installed_version(plugin_id):
                raise PluginError("Plugin version changed; reload first", code="plugin_version_conflict")
            defaults = self.package_defaults(plugin_id)
            self._settings(plugin_id, defaults, values)
            state.setdefault("configurations", {})[plugin_id] = deepcopy(values)
            self._write_state(state)
            return self.configuration(plugin_id)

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
                self.is_enabled(registration.manifest.plugin_id)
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
        plugin_id = binding.manifest.plugin_id
        if plugin_id in self.runtime_enabled:
            result = method(*args, **kwargs)
            return await result if inspect.isawaitable(result) else result
        with self._lock:
            registration = self._get(plugin_id)
            if not registration.manifest.enabled or registration.provider is not binding.provider:
                raise PluginError("Extension is no longer active.", code="plugin_disabled")
            generation = registration.health_generation
            self._inflight[plugin_id] = self._inflight.get(plugin_id, 0) + 1
        try:
            return await self._extension_call(method, *args, **kwargs)
        except Exception as exc:
            code = "plugin_execution_timeout" if isinstance(exc, TimeoutError) else "plugin_execution_failed"
            with self._lock:
                if registration.health_generation == generation:
                    registration.status = PluginStatus.failed
                    registration.error = {"code": code, "message": "Extension operation failed."}
            raise PluginError("Extension operation failed.", code=code) from exc
        finally:
            with self._lock:
                self._inflight[plugin_id] -= 1
                if not self._inflight[plugin_id]:
                    del self._inflight[plugin_id]
                draining = plugin_id not in self._inflight and not self._get(plugin_id).manifest.enabled
            if draining:
                await self._stop_extension(registration)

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
            "installed": True,
            "managed": manifest.plugin_id in MANAGED_PLUGIN_IDS,
            "configurable": manifest.plugin_id in PACKAGE_SETTINGS,
            "can_disable": manifest.plugin_id not in self.runtime_enabled,
            "busy": self._busy(manifest.plugin_id),
            "rollback_version": (
                self._state["installations"].get(manifest.plugin_id, {}).get("previous") or {}
            ).get("package", {}).get("version"),
        }

    def _read_state(self) -> dict[str, Any]:
        if not self.state_path.is_file():
            return {"schema_version": 2, "enabled": {}, "installations": {}, "migrated": []}
        try:
            payload = json.loads(self.state_path.read_text(encoding="utf-8"))
            if not isinstance(payload, dict) or payload.get("schema_version", 2) != 2:
                raise ValueError("Unsupported registry format")
            enabled = payload.get("enabled", {})
            installations = payload.get("installations", {})
            migrated = payload.get("migrated", [])
            if not isinstance(enabled, dict) or any(not isinstance(value, bool) for value in enabled.values()):
                raise ValueError("Invalid enabled registry")
            if not isinstance(installations, dict) or any(
                not isinstance(value, dict)
                or not isinstance(value.get("current"), dict)
                or not isinstance(value["current"].get("package"), dict)
                or not isinstance(value["current"]["package"].get("version"), str)
                or (value.get("previous") is not None and (
                    not isinstance(value["previous"], dict)
                    or not isinstance(value["previous"].get("package"), dict)
                    or not isinstance(value["previous"]["package"].get("version"), str)))
                for key, value in installations.items() if key in MANAGED_PLUGIN_IDS
            ):
                raise ValueError("Invalid installation registry")
            if not isinstance(migrated, list) or any(not isinstance(value, str) for value in migrated):
                raise ValueError("Invalid migration registry")
            if not isinstance(payload.get("configurations", {}), dict):
                raise ValueError("Invalid plugin configuration registry")
            # Unavailable implementations remain inert, including their settings and version history.
            return {**payload, "schema_version": 2, "enabled": enabled, "installations": installations, "migrated": migrated}
        except (OSError, ValueError, TypeError) as exc:
            raise PluginError("Plugin registry cannot be read safely", code="plugin_state_invalid") from exc

    def _mutable_state(self) -> dict[str, Any]:
        state = self._read_state()
        if state != self._state:
            raise PluginError("Registry changed; rescan first", code="plugin_state_changed")
        return deepcopy(state)

    def _write_state(self, state: dict[str, Any]) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        temporary: str | None = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.state_path.parent,
                                             prefix=".registry-", suffix=".tmp", delete=False) as stream:
                temporary = stream.name
                stream.write(json.dumps(state, ensure_ascii=False, indent=2) + "\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.state_path)
        except OSError as exc:
            raise PluginError("Plugin registry update failed", code="plugin_state_write_failed") from exc
        finally:
            if temporary is not None:
                with suppress(OSError):
                    Path(temporary).unlink(missing_ok=True)
        self._state = state
        self._state_error = None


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
