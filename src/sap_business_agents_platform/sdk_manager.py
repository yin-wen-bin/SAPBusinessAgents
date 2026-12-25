from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import platform
import re
import shutil
import subprocess
import sys
import threading
import time
from contextlib import nullcontext
import uuid
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from importlib import metadata
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import quote

import httpx
from packaging.version import InvalidVersion, Version
from .runtime_admission import metered


_SDK_ID = re.compile(r"^[a-z][a-z0-9-]{1,63}$")
_PROVIDER_ID = re.compile(r"^[a-z][a-z0-9-]{1,63}$")
_PYTHON_PACKAGE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_PYTHON_MODULE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]*$")
_NPM_PACKAGE = re.compile(r"^(?:@[a-z0-9._-]+/)?[a-z0-9._-]+$")
_MODEL_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_AVAILABILITY = {"active", "planned", "reserved", "reserved_blocked"}
_INTEGRATION_RESOURCE_KINDS = {"app", "mcp_server"}
_INTEGRATION_FEATURES = {
    "catalog",
    "configuredDiscovery",
    "status",
    "authentication",
    "configuration",
    "directToolCall",
}
_INTEGRATION_READINESS = {"production", "preview", "reserved", "unavailable"}


class SDKManagerError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        code: str = "sdk_manager_error",
        detail: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.detail = detail or {}


@dataclass(frozen=True, slots=True)
class SDKDefinition:
    provider_id: str
    sdk_id: str
    name: dict[str, str]
    description: dict[str, str]
    ecosystem: str
    package_name: str
    module_name: str | None
    availability: str
    declared_selectable: bool
    platforms: tuple[str, ...]
    capabilities: tuple[str, ...]
    authentication: str
    provider_implemented: bool
    live_validated: bool
    blockers: tuple[str, ...]
    project_root: str | None
    update_enabled: bool
    restart_required: bool
    integration_runtime: dict[str, Any] = field(default_factory=dict)


class SDKAdapter(Protocol):
    def installed_version(self, definition: SDKDefinition) -> str | None: ...

    async def latest_version(self, definition: SDKDefinition) -> str: ...

    async def update(self, definition: SDKDefinition, target_version: str) -> None: ...


class RuntimeProbe(Protocol):
    async def check_authentication(self, definition: SDKDefinition) -> dict[str, Any]: ...

    async def list_models(self, definition: SDKDefinition) -> dict[str, Any]: ...

    async def check_model(
        self, definition: SDKDefinition, model_id: str, workspace: Path, *, reasoning_effort: str
    ) -> dict[str, Any]: ...

    def client_version(self, definition: SDKDefinition) -> str | None: ...


class PythonPackageAdapter:
    isolated_activation = True
    def __init__(self, *, timeout_seconds: float = 30, update_timeout_seconds: int = 300) -> None:
        self.timeout_seconds = timeout_seconds
        self.update_timeout_seconds = update_timeout_seconds

    @metered('installation')
    def installed_version(self, definition: SDKDefinition) -> str | None:
        _validate_python_package(definition.package_name)
        try:
            return metadata.version(definition.package_name)
        except metadata.PackageNotFoundError:
            return None

    async def latest_version(self, definition: SDKDefinition) -> str:
        package_name = _validate_python_package(definition.package_name)
        url = f"https://pypi.org/pypi/{quote(package_name, safe='')}/json"
        try:
            async with httpx.AsyncClient(timeout=self.timeout_seconds, trust_env=False) as client:
                response = await client.get(url, headers={"Accept": "application/json"})
                response.raise_for_status()
                payload = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise SDKManagerError(
                "Could not read the latest Python package version.",
                code="sdk_registry_unavailable",
            ) from exc
        latest = str((payload.get("info") or {}).get("version") or "").strip()
        _parse_version(latest)
        return latest

    async def update(self, definition: SDKDefinition, target_version: str) -> None:
        if definition.provider_id == 'codex':
            raise SDKManagerError('Use the candidate environment update.', code='sdk_controlled_activation_required')
        package_name = _validate_python_package(definition.package_name)
        _parse_version(target_version)
        await asyncio.to_thread(
            _run_package_manager,
            [
                sys.executable,
                "-m",
                "pip",
                "install",
                "--disable-pip-version-check",
                "--upgrade",
                f"{package_name}=={target_version}",
            ],
            None,
            self.update_timeout_seconds,
        )

    async def prepare_update(self, definition, target_version, *, cache_root, progress):
        from .sdk_update import CodexPackageUpdate
        if definition.provider_id != 'codex' or definition.package_name != 'openai-codex':
            raise SDKManagerError('Unsupported staged update.',code='sdk_update_disabled')
        pipeline=CodexPackageUpdate(cache_root,install_seconds=self.update_timeout_seconds)
        bundle=await asyncio.to_thread(pipeline.prepare,target_version,progress)
        return pipeline,bundle

    async def install_prepared(self, definition, prepared, *, progress):
        if definition.provider_id == 'codex':
            raise SDKManagerError('Use the candidate environment update.', code='sdk_controlled_activation_required')
        pipeline,bundle=prepared
        return await asyncio.to_thread(pipeline.install,bundle,progress)

    def installed_runtime_version(self, definition):
        try: return metadata.version('openai-codex-cli-bin')
        except metadata.PackageNotFoundError: return None

    def installed_dependencies_consistent(self, definition):
        try:
            from packaging.requirements import Requirement
            for raw in metadata.requires(definition.package_name) or []:
                requirement=Requirement(raw)
                if requirement.marker is None or requirement.marker.evaluate():
                    if Version(metadata.version(requirement.name)) not in requirement.specifier:return False
            return True
        except (metadata.PackageNotFoundError,ValueError): return False


