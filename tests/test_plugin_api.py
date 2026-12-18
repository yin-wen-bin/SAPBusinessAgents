from fastapi.testclient import TestClient

from sap_business_agents_platform.app import create_app
from tests.test_platform_runtime import FakeEmbeddedProvider, FakePlanner, _settings

HEADERS = {"X-SAPBA-Action": "plugin-lifecycle"}


def test_core_and_empty_catalog(tmp_path):
    app = create_app(_settings(tmp_path), planner=FakePlanner(), embedded_provider=FakeEmbeddedProvider())
    client = TestClient(app)
    states = {p["plugin_id"]: p for p in client.get("/api/plugins").json()}
    assert set(states) == {"embedded-sap-odata", "sapskillhub", "codex-runtime", "business-agent-catalog"}
    assert not states["embedded-sap-odata"]["can_disable"]
    assert client.get("/api/plugins/local-releases").json() == {"items": [], "errors": []}
    assert client.put("/api/plugins/embedded-sap-odata/enabled", json={"enabled": False}).status_code == 409
    assert client.delete("/api/plugins/codex-runtime/installation", headers=HEADERS).status_code == 409
    assert client.post("/api/plugins/rescan", headers={"Origin":"https://untrusted.example"}).status_code == 403
    assert client.get("/api/plugins/sapskillhub/configuration").status_code == 409


def test_disable_runtime_while_busy_is_rejected(tmp_path, monkeypatch):
    from sap_business_agents_platform import startup_control
    app = create_app(_settings(tmp_path), planner=FakePlanner(), embedded_provider=FakeEmbeddedProvider())
    client = TestClient(app)
    monkeypatch.setattr(startup_control, "activity", lambda root: {"runs": 1})
    before = client.get("/api/plugins").json()
    for name in ("codex-runtime", "business-agent-catalog", "sapskillhub"):
        result = client.put(f"/api/plugins/{name}/enabled", json={"enabled": False})
        assert result.status_code == 409 and result.json()["detail"]["code"] == "plugin_busy"
    assert client.get("/api/plugins").json() == before
