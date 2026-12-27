from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path

import pytest

from sap_business_agents_platform.plugins import PluginError, PluginManager, official_plugin_manifests


from typing import Literal
from pydantic import BaseModel, ConfigDict, Field
from sap_business_agents_platform import plugin_packages as packages, plugins

PLUGIN = "fixture-display"


class DisplayOptions(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    mode: Literal["compact", "detailed"]
    refresh_seconds: int = Field(default=60, ge=10, le=300)


@pytest.fixture(autouse=True)
def approved_fixture(monkeypatch, tmp_path):
    monkeypatch.setitem(packages.PACKAGE_SETTINGS, PLUGIN, DisplayOptions)
    manifest = official_plugin_manifests()[0].model_dump()
    manifest.update(plugin_id=PLUGIN, enabled=False, name={"en": "Display", "zh": "显示"},
                    permissions={}, capabilities=[{"capability": "display.v1", "operations": ["render"]}])
    fixture = plugins.PluginManifest.model_validate(manifest)
    monkeypatch.setattr(plugins, "official_plugin_manifests", lambda: [*official_plugin_manifests(), fixture])
    bundle = tmp_path / "bundle"
    path = bundle / PLUGIN / "1.0.0.json"
    path.parent.mkdir(parents=True)
    path.write_bytes(json.dumps(dict(plugin_id=PLUGIN, interface_version="1.0", version="1.0.0",
                                    schema_version="1.0", defaults={"mode": "compact"})).encode())
    monkeypatch.setattr(packages, "BUNDLED_ROOT", bundle)
    monkeypatch.setitem(packages.BUNDLED_RELEASES, (PLUGIN, "1.0.0"), hashlib.sha256(path.read_bytes()).hexdigest())
    return fixture


class Provider:
    async def health(self):
        return {"ok": True}


def manager(root: Path, **kwargs):
    result = PluginManager(root / "manifests", root / "registry.json", plugins.official_plugin_manifests(), **kwargs)
    result.bind_provider(PLUGIN, Provider())
    return result


def add_release(root: Path, version="1.1.0", *, approve=True, **changes):
    package = {"schema_version": "1.0", "plugin_id": PLUGIN, "version": version,
               "interface_version": "1.0", "defaults": {"mode": "detailed", "refresh_seconds": 90}}
    package.update(changes)
    raw = (json.dumps(package, indent=2) + "\n").encode()
    inbox = root / "inbox"
    inbox.mkdir(parents=True, exist_ok=True)
    path = inbox / f"fixture-{version}.json"
    path.write_bytes(raw)
    if approve:
        approval = root / "approved-releases.json"
        values = json.loads(approval.read_text()) if approval.exists() else {"schema_version": 1, "releases": []}
        values["releases"].append({"plugin_id": package["plugin_id"], "version": version,
                                   "sha256": hashlib.sha256(raw).hexdigest()})
        approval.write_text(json.dumps(values), encoding="utf-8")
    return path


def install(instance, version="1.0.0"):
    return asyncio.run(instance.change_installation(PLUGIN, "install", version))


def test_complete_lifecycle_and_restart_preserve_version_defaults_and_tombstone(tmp_path):
    instance = manager(tmp_path)
    assert not instance.is_installed(PLUGIN)
    assert len(instance.local_releases()["items"]) == 1
    installed = install(instance)
    assert installed["managed"] and installed["installed"] and not installed["enabled"]
    assert install(instance) == installed
    assert asyncio.run(instance.set_enabled(PLUGIN, True))["status"] == "ready"
    add_release(tmp_path)
    with pytest.raises(PluginError, match="Disable"):
        asyncio.run(instance.change_installation(PLUGIN, "upgrade", "1.1.0"))
    asyncio.run(instance.set_enabled(PLUGIN, False))
    upgraded = asyncio.run(instance.change_installation(PLUGIN, "upgrade", "1.1.0"))
    assert upgraded["version"] == "1.1.0" and upgraded["rollback_version"] == "1.0.0"
    assert instance.package_defaults(PLUGIN)["refresh_seconds"] == 90
    assert asyncio.run(instance.change_installation(PLUGIN, "upgrade", "1.1.0")) == upgraded
    (tmp_path / "inbox" / "fixture-1.1.0.json").unlink()
    restarted = manager(tmp_path)
    assert restarted.installed_version(PLUGIN) == "1.1.0"
    assert restarted.package_defaults(PLUGIN)["refresh_seconds"] == 90
    rolled_back = asyncio.run(restarted.change_installation(PLUGIN, "rollback", "1.0.0"))
    assert rolled_back["version"] == "1.0.0"
    assert restarted.package_defaults(PLUGIN) == {"mode": "compact"}
    asyncio.run(restarted.uninstall(PLUGIN))
    asyncio.run(restarted.uninstall(PLUGIN))
    restarted = manager(tmp_path)
    assert not restarted.is_installed(PLUGIN)
    assert not restarted.is_enabled(PLUGIN)
    assert install(restarted)["enabled"] is False


@pytest.mark.parametrize("changes", [
    {"entrypoint": "evil.py"}, {"interface_version": "2.0"}, {"plugin_id": "unknown-plugin"},
    {"defaults": {"concurrency": 900}}, {"defaults": {"refresh_seconds": "90"}},
    {"defaults": {"password": "mock"}},
])
def test_approved_bytes_still_require_known_implementation_and_valid_config(tmp_path, changes):
    instance = manager(tmp_path)
    add_release(tmp_path, **changes)
    with pytest.raises(PluginError) as raised:
        install(instance, "1.1.0")
    assert raised.value.code == "plugin_release_not_found"
    assert not instance.is_installed(PLUGIN)
    assert instance.local_releases()["errors"]


def test_unapproved_or_modified_package_cannot_replace_installed_release(tmp_path):
    instance = manager(tmp_path)
    install(instance)
    path = add_release(tmp_path, approve=False)
    with pytest.raises(PluginError):
        asyncio.run(instance.change_installation(PLUGIN, "upgrade", "1.1.0"))
    path = add_release(tmp_path)
    path.write_text(path.read_text() + " ")
    before = (tmp_path / "registry.json").read_bytes()
    with pytest.raises(PluginError):
        asyncio.run(instance.change_installation(PLUGIN, "upgrade", "1.1.0"))
    assert instance.installed_version(PLUGIN) == "1.0.0"
    assert (tmp_path / "registry.json").read_bytes() == before


def test_conflicting_approval_for_same_version_fails_closed(tmp_path):
    instance = manager(tmp_path)
    add_release(tmp_path)
    install(instance, "1.1.0")
    add_release(tmp_path, defaults={"mode": "compact"})
    with pytest.raises(PluginError):
        install(instance, "1.1.0")
    assert instance.local_releases()["errors"]
    with pytest.raises(PluginError):
        asyncio.run(instance.set_enabled(PLUGIN, True))


def test_busy_plugin_cannot_upgrade_rollback_or_uninstall(tmp_path):
    instance = manager(tmp_path)
    install(instance)
    add_release(tmp_path)
    asyncio.run(instance.change_installation(PLUGIN, "upgrade", "1.1.0"))
    instance.set_usage_guard(PLUGIN, lambda: True)
    assert instance.get(PLUGIN)["busy"] is True
    operations = [("upgrade", "1.2.0"), ("rollback", "1.0.0")]
    for action, version in operations:
        with pytest.raises(PluginError) as raised:
            asyncio.run(instance.change_installation(PLUGIN, action, version))
        assert raised.value.code == "plugin_busy"
    with pytest.raises(PluginError) as raised:
        asyncio.run(instance.uninstall(PLUGIN))
    assert raised.value.code == "plugin_busy"


@pytest.mark.parametrize("operation", ["enable", "upgrade", "uninstall"])
def test_failed_atomic_write_keeps_memory_and_disk_unchanged(tmp_path, monkeypatch, operation):
    instance = manager(tmp_path)
    install(instance)
    add_release(tmp_path)
    before = (tmp_path / "registry.json").read_bytes()
    def fail_replace(*args):
        raise OSError("disk unavailable")
    monkeypatch.setattr("sap_business_agents_platform.plugins.os.replace", fail_replace)
    with pytest.raises(PluginError) as raised:
        if operation == "enable":
            asyncio.run(instance.set_enabled(PLUGIN, True))
        elif operation == "upgrade":
            asyncio.run(instance.change_installation(PLUGIN, "upgrade", "1.1.0"))
        else:
            asyncio.run(instance.uninstall(PLUGIN))
    assert raised.value.code == "plugin_state_write_failed"
    assert instance.get(PLUGIN)["enabled"] is False
    assert instance.installed_version(PLUGIN) == "1.0.0"
    assert (tmp_path / "registry.json").read_bytes() == before
    assert not list(tmp_path.glob(".registry-*.tmp"))


def test_protected_core_cannot_be_disabled_or_replaced(tmp_path):
    instance = manager(tmp_path, runtime_enabled={"embedded-sap-odata": True})
    with pytest.raises(PluginError) as raised:
        asyncio.run(instance.set_enabled("embedded-sap-odata", False))
    assert raised.value.code == "plugin_protected"
    manifest = next(item for item in official_plugin_manifests() if item.plugin_id == "embedded-sap-odata")
    altered = manifest.model_copy(update={"version": "9.0.0"})
    instance.manifest_root.mkdir()
    (instance.manifest_root / "replacement.json").write_text(altered.model_dump_json(), encoding="utf-8")
    assert instance.rescan()["errors"]
    assert instance.get("embedded-sap-odata")["version"] == "2.0.0"
    assert instance.get("embedded-sap-odata")["enabled"] is True


def test_health_completion_does_not_revive_disabled_or_uninstalled_plugin(tmp_path):
    async def run():
        instance = manager(tmp_path)
        await instance.change_installation(PLUGIN, "install", "1.0.0")
        started, release = asyncio.Event(), asyncio.Event()
        class SlowProvider:
            async def health(self):
                started.set()
                await release.wait()
                return {"ok": True}
        instance.bind_provider(PLUGIN, SlowProvider())
        enabling = asyncio.create_task(instance.set_enabled(PLUGIN, True))
        await started.wait()
        await instance.set_enabled(PLUGIN, False)
        release.set()
        await enabling
        assert instance.get(PLUGIN)["status"] == "disabled"
        assert not instance.is_enabled(PLUGIN)
        await instance.uninstall(PLUGIN)
        assert not instance.is_installed(PLUGIN)
    asyncio.run(run())


def test_revoked_approval_and_cache_tamper_block_execution(tmp_path):
    instance = manager(tmp_path)
    add_release(tmp_path)
    install(instance, "1.1.0")
    asyncio.run(instance.set_enabled(PLUGIN, True))
    (tmp_path / "approved-releases.json").write_text('{"schema_version":1,"releases":[]}')
    assert not instance.is_enabled(PLUGIN)
    with pytest.raises(PluginError):
        instance.resolve("display.v1", "render")
    add_release(tmp_path)
    state_path = tmp_path / "registry.json"
    state = json.loads(state_path.read_text())
    state["installations"][PLUGIN]["current"]["package"]["defaults"]["mode"] = "compact"
    state_path.write_text(json.dumps(state))
    restarted = manager(tmp_path)
    assert restarted.get(PLUGIN)["status"] == "failed"
    assert not restarted.is_enabled(PLUGIN)
    with pytest.raises(PluginError):
        restarted.package_defaults(PLUGIN)


def test_corrupt_registry_is_reported_and_not_overwritten(tmp_path):
    (tmp_path / "registry.json").write_text("incomplete")
    instance = manager(tmp_path)
    assert instance.local_releases()["errors"]
    with pytest.raises(PluginError) as raised:
        install(instance)
    assert raised.value.code == "plugin_state_invalid"
    assert (tmp_path / "registry.json").read_text() == "incomplete"


def test_duplicate_local_content_quarantines_a_previously_approved_version(tmp_path):
    instance = manager(tmp_path)
    path = add_release(tmp_path)
    (path.parent / "fixture-z-conflict.json").write_text(path.read_text() + " ")
    catalog = instance.local_releases()
    assert not any(item["version"] == "1.1.0" for item in catalog["items"])
    assert any(item["code"] == "plugin_version_conflict" for item in catalog["errors"])
    with pytest.raises(PluginError):
        install(instance, "1.1.0")


def test_latest_health_check_owns_state_after_disable_and_reenable(tmp_path):
    async def run():
        instance = manager(tmp_path)
        await instance.change_installation(PLUGIN, "install", "1.0.0")
        first_started, first_release, second_started, second_release = [asyncio.Event() for _ in range(4)]
        class ChangingProvider:
            calls = 0
            async def health(self):
                self.calls += 1
                if self.calls == 1:
                    first_started.set()
                    await first_release.wait()
                    return {"ok": False, "code": "old-health"}
                second_started.set()
                await second_release.wait()
                return {"ok": True, "code": "new-health"}
        instance.bind_provider(PLUGIN, ChangingProvider())
        first = asyncio.create_task(instance.set_enabled(PLUGIN, True))
        await first_started.wait()
        await instance.set_enabled(PLUGIN, False)
        second = asyncio.create_task(instance.set_enabled(PLUGIN, True))
        await second_started.wait()
        first_release.set()
        await first
        assert instance.get(PLUGIN)["status"] == "starting"
        second_release.set()
        await second
        assert instance.get(PLUGIN)["status"] == "ready"
        assert instance.get(PLUGIN)["health"]["code"] == "new-health"
    asyncio.run(run())


def test_parallel_install_and_idempotent_upgrade_produce_one_consistent_version(tmp_path):
    async def run():
        instance = manager(tmp_path)
        results = await asyncio.gather(*(instance.change_installation(PLUGIN, "install", "1.0.0") for _ in range(4)))
        assert all(row["version"] == "1.0.0" for row in results)
        add_release(tmp_path)
        results = await asyncio.gather(*(instance.change_installation(PLUGIN, "upgrade", "1.1.0") for _ in range(4)))
        assert all(row["version"] == "1.1.0" and row["rollback_version"] == "1.0.0" for row in results)
        assert manager(tmp_path).installed_version(PLUGIN) == "1.1.0"
    asyncio.run(run())


def test_unavailable_history_retained_but_inert(tmp_path):
    old = {"enabled": {"other-plugin": True}, "installations": {"other-plugin": {"current": {}}},
           "migrated": ["other-plugin"], "configurations": {"other-plugin": {"value": "keep"}}}
    path = tmp_path / "registry.json"
    path.write_text(json.dumps(old))
    registry = manager(tmp_path)
    assert not registry.is_installed("other-plugin")
    assert not registry.is_enabled("other-plugin")
    install(registry)
    after = json.loads(path.read_text())
    assert all(after[key]["other-plugin"] == old[key]["other-plugin"] for key in ["enabled", "configurations", "installations"])
    assert "other-plugin" in after["migrated"]


def test_configuration_roundtrip_and_version_binding(tmp_path):
    registry = manager(tmp_path)
    install(registry)
    assert registry.configure(PLUGIN, "1.0.0", {"mode":"detailed"})["values"]["mode"] == "detailed"
    add_release(tmp_path)
    asyncio.run(registry.change_installation(PLUGIN, "upgrade", "1.1.0"))
    assert registry.configuration(PLUGIN)["values"]["refresh_seconds"] == 90
    with pytest.raises(PluginError, match="version changed"):
        registry.configure(PLUGIN, "1.0.0", {})
    asyncio.run(registry.change_installation(PLUGIN, "rollback", "1.0.0"))
    asyncio.run(registry.uninstall(PLUGIN))
    install(registry)
    assert registry.configuration(PLUGIN)["values"] == {"mode": "detailed", "refresh_seconds": 60}
    assert registry.configure(PLUGIN, "1.0.0", {})["values"]["mode"] == "compact"


def test_real_installation_routes(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from sap_business_agents_platform import read_capabilities
    from sap_business_agents_platform.app import create_app
    from tests.test_platform_runtime import FakeEmbeddedProvider, FakePlanner, _settings

    monkeypatch.setattr(read_capabilities, "official_plugin_manifests", plugins.official_plugin_manifests)
    app = create_app(_settings(tmp_path), planner=FakePlanner(), embedded_provider=FakeEmbeddedProvider())
    app.state.plugin_manager.bind_provider(PLUGIN, Provider())
    client = TestClient(app)
    url = "/api/plugins/" + PLUGIN
    headers = {"X-SAPBA-Action": "plugin-lifecycle"}
    payload = {"action":"install", "version":"1.0.0"}
    assert client.put(url+"/installation", json=payload).status_code == 403
    assert client.put(url+"/installation", json=payload, headers={**headers, "Origin":"https://untrusted.example"}).status_code == 403
    assert client.put(url+"/installation", json=payload, headers=headers).json()["enabled"] is False
    body = {"version":"1.0.0","values":{"mode":"detailed"}}
    assert client.put(url+"/configuration", json=body).status_code == 403
    assert client.put(url+"/configuration", json=body, headers=headers).json()["values"]["mode"] == "detailed"
    invalid = {**body, "values":{"unknown":"x"}}
    assert client.put(url+"/configuration", json=invalid, headers=headers).status_code == 409
    assert client.put(url+"/enabled", json={"enabled":True}).json()["enabled"]
    assert client.post(url+"/health").json()["health"]["ok"]
    assert client.delete(url+"/installation", headers=headers).status_code == 409
    assert client.put(url+"/enabled", json={"enabled":False}).status_code == 200
    assert not client.delete(url+"/installation", headers=headers).json()["installed"]


def test_core_state_is_derived_on_every_scan_without_rewriting_legacy_flags(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from sap_business_agents_platform.read_capabilities import CORE_PLUGIN_IDS

    registry = tmp_path / "registry.json"
    manifests = tmp_path / "manifests"
    manifests.mkdir()
    for manifest in official_plugin_manifests():
        if manifest.plugin_id in CORE_PLUGIN_IDS:
            (manifests / (manifest.plugin_id + ".json")).write_text(
                manifest.model_copy(update={"version": "99.0.0"}).model_dump_json(), "utf-8"
            )
    for cycle in range(3):
        registry.write_text(json.dumps({"enabled": dict.fromkeys(CORE_PLUGIN_IDS, False)}))
        instance = manager(tmp_path, runtime_enabled=dict.fromkeys(CORE_PLUGIN_IDS, True))
        before = registry.stat().st_mtime_ns, registry.read_bytes()
        assert {p["plugin_id"] for p in instance.list() if p["enabled"]} == CORE_PLUGIN_IDS
        assert all(instance.get(key)["version"] != "99.0.0" for key in CORE_PLUGIN_IDS)
        def attempt(key):
            with pytest.raises(PluginError) as rejected:
                asyncio.run(instance.set_enabled(key, False))
            assert rejected.value.code == "plugin_protected"
            assert asyncio.run(instance.set_enabled(key, True))["enabled"]

        with ThreadPoolExecutor(max_workers=5) as workers:
            tasks = [workers.submit(attempt, key) for key in CORE_PLUGIN_IDS]
            assert len(instance.rescan()["errors"]) == 4
            for task in tasks:
                task.result()
        assert all(instance.is_enabled(key) for key in CORE_PLUGIN_IDS)
        assert (registry.stat().st_mtime_ns, registry.read_bytes()) == before
        install(instance)
        asyncio.run(instance.set_enabled(PLUGIN, True))
        asyncio.run(instance.set_enabled(PLUGIN, False))
        assert all(instance.is_enabled(key) for key in CORE_PLUGIN_IDS)


def test_inflight_display_drains_and_keeps_configuration(tmp_path):
    async def exercise():
        started, finish = asyncio.Event(), asyncio.Event()
        instance = manager(tmp_path)
        class Display(Provider):
            closed = False
            async def render(self):
                snapshot = instance.configuration(PLUGIN)
                started.set()
                await finish.wait()
                assert not self.closed
                return snapshot
            async def close(self):
                self.closed = True
        provider = Display()
        instance.bind_provider(PLUGIN, provider)
        await instance.change_installation(PLUGIN,"install","1.0.0")
        instance.configure(PLUGIN,"1.0.0",{"refresh_seconds":30})
        await instance.set_enabled(PLUGIN,True)
        active = asyncio.create_task(instance.invoke("display.v1","render"))
        await asyncio.wait_for(started.wait(), 2)
        assert not (await instance.set_enabled(PLUGIN,False))["enabled"]
        assert not provider.closed
        with pytest.raises(PluginError):
            await instance.invoke("display.v1","render")
        with pytest.raises(PluginError):
            await instance.uninstall(PLUGIN)
        finish.set()
        value = await active
        assert provider.closed and value["version"] == "1.0.0"
        assert value["values"]["refresh_seconds"]==30
        assert not instance.get(PLUGIN)["busy"]
    asyncio.run(exercise())