class NpmPackageAdapter:
    def __init__(
        self,
        repository_root: Path,
        *,
        timeout_seconds: float = 30,
        update_timeout_seconds: int = 300,
    ) -> None:
        self.repository_root = repository_root.resolve()
        self.timeout_seconds = timeout_seconds
        self.update_timeout_seconds = update_timeout_seconds

    def installed_version(self, definition: SDKDefinition) -> str | None:
        package_name = _validate_npm_package(definition.package_name)
        project_root = self._project_root(definition)
        package_path = project_root / "node_modules" / Path(*package_name.split("/")) / "package.json"
        if not package_path.is_file():
            return None
        try:
            payload = json.loads(package_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise SDKManagerError(
                "The installed npm package metadata is unreadable.",
                code="sdk_metadata_invalid",
            ) from exc
        installed = str(payload.get("version") or "").strip()
        _parse_version(installed)
        return installed

    async def latest_version(self, definition: SDKDefinition) -> str:
        package_name = _validate_npm_package(definition.package_name)
        url = f"https://registry.npmjs.org/{quote(package_name, safe='')}/latest"
        try:
            async with httpx.AsyncClient(timeout=self.timeout_seconds, trust_env=False) as client:
                response = await client.get(url, headers={"Accept": "application/json"})
                response.raise_for_status()
                payload = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise SDKManagerError(
                "Could not read the latest npm package version.",
                code="sdk_registry_unavailable",
            ) from exc
        latest = str(payload.get("version") or "").strip()
        _parse_version(latest)
        return latest

    async def update(self, definition: SDKDefinition, target_version: str) -> None:
        package_name = _validate_npm_package(definition.package_name)
        _parse_version(target_version)
        npm = shutil.which("npm.cmd") or shutil.which("npm")
        if not npm:
            raise SDKManagerError("npm is not installed.", code="sdk_package_manager_missing")
        await asyncio.to_thread(
            _run_package_manager,
            [npm, "install", "--save-exact", f"{package_name}@{target_version}"],
            self._project_root(definition),
            self.update_timeout_seconds,
        )

    def _project_root(self, definition: SDKDefinition) -> Path:
        if not definition.project_root:
            raise SDKManagerError(
                "An npm SDK must declare its project root.",
                code="sdk_definition_invalid",
            )
        candidate = (self.repository_root / definition.project_root).resolve()
        if candidate != self.repository_root and self.repository_root not in candidate.parents:
            raise SDKManagerError(
                "The npm project root is outside the repository.",
                code="sdk_definition_invalid",
            )
        if not (candidate / "package.json").is_file():
            raise SDKManagerError(
                "The npm project root has no package.json.",
                code="sdk_definition_invalid",
            )
        return candidate


class SDKManager:
    def __init__(
        self,
        definitions_path: Path,
        repository_root: Path,
        *,
        adapters: dict[str, SDKAdapter] | None = None,
        runtime_probes: dict[str, RuntimeProbe] | None = None,
        selection_path: Path | None = None,
        legacy_model: str | None = None,
    ) -> None:
        self.definitions_path = definitions_path.resolve()
        self.repository_root = repository_root.resolve()
        self.registry_default_provider_id, self.definitions = _load_definitions(
            self.definitions_path
        )
        self.adapters: dict[str, SDKAdapter] = adapters or {
            "python": PythonPackageAdapter(),
            "npm": NpmPackageAdapter(self.repository_root),
        }
        unsupported = sorted({item.ecosystem for item in self.definitions}.difference(self.adapters))
        if unsupported:
            raise SDKManagerError(
                "Unsupported SDK ecosystem(s): " + ", ".join(unsupported),
                code="sdk_definition_invalid",
            )
        self.runtime_probes = dict(runtime_probes or {})
        self.legacy_model = str(legacy_model or "").strip() or None
        self.selection_path = (
            selection_path.resolve()
            if selection_path is not None
            else (self.repository_root / ".local-data" / "sdk-runtimes" / "default.json").resolve()
        )
        self._state: dict[str, dict[str, Any]] = {}
        for item in self.definitions:
            installed = None if item.provider_id == "workbuddy" else self.adapters[item.ecosystem].installed_version(item)
            trusted_active_login = bool(
                installed
                and item.provider_id == "codex"
                and item.authentication == "existing_login"
                and item.availability == "active"
                and item.live_validated
            )
            self._state[item.sdk_id] = {
                "latest_version": None,
                "checked_at": None,
                "error": None,
                "authenticated": True if trusted_active_login else None,
                "authentication_status": (
                    "existing_login" if trusted_active_login else "not_checked"
                ),
                "authentication_error": None,
                "version_check": {"status": "not_checked", "checked_at": None, "error": None},
            }
        self._locks = {item.sdk_id: asyncio.Lock() for item in self.definitions}
        self._config_lock = threading.RLock()
        self._runtime_config = self._load_runtime_config()
        from .workbuddy_manager import WorkBuddyManager
        self.workbuddy = WorkBuddyManager(self.repository_root)
        self.authentication_service = None
        self._updates = {}
        self._updates_lock = threading.RLock()
        self._update_log_times = {}
        self._recover_workbuddy_update()
        from .workbuddy_online_update import OnlineUpdate
        self.online_update = OnlineUpdate(self)
        from .codex_activation import CodexActivation
        self.codex_activation = CodexActivation(self)

    def _recover_workbuddy_update(self):
        """Existing diagnostic receipts can block a repeat, never authorize it."""
        from itertools import islice
        directory=self.repository_root/'.local-data/sdk-update-diagnostics/codebuddy-agent-sdk'
        if not directory.exists():return
        try:
            paths=list(islice(directory.glob('*.json'),129))
            if len(paths)>128:raise ValueError('review_required')
            unresolved=[]
            for path in paths:
                if path.stat().st_size>65536:raise ValueError('receipt_invalid')
                value=json.loads(path.read_bytes())
                if not isinstance(value,dict) or value.get('operation_id')!=path.stem:raise ValueError('receipt_invalid')
                if value.get('status') in {'running','needs_review','cleanup_pending'}:unresolved.append(value)
            if not unresolved:return
            value=max(unresolved,key=lambda v:v.get('started_at',''))
            self._updates['codebuddy-agent-sdk']={**value,'status':'needs_review',
                'error':{'code':'sdk_update_outcome_unconfirmed','phase':value.get('phase','version_confirmation')}}
        except (OSError,ValueError,TypeError):
            self._updates['codebuddy-agent-sdk']={'operation_id':'review-required','status':'needs_review',
                'phase':'version_confirmation','error':{'code':'sdk_update_outcome_unconfirmed','phase':'version_confirmation'}}

    @property
    def default_provider_id(self) -> str | None:
        value = self._runtime_config.get("default_provider_id")
        return str(value) if value else None

    @property
    def configuration_revision(self) -> int:
        return int(self._runtime_config.get("revision") or 0)

    def list(self) -> list[dict[str, Any]]:
        return [self._snapshot(item) for item in self.definitions]

    def admission_status(self, provider_id: str) -> dict[str, Any]:
        """Full uncached gate for only the chosen Runtime; never display state."""
        if provider_id == "workbuddy":
            return self._snapshot(self._get_provider(provider_id), admission=True)
        return self._snapshot(self._get_provider(provider_id))

    def prepare_runtime_snapshot(self, provider_id: str) -> dict[str, Any]:
        """One full gate, not a display projection or a cross-request receipt."""
        from .runtime_admission import measure
        with measure('lock_wait'):
            self._config_lock.acquire()
        try:
            revision = self.configuration_revision
            result = self.runtime_snapshot(provider_id)
            definition = self._get_provider(provider_id)
            with measure('consistency'):
                if (self.configuration_revision != revision
                        or self.adapters[definition.ecosystem].installed_version(definition) != result['version']
                        or self._client_version(definition) != result['cli_version']):
                    raise SDKManagerError('Runtime changed during admission.', code='runtime_binding_changed')
            return result
        finally:
            self._config_lock.release()

    def installation_status(self, provider_id: str) -> dict[str, Any]:
        """Installation metadata only; never a model or execution admission."""
        definition = self._get_provider(provider_id)
        if provider_id == 'workbuddy':
            from .workbuddy_environment import WorkBuddyError
            try:
                version = self.workbuddy.environment.release()['sdk_version']
            except WorkBuddyError:
                version = None
        else:
            version = self.adapters[definition.ecosystem].installed_version(definition)
        return {'provider_id': provider_id, 'installed': version is not None, 'current_version': version}

    def save_workbuddy_site(self, service_site, expected_revision, request_id):
        prior = self.workbuddy.site_request_result(service_site, expected_revision, request_id)
        if prior:
            return prior
        if self.authentication_service:
            with self.authentication_service.configuration_change("workbuddy"):
                result = self.workbuddy.save_site(service_site, expected_revision, request_id,
                    selected=self.default_provider_id == "workbuddy")
                if result.get("changed"):
                    from .workbuddy_site import binding
                    self.authentication_service.invalidate_configuration("workbuddy", binding(result))
                return result
        return self.workbuddy.save_site(service_site, expected_revision, request_id,
                                       selected=self.default_provider_id == "workbuddy")

    def migrate_workbuddy_site(self, *, only_existing=False):
        current = self.workbuddy.site_configuration()
        # Merely starting the API/status projection must not materialize an
        # uninstalled Provider's registry inside a managed Git checkout.
        if only_existing and not self.workbuddy.environment.state_path.exists():
            return current
        if current.get("service_site_migration_required"):
            return self.save_workbuddy_site("china", 0, "initial-china-site-1")
        return current

    def apply_authentication_state(self, provider_id, account):
        """Account-dependent checks only; environment/operation evidence is preserved."""
        if provider_id == "workbuddy":
            from .workbuddy_site import assert_binding, binding
            context = assert_binding(self.workbuddy.environment.state(), account)
            def update(state):
                state.update(authenticated=account["authenticated"], authentication_status=account["status"],
                             authentication_revision=account["revision"], checked_at=account["checked_at"],
                             authentication_environment=self.workbuddy.environment.release()["environment_digest"],
                             authentication_site=binding(context),
                             error={"code": account["failure_code"]} if account.get("failure_code") else None)
                if account.get('authenticated') is True:
                    state['authentication_identity_digest'] = (account.get('confirmed_binding') or {}).get('identity_digest')
                # Preserve historical checks instead of rewriting them. A new
                # account revision is checked alongside the site before reuse.
                if account.get("changed"):
                    state["model_authentication_revision"] = account["revision"]
                    for check in state.get("models", {}).values():
                        import copy
                        state.setdefault("model_check_history", []).append(copy.deepcopy(check))
                        check.update(compatible=False, status="authentication_changed")
            self.workbuddy.environment.mutate(update)
            return
        definition = self._get_provider(provider_id)
        with self._config_lock:
            self._state[definition.sdk_id].update(authenticated=account["authenticated"],
                # This legacy value participates in model check digests. Keep
                # its original encoding; the unified projection has new labels.
                authentication_status="existing_login" if account["authenticated"] is True else account["status"], authentication_error=None)
            if account.get("changed"):
                self._provider_runtime_state(definition)["authentication_revision"] = account["revision"]
                checks = self._runtime_config.setdefault("model_checks", {})
                for key in list(checks):
                    if str(key).startswith(provider_id + ":"):
                        checks.pop(key)
                self._persist_runtime_config()

    async def check_all(self) -> list[dict[str, Any]]:
        await asyncio.gather(*(self.check(item.sdk_id) for item in self.definitions
            if item.provider_id != "workbuddy" or self.workbuddy.snapshot().get("enabled")))
        return self.list()

    async def check(self, sdk_id: str) -> dict[str, Any]:
        definition = self._get_sdk(sdk_id)
        if self.authentication_service and definition.provider_id in {"codex", "workbuddy"}:
            await self.authentication_service.check(definition.provider_id)
            if definition.provider_id == "codex":
                # Preserve the legacy explicit installation/version check too;
                # the dedicated authentication route never performs this step.
                async with self._locks[sdk_id]:
                    await self._check_version_unlocked(definition)
            return next(v for v in self.list() if v["sdk_id"] == sdk_id)
        if definition.provider_id == "workbuddy":
            await self.workbuddy.check()
            return self._snapshot(definition)
        async with self._locks[sdk_id]:
            await self._check_unlocked(definition)
            return self._snapshot(definition)

    async def check_provider(self, provider_id: str) -> dict[str, Any]:
        definition = self._get_provider(provider_id)
        return await self.check(definition.sdk_id)

    async def check_versions(self, sdk_id: str) -> dict[str, Any]:
        """Explicit package-registry read only; no auth, model, or Runtime snapshot."""
        definition = self._get_sdk(sdk_id)
        if definition.provider_id == "workbuddy":
            return await self._workbuddy_versions(definition)
        async with self._locks[sdk_id]:
            await self._check_version_unlocked(definition, legacy=False)
            state = self._state[sdk_id]
            installed = self.adapters[definition.ecosystem].installed_version(definition)
            latest = state["latest_version"]
            update=self.maintenance_status(definition.provider_id)
            adapter=self.adapters[definition.ecosystem]
            if (update and update.get('status')=='needs_review'
                    and callable(getattr(adapter,'installed_dependencies_consistent',None))
                    and adapter.installed_dependencies_consistent(definition)):
                cli=adapter.installed_runtime_version(definition)
                applied=installed==update.get('target_version') and cli==update.get('expected_cli')
                self._update_progress(definition,update['operation_id'],status='completed' if applied else 'failed',
                    phase='restart_pending' if applied and definition.restart_required else 'version_confirmation',
                    outcome='installed' if applied else 'reviewed',cleanup_complete=True,
                    previous_error=update.get('error'),error=None if applied else update.get('error'),
                    observed_versions={'sdk':installed,'cli':cli})
            return {"provider_id": definition.provider_id, "sdk_id": sdk_id,
                    "current_version": installed, "latest_version": latest,
                    "update_enabled": definition.update_enabled,
                    "update_available": bool(installed and latest and _parse_version(latest) > _parse_version(installed)),
                    "version_check": dict(state["version_check"]),
                    "update_status":self.maintenance_status(definition.provider_id)}

    def models(self, provider_id: str) -> dict[str, Any]:
        if provider_id == "workbuddy":
            return self.workbuddy.models()
        definition = self._get_provider(provider_id)
        catalog = self._catalog(definition)
        models = [self._decorate_model(definition, item) for item in catalog.get("models", [])]
        selected_model = self._provider_runtime_state(definition)["default_model_id"]
        if selected_model and not any(item["model_id"] == selected_model for item in models):
            models.append(
                {
                    "model_id": selected_model,
                    "display_name": selected_model,
                    "is_sdk_default": False,
                    "input_modalities": [],
                    "default_reasoning_effort": None,
                    "supported_reasoning_efforts": [],
                    "service_tiers": [],
                    "upgrade_target": None,
                    "upgrade_message": None,
                    "catalog_sdk_version": catalog.get("sdk_version"),
                    "catalog_cli_version": catalog.get("cli_version"),
                    "retired": True,
                    "selected": True,
                    "check_status": "retired",
                    "selectable": False,
                    "check": None,
                }
            )
        return {
            "provider_id": provider_id,
            "sdk_version": catalog.get("sdk_version"),
            "cli_version": catalog.get("cli_version"),
            "catalog_digest": catalog.get("catalog_digest"),
            "model_catalog_complete": bool(catalog.get("model_catalog_complete")),
            "catalog_status": self._catalog_status(definition),
            "captured_at": catalog.get("captured_at"),
            "error": catalog.get("error"),
            "default_model_id": selected_model,
            "items": models,
        }

    async def refresh_models(self, provider_id: str) -> dict[str, Any]:
        if self.authentication_service:
            async with self.authentication_service.use(provider_id, self.authentication_service.bind(provider_id, {})):
                return await self._refresh_models(provider_id)
        return await self._refresh_models(provider_id)

    async def _refresh_models(self, provider_id: str) -> dict[str, Any]:
        if provider_id == "workbuddy":
            return await self.workbuddy.refresh_models()
        definition = self._get_provider(provider_id)
        async with self._locks[definition.sdk_id]:
            probe = self.runtime_probes.get(provider_id)
            list_models = getattr(probe, "list_models", None)
            if not callable(list_models):
                raise SDKManagerError(
                    "This Agent Runtime cannot discover models.",
                    code="model_catalog_unavailable",
                )
            installed = self.adapters[definition.ecosystem].installed_version(definition)
            if not installed:
                raise SDKManagerError("The SDK is not installed.", code="sdk_not_installed")
            try:
                result = await list_models(definition)
                raw_models = result.get("models") if isinstance(result, dict) else None
                if not isinstance(raw_models, list):
                    raise ValueError("The Runtime model catalog is invalid.")
                normalized: list[dict[str, Any]] = []
                seen: set[str] = set()
                for raw in raw_models:
                    item = _normalize_model(raw)
                    if item is None:
                        continue
                    model_id = item["model_id"]
                    if model_id in seen:
                        raise ValueError("The Runtime model catalog contains duplicate ids.")
                    seen.add(model_id)
                    normalized.append(item)
                cli_version = self._client_version(definition)
                complete = not bool(result.get("next_cursor"))
                digest = _stable_digest(
                    {
                        "provider_id": provider_id,
                        "sdk_version": installed,
                        "cli_version": cli_version,
                        "models": normalized,
                        "complete": complete,
                    }
                )
                catalog = {
                    "provider_id": provider_id,
                    "sdk_version": installed,
                    "cli_version": cli_version,
                    "catalog_digest": digest,
                    "model_catalog_complete": complete,
                    "captured_at": _timestamp(),
                    "models": normalized,
                    "error": None,
                }
            except Exception as exc:
                catalog = {
                    **self._catalog(definition),
                    "captured_at": _timestamp(),
                    "error": {
                        "code": str(getattr(exc, "code", "model_catalog_unavailable")),
                        "message": str(exc) or type(exc).__name__,
                    },
                }
                self._runtime_config.setdefault("model_catalogs", {})[provider_id] = catalog
                self._persist_runtime_config()
                raise SDKManagerError(
                    "Could not read the Runtime model catalog.",
                    code="model_catalog_unavailable",
                ) from exc
            self._runtime_config.setdefault("model_catalogs", {})[provider_id] = catalog
            runtime_state = self._provider_runtime_state(definition)
            model_ids = {item["model_id"] for item in normalized}
            requested = self.legacy_model if provider_id == self.registry_default_provider_id else None
            if runtime_state.get("model_source") == "environment_migration" and requested:
                if requested in model_ids:
                    runtime_state["legacy_model_error"] = None
                else:
                    runtime_state["legacy_model_error"] = "legacy_model_unsupported"
            elif not runtime_state.get("default_model_id"):
                if requested:
                    if requested in model_ids:
                        runtime_state["default_model_id"] = requested
                        runtime_state["model_source"] = "environment_migration"
                        runtime_state["legacy_model_error"] = None
                    else:
                        runtime_state["legacy_model_error"] = "legacy_model_unsupported"
                else:
                    defaults = [item for item in normalized if item.get("is_sdk_default")]
                    if len(defaults) == 1:
                        runtime_state["default_model_id"] = defaults[0]["model_id"]
                        runtime_state["model_source"] = "sdk_default"
            self._persist_runtime_config()
            return self.models(provider_id)

    async def check_model(self, provider_id: str, model_id: str, reasoning_effort: str | None = None, request_id: str | None = None) -> dict[str, Any]:
        if self.authentication_service:
            async with self.authentication_service.use(provider_id, self.authentication_service.bind(provider_id, {})):
                return await self._check_model(provider_id, model_id, reasoning_effort, request_id)
        return await self._check_model(provider_id, model_id, reasoning_effort, request_id)

    async def _check_model(self, provider_id: str, model_id: str, reasoning_effort: str | None = None, request_id: str | None = None) -> dict[str, Any]:
        if provider_id == "workbuddy":
            return await self.workbuddy.check_model(model_id, reasoning_effort, request_id=request_id)
        definition = self._get_provider(provider_id)
        model_id = _validate_model_id(model_id)
        async with self._locks[definition.sdk_id]:
            model = self._catalog_model(definition, model_id)
            effort, _ = self.reasoning_configuration(provider_id, model_id, reasoning_effort)
            probe = self.runtime_probes.get(provider_id)
            check_model = getattr(probe, "check_model", None)
            if not callable(check_model):
                raise SDKManagerError(
                    "This Agent Runtime cannot check model compatibility.",
                    code="runtime_model_check_unavailable",
                )
            parameters = inspect.signature(check_model).parameters
            if "reasoning_effort" not in parameters and not any(p.kind == inspect.Parameter.VAR_KEYWORD for p in parameters.values()):
                raise SDKManagerError("This Runtime adapter cannot send explicit reasoning effort.", code="runtime_reasoning_effort_unsupported")
            workspace = (
                self.selection_path.parent
                / "probes"
                / provider_id
                / f"{_stable_digest(model_id)[:12]}-{uuid.uuid4().hex[:12]}"
            )
            workspace.mkdir(parents=True, exist_ok=True)
            installed = self.adapters[definition.ecosystem].installed_version(definition)
            catalog = self._catalog(definition)
            try:
                result = await check_model(definition, model_id, workspace, reasoning_effort=effort)
            except Exception as exc:
                result = {
                    "compatible": False,
                    "status": str(getattr(exc, "code", "runtime_model_probe_failed")),
                    "probe_diagnostics": getattr(exc, "probe_diagnostics", None),
                    "error": {
                        "code": str(getattr(exc, "code", "runtime_model_probe_failed")),
                        "message": str(exc) or type(exc).__name__,
                    },
                }
            finally:
                shutil.rmtree(workspace, ignore_errors=True)
            if result.get("compatible") is True:
                self._update_authentication_state(
                    definition,
                    authenticated=True,
                    status="existing_login",
                    error=None,
                )
            elif result.get("status") == "runtime_model_authentication_failed":
                self._update_authentication_state(
                    definition,
                    authenticated=False,
                    status="login_required",
                    error=result.get("error"),
                )
            runtime_state = self._provider_runtime_state(definition)
            record = {
                "provider_id": provider_id,
                "model_id": model_id,
                "reasoning_effort": effort,
                "status": str(result.get("status") or "runtime_model_probe_failed"),
                "compatible": result.get("compatible") is True,
                "sdk_version": installed,
                "cli_version": self._client_version(definition),
                "platform": _platform_key(),
                "provider_configuration_digest": _definition_digest(definition),
                "catalog_digest": catalog.get("catalog_digest"),
                "authentication_status": (
                    self._state[definition.sdk_id].get("authentication_status")
                ),
                "authentication_revision": int(
                    runtime_state.get("authentication_revision") or 0
                ),
                "checked_at": _timestamp(),
                "error": result.get("error"),
            }
            record["check_digest"] = _stable_digest(
                {key: value for key, value in record.items() if key != "checked_at"}
            )
            # Observed timings are not part of the compatibility binding.
            if isinstance(result.get("probe_diagnostics"), dict):
                record["probe_diagnostics"] = result["probe_diagnostics"]
            self._runtime_config.setdefault("model_checks", {})[
                self._model_check_key(provider_id, model_id, effort)
            ] = record
            self._persist_runtime_config()
            decorated = self._decorate_model(definition, model)
            return {"provider_id": provider_id, "item": decorated, "check": record}

    def reasoning_configuration(
        self, provider_id: str, model_id: str, requested: str | None = None,
    ) -> tuple[str | None, str]:
        """Resolve an explicit SDK-supported value; never inherit a CLI global default."""
        if provider_id == "workbuddy":
            if requested is not None:
                raise SDKManagerError("WorkBuddy reasoning is controlled by its SDK.", code="workbuddy_reasoning_effort_sdk_default")
            return None, "sdk_default"
        definition = self._get_provider(provider_id)
        model = self._catalog_model(definition, model_id)
        saved = self._provider_runtime_state(definition).get("model_reasoning_efforts", {}).get(model_id)
        value = requested if requested is not None else saved
        source = "system_settings" if value is not None else "sdk_default"
        if value is None:
            value = model.get("default_reasoning_effort")
        if not isinstance(value, str) or value not in model.get("supported_reasoning_efforts", []):
            raise SDKManagerError("Select a supported reasoning effort from the current model catalog.",
                                  code="runtime_reasoning_effort_invalid")
        return value, source

    async def _check_for_model_save(
        self, definition: SDKDefinition, model_id: str, effort: str | None = None
    ) -> dict[str, Any]:
        check = self._current_model_check(definition, model_id, effort)
        if check and check.get("status") == "runtime_model_probe_timeout":
            raise SDKManagerError(
                "Compatibility is unconfirmed. Run the compatibility check again before saving.",
                code="runtime_model_probe_timeout",
            )
        if not check or check.get("compatible") is not True:
            check = (await self.check_model(definition.provider_id, model_id, effort))["check"]
        return check

    async def set_reasoning_effort(self, provider_id: str, model_id: str, reasoning_effort: str) -> dict[str, Any]:
        definition = self._get_provider(provider_id)
        model_id = _validate_model_id(model_id)
        effort, _ = self.reasoning_configuration(provider_id, model_id, reasoning_effort)
        check = await self._check_for_model_save(definition, model_id, effort)
        if check.get("compatible") is not True:
            raise SDKManagerError("The selected model and reasoning effort did not pass compatibility checks.",
                                  code=str(check.get("status") or "runtime_model_incompatible"))
        with self._config_lock:
            # Revalidate after the asynchronous probe: catalog/authentication may have changed.
            self.reasoning_configuration(provider_id, model_id, effort)
            current_check = self._current_model_check(definition, model_id, effort)
            if not current_check or current_check.get("compatible") is not True:
                raise SDKManagerError("Repeat the compatibility check.", code="runtime_model_check_required")
            state = self._provider_runtime_state(definition)
            state.setdefault("model_reasoning_efforts", {})[model_id] = effort
            state["updated_at"] = _timestamp()
            self._persist_runtime_config()
        return self.models(provider_id)

    async def set_default_model(self, provider_id: str, model_id: str) -> dict[str, Any]:
        if self.authentication_service:
            async with self.authentication_service.use(provider_id, self.authentication_service.bind(provider_id, {})):
                return await self._set_default_model(provider_id, model_id)
        return await self._set_default_model(provider_id, model_id)

    async def _set_default_model(self, provider_id: str, model_id: str) -> dict[str, Any]:
        if provider_id == "workbuddy":
            await self.workbuddy.set_default_model(model_id)
            return self._snapshot(self._get_provider(provider_id))
        definition = self._get_provider(provider_id)
        model_id = _validate_model_id(model_id)
        self._catalog_model(definition, model_id)
        check = await self._check_for_model_save(definition, model_id)
        if check.get("compatible") is not True:
            error = check.get("error") or {}
            raise SDKManagerError(
                str(error.get("message") or "The selected model is not compatible."),
                code=str(error.get("code") or check.get("status") or "runtime_model_incompatible"),
                detail={"provider_id": provider_id, "model_id": model_id},
            )
        with self._config_lock:
            runtime_state = self._provider_runtime_state(definition)
            runtime_state["default_model_id"] = model_id
            runtime_state["model_source"] = "system_settings"
            runtime_state["legacy_model_error"] = None
            runtime_state["updated_at"] = _timestamp()
            self._persist_runtime_config()
        return self._snapshot(definition)

    def set_enabled(self, provider_id: str, enabled: bool) -> dict[str, Any]:
        if enabled and self.authentication_service:
            self.authentication_service.assert_binding(provider_id, self.authentication_service.bind(provider_id, {}))
        if provider_id == "workbuddy":
            self.workbuddy.set_enabled(enabled)
            return self._snapshot(self._get_provider(provider_id))
        definition = self._get_provider(provider_id)
        with self._config_lock:
            if enabled:
                snapshot = self._snapshot(definition)
                if not snapshot["can_enable"]:
                    raise SDKManagerError(
                        "The Agent Runtime has not passed all enablement gates.",
                        code="runtime_not_selectable",
                        detail={"provider_id": provider_id, "blockers": snapshot["blockers"]},
                    )
            runtime_state = self._provider_runtime_state(definition)
            runtime_state["enabled"] = bool(enabled)
            runtime_state["updated_at"] = _timestamp()
            if not enabled and self.default_provider_id == provider_id:
                self._runtime_config["default_provider_id"] = None
            self._persist_runtime_config()
        return self._snapshot(definition)

    async def recover_update(self, sdk_id: str, parent_id: str, *, expected_target_version: str | None = None, retry_of: str | None = None, action: str = 'continue', request_id: str | None = None):
        definition = self._get_sdk(sdk_id)
        if definition.provider_id == 'codex':
            if retry_of is not None:raise SDKManagerError('Original operation required.',code='sdk_update_request_conflict')
            return await self.codex_activation.recover(definition,parent_id,expected_target_version,action=action,request_id=request_id)
        if action!='continue' or request_id is not None:
            raise SDKManagerError('Recovery action is not supported for this SDK.',code='sdk_update_recovery_unsupported')
        if sdk_id != 'codebuddy-agent-sdk':
            raise SDKManagerError('Recovery is not supported for this SDK.', code='sdk_update_recovery_unsupported')
        return await self.online_update.submit_recovery(definition, parent_id, expected_target_version, retry_of=retry_of)

    async def update(self, sdk_id: str, *, expected_target_version: str | None = None, request_id: str | None = None) -> dict[str, Any]:
        definition=self._get_sdk(sdk_id)
        provider_id=definition.provider_id
        if provider_id=='workbuddy':
            return await self.online_update.submit(definition, expected_target_version or self._state[sdk_id].get('latest_version'),
                                                   **({'request_id':request_id} if request_id is not None else {}))
        if provider_id=='codex' and getattr(self.adapters[definition.ecosystem],'isolated_activation',False):
            target=expected_target_version or self._state[sdk_id].get('latest_version')
            if not target:
                await self._check_version_unlocked(definition,legacy=False)
                target=self._state[sdk_id].get('latest_version')
            return await self.codex_activation.submit(definition,target,request_id)
        if provider_id=='codex' and callable(getattr(self.adapters[definition.ecosystem],'prepare_update',None)):
            return await self._update_staged(definition)
        if self.authentication_service:
            # Installation may precede authentication: protect mutation, not sign-in eligibility.
            async with self.authentication_service.sdk_maintenance(provider_id):
                return await self._update(sdk_id)
        return await self._update(sdk_id)

    def maintenance_status(self, provider_id):
        definition=self._get_provider(provider_id)
        if provider_id=='codex' and hasattr(self,'codex_activation'):
            recorded=self.codex_activation.status()
            if recorded is not None:return recorded
        with self._updates_lock:
            recorded = _copy_json(self._updates.get(definition.sdk_id))
        if provider_id == 'workbuddy' and recorded and recorded.get('status') in {'failed','rolled_back'}:
            from .workbuddy_update_recovery import with_current_offer
            return with_current_offer(self, recorded)
        return recorded

    def _update_progress(self, definition, operation_id, **change):
        from .startup_control import atomic
        allowed={'status','phase','target_version','before_version','expected_cli','downloaded_bytes','total_bytes',
                 'filename','cache_reused','cleanup_complete','process_id','process_identity','error','previous_error','outcome','observed_versions','candidate_environment_digest'}
        with self._updates_lock:
            state=self._updates.get(definition.sdk_id)
            if not state or state['operation_id']!=operation_id:return
            previous=(state.get('phase'),state.get('status'))
            state.update({k:v for k,v in change.items() if k in allowed})
            state['updated_at']=_timestamp()
            # Live progress is separate from display/admission fingerprints.
            # Persist a bounded, sanitized diagnostic receipt, not an installer
            # job protocol or an authorization/cache for a future execution.
            now=time.monotonic()
            if previous!=(state.get('phase'),state.get('status')) or now-self._update_log_times.get(operation_id,0)>=5:
                directory=self.repository_root/'.local-data/sdk-update-diagnostics'/definition.sdk_id
                atomic(directory/(operation_id+'.json'),state)
                self._update_log_times[operation_id]=now

    async def _await_update(self, awaitable):
        task=asyncio.create_task(awaitable)
        cancelled=False
        while True:
            try:
                result=await asyncio.shield(task)
                break
            except asyncio.CancelledError:
                cancelled=True
                if task.done():
                    result=task.result()
                    break
        if cancelled:raise asyncio.CancelledError
        return result

    def _workbuddy_updater(self):
        from .workbuddy_sdk_update import WorkBuddyPackageUpdate
        from .sdk_update import sha
        inputs=self.workbuddy.environment.state().get('installation') or {}
        python=Path(inputs.get('python',''))
        if not python.is_file() or sha(python)!=inputs.get('python_sha256'):
            raise SDKManagerError('Independent bootstrap is not confirmed.',code='workbuddy_installation_input_changed')
        release=self.workbuddy.environment.release()
        return WorkBuddyPackageUpdate(self.repository_root/'.local-data/sdk-update-cache/workbuddy',
            repository=self.repository_root,python=python,worker=Path(release['directory'])/release['worker'])

    async def _workbuddy_versions(self,definition):
        from packaging.version import Version
        async with self._locks[definition.sdk_id]:
            try:
                release=await asyncio.to_thread(self.workbuddy.environment.release)
            except (SDKManagerError,OSError,ValueError):
                release={}
            state=self._state[definition.sdk_id]
            try:
                latest=await self.adapters[definition.ecosystem].latest_version(definition)
                version=Version(latest)
                if version.is_prerelease or version.is_devrelease or version.local:
                    raise SDKManagerError('No supported stable target.',code='workbuddy_update_target_unsupported')
                state.update(latest_version=str(version),version_check={'status':'checked','checked_at':_timestamp(),'error':None})
            except (SDKManagerError,ValueError) as exc:
                state.update(latest_version=None,version_check={'status':'failed','checked_at':_timestamp(),
                    'error':{'code':getattr(exc,'code','sdk_registry_unavailable'),'phase':'version_check'}})
            installed=release.get('sdk_version');latest=state['latest_version']
            supported=bool(self.workbuddy.environment.state().get('installation')) and _platform_key() in definition.platforms
            return {'provider_id':'workbuddy','sdk_id':definition.sdk_id,'current_version':installed,
                'environment_digest':release.get('environment_digest') or self.workbuddy.environment.state().get('environment_digest'),
                'cli_version':release.get('cli_version'),'latest_version':latest,'version_check':_copy_json(state['version_check']),
                'update_enabled':definition.update_enabled and supported,'update_preparation_supported':supported,
                'update_activation_automatic':True,'update_supported':supported,'version_check_supported':True,
                'update_available':bool(installed and latest and Version(latest)>Version(installed)),
                'update_status':self.maintenance_status('workbuddy')}

    async def _update_workbuddy(self,definition,*,expected_target_version=None):
        from .workbuddy_sdk_update import source_binding
        sdk_id=definition.sdk_id
        if not definition.update_enabled:raise SDKManagerError('Update disabled.',code='sdk_update_disabled')
        with self._updates_lock:
            prior=self._updates.get(sdk_id,{})
            if prior.get('status') in {'running','cleanup_pending','needs_review'}:
                raise SDKManagerError('Review original candidate first.',code='sdk_update_outcome_unconfirmed')
            operation_id='update_'+uuid.uuid4().hex
            self._updates[sdk_id]={'operation_id':operation_id,'status':'running','phase':'version_check',
                                  'started_at':_timestamp(),'cleanup_complete':True}
        emit=lambda **v:self._update_progress(definition,operation_id,**v)
        try:
            versions=await self._workbuddy_versions(definition)
            if versions['version_check']['status']=='failed':
                raise SDKManagerError('Available version unknown.',code=versions['version_check']['error']['code'])
            if not versions['update_available']:raise SDKManagerError('SDK is current.',code='sdk_already_current')
            if expected_target_version is not None and _parse_version(expected_target_version)!=_parse_version(versions['latest_version']):
                raise SDKManagerError('Selected target changed; review versions again.',code='sdk_update_binding_changed',detail={'phase':'version_check'})
            updater=await asyncio.to_thread(self._workbuddy_updater);binding=source_binding(self.workbuddy.environment.state())
            if binding['environment_digest']!=versions['environment_digest']:
                raise SDKManagerError('Environment changed during version review.',code='sdk_update_binding_changed')
            emit(target_version=versions['latest_version'],before_version=versions['current_version'],phase='downloading')
            bundle=await self._await_update(asyncio.to_thread(updater.prepare,versions['latest_version'],emit))
            guard=self.authentication_service.sdk_maintenance('workbuddy') if self.authentication_service else nullcontext()
            emit(phase='waiting_maintenance')
            async with guard:
                if self.workbuddy.supervisor.active or self.workbuddy.supervisor.queued or self.workbuddy.supervisor.pending():
                    raise SDKManagerError('WorkBuddy is active.',code='runtime_authentication_busy')
                if source_binding(self.workbuddy.environment.state())!=binding:
                    raise SDKManagerError('Binding changed during download.',code='sdk_update_binding_changed')
                receipt=await self._await_update(asyncio.to_thread(updater.prepare_candidate,bundle,binding,emit,operation_id=operation_id))
                if source_binding(self.workbuddy.environment.state())!=binding:
                    raise SDKManagerError('Binding changed while preparing candidate.',code='sdk_update_binding_changed')
                emit(status='needs_review',phase='version_confirmation',outcome='candidate_prepared',cleanup_complete=True,
                     candidate_environment_digest=receipt['environment_digest'],
                     observed_versions={'sdk':receipt['sdk_version'],'cli':receipt['cli_version']},
                     error={'code':'workbuddy_update_evidence_required','phase':'version_confirmation'})
                return {**versions,'update_status':self.maintenance_status('workbuddy'),
                        'maintenance_kind':'upgrade_candidate','candidate_environment_digest':receipt['environment_digest'],
                        'activated':False,'restart_required':False}
        except BaseException as exc:
            current=self.maintenance_status('workbuddy') or {}
            phase=getattr(exc,'detail',{}).get('phase',current.get('phase','version_check'))
            code=getattr(exc,'code','sdk_update_interrupted' if isinstance(exc,asyncio.CancelledError) else 'sdk_update_failed')
            uncertain=phase in {'installation','cleanup','version_confirmation'}
            emit(status='needs_review' if uncertain else 'failed',phase=phase,
                 outcome='candidate_unconfirmed' if uncertain else 'not_installed',error={'code':code,'phase':phase})
            raise

    async def _update_staged(self, definition):
        sdk_id=definition.sdk_id;adapter=self.adapters[definition.ecosystem]
        if not definition.update_enabled:raise SDKManagerError('Update disabled.',code='sdk_update_disabled')
        with self._updates_lock:
            prior=self._updates.get(sdk_id,{})
            if prior.get('status') in {'running','cleanup_pending','needs_review'}:
                raise SDKManagerError('Review the original maintenance operation.',code='sdk_update_outcome_unconfirmed' if prior.get('status')=='needs_review' else 'sdk_update_busy')
            operation_id='update_'+uuid.uuid4().hex
            self._updates[sdk_id]={'operation_id':operation_id,'status':'running','phase':'version_check',
                                  'started_at':_timestamp(),'cleanup_complete':True}
        emit=lambda **values:self._update_progress(definition,operation_id,**values)
        mutated=False
        try:
            async with self._locks[sdk_id]:
                await self._check_version_unlocked(definition,legacy=False)
                before=adapter.installed_version(definition)
                target=self._state[sdk_id]['latest_version']
                if not before:raise SDKManagerError('SDK not installed.',code='sdk_not_installed')
                if not target:raise SDKManagerError('Available version unknown.',code='sdk_registry_unavailable')
                if _parse_version(target)<=_parse_version(before):raise SDKManagerError('SDK is current.',code='sdk_already_current')
            emit(target_version=target,before_version=before,phase='downloading')
            prepared=await self._await_update(adapter.prepare_update(definition,target,
                cache_root=self.repository_root/'.local-data/sdk-update-cache/codex',progress=emit))
            emit(phase='waiting_maintenance')
            guard=self.authentication_service.sdk_maintenance(definition.provider_id) if self.authentication_service else nullcontext()
            async with guard:
                async with self._locks[sdk_id]:
                    # Keep the original complete preflight, but freeze the
                    # explicitly selected target instead of silently upgrading
                    # to a newer publication during the download.
                    await self._check_unlocked(definition)
                    if adapter.installed_version(definition)!=before:
                        raise SDKManagerError('Installation changed.',code='sdk_update_binding_changed')
                    if self._state[sdk_id]['version_check']['status']=='failed':
                        raise SDKManagerError('Version recheck failed.',code='sdk_registry_unavailable')
                    emit(phase='local_resolution')
                    def installation_progress(**values):
                        nonlocal mutated
                        if values.get('phase')=='installation':mutated=True
                        emit(**values)
                    receipt=await self._await_update(adapter.install_prepared(definition,prepared,progress=installation_progress))
                    emit(phase='version_confirmation',expected_cli=receipt['expected_cli'])
                    after=adapter.installed_version(definition)
                    cli=adapter.installed_runtime_version(definition)
                    if (after!=target or cli!=receipt['expected_cli']
                            or callable(getattr(adapter,'installed_dependencies_consistent',None)) and not adapter.installed_dependencies_consistent(definition)):
                        raise SDKManagerError('Installed SDK/runtime differs from the selected target.',code='sdk_update_not_applied',detail={'phase':'version_confirmation'})
                    emit(status='completed',phase='restart_pending' if definition.restart_required else 'completed',
                         outcome='installed',cleanup_complete=True,observed_versions={'sdk':after,'cli':cli})
                    result=self._snapshot(definition)
                    return {**result,'updated_from':before,'updated_to':after,'update_status':self.maintenance_status(definition.provider_id)}
        except BaseException as exc:
            current=self.maintenance_status(definition.provider_id) or {}
            phase=getattr(exc,'detail',{}).get('phase',current.get('phase','version_check'))
            code=getattr(exc,'code','sdk_update_interrupted' if isinstance(exc,asyncio.CancelledError) else 'sdk_update_failed')
            emit(status='needs_review' if mutated else 'failed',phase=phase,
                 outcome='unknown' if mutated else 'not_installed',error={'code':code,'phase':phase})
            if isinstance(exc,SDKManagerError):
                raise SDKManagerError(str(exc),code=exc.code,detail={**exc.detail,'phase':phase,'outcome':'unknown' if mutated else 'not_installed'}) from exc
            raise

    async def _update(self, sdk_id: str) -> dict[str, Any]:
        definition = self._get_sdk(sdk_id)
        if definition.provider_id == "workbuddy":
            # The independent installer predates the shared flat SDK response.
            # Retain that maintenance entry point, not an online-upgrade claim.
            result = await self.workbuddy.update()
            if isinstance(result.get("item"), dict):
                return {**result["item"], "restart_required": bool(result.get("restart_required")),
                        "maintenance_kind": "environment_repair"}
            return result
        if not definition.update_enabled:
            raise SDKManagerError("This SDK cannot be updated here.", code="sdk_update_disabled")
        async with self._locks[sdk_id]:
            await self._check_unlocked(definition)
            before = self.adapters[definition.ecosystem].installed_version(definition)
            latest = self._state[sdk_id]["latest_version"]
            if before is None:
                raise SDKManagerError("The SDK is not installed.", code="sdk_not_installed")
            if not latest:
                code = (self._state[sdk_id].get("version_check", {}).get("error") or {}).get("code", "sdk_registry_unavailable")
                raise SDKManagerError("Could not confirm the available SDK version.", code=code,
                                      detail={"phase": "version_check"})
            if _parse_version(latest) <= _parse_version(before):
                raise SDKManagerError("The SDK is already up to date.", code="sdk_already_current")
            try:
                installation = asyncio.create_task(self.adapters[definition.ecosystem].update(definition, latest))
                try:
                    await asyncio.shield(installation)
                except asyncio.CancelledError:
                    # Package managers run in a thread. A disconnected caller
                    # must not release maintenance while that thread mutates.
                    try:
                        await asyncio.shield(installation)
                    finally:
                        raise
            except SDKManagerError as exc:
                raise SDKManagerError(str(exc), code=exc.code, detail={"phase": "installation"}) from exc
            after = self.adapters[definition.ecosystem].installed_version(definition)
            if after is None or _parse_version(after) < _parse_version(latest):
                raise SDKManagerError(
                    "The package manager finished but the target version is not installed.",
                    code="sdk_update_not_applied",
                    detail={"phase": "version_confirmation"},
                )
            self._state[sdk_id].update(
                latest_version=latest,
                checked_at=_timestamp(),
                error=None,
            )
            snapshot = self._snapshot(definition)
            snapshot["updated_from"] = before
            snapshot["updated_to"] = after
            return snapshot

    def set_default(self, provider_id: str) -> dict[str, Any]:
        definition = self._get_provider(provider_id)
        snapshot = self.admission_status(provider_id) if provider_id == "workbuddy" else self._snapshot(definition)
        if not snapshot["selectable"]:
            raise SDKManagerError(
                "The selected Agent Runtime has not passed all availability gates.",
                code="runtime_not_selectable",
                detail={"provider_id": provider_id, "blockers": snapshot["blockers"]},
            )
        with self._config_lock:
            self._runtime_config["default_provider_id"] = provider_id
            self._persist_runtime_config()
        return self._snapshot(definition)

    def runtime_snapshot(self, provider_id: str | None = None) -> dict[str, Any]:
        snapshot = self._runtime_snapshot(provider_id)
        return self.authentication_service.bind(snapshot["provider_id"], snapshot) if self.authentication_service else snapshot

    def _runtime_snapshot(self, provider_id: str | None = None) -> dict[str, Any]:
        selected = provider_id or self.default_provider_id
        if selected == "workbuddy":
            return self.workbuddy.runtime_snapshot()
        if not selected:
            raise SDKManagerError(
                "No default Agent Runtime is configured.",
                code="runtime_default_not_configured",
            )
        definition = self._get_provider(selected)
        snapshot = self._snapshot(definition)
        if not snapshot["selectable"]:
            raise SDKManagerError(
                "The selected Agent Runtime is not ready for new tasks.",
                code="runtime_not_selectable",
                detail={"provider_id": selected, "blockers": snapshot["blockers"]},
            )
        runtime_state = self._provider_runtime_state(definition)
        check = self._current_model_check(definition)
        effort, effort_source = self.reasoning_configuration(selected, str(runtime_state.get("default_model_id")))
        return {
            "provider_id": definition.provider_id,
            "sdk_id": definition.sdk_id,
            "version": snapshot["current_version"],
            "cli_version": snapshot["cli_version"],
            "model": runtime_state.get("default_model_id"),
            "model_source": runtime_state.get("model_source"),
            "reasoning_effort": effort,
            "reasoning_effort_source": effort_source,
            "model_catalog_digest": snapshot.get("model_catalog_digest"),
            "model_check_digest": check.get("check_digest") if check else None,
            "runtime_configuration_revision": self.configuration_revision,
            "configuration_digest": _stable_digest({"provider": _definition_digest(definition), "model": runtime_state.get("default_model_id"), "reasoning_effort": effort}),
            "capabilities": list(definition.capabilities),
            "integration_runtime": _copy_json(definition.integration_runtime),
            "selected_at": _timestamp(),
        }

    def runtime_snapshot_for_model(self, provider_id: str, model_id: str) -> dict[str, Any]:
        snapshot = self._runtime_snapshot_for_model(provider_id, model_id)
        return self.authentication_service.bind(provider_id, snapshot) if self.authentication_service else snapshot

    def _runtime_snapshot_for_model(self, provider_id: str, model_id: str) -> dict[str, Any]:
        """Bind a checked task model without mutating the user's system default."""
        if provider_id == "workbuddy":
            return self.workbuddy.runtime_snapshot(model_id)
        definition = self._get_provider(provider_id)
        snapshot = self._snapshot(definition)
        blockers = [str(value) for value in snapshot["blockers"]
                    if not str(value).startswith("runtime_model_")
                    and str(value) != "legacy_model_unsupported"]
        if blockers or not snapshot.get("enabled") or not definition.declared_selectable:
            raise SDKManagerError("The Agent Runtime is not ready for new tasks.",
                                  code="runtime_not_selectable", detail={"blockers": blockers})
        self._catalog_model(definition, model_id)
        effort, effort_source = self.reasoning_configuration(provider_id, model_id)
        check = self._current_model_check(definition, model_id)
        if not check or check.get("compatible") is not True:
            raise SDKManagerError("Check this model's compatibility in system settings first.",
                                  code="runtime_model_check_required")
        binding = {
            "provider_id": provider_id, "sdk_id": definition.sdk_id,
            "version": snapshot["current_version"], "cli_version": snapshot["cli_version"],
            "model": model_id, "model_source": "agent_sample_discovery",
            "reasoning_effort": effort, "reasoning_effort_source": effort_source,
            "model_catalog_digest": snapshot.get("model_catalog_digest"),
            "model_check_digest": check.get("check_digest"),
            "runtime_configuration_revision": self.configuration_revision,
            "capabilities": list(definition.capabilities),
            "selected_at": _timestamp(),
        }
        binding["configuration_digest"] = hashlib.sha256(json.dumps(
            {"provider": _definition_digest(definition), "model": model_id,
             "reasoning_effort": effort,
             "catalog": binding["model_catalog_digest"], "check": binding["model_check_digest"]},
            sort_keys=True, separators=(",", ":"),
        ).encode("utf-8")).hexdigest()
        return binding

    async def _check_version_unlocked(self, definition: SDKDefinition, *, legacy=True) -> None:
        state = self._state[definition.sdk_id]
        try:
            latest = await self.adapters[definition.ecosystem].latest_version(definition)
        except SDKManagerError as exc:
            checked_at = _timestamp()
            state["latest_version"] = None
            if legacy:
                state.update(checked_at=checked_at, error={"code": exc.code, "message": str(exc)})
            state["version_check"] = {"status": "failed", "checked_at": checked_at,
                                      "error": {"code": exc.code, "phase": "version_check"}}
        else:
            checked_at = _timestamp()
            state["latest_version"] = latest
            if legacy:
                state.update(checked_at=checked_at, error=None)
            state["version_check"] = {"status": "checked", "checked_at": checked_at, "error": None}

    async def _check_unlocked(self, definition: SDKDefinition) -> None:
        await self._check_version_unlocked(definition)

        if definition.authentication == "not_configured" or not definition.provider_implemented:
            self._update_authentication_state(
                definition,
                authenticated=None,
                status="not_configured",
                error=None,
            )
            return
        probe = self.runtime_probes.get(definition.provider_id)
        if probe is None:
            self._update_authentication_state(
                definition,
                authenticated=False,
                status="failed",
                error={
                    "code": "runtime_probe_unavailable",
                    "message": "No runtime authentication probe is registered.",
                },
            )
            return
        try:
            result = await probe.check_authentication(definition)
        except Exception as exc:
            self._update_authentication_state(
                definition,
                authenticated=False,
                status="failed",
                error={
                    "code": str(getattr(exc, "code", "runtime_authentication_check_failed")),
                    "message": str(exc) or type(exc).__name__,
                },
            )
            return
        authenticated = result.get("authenticated")
        self._update_authentication_state(
            definition,
            authenticated=authenticated if isinstance(authenticated, bool) else None,
            status=str(result.get("status") or "checked"),
            error=result.get("error"),
        )

    def _update_authentication_state(
        self,
        definition: SDKDefinition,
        *,
        authenticated: bool | None,
        status: str,
        error: Any,
    ) -> None:
        state = self._state[definition.sdk_id]
        previous = (state.get("authenticated"), state.get("authentication_status"))
        current = (authenticated, status)
        state.update(
            authenticated=authenticated,
            authentication_status=status,
            authentication_error=error,
        )
        if previous == current:
            return
        runtime_state = self._provider_runtime_state(definition)
        runtime_state["authentication_revision"] = (
            int(runtime_state.get("authentication_revision") or 0) + 1
        )
        prefix = f"{definition.provider_id}:"
        checks = self._runtime_config.setdefault("model_checks", {})
        for key in [value for value in checks if str(value).startswith(prefix)]:
            checks.pop(key, None)
        self._persist_runtime_config()

    @metered('status')
    def _snapshot(self, definition: SDKDefinition, *, admission=False) -> dict[str, Any]:
        value = (self.workbuddy.snapshot(definition, selected=self.default_provider_id == "workbuddy", admission=True)
                 if admission and definition.provider_id == "workbuddy" else self._snapshot_raw(definition))
        if self.authentication_service:
            authentication = self.authentication_service.view(definition.provider_id)
            value["authentication"] = authentication
            active = authentication.get("operation", {}).get("status") if authentication.get("operation") else None
            if active in {"queued", "running", "waiting_authentication", "cancelling", "cleanup_pending"} or authentication["status"] in {"signed_out", "expired", "check_failed"}:
                code = "runtime_authentication_operation_active" if active in {"queued", "running", "waiting_authentication", "cancelling", "cleanup_pending"} else "runtime_authentication_check_required"
                value["blockers"] = list(dict.fromkeys([*value.get("blockers", []), code]))
                value.update(selectable=False, can_enable=False)
        return value

    def _snapshot_raw(self, definition: SDKDefinition) -> dict[str, Any]:
        if definition.provider_id == "workbuddy":
            value=self.workbuddy.snapshot(definition, selected=self.default_provider_id == "workbuddy")
            version=self._state[definition.sdk_id]
            supported=bool(value.get('can_update')) and value.get('platform_supported') is True
            value.update(latest_version=version.get('latest_version'),version_check=version.get('version_check'),
                         validated_target_version=value.get('current_version') if value.get('sdk_integration',{}).get('status')=='certified' else None,
                         update_preparation_supported=supported,update_activation_automatic=True,version_check_supported=True,
                         update_supported=supported,
                         update_enabled=definition.update_enabled and supported,
                         update_status=self.maintenance_status('workbuddy'))
            if value.get('current_version') and value.get('latest_version'):
                value['update_available']=_parse_version(value['latest_version'])>_parse_version(value['current_version'])
            return value
        adapter = self.adapters[definition.ecosystem]
        installed = adapter.installed_version(definition)
        state = self._state[definition.sdk_id]
        latest = state["latest_version"]
        update_available = bool(
            installed and latest and _parse_version(latest) > _parse_version(installed)
        )
        platform_key = _platform_key()
        platform_supported = platform_key in definition.platforms
        base_blockers = list(definition.blockers)
        if installed is None:
            base_blockers.append("sdk_not_installed")
        if not platform_supported:
            base_blockers.append("platform_not_supported")
        if not definition.provider_implemented:
            base_blockers.append("provider_not_implemented")
        if not definition.live_validated:
            base_blockers.append("free_query_live_acceptance_required")
        if state["authenticated"] is False:
            base_blockers.append("authentication_unavailable")
        elif state["authenticated"] is None and definition.declared_selectable:
            base_blockers.append("authentication_not_checked")
        base_blockers = list(dict.fromkeys(base_blockers))
        runtime_state = self._provider_runtime_state(definition)
        enabled = bool(runtime_state.get("enabled"))
        model_id = runtime_state.get("default_model_id")
        catalog_status = self._catalog_status(definition)
        model_status = "not_configured"
        model_ready = False
        if model_id:
            if catalog_status == "not_loaded":
                model_status = "catalog_required"
            elif catalog_status == "stale":
                model_status = "catalog_stale"
            elif catalog_status == "incomplete":
                model_status = "catalog_incomplete"
            elif not self._has_catalog_model(definition, str(model_id)):
                model_status = "retired"
            else:
                check = self._current_model_check(definition)
                if check and check.get("compatible") is True:
                    model_status = "compatible"
                    model_ready = True
                elif check:
                    model_status = str(check.get("status") or "incompatible")
                else:
                    model_status = "check_required"
        blockers = list(base_blockers)
        if definition.declared_selectable:
            if not enabled:
                blockers.append("runtime_disabled")
            if catalog_status == "unavailable":
                blockers.append("runtime_model_catalog_unavailable")
            elif model_status == "not_configured":
                blockers.append("runtime_model_not_configured")
            elif model_status == "catalog_required":
                blockers.append("runtime_model_catalog_required")
            elif model_status == "catalog_stale":
                blockers.append("runtime_model_catalog_stale")
            elif model_status == "catalog_incomplete":
                blockers.append("runtime_model_catalog_incomplete")
            elif model_status == "retired":
                blockers.append("runtime_model_retired")
            elif not model_ready:
                blockers.append("runtime_model_check_required")
        blockers = list(dict.fromkeys(blockers))
        base_ready = not base_blockers
        can_enable = bool(definition.declared_selectable and base_ready and model_ready)
        selectable = bool(
            definition.declared_selectable
            and enabled
            and base_ready
            and model_ready
        )
        probe = self.runtime_probes.get(definition.provider_id)
        return {
            "provider_id": definition.provider_id,
            "sdk_id": definition.sdk_id,
            "name": definition.name,
            "description": definition.description,
            "ecosystem": definition.ecosystem,
            "package_name": definition.package_name,
            "module_name": definition.module_name,
            "installed": installed is not None,
            "current_version": installed,
            "cli_version": self._client_version(definition),
            "version": installed,
            "latest_version": latest,
            "version_check": dict(state["version_check"]),
            "update_available": update_available,
            "update_enabled": definition.update_enabled,
            "restart_required": definition.restart_required,
            "checked_at": state["checked_at"],
            "check_status": (
                "failed"
                if state["error"]
                else ("checked" if state["checked_at"] else "not_checked")
            ),
            "error": state["error"],
            "authenticated": state["authenticated"],
            "authentication_status": state["authentication_status"],
            "authentication_error": state["authentication_error"],
            "platform": platform_key,
            "platform_supported": platform_supported,
            "platforms": list(definition.platforms),
            "capabilities": list(definition.capabilities),
            "integration_runtime": _copy_json(definition.integration_runtime),
            "availability": definition.availability,
            "enabled": enabled,
            "can_enable": can_enable,
            "selectable": selectable,
            "selected": definition.provider_id == self.default_provider_id,
            "default_model_id": model_id,
            "model_source": runtime_state.get("model_source"),
            "model_status": model_status,
            "model_catalog_status": catalog_status,
            "model_catalog_complete": bool(self._catalog(definition).get("model_catalog_complete")),
            "model_catalog_digest": self._catalog(definition).get("catalog_digest"),
            "model_count": len(self._catalog(definition).get("models", [])),
            "model_discovery_supported": callable(getattr(probe, "list_models", None)),
            "model_check_supported": callable(getattr(probe, "check_model", None)),
            "runtime_configuration_revision": self.configuration_revision,
            "blockers": blockers,
            "provider_implemented": definition.provider_implemented,
            "live_validated": definition.live_validated,
            "configuration_digest": _definition_digest(definition),
        }

    def _get_sdk(self, sdk_id: str) -> SDKDefinition:
        for definition in self.definitions:
            if definition.sdk_id == sdk_id:
                return definition
        raise SDKManagerError("Unknown SDK.", code="sdk_not_found")

    def _get_provider(self, provider_id: str) -> SDKDefinition:
        for definition in self.definitions:
            if definition.provider_id == provider_id:
                return definition
        raise SDKManagerError("Unknown Agent Runtime.", code="runtime_not_found")

    def _load_runtime_config(self) -> dict[str, Any]:
        initial = self._initial_runtime_config()
        if not self.selection_path.is_file():
            return initial
        try:
            payload = json.loads(self.selection_path.read_text(encoding="utf-8"))
            if payload.get("schema_version") == 1:
                selected = str(payload.get("provider_id") or "")
                self._get_provider(selected)
                initial["default_provider_id"] = selected
                initial["providers"][selected]["enabled"] = True
                return initial
            if payload.get("schema_version") != 2:
                return initial
            selected = payload.get("default_provider_id")
            if selected is not None:
                self._get_provider(str(selected))
            providers = payload.get("providers")
            catalogs = payload.get("model_catalogs")
            checks = payload.get("model_checks")
            if not isinstance(providers, dict) or not isinstance(catalogs, dict) or not isinstance(checks, dict):
                return initial
            initial.update(
                revision=max(0, int(payload.get("revision") or 0)),
                default_provider_id=str(selected) if selected else None,
                model_catalogs=catalogs,
                model_checks=checks,
            )
            for definition in self.definitions:
                value = providers.get(definition.provider_id)
                if isinstance(value, dict):
                    initial["providers"][definition.provider_id].update(
                        enabled=value.get("enabled") is True,
                        default_model_id=(str(value.get("default_model_id")) if value.get("default_model_id") else None),
                        model_source=(str(value.get("model_source")) if value.get("model_source") else None),
                        model_reasoning_efforts=(dict(value.get("model_reasoning_efforts")) if isinstance(value.get("model_reasoning_efforts"), dict) else {}),
                        legacy_model_error=(str(value.get("legacy_model_error")) if value.get("legacy_model_error") else None),
                        authentication_revision=max(
                            0, int(value.get("authentication_revision") or 0)
                        ),
                        updated_at=value.get("updated_at"),
                    )
            return initial
        except (OSError, ValueError, TypeError, json.JSONDecodeError, SDKManagerError):
            return initial

    def _initial_runtime_config(self) -> dict[str, Any]:
        providers: dict[str, dict[str, Any]] = {}
        for definition in self.definitions:
            is_default = definition.provider_id == self.registry_default_provider_id
            providers[definition.provider_id] = {
                "enabled": is_default,
                "default_model_id": self.legacy_model if is_default else None,
                "model_source": "environment_migration" if is_default and self.legacy_model else None,
                "legacy_model_error": None,
                "authentication_revision": 0,
                "updated_at": None,
            }
        return {
            "schema_version": 2,
            "revision": 0,
            "default_provider_id": self.registry_default_provider_id,
            "providers": providers,
            "model_catalogs": {},
            "model_checks": {},
            "updated_at": None,
        }

    def _persist_runtime_config(self) -> None:
        with self._config_lock:
            self._runtime_config["schema_version"] = 2
            self._runtime_config["revision"] = self.configuration_revision + 1
            self._runtime_config["updated_at"] = _timestamp()
            self.selection_path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.selection_path.with_suffix(".tmp")
            temporary.write_text(
                json.dumps(self._runtime_config, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            temporary.replace(self.selection_path)

    def _provider_runtime_state(self, definition: SDKDefinition) -> dict[str, Any]:
        providers = self._runtime_config.setdefault("providers", {})
        return providers.setdefault(
            definition.provider_id,
            {
                "enabled": False,
                "default_model_id": None,
                "model_source": None,
                "legacy_model_error": None,
                "authentication_revision": 0,
                "updated_at": None,
            },
        )

    def _catalog(self, definition: SDKDefinition) -> dict[str, Any]:
        value = self._runtime_config.setdefault("model_catalogs", {}).get(definition.provider_id)
        return value if isinstance(value, dict) else {}

    def _catalog_status(self, definition: SDKDefinition) -> str:
        probe = self.runtime_probes.get(definition.provider_id)
        if not callable(getattr(probe, "list_models", None)):
            return "unavailable"
        catalog = self._catalog(definition)
        if not catalog:
            return "not_loaded"
        if catalog.get("error"):
            return "stale" if catalog.get("models") else "failed"
        installed = self.adapters[definition.ecosystem].installed_version(definition)
        if catalog.get("sdk_version") != installed or catalog.get("cli_version") != self._client_version(definition):
            return "stale"
        if not catalog.get("model_catalog_complete"):
            return "incomplete"
        return "ready"

    def _catalog_model(self, definition: SDKDefinition, model_id: str) -> dict[str, Any]:
        if self._catalog_status(definition) != "ready":
            raise SDKManagerError(
                "A complete current model catalog is required.",
                code="runtime_model_catalog_required",
            )
        for item in self._catalog(definition).get("models", []):
            if item.get("model_id") == model_id:
                return item
        raise SDKManagerError(
            "The selected model is not in the current Runtime catalog.",
            code="runtime_model_not_registered",
        )

    def _has_catalog_model(self, definition: SDKDefinition, model_id: str) -> bool:
        return any(
            item.get("model_id") == model_id
            for item in self._catalog(definition).get("models", [])
            if isinstance(item, dict)
        )

    def _model_check_key(self, provider_id: str, model_id: str, reasoning_effort: str) -> str:
        return f"{provider_id}:{model_id}:{reasoning_effort}"

    @metered('model')
    def _current_model_check(
        self, definition: SDKDefinition, model_id: str | None = None, reasoning_effort: str | None = None
    ) -> dict[str, Any] | None:
        selected = model_id or self._provider_runtime_state(definition).get("default_model_id")
        if not selected:
            return None
        try:
            effort, _ = self.reasoning_configuration(definition.provider_id, str(selected), reasoning_effort)
        except SDKManagerError:
            return None
        value = self._runtime_config.setdefault("model_checks", {}).get(
            self._model_check_key(definition.provider_id, str(selected), effort)
        )
        if not isinstance(value, dict):
            return None
        catalog = self._catalog(definition)
        expected = {
            "reasoning_effort": effort,
            "sdk_version": self.adapters[definition.ecosystem].installed_version(definition),
            "cli_version": self._client_version(definition),
            "platform": _platform_key(),
            "provider_configuration_digest": _definition_digest(definition),
            "catalog_digest": catalog.get("catalog_digest"),
            "authentication_status": self._state[definition.sdk_id].get(
                "authentication_status"
            ),
            "authentication_revision": int(
                self._provider_runtime_state(definition).get("authentication_revision")
                or 0
            ),
        }
        if any(value.get(key) != expected_value for key, expected_value in expected.items()):
            return None
        return value

    def _decorate_model(self, definition: SDKDefinition, item: dict[str, Any]) -> dict[str, Any]:
        from .model_compatibility_view import projection
        model_id = str(item.get("model_id") or "")
        try:
            effort, effort_source = self.reasoning_configuration(definition.provider_id, model_id)
            effort_error = None
        except SDKManagerError as exc:
            effort, effort_source, effort_error = None, None, exc.code
        check = self._current_model_check(definition, model_id)
        check_status = (
            str(check.get("status") or "incompatible")
            if check
            else "check_required"
        )
        return {
            **item,
            "reasoning_effort": effort,
            "reasoning_effort_source": effort_source,
            "reasoning_effort_error": effort_error,
            "saved_reasoning_effort": self._provider_runtime_state(definition).get("model_reasoning_efforts", {}).get(model_id),
            "catalog_sdk_version": self._catalog(definition).get("sdk_version"),
            "catalog_cli_version": self._catalog(definition).get("cli_version"),
            "retired": False,
            "selected": self._provider_runtime_state(definition).get("default_model_id") == model_id,
            "check_status": check_status,
            "selectable": bool(
                self._catalog_status(definition) == "ready"
                and check
                and check.get("compatible") is True
            ),
            "check": check,
            "compatibility_applicability": projection(
                check=check or {}, current=check is not None,
                authenticated=self._state[definition.sdk_id].get("authenticated"),
                ready=self._catalog_status(definition) == "ready" and effort_error is None),
        }

    @metered('client_version')
    def _client_version(self, definition: SDKDefinition) -> str | None:
        probe = self.runtime_probes.get(definition.provider_id)
        method = getattr(probe, "client_version", None)
        if not callable(method):
            return None
        try:
            value = method(definition)
        except Exception:
            return None
        return str(value) if value else None


def _load_definitions(path: Path) -> tuple[str, list[SDKDefinition]]:
    if not path.exists():
        return "codex", []
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SDKManagerError("Cannot load the SDK registry.", code="sdk_definition_invalid") from exc
    if payload.get("schema_version") == 1:
        return _load_legacy_definitions(payload)
    schema_version = payload.get("schemaVersion")
    if schema_version not in {2, 3} or not isinstance(payload.get("providers"), list):
        raise SDKManagerError("The SDK registry schema is invalid.", code="sdk_definition_invalid")
    default_provider_id = str(payload.get("defaultProviderId") or "")
    definitions: list[SDKDefinition] = []
    seen_sdks: set[str] = set()
    seen_providers: set[str] = set()
    for raw in payload["providers"]:
        if not isinstance(raw, dict):
            raise SDKManagerError("An SDK definition is invalid.", code="sdk_definition_invalid")
        provider_id = str(raw.get("providerId") or "")
        sdk_id = str(raw.get("sdkId") or "")
        ecosystem = str(raw.get("ecosystem") or "")
        package_name = str(raw.get("packageName") or "")
        module_name = str(raw.get("moduleName") or "") or None
        availability = str(raw.get("availability") or "")
        if (
            not _PROVIDER_ID.fullmatch(provider_id)
            or provider_id in seen_providers
            or not _SDK_ID.fullmatch(sdk_id)
            or sdk_id in seen_sdks
        ):
            raise SDKManagerError(
                "A provider or SDK id is invalid or duplicated.",
                code="sdk_definition_invalid",
            )
        if ecosystem not in {"python", "npm"}:
            raise SDKManagerError("An SDK ecosystem is invalid.", code="sdk_definition_invalid")
        if ecosystem == "python":
            _validate_python_package(package_name)
            if module_name and not _PYTHON_MODULE.fullmatch(module_name):
                raise SDKManagerError("Invalid Python module name.", code="sdk_definition_invalid")
        else:
            _validate_npm_package(package_name)
        if availability not in _AVAILABILITY:
            raise SDKManagerError("SDK availability is invalid.", code="sdk_definition_invalid")
        name = raw.get("name")
        description = raw.get("description")
        platforms = raw.get("platforms")
        capabilities = raw.get("capabilities")
        blockers = raw.get("blockers", [])
        if not _localized(name) or not _localized(description):
            raise SDKManagerError("SDK text must be bilingual.", code="sdk_definition_invalid")
        if not _string_list(platforms) or not _string_list(capabilities) or not _string_list(blockers, allow_empty=True):
            raise SDKManagerError("SDK lists are invalid.", code="sdk_definition_invalid")
        seen_sdks.add(sdk_id)
        seen_providers.add(provider_id)
        definitions.append(
            SDKDefinition(
                provider_id=provider_id,
                sdk_id=sdk_id,
                name=dict(name),
                description=dict(description),
                ecosystem=ecosystem,
                package_name=package_name,
                module_name=module_name,
                availability=availability,
                declared_selectable=raw.get("selectable") is True,
                platforms=tuple(str(item) for item in platforms),
                capabilities=tuple(str(item) for item in capabilities),
                authentication=str(raw.get("authentication") or "not_configured"),
                provider_implemented=raw.get("providerImplemented") is True,
                live_validated=raw.get("liveValidated") is True,
                blockers=tuple(str(item) for item in blockers),
                project_root=str(raw.get("projectRoot")) if raw.get("projectRoot") else None,
                update_enabled=raw.get("updateEnabled") is True,
                restart_required=raw.get("restartRequired") is True,
                integration_runtime=_load_integration_runtime(
                    raw.get("integrationRuntime"),
                    required=schema_version == 3,
                ),
            )
        )
    if default_provider_id not in seen_providers:
        raise SDKManagerError(
            "The default provider is not registered.",
            code="sdk_definition_invalid",
        )
    return default_provider_id, definitions


def _load_legacy_definitions(payload: dict[str, Any]) -> tuple[str, list[SDKDefinition]]:
    raw_sdks = payload.get("sdks")
    if not isinstance(raw_sdks, list) or not raw_sdks:
        raise SDKManagerError("The SDK registry schema is invalid.", code="sdk_definition_invalid")
    definitions: list[SDKDefinition] = []
    for index, raw in enumerate(raw_sdks):
        if not isinstance(raw, dict):
            raise SDKManagerError("An SDK definition is invalid.", code="sdk_definition_invalid")
        sdk_id = str(raw.get("sdk_id") or "")
        ecosystem = str(raw.get("ecosystem") or "")
        package_name = str(raw.get("package_name") or "")
        if not _SDK_ID.fullmatch(sdk_id) or ecosystem not in {"python", "npm"}:
            raise SDKManagerError("An SDK definition is invalid.", code="sdk_definition_invalid")
        provider_id = "codex" if index == 0 else sdk_id.removesuffix("-sdk")
        definitions.append(
            SDKDefinition(
                provider_id=provider_id,
                sdk_id=sdk_id,
                name=dict(raw.get("name") or {}),
                description=dict(raw.get("description") or {}),
                ecosystem=ecosystem,
                package_name=package_name,
                module_name="openai_codex" if sdk_id == "codex-python-sdk" else None,
                availability="active" if index == 0 else "planned",
                declared_selectable=index == 0,
                platforms=("windows",),
                capabilities=("planning", "resume", "structured_output"),
                authentication="existing_login",
                provider_implemented=index == 0,
                live_validated=index == 0,
                blockers=(),
                project_root=str(raw.get("project_root")) if raw.get("project_root") else None,
                update_enabled=raw.get("update_enabled") is True,
                restart_required=raw.get("restart_required") is True,
                integration_runtime=_disabled_integration_runtime(),
            )
        )
    return definitions[0].provider_id, definitions


def _localized(value: Any) -> bool:
    return isinstance(value, dict) and all(
        str(value.get(locale) or "").strip() for locale in ("zh", "en")
    )


def _load_integration_runtime(value: Any, *, required: bool) -> dict[str, Any]:
    if value is None and not required:
        return _disabled_integration_runtime()
    if not isinstance(value, dict):
        raise SDKManagerError(
            "Integration Runtime configuration is invalid.",
            code="sdk_definition_invalid",
        )
    adapter_id = value.get("adapterId")
    if adapter_id is not None and not _PROVIDER_ID.fullmatch(str(adapter_id)):
        raise SDKManagerError(
            "Integration Runtime adapter id is invalid.",
            code="sdk_definition_invalid",
        )
    resource_kinds = value.get("resourceKinds")
    features = value.get("features")
    blockers = value.get("blockers", [])
    readiness = str(value.get("readiness") or "")
    if (
        not _string_list(resource_kinds, allow_empty=True)
        or not set(resource_kinds).issubset(_INTEGRATION_RESOURCE_KINDS)
        or not isinstance(features, dict)
        or set(features) != _INTEGRATION_FEATURES
        or any(not isinstance(features[name], bool) for name in _INTEGRATION_FEATURES)
        or str(value.get("credentialOwner") or "") != "runtime"
        or readiness not in _INTEGRATION_READINESS
        or not _string_list(blockers, allow_empty=True)
    ):
        raise SDKManagerError(
            "Integration Runtime capability declaration is invalid.",
            code="sdk_definition_invalid",
        )
    return {
        "adapter_id": str(adapter_id) if adapter_id is not None else None,
        "resource_kinds": [str(item) for item in resource_kinds],
        "features": {
            "catalog": features["catalog"],
            "configured_discovery": features["configuredDiscovery"],
            "status": features["status"],
            "authentication": features["authentication"],
            "configuration": features["configuration"],
            "direct_tool_call": features["directToolCall"],
        },
        "credential_owner": "runtime",
        "readiness": readiness,
        "blockers": [str(item) for item in blockers],
    }


def _disabled_integration_runtime() -> dict[str, Any]:
    return {
        "adapter_id": None,
        "resource_kinds": [],
        "features": {
            "catalog": False,
            "configured_discovery": False,
            "status": False,
            "authentication": False,
            "configuration": False,
            "direct_tool_call": False,
        },
        "credential_owner": "runtime",
        "readiness": "unavailable",
        "blockers": ["integration_adapter_not_configured"],
    }


def _copy_json(value: Any) -> Any:
    return json.loads(json.dumps(value, ensure_ascii=False))


def _string_list(value: Any, *, allow_empty: bool = False) -> bool:
    return (
        isinstance(value, list)
        and (allow_empty or bool(value))
        and all(isinstance(item, str) and item.strip() for item in value)
        and len(value) == len(set(value))
    )


def _validate_python_package(value: str) -> str:
    if not _PYTHON_PACKAGE.fullmatch(value):
        raise SDKManagerError("Invalid Python package name.", code="sdk_definition_invalid")
    return value


def _validate_npm_package(value: str) -> str:
    if not _NPM_PACKAGE.fullmatch(value):
        raise SDKManagerError("Invalid npm package name.", code="sdk_definition_invalid")
    return value


def _parse_version(value: str) -> Version:
    try:
        return Version(value)
    except InvalidVersion as exc:
        raise SDKManagerError("Invalid SDK version.", code="sdk_version_invalid") from exc


def _run_package_manager(command: list[str], cwd: Path | None, timeout_seconds: int) -> None:
    try:
        completed = subprocess.run(
            command,
            cwd=cwd,
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            shell=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise SDKManagerError("The SDK update timed out.", code="sdk_update_timeout") from exc
    except OSError as exc:
        raise SDKManagerError(
            "The package manager could not start.",
            code="sdk_package_manager_failed",
        ) from exc
    if completed.returncode != 0:
        raise SDKManagerError(
            f"The package manager exited with code {completed.returncode}.",
            code="sdk_package_manager_failed",
        )


def _platform_key() -> str:
    if sys.platform == "win32":
        return "windows"
    architecture = platform.machine().lower()
    normalized_arch = "arm64" if architecture in {"arm64", "aarch64"} else "x64"
    if sys.platform == "darwin":
        return f"darwin-{normalized_arch}"
    if sys.platform.startswith("linux"):
        return f"linux-{normalized_arch}"
    return f"{sys.platform}-{normalized_arch}"


def _definition_digest(definition: SDKDefinition) -> str:
    payload = json.dumps(asdict(definition), sort_keys=True, ensure_ascii=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _validate_model_id(value: str) -> str:
    normalized = str(value or "").strip()
    if not _MODEL_ID.fullmatch(normalized):
        raise SDKManagerError("Invalid Runtime model id.", code="runtime_model_id_invalid")
    return normalized


def _stable_digest(value: Any) -> str:
    payload = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _normalize_model(raw: Any) -> dict[str, Any] | None:
    if hasattr(raw, "model_dump"):
        raw = raw.model_dump(mode="json")
    if not isinstance(raw, dict) or raw.get("hidden") is True:
        return None
    model_id = _validate_model_id(str(raw.get("id") or raw.get("model") or ""))
    efforts: list[str] = []
    for value in raw.get("supported_reasoning_efforts") or raw.get("supportedReasoningEfforts") or []:
        if isinstance(value, dict):
            effort = value.get("reasoning_effort") or value.get("reasoningEffort")
        else:
            effort = value
        if effort and str(effort) not in efforts:
            efforts.append(str(effort))
    tiers: list[str] = []
    for value in raw.get("service_tiers") or raw.get("serviceTiers") or []:
        tier = value.get("id") if isinstance(value, dict) else value
        if tier and str(tier) not in tiers:
            tiers.append(str(tier))
    upgrade_info = raw.get("upgrade_info") or raw.get("upgradeInfo")
    if not isinstance(upgrade_info, dict):
        upgrade_info = {}
    upgrade_target = raw.get("upgrade") or upgrade_info.get("model")
    upgrade_message = (
        upgrade_info.get("migration_markdown")
        or upgrade_info.get("migrationMarkdown")
        or upgrade_info.get("upgrade_copy")
        or upgrade_info.get("upgradeCopy")
    )
    return {
        "model_id": model_id,
        "display_name": str(raw.get("display_name") or raw.get("displayName") or model_id),
        "is_sdk_default": raw.get("is_default") is True or raw.get("isDefault") is True,
        "input_modalities": [str(value) for value in raw.get("input_modalities") or raw.get("inputModalities") or []],
        "default_reasoning_effort": (
            str(raw.get("default_reasoning_effort") or raw.get("defaultReasoningEffort"))
            if raw.get("default_reasoning_effort") or raw.get("defaultReasoningEffort")
            else None
        ),
        "supported_reasoning_efforts": efforts,
        "service_tiers": tiers,
        "upgrade_target": str(upgrade_target) if upgrade_target else None,
        "upgrade_message": str(upgrade_message).strip() if upgrade_message else None,
    }


def _timestamp() -> str:
    return datetime.now(UTC).isoformat()
