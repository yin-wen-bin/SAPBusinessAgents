"""Opt-in offline build: the checkout and the currently served dist are never build destinations."""
import os
import json
import hashlib
import shutil
import subprocess
from pathlib import Path

import pytest
from sap_business_agents_platform.site_release import SiteReleaseManager


@pytest.mark.skipif(os.getenv("SAPBA_TEST_PUBLICATION_UI") != "1", reason="explicit offline Astro build")
def test_isolated_publication_ui(tmp_path):
    repo = Path(__file__).resolve().parents[1]
    baseline = Path(os.getenv("SAPBA_TEST_UI_BASELINE", str(repo))).resolve()
    stage = tmp_path / "ui"
    for top in ("agents","workflows","config","site"):
        shutil.copytree(baseline / top, stage / top,
            ignore=shutil.ignore_patterns("node_modules", "dist", ".astro", ".git", "__pycache__", ".env", ".env.*"))
    for file in ("src/components/AgentManagementCenter.tsx","src/components/WorkflowBuilder.tsx",
                 "src/components/WorkflowCenter.tsx","src/components/AgentPublicationProgress.tsx","src/lib/agentManagement.ts"):
        shutil.copyfile(repo / "site" / file, stage / "site" / file)
    site = stage / "site"
    assert site.resolve().is_relative_to(tmp_path.resolve())
    lock = (site / "package-lock.json").read_bytes()
    if baseline != repo:
        index = json.loads((baseline.parent / "after-inputs.json").read_bytes())
        assert hashlib.sha256(lock).hexdigest() == index["site/package-lock.json"]
    tools_site = Path(os.environ.get("SAPBA_TEST_UI_TOOLS", str(baseline / "site"))).resolve()
    assert (tools_site / "package-lock.json").read_bytes() == lock
    if "SAPBA_TEST_UI_TOOLS" in os.environ:
        from sap_business_agents_platform.publication_site import _build_tools
        _build_tools(tools_site, hashlib.sha256(lock).hexdigest())
    assert json.loads(lock)["packages"]["node_modules/astro"]["version"] == json.loads((tools_site / "node_modules/astro/package.json").read_bytes())["version"]
    manager = SiteReleaseManager(baseline, tmp_path / "test-data")
    manager._ensure_node_modules(site, target=tools_site / "node_modules")
    env = {**os.environ, "ASTRO_TELEMETRY_DISABLED":"1", "PUBLIC_SITE_BASE":"/",
           "PUBLIC_SAPBA_API_URL":"http://127.0.0.1:1", "CI":"1"}
    astro = site / "node_modules/astro/bin/astro.mjs"
    node = shutil.which("node")
    assert node
    for args in ([site / "scripts/validate-agent-catalog.mjs"], [site / "scripts/generate-agent-catalog.mjs"],
                 [astro, "check"], [astro, "build"]):
        result = subprocess.run([node,*args], cwd=site, env=env, capture_output=True,
                                encoding="utf-8", errors="replace", timeout=240)
        assert result.returncode == 0, (result.stdout + result.stderr)[-6000:]
    for route in ("zh/agent-management", "en/agent-management","zh/workflows","en/workflows"):
        assert (site / "dist" / route / "index.html").is_file()
