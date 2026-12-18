"""Local lifecycle endpoints for approved declarative plugin packages."""
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict

from .plugin_api import require_plugin_request
from .plugins import PluginError


class PluginInstallationUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["install", "upgrade", "rollback"]
    version: str


def plugin_http_error(exc: PluginError) -> HTTPException:
    status = 404 if exc.code in {"plugin_not_found", "plugin_release_not_found"} else 409
    return HTTPException(status, {"code": exc.code, "message": str(exc), "detail": exc.detail})


class ConfigurationUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    version: str
    values: dict[str, Any]


def require_idle(settings) -> None:
    # The bundled providers serve both Runtime tasks and deterministic runs.
    # Check at the mutation boundary, not on every capability lookup.
    from .startup_control import activity, maintenance_pending
    if activity(settings.data_root) or maintenance_pending(settings.data_root):
        raise HTTPException(409, {"code": "plugin_busy"})


def plugin_installation_router(manager, settings) -> APIRouter:
    router = APIRouter()

    @router.get("/api/plugins/local-releases")
    def local_releases():
        try:
            return manager.local_releases()
        except PluginError as exc:
            raise plugin_http_error(exc) from exc

    @router.put("/api/plugins/{plugin_id}/installation")
    async def change_installation(plugin_id: str, payload: PluginInstallationUpdate, request: Request):
        require_plugin_request(request, settings, installation=True)
        try:
            return await manager.change_installation(plugin_id, payload.action, payload.version)
        except PluginError as exc:
            raise plugin_http_error(exc) from exc

    @router.delete("/api/plugins/{plugin_id}/installation")
    async def uninstall(plugin_id: str, request: Request):
        require_plugin_request(request, settings, installation=True)
        try:
            return await manager.uninstall(plugin_id)
        except PluginError as exc:
            raise plugin_http_error(exc) from exc

    @router.get("/api/plugins/{plugin_id}/configuration")
    def configuration(plugin_id: str, request: Request):
        require_plugin_request(request, settings)
        try:
            return manager.configuration(plugin_id)
        except PluginError as exc:
            raise plugin_http_error(exc) from exc

    @router.put("/api/plugins/{plugin_id}/configuration")
    def configure(plugin_id: str, payload: ConfigurationUpdate, request: Request):
        require_plugin_request(request, settings, installation=True)
        try:
            return manager.configure(plugin_id, payload.version, payload.values)
        except PluginError as exc:
            raise plugin_http_error(exc) from exc

    return router
