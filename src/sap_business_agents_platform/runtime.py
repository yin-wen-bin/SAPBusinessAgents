from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import json
import subprocess
from importlib import metadata
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from pathlib import Path
from time import monotonic
from typing import Any, Iterator

from .sdk_manager import SDKDefinition, SDKManager


class RuntimeUnavailableError(RuntimeError):
    def __init__(self, message: str, *, code: str = "runtime_unavailable",
                 probe_diagnostics: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.probe_diagnostics = probe_diagnostics


class CodexRuntimeProbe:
    def __init__(self, *, timeout_seconds: float = 10.0, model_timeout_seconds: float = 20.0,
                 compatibility_timeout_seconds: float = 120.0) -> None:
        self.timeout_seconds = timeout_seconds
        self.model_timeout_seconds = model_timeout_seconds
        self.compatibility_timeout_seconds = compatibility_timeout_seconds

    def client_version(self, definition: SDKDefinition) -> str | None:
        del definition
        try:
            return metadata.version("openai-codex-cli-bin")
        except metadata.PackageNotFoundError:
            return None

    async def list_models(self, definition: SDKDefinition) -> dict[str, Any]:
        del definition
        try:
            from openai_codex import AsyncCodex
        except ImportError as exc:
            raise RuntimeUnavailableError(
                "The Codex Python SDK is not installed.", code="sdk_not_installed"
            ) from exc
        async with AsyncCodex() as codex:
            response = await asyncio.wait_for(
                codex.models(include_hidden=False), timeout=self.model_timeout_seconds
            )
        return {
            "models": [item.model_dump(mode="json") for item in response.data],
            "next_cursor": response.next_cursor,
        }

    async def check_model(
        self, definition: SDKDefinition, model_id: str, workspace: Path, *, reasoning_effort: str
    ) -> dict[str, Any]:
        del definition
        try:
            from openai_codex import ApprovalMode, Sandbox
        except ImportError as exc:
            raise RuntimeUnavailableError(
                "The Codex Python SDK is not installed.", code="sdk_not_installed"
            ) from exc

        from .codex_planner import _agent_authoring_codex

        # One deadline for the whole probe. The SDK's run() includes remote
        # connection setup; it does not expose separate network/inference times.
        started = phase_start = monotonic()
        phase = "sdk_connect"
        timings: dict[str, int] = {}
        budget = asyncio.timeout(self.compatibility_timeout_seconds)
        failed_phase = None

        def expired() -> bool:
            # Also catch slow synchronous setup or a client suppressing cancellation.
            return budget.expired() or monotonic() - started >= self.compatibility_timeout_seconds

        def advance(next_phase: str) -> None:
            nonlocal phase, phase_start
            if next_phase != "cleanup" and expired():
                raise TimeoutError
            now = monotonic()
            timings[phase] = round((now - phase_start) * 1000)
            phase, phase_start = next_phase, now

        def diagnostics() -> dict[str, Any]:
            now = monotonic()
            return {
                "phase": failed_phase or phase,
                "timeout_seconds": self.compatibility_timeout_seconds,
                "elapsed_ms": round((now - started) * 1000),
                "timings_ms": {**timings, phase: round((now - phase_start) * 1000)},
            }

        async def verify(codex: Any) -> None:
            advance("session_start")
            thread = await codex.thread_start(
                cwd=str(workspace),
                ephemeral=True,
                model=model_id,
                sandbox=Sandbox.read_only,
                approval_mode=ApprovalMode.deny_all,
                developer_instructions=(
                    "This is a compatibility probe. Do not use tools, inspect files, "
                    "or access any external system. Return only the requested JSON."
                ),
            )
            advance("model_response")
            result = await thread.run(
                'Return exactly {"status":"ok"}.',
                effort=reasoning_effort,
                output_schema={
                    "type": "object",
                    "properties": {"status": {"type": "string", "const": "ok"}},
                    "required": ["status"],
                    "additionalProperties": False,
                },
            )
            advance("validation")
            payload = json.loads(result.final_response or "{}")
            if payload != {"status": "ok"}:
                raise RuntimeUnavailableError(
                    "The model probe returned an invalid response.",
                    code="runtime_model_probe_invalid_response",
                )

        try:
            async with budget, _agent_authoring_codex(workspace) as codex:
                try:
                    await verify(codex)
                except (Exception, asyncio.CancelledError):
                    failed_phase = phase
                    raise
                finally:
                    advance("cleanup")
            if expired():
                raise TimeoutError
        except TimeoutError as exc:
            detail = diagnostics()
            detail["timeout_source"] = "platform" if expired() else "sdk"
            raise RuntimeUnavailableError(
                "The compatibility check timed out. Compatibility is unconfirmed.",
                code="runtime_model_probe_timeout", probe_diagnostics=detail,
            ) from exc
        except RuntimeUnavailableError as exc:
            exc.probe_diagnostics = diagnostics()
            raise
        except Exception as exc:
            message = str(exc) or type(exc).__name__
            lowered = message.lower()
            if isinstance(exc, json.JSONDecodeError):
                code = "runtime_model_probe_invalid_response"
            elif "requires a newer version" in lowered or "upgrade" in lowered:
                code = "runtime_model_incompatible"
            elif any(value in lowered for value in ("not available", "not found", "permission", "access")):
                code = "runtime_model_access_unavailable"
            elif any(value in lowered for value in ("login", "authentication", "unauthorized")):
                code = "runtime_model_authentication_failed"
            else:
                code = "runtime_model_probe_failed"
            raise RuntimeUnavailableError(message, code=code, probe_diagnostics=diagnostics()) from exc
        return {"compatible": True, "status": "compatible", "error": None,
                "probe_diagnostics": {**diagnostics(), "phase": "completed"}}

    async def check_authentication(self, definition: SDKDefinition) -> dict[str, Any]:
        del definition
        installed = importlib.util.find_spec("openai_codex") is not None
        if not installed:
            return {
                "authenticated": False,
                "status": "sdk_not_installed",
                "error": {
                    "code": "sdk_not_installed",
                    "message": "The Codex Python SDK is not installed.",
                },
            }
        try:
            from codex_cli_bin import bundled_codex_path

            process = await asyncio.create_subprocess_exec(
                str(bundled_codex_path()),
                "login",
                "status",
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            try:
                await asyncio.wait_for(
                    process.communicate(), timeout=self.timeout_seconds
                )
            except TimeoutError:
                process.kill()
                await process.wait()
                raise RuntimeUnavailableError(
                    "Codex login status check timed out.",
                    code="codex_authentication_check_timeout",
                )
            authenticated = process.returncode == 0
        except Exception as exc:
            return {
                "authenticated": False,
                "status": "failed",
                "error": {
                    "code": str(
                        getattr(exc, "code", "codex_authentication_check_failed")
                    ),
                    "message": str(exc) or type(exc).__name__,
                },
            }
        return {
            "authenticated": authenticated,
            "status": "existing_login" if authenticated else "login_required",
            "error": (
                None
                if authenticated
                else {
                    "code": "codex_existing_login_unavailable",
                    "message": "Codex is not logged in on this Windows account.",
                }
            ),
        }


class WorkBuddyRuntimeProbe:
    """Compatibility facade; SDK probes always execute in the independent worker."""
    def __init__(self, repository_root: Path, *, timeout_seconds: float = 10.0) -> None:
        self.repository_root = repository_root.resolve()
        self.timeout_seconds = timeout_seconds

    async def check_authentication(self, definition: SDKDefinition) -> dict[str, Any]:
        del definition
        from .workbuddy_manager import WorkBuddyManager
        return await WorkBuddyManager(self.repository_root).check()


class RuntimeRouter:
    """Select one bounded planner and authoring runtime.

    The selected provider is normally the persisted global default. Run execution
    pins a provider so a later settings change cannot move an in-flight task.
    """

    def __init__(
        self,
        manager: SDKManager,
        providers: dict[str, Any],
        *,
        provider_factories: dict[str, Any] | None = None,
    ) -> None:
        self.manager = manager
        self.providers = dict(providers)
        self.provider_factories = dict(provider_factories or {})
        self._provider_cache: dict[tuple[str, str | None, str | None], Any] = {}
        self._pinned_binding: ContextVar[tuple[str, str | None, str | None] | None] = ContextVar(
            "sapba_runtime_binding", default=None
        )
        self._workbuddy_snapshot: ContextVar[dict | None] = ContextVar("workbuddy_frozen_snapshot", default=None)
        self._authentication_snapshot: ContextVar[dict | None] = ContextVar("runtime_authentication_snapshot", default=None)

    @property
    def current_provider_id(self) -> str:
        pinned = self._pinned_binding.get()
        selected = pinned[0] if pinned else self.manager.default_provider_id
        if not selected:
            raise RuntimeUnavailableError(
                "No default Agent Runtime is configured.",
                code="runtime_default_not_configured",
            )
        return selected

    @property
    def current_model_id(self) -> str | None:
        pinned = self._pinned_binding.get()
        if pinned:
            return pinned[1]
        snapshot = self.manager.runtime_snapshot(self.current_provider_id)
        model = snapshot.get("model")
        return str(model) if model else None

    def snapshot(self, provider_id: str | None = None) -> dict[str, Any]:
        selected = provider_id or self.current_provider_id
        from .runtime_admission import selected_status
        prepare = getattr(self.manager, 'prepare_runtime_snapshot', None)
        if selected != 'workbuddy' and callable(prepare):
            from .sdk_manager import SDKManagerError
            try:
                snapshot = prepare(selected)
            except SDKManagerError as exc:
                if exc.code != 'runtime_not_selectable':
                    raise
                blockers = (exc.detail or {}).get('blockers', [])
                raise RuntimeUnavailableError(
                    "The selected Agent Runtime is not ready for new tasks"
                    + (f": {', '.join(str(value) for value in blockers)}" if blockers else "."),
                    code="runtime_not_selectable") from exc
        else:
            item = selected_status(self.manager, selected)
            if not isinstance(item, dict) or item.get("selectable") is not True:
                blockers = item.get("blockers") if isinstance(item, dict) else []
                raise RuntimeUnavailableError(
                    "The selected Agent Runtime is not ready for new tasks"
                    + (f": {', '.join(str(value) for value in blockers)}" if blockers else "."),
                    code="runtime_not_selectable",
                )
            snapshot = self.manager.runtime_snapshot(selected)
        model = snapshot.get("model")
        self._provider(selected, str(model) if model else None, snapshot.get("reasoning_effort"))
        snapshot["configuration_digest"] = hashlib.sha256(
            json.dumps(
                {
                    "sdk_configuration_digest": snapshot["configuration_digest"],
                    "model": snapshot["model"],
                    "reasoning_effort": snapshot.get("reasoning_effort"),
                    "model_catalog_digest": snapshot.get("model_catalog_digest"),
                    "model_check_digest": snapshot.get("model_check_digest"),
                    "runtime_configuration_revision": snapshot.get(
                        "runtime_configuration_revision"
                    ),
                },
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()
        auth = getattr(self.manager, "authentication_service", None)
        return auth.bind(selected, snapshot) if auth else snapshot

    def trial_review_snapshot(self):
        # New review only. A draft's author or a surrounding pinned operation
        # does not choose the reviewer. Do not fall back if selection races.
        provider = self.manager.default_provider_id
        revision = self.manager.configuration_revision
        if not provider:
            raise RuntimeUnavailableError("No default Runtime is configured.", code="runtime_default_not_configured")
        if provider == "workbuddy":
            from .acceptance_runtime import resolve_acceptance_runtime
            snapshot = resolve_acceptance_runtime(self.manager)
        elif provider == "codex":
            snapshot = self.snapshot(provider)
        else:
            raise RuntimeUnavailableError("Unsupported review Runtime.", code="trial_review_runtime_required")
        if (snapshot.get("provider_id") != provider or self.manager.default_provider_id != provider
                or self.manager.configuration_revision != revision):
            raise RuntimeUnavailableError("The review Runtime changed.", code="trial_review_runtime_changed")
        return snapshot

    def prepare_admission(self, request):
        from .runtime_admission import PreparedRuntime
        request.check_deadline()
        selected = request.provider_id or (request.snapshot or {}).get('provider_id') or self.current_provider_id
        if request.snapshot is not None and selected != request.snapshot.get('provider_id'):
            raise RuntimeUnavailableError('Inconsistent Runtime binding.', code='runtime_binding_invalid')
        if selected != 'workbuddy' or request.operation is None:
            # Codex and legacy callers retain the exact strict path.
            result = self.snapshot_for_binding(request.snapshot) if request.snapshot else self.snapshot(selected)
            request.check_deadline()
            return PreparedRuntime(result, request.operation, request.permission_mode)
        from .workbuddy_inspection import inspect
        with inspect(self.manager.workbuddy.environment):
            auth = getattr(self.manager, 'authentication_service', None)
            if request.snapshot is not None and auth:
                auth.assert_binding(selected, request.snapshot)
            result = self.manager.workbuddy.prepare_admission(request).snapshot
            token = self._workbuddy_snapshot.set(result)
            try:
                self._provider(selected, result['model'], result.get('reasoning_effort'))
            finally:
                self._workbuddy_snapshot.reset(token)
            if request.snapshot is None:
                result['configuration_digest'] = hashlib.sha256(json.dumps({
                    'sdk_configuration_digest': result['configuration_digest'], 'model': result['model'],
                    'reasoning_effort': result.get('reasoning_effort'),
                    'model_catalog_digest': result.get('model_catalog_digest'),
                    'model_check_digest': result.get('model_check_digest'),
                    'runtime_configuration_revision': result.get('runtime_configuration_revision')},
                    ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')).hexdigest()
            result = auth.bind(selected, result) if auth else result
            request.check_deadline()
            return PreparedRuntime(result, request.operation, request.permission_mode)

    def snapshot_for_model(self, provider_id: str, model_id: str) -> dict[str, Any]:
        """Read the latest checked settings for a bound model, not the default model."""
        snapshot = dict(self.manager.runtime_snapshot_for_model(provider_id, model_id))
        auth = getattr(self.manager, "authentication_service", None)
        return auth.bind(provider_id, snapshot) if auth else snapshot

    def snapshot_for_binding(self, snapshot: dict) -> dict:
        auth = getattr(self.manager, "authentication_service", None)
        if auth:
            auth.assert_binding(snapshot["provider_id"], snapshot)
        if snapshot.get("provider_id") == "workbuddy":
            return self.manager.workbuddy.bound_snapshot(snapshot)
        return self.snapshot_for_model(snapshot["provider_id"], snapshot["model"])

    def authoring_snapshot_for_binding(self, snapshot: dict) -> dict:
        """Resolve only a new authoring turn, never migrate an in-flight task."""
        if snapshot.get('provider_id') != 'workbuddy':
            return self.snapshot_for_binding(snapshot)
        auth = getattr(self.manager, 'authentication_service', None)
        if auth is None:
            return self.snapshot_for_binding(snapshot)
        try:
            return self.snapshot_for_binding(snapshot)
        except Exception as exc:
            if getattr(exc,'code',None) != 'runtime_authentication_binding_changed':
                raise
        from .workbuddy_auth_recovery import applicable_receipt
        environment=self.manager.workbuddy.environment
        state=environment.state()
        current=auth.bind('workbuddy',{})
        auth.assert_binding('workbuddy',current)
        if (snapshot.get('authentication_revision') != snapshot.get('authentication_binding_revision')
                or current.get('authentication_binding_revision') != state.get('authentication_revision')):
            raise RuntimeUnavailableError('The original account binding cannot be restored.',code='runtime_authentication_binding_changed')
        receipt=applicable_receipt(environment,state,model=snapshot.get('model'),
            source_revision=snapshot.get('authentication_revision'),check_digest=snapshot.get('model_check_digest'))
        if receipt is None:
            raise RuntimeUnavailableError('Same-account recovery evidence is required.',code='runtime_authentication_binding_changed')
        target=self.manager.workbuddy.runtime_snapshot(snapshot['model'])
        for key in ('provider_id','model','actual_model','environment_digest','version','cli_version',
                    'sdk_fingerprint','service_site','service_site_revision','service_site_digest','model_check_digest'):
            if snapshot.get(key) != target.get(key):
                raise RuntimeUnavailableError('Recovery cannot change the Runtime.',code='runtime_authentication_binding_changed')
        target=auth.bind('workbuddy',target)
        target['authentication_recovery_id']=receipt['id']
        return target

    def workbuddy_reservation(self):
        return self.manager.workbuddy.supervisor.reserve()

    def workbuddy_reserved(self):
        return self.manager.workbuddy.supervisor.reserved

    @contextmanager
    def pin_snapshot(self, snapshot: dict) -> Iterator[None]:
        auth = getattr(self.manager, "authentication_service", None)
        if auth:
            auth.assert_binding(snapshot["provider_id"], snapshot)
        token = self._authentication_snapshot.set(snapshot)
        try:
            with self._pin_snapshot(snapshot):
                yield
        finally:
            self._authentication_snapshot.reset(token)

    @contextmanager
    def _pin_snapshot(self, snapshot: dict) -> Iterator[None]:
        if snapshot.get("provider_id") != "workbuddy":
            with self.pin(snapshot.get("provider_id"), snapshot.get("model"), snapshot.get("reasoning_effort")):
                yield
            return
        saved = self.manager.workbuddy.bound_snapshot(snapshot)
        snapshot_token = self._workbuddy_snapshot.set(saved)
        token = self._pinned_binding.set(("workbuddy", saved["model"], None))
        try:
            yield
        finally:
            self._pinned_binding.reset(token)
            self._workbuddy_snapshot.reset(snapshot_token)

    @contextmanager
    def pin(self, provider_id: str | None, model_id: str | None = None, reasoning_effort: str | None = None) -> Iterator[None]:
        selected = provider_id or self.manager.default_provider_id
        if not selected:
            raise RuntimeUnavailableError(
                "No default Agent Runtime is configured.",
                code="runtime_default_not_configured",
            )
        if model_id is None:
            snapshot = self.manager.runtime_snapshot(selected)
            model = snapshot.get("model")
            model_id = str(model) if model else None
            reasoning_effort = reasoning_effort if reasoning_effort is not None else snapshot.get("reasoning_effort")
        if reasoning_effort is None and model_id:
            snapshot = self.manager.runtime_snapshot_for_model(selected, model_id)
            reasoning_effort = snapshot.get("reasoning_effort")
        self._provider(selected, model_id, reasoning_effort)
        token = self._pinned_binding.set((selected, model_id, reasoning_effort))
        try:
            yield
        finally:
            self._pinned_binding.reset(token)

    def supports(self, operation: str) -> bool:
        from .runtime_policy import RETIRED_OPERATIONS
        if operation in RETIRED_OPERATIONS:
            return False
        provider = self._provider(self.current_provider_id, self.current_model_id)
        return callable(getattr(provider, operation, None))

    def feedback_capabilities(self, provider_id: str, model_id: str | None = None) -> dict[str, bool]:
        provider = self._provider(provider_id, model_id)
        declared = getattr(provider, "feedback_capabilities", None)
        value = declared() if callable(declared) else {}
        return {name: bool(value.get(name)) for name in
                ("stream_events", "resume", "steer", "image_input")}

    def bind_events(self, sink: Any) -> Any:
        provider = self._provider(self.current_provider_id, self.current_model_id)
        method = getattr(provider, "bind_events", None)
        return method(sink) if callable(method) else nullcontext()

    async def plan(self, *args: Any, **kwargs: Any) -> Any:
        return await self._invoke("plan", *args, **kwargs)

    async def ground_plan(self, *args: Any, **kwargs: Any) -> Any:
        return await self._invoke("ground_plan", *args, **kwargs)

    async def summarize(self, *args: Any, **kwargs: Any) -> Any:
        return await self._invoke("summarize", *args, **kwargs)

    async def author_draft(self, *args: Any, **kwargs: Any) -> Any:
        return await self._invoke("author_draft", *args, **kwargs)

    async def review_agent_feedback(self, *args: Any, **kwargs: Any) -> Any:
        return await self._invoke("review_agent_feedback", *args, **kwargs)

    async def abort_agent_feedback(self, operation_id: str) -> bool:
        return bool(await self._invoke("abort_agent_feedback", operation_id))

    def resolve_legacy_snapshot(self, snapshot: dict[str, Any]) -> dict[str, Any]:
        """Bind future turns once; callers persist separately from immutable run history."""
        auth = getattr(self.manager, "authentication_service", None)
        if auth:
            auth.assert_binding(str(snapshot.get("provider_id") or "codex"), snapshot)
        if snapshot.get("provider_id") == "workbuddy":
            return self.manager.workbuddy.bound_snapshot(snapshot)
        if snapshot.get("reasoning_effort") is not None:
            return snapshot
        provider_id = str(snapshot.get("provider_id") or "codex")
        model_id = snapshot.get("model")
        if not model_id:
            raise RuntimeUnavailableError("The historical model was not recorded; create a new session.", code="runtime_binding_incomplete")
        current = self.manager.runtime_snapshot_for_model(provider_id, str(model_id))
        current["model_source"] = snapshot.get("model_source") or "historical_session"
        current["reasoning_effort_source"] = "legacy_future_binding"
        current["legacy_configuration_digest"] = snapshot.get("configuration_digest")
        return current

    async def compose_workflow(self, *args: Any, **kwargs: Any) -> Any:
        return await self._invoke("compose_workflow", *args, **kwargs)

    async def review_workflow(self, *args: Any, **kwargs: Any) -> Any:
        return await self._invoke("review_workflow", *args, **kwargs)

    async def repair_workflow(self, *args: Any, **kwargs: Any) -> Any:
        return await self._invoke("repair_workflow", *args, **kwargs)

    async def review_workflow_feedback(self, *args: Any, **kwargs: Any) -> Any:
        return await self._invoke("review_workflow_feedback", *args, **kwargs)

    async def author_workflow_v2(self, *args: Any, **kwargs: Any) -> Any:
        return await self._invoke("author_workflow_v2", *args, **kwargs)

    async def resume_workflow_composition(self, *args: Any, **kwargs: Any) -> Any:
        return await self._invoke("review_workflow_feedback", *args, **kwargs)

    async def request_additional_input(self, *args: Any, **kwargs: Any) -> Any:
        return await self._invoke("plan", *args, **kwargs)

    async def review_free_query_feedback(self, *args: Any, **kwargs: Any) -> Any:
        return await self._invoke("review_free_query_feedback", *args, **kwargs)

    async def resume_free_query_session(self, *args: Any, **kwargs: Any) -> Any:
        return await self._invoke("plan", *args, **kwargs)

    async def revise_free_query_presentation(self, *args: Any, **kwargs: Any) -> Any:
        return await self._invoke("revise_free_query_presentation", *args, **kwargs)

    async def analyze_role_matching(self, *args: Any, **kwargs: Any) -> Any:
        return await self._invoke("analyze_role_matching", *args, **kwargs)

    async def review_role_matching_feedback(self, *args: Any, **kwargs: Any) -> Any:
        return await self._invoke("review_role_matching_feedback", *args, **kwargs)

    async def cancel(self, thread_id: str | None = None) -> None:
        provider = self._provider(self.current_provider_id, self.current_model_id)
        method = getattr(provider, "cancel", None)
        if callable(method):
            await method(thread_id)

    async def execute(self, operation: str, *args: Any, **kwargs: Any) -> Any:
        return await self._invoke(operation, *args, **kwargs)

    async def _invoke(self, operation: str, *args: Any, **kwargs: Any) -> Any:
        auth = getattr(self.manager, "authentication_service", None)
        if auth:
            provider_id = self.current_provider_id
            snapshot = self._authentication_snapshot.get() or auth.bind(provider_id, {})
            async with auth.use(provider_id, snapshot):
                result = await self._invoke_unlocked(operation, *args, **kwargs)
                auth.assert_binding(provider_id, snapshot)
                return result
        return await self._invoke_unlocked(operation, *args, **kwargs)

    async def _invoke_unlocked(self, operation: str, *args: Any, **kwargs: Any) -> Any:
        from .runtime_policy import RETIRED_OPERATIONS
        if operation in RETIRED_OPERATIONS:
            raise RuntimeUnavailableError("This query operation has been retired; start a Harness query.",
                                          code="runtime_operation_retired")
        provider = self._provider(self.current_provider_id, self.current_model_id)
        method = getattr(provider, operation, None)
        if not callable(method):
            raise RuntimeUnavailableError(
                f"The selected Agent Runtime does not support {operation}.",
                code="runtime_operation_unavailable",
            )
        return await method(*args, **kwargs)

    @property
    def current_reasoning_effort(self) -> str | None:
        pinned = self._pinned_binding.get()
        return pinned[2] if pinned else self.manager.runtime_snapshot(self.current_provider_id).get("reasoning_effort")

    def _provider(self, provider_id: str, model_id: str | None = None, reasoning_effort: str | None = None) -> Any:
        factory = self.provider_factories.get(provider_id)
        if callable(factory):
            if provider_id == "workbuddy":
                snapshot = self._workbuddy_snapshot.get() or self.manager.workbuddy.runtime_snapshot(model_id)
                key = (provider_id, snapshot["model"], snapshot["configuration_digest"])
                if key not in self._provider_cache:
                    self._provider_cache[key] = factory(snapshot["model"], None, runtime_snapshot=snapshot)
                return self._provider_cache[key]
            if reasoning_effort is None:
                reasoning_effort = self.current_reasoning_effort
            key = (provider_id, model_id, reasoning_effort)
            if key not in self._provider_cache:
                self._provider_cache[key] = factory(model_id, reasoning_effort)
            return self._provider_cache[key]
        provider = self.providers.get(provider_id)
        if provider is None:
            raise RuntimeUnavailableError(
                f"Agent Runtime provider is unavailable: {provider_id}",
                code="runtime_provider_unavailable",
            )
        return provider


class StaticRuntimeRouter:
    """Compatibility wrapper used by tests and explicit planner injection."""

    def __init__(self, planner: Any) -> None:
        self.planner = planner
        self.current_provider_id = "codex"

    def snapshot(self, provider_id: str | None = None) -> dict[str, Any]:
        del provider_id
        return {
            "provider_id": "codex",
            "sdk_id": "codex-python-sdk",
            "version": None,
            "model": getattr(self.planner, "model", None),
            "reasoning_effort": getattr(self.planner, "reasoning_effort", None),
            "configuration_digest": "injected-planner",
            "capabilities": ["planning"],
            "selected_at": None,
        }

    def snapshot_for_model(self, provider_id: str, model_id: str) -> dict[str, Any]:
        snapshot = self.snapshot(provider_id)
        if snapshot["provider_id"] != provider_id or snapshot["model"] != model_id:
            raise RuntimeUnavailableError(
                "The injected Runtime does not match the bound draft model.",
                code="agent_runtime_binding_missing",
            )
        return snapshot

    @contextmanager
    def pin(self, provider_id: str | None, model_id: str | None = None, reasoning_effort: str | None = None) -> Iterator[None]:
        del provider_id, model_id, reasoning_effort
        yield

    def supports(self, operation: str) -> bool:
        from .runtime_policy import RETIRED_OPERATIONS
        if operation in RETIRED_OPERATIONS:
            return False
        return callable(getattr(self.planner, operation, None))

    @contextmanager
    def bind_events(self, sink: Any) -> Iterator[None]:
        method = getattr(self.planner, "bind_events", None)
        with method(sink) if callable(method) else nullcontext():
            yield

    def __getattr__(self, name: str) -> Any:
        from .runtime_policy import RETIRED_OPERATIONS, require_operation
        if name in RETIRED_OPERATIONS:
            async def retired(*args, **kwargs):
                require_operation(name)
            return retired
        return getattr(self.planner, name)
