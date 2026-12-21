"""Trusted fixture only for an owned, isolated native acceptance target."""
import hashlib
import json
import os
from pathlib import Path
import sys

from pydantic import BaseModel, ConfigDict, Field

from sap_business_agents_platform import cli, plugin_packages as packages, plugins, read_capabilities

root = Path.cwd().resolve()
data = Path(os.environ["SAPBA_DATA_ROOT"]).resolve()
assert data == root / ".local-data" and not (root / ".env").exists()
assert root.name == "source" and root.parent.parent.name == "targets"
assert Path(plugins.__file__).resolve().is_relative_to(root / "src")
assert int(sys.argv[-1]) not in (8765, 8767)
name = "fixture-display"


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid",strict=True)
    mode: str
    refresh_seconds: int = Field(default=60, ge=10, le=300)


class Provider:
    async def health(self):
        return {"ok":True}


packages.PACKAGE_SETTINGS[name] = Settings
packages.BUNDLED_ROOT = data / "bundle"
path = packages.BUNDLED_ROOT / name / "1.0.0.json"
path.parent.mkdir(parents=True,exist_ok=True)
path.write_bytes(json.dumps(dict(plugin_id=name, interface_version="1.0", version="1.0.0",
                                schema_version="1.0", defaults={"mode":"compact"})).encode())
packages.BUNDLED_RELEASES[(name,"1.0.0")] = hashlib.sha256(path.read_bytes()).hexdigest()
manifest = plugins.official_plugin_manifests()[0].model_dump()
manifest.update(plugin_id=name,enabled=False,name={"en":"Display","zh":"显示样例"},permissions={},
                capabilities=[{"capability":"display.v1","operations":["render"]}])
fixture = plugins.PluginManifest.model_validate(manifest)
read_capabilities.official_plugin_manifests = lambda: [*plugins.official_plugin_manifests(),fixture]
build = read_capabilities.build_read_capabilities


def factory(*args, **kwargs):
    capabilities = build(*args, **kwargs)
    capabilities.manager.bind_provider(name, Provider())
    return capabilities


read_capabilities.build_read_capabilities = factory
cli.main()
