from ipaddress import ip_address
from fastapi import HTTPException, Request


def require_plugin_request(request: Request, settings, *, installation: bool = False) -> None:
    # TestClient supplies this transport peer directly, not through an HTTP header.
    peer = request.client.host if request.client else ""
    try:
        local = ip_address(peer).is_loopback
    except ValueError:
        local = peer == "testclient"
    origin = request.headers.get("origin")
    if not local or (origin is not None and origin not in settings.local_ui_origins):
        raise HTTPException(403, {"code": "plugin_local_request_required"})
    if installation and request.headers.get("x-sapba-action") != "plugin-lifecycle":
        raise HTTPException(403, {"code": "plugin_action_header_required"})
