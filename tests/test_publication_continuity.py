"""Offline: preserve availability of only the four unchanged historical packages; no release receipts."""
from contextlib import closing
import json
from pathlib import Path
import shutil
import sqlite3
from types import SimpleNamespace

from sap_business_agents_platform import publication_continuity as continuity
from sap_business_agents_platform.publication_evidence import agent_receipts_from_connection, agent_status, runtime_eligible


def test_closed_installation_exact_versions_and_content(tmp_path):
    origin = Path(__file__).resolve().parents[1]
    dev, pub = tmp_path / "dev", tmp_path / "official"
    db = tmp_path / "state" / "platform.sqlite3"
    db.parent.mkdir()
    with closing(sqlite3.connect(db)) as c:
        c.execute("CREATE TABLE agent_management_events(agent_id,to_version,agent_hash,commit_sha,action,branch)")
        baseline = agent_receipts_from_connection(c)
        assert set(continuity.PACKAGES) == {"agents/FI/month-end-closing", "agents/CO/product-cost-variance",
            "agents/MM/inventory-health-balancing", "agents/SD/new-sales-demand-coverage"}
        for rel in continuity.PACKAGES:
            shutil.copytree(origin/rel, pub/rel)
        receipt = db.parent / continuity.RECEIPT
        record = continuity.decision(db, dev, pub)
        receipt.write_text(json.dumps(record))
        signed = agent_receipts_from_connection(c)
        for rel, entry in continuity.PACKAGES.items():
            path = Path(rel)/"agent.json"
            blob = (pub/path).read_bytes()
            m = json.loads(blob)
            assert m["version"] == entry[0]
            assert agent_status(pub,path,m,baseline) == "needs_review"
            assert agent_status(pub,path,m,signed) == "legacy_runnable"
            assert not continuity.retained(origin,path,m,signed.continuity_roots)
            (pub/path).write_text(json.dumps({**m,"version":"9.9.9"}),encoding="utf8")
            assert agent_status(pub,path,{**m,"version":"9.9.9"},signed) == "needs_review"
            assert not continuity.retained(pub,path,m,signed.continuity_roots)
            (pub/path).write_bytes(blob)
            extra = pub/path.parent/"future-rule.py"
            extra.write_text("# other package")
            assert not continuity.retained(pub,path,m,signed.continuity_roots)
            extra.unlink()
            rule = next((p for p in (pub/path.parent).rglob("*") if p.is_file() and p!=pub/path))
            old=rule.read_bytes();rule.write_bytes(old+b"\nchange")
            assert not continuity.retained(pub,path,m,signed.continuity_roots)
            rule.write_bytes(old)
        assert runtime_eligible("legacy_runnable") and not runtime_eligible("needs_review") and not runtime_eligible(None)
        assert not signed and c.execute("SELECT count(*) from agent_management_events").fetchone()==(0,)
        from sap_business_agents_platform.manifests import AgentRepository
        from sap_business_agents_platform.agent_catalog import AgentCatalogProjection
        repo = AgentRepository(pub/"agents", publication_store=SimpleNamespace(_connect=lambda:sqlite3.connect(db)))
        summary = AgentCatalogProjection(SimpleNamespace(agents=repo))
        try:
            rows, _, timings = summary._build()
            assert {r["id"] for r in rows if r.get("publication_evidence")=="legacy_runnable"} == {
                Path(rel).name for rel in continuity.PACKAGES}
            assert timings["database_reads"] == 1
        finally:
            summary.close()
        receipt.write_text(json.dumps({**record,"permission":"published"}))
        assert not agent_receipts_from_connection(c).continuity_roots
        assert not continuity.approved_roots(sqlite3.connect(":memory:"))
