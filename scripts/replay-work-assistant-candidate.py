"""Replay a recorded public prepare action, never the SDK conversation or a production save.

Run with -I -B. The archive path, request hash and historical revision are explicit inputs.
Only the matching structured final action is consumed. Only checksums and check results
are printed; credentials, draft contents and raw SDK messages are never exported.
"""
import argparse
import asyncio
import contextlib
import gc
import hashlib
import json
import sqlite3
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace


def sha(s):
    return hashlib.sha256(s.encode("utf8")).hexdigest()


def proposal(path, expected):
    with path.open(encoding="utf8") as stream:
        for line in stream:
            if '"output_text"' not in line:
                continue
            event = json.loads(line)
            item = event.get("payload") or {}
            if (event.get("type") != "response_item" or item.get("type") != "message" or item.get("role") != "assistant"
                    or item.get("phase") not in (None, "final_answer") or item.get("channel") not in (None, "final")):
                continue
            for part in item.get("content") or []:
                if part.get("type") != "output_text":
                    continue
                try:
                    step = json.loads(part["text"])
                except ValueError:
                    continue
                if isinstance(step, dict) and step.get("action") == "prepare" and sha(step["payload_json"]) == expected:
                    return json.loads(step["payload_json"])
    raise ValueError("exact_public_proposal_not_found")


def snapshot(args):
    with contextlib.closing(sqlite3.connect(args.database.resolve().as_uri()+"?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        values = (args.draft, args.revision)
        d = db.execute("SELECT * FROM agent_authoring_drafts WHERE draft_id=?", values[:1]).fetchone()
        r = db.execute("SELECT * FROM agent_authoring_revisions WHERE draft_id=? AND revision=?", values).fetchone()
        if not d or not r or sha(r["package_json"]) != args.package_sha:
            raise ValueError("historical_package_unverified")
        return dict(d), dict(r)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", required=True, type=Path)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--public-rollout",type=Path)
    source.add_argument("--turn-journal",type=Path,help="Controller-owned turn checkpoint adjacent to its retained proposal")
    parser.add_argument("--source-root",type=Path,default=Path(__file__).resolve().parents[1]/"src")
    for key in ("draft", "package-sha", "proposal-sha"):
        parser.add_argument("--"+key, required=True)
    parser.add_argument("--revision", required=True, type=int)
    args = parser.parse_args()
    if not sys.flags.isolated or not sys.dont_write_bytecode or sys.flags.optimize:
        raise ValueError("use_python_isolated_no_bytecode")
    def offline(event, _args):
        if event in {"socket.connect", "socket.getaddrinfo", "socket.sendto"}:
            raise RuntimeError("network_forbidden_in_replay")
    # Windows asyncio implements its internal wake-up pipe with a loopback socketpair.
    loop = asyncio.new_event_loop()
    sys.addaudithook(offline)
    sys.path.insert(0, str(args.source_root.resolve(strict=True)))
    from sap_business_agents_platform.agent_lifecycle import AgentLifecycleService
    from sap_business_agents_platform.config import Settings
    from sap_business_agents_platform.database import RunStore
    from sap_business_agents_platform.manifests import AgentRepository
    from sap_business_agents_platform.work_assistant import Assistant, Message
    from sap_business_agents_platform.work_assistant_runtime import decode_step
    from sap_business_agents_platform.work_assistant_tools import TOOLS

    diagnostics = None
    if args.turn_journal:
        from sap_business_agents_platform.authoring_harness import content_digest
        log = json.loads(args.turn_journal.read_bytes())
        record = json.loads(args.turn_journal.with_name("proposal.json").read_bytes())
        obj = {"kind":"agent","id":args.draft,"revision":args.revision}
        with contextlib.closing(sqlite3.connect(args.database.resolve().as_uri()+"?mode=ro",uri=True)) as db:
            db.execute("PRAGMA query_only=ON")
            row = db.execute("SELECT session_id,payload_json FROM work_assistant_turns WHERE turn_id=?",
                             (args.turn_journal.stem,)).fetchone()
        assert row and json.loads(row[1])["target"]==obj
        assert record["task"]==log["task"]==content_digest([row[0],obj])
        assert content_digest(log["value"])==log["hash"] and record["hash"]==args.proposal_sha
        prop = record["value"]
        assert content_digest(prop)==args.proposal_sha
        history = log["value"]["history"]
        assert any(isinstance(m := (entry.get("observation") or {}).get("material"),dict)
                   and m.get("sha256")==args.proposal_sha for entry in history)
        additional=[check for entry in history if (step:=entry.get("step") or {}).get("name")=="candidate_check"
                    for check in step.get("arguments",{}).get("checks",[])]
        matched = {content_digest(c) for c in additional}
        diagnostics={"additional_assertions":len(additional),"original_not_covered":[i+1 for i,c in enumerate(prop["checks"]) if content_digest(c) not in matched]}
    else:
        prop = proposal(args.public_rollout, args.proposal_sha)
    original = snapshot(args)
    size = len(json.dumps(prop["edits"], ensure_ascii=False).encode())
    results = []
    class Replay:
        calls = 0
        async def resolve_binding(self, *_):
            return {"provider_id": self.provider, "model": "offline-recorded-action"}
        @contextlib.asynccontextmanager
        async def work_scope(self, *_):
            yield time.monotonic()+180
        async def work_step(self, *_, **__):
            self.calls += 1
            if self.calls==2:
                return {"action":"answer","text":"Offline replay ended."}
            assert self.calls==1
            return decode_step(dict(action="prepare", name="", text="", payload_json=json.dumps(prop)), TOOLS)

    # Each adapter receives its own writable copy. No real runtime object or SAP client exists.
    with tempfile.TemporaryDirectory(prefix="sapba-wa-exact-") as directory:
        async def run(provider):
            root = Path(directory)/provider
            settings = Settings(repository_root=root, data_root=root/"state", draft_root=root/"drafts")
            store = RunStore(settings.database_path)
            empty = SimpleNamespace()
            service = AgentLifecycleService(settings, store, AgentRepository(root/"agents"), empty, empty, empty)
            d, r = (row.copy() for row in original)
            d.update(path=str(root/"drafts"/args.draft), revision=args.revision, thread_id=None)
            with contextlib.closing(store._connect()) as db, db:
                for table, row in (("agent_authoring_drafts", d), ("agent_authoring_revisions", r)):
                    db.execute("INSERT INTO "+table+" ("+",".join(row)+") VALUES ("+",".join("?" for _ in row)+")", tuple(row.values()))
            runtime = Replay()
            runtime.provider = provider
            state = SimpleNamespace(settings=settings, store=store, agent_lifecycle=service)
            assistant = Assistant(state, runtime=runtime)
            obj = {"kind":"agent", "id":args.draft, "revision":args.revision}
            q = assistant.start(Message(sessionId="offline", requestId="exact", context=obj, target=obj, message="离线核对原候选"))
            await assistant.jobs[q["turnId"]]
            row = assistant.records.get("offline",q["turnId"])
            assert store.get_agent_authoring_draft(args.draft)["revision"] == args.revision
            if row["status"] != "completed" or not row["candidate_json"]:
                turn=json.loads(row["payload_json"])
                if not args.turn_journal or turn.get("error")!="work_assistant_candidate_check_failed":
                    raise ValueError("replay_rejected:"+str(turn.get("error")))
                assert turn.get("editOutcome")=="verification_incomplete" and not row["candidate_json"]
                return dict(provider=provider,candidate=None,checks_passed=turn["verification"]["completed"],
                            issue=turn["lastIssue"]["validation"])
            candidate = json.loads(row["candidate_json"])
            checks = candidate["verification"]["fixture_checks"]
            assert candidate["proposal"] == prop and all(c["status"] == "passed" for c in checks) and len(checks) == len(prop["checks"])
            assert not candidate["verification"]["live_run"] and not candidate["verification"]["business_acceptance"]
            return dict(provider=provider, candidate=candidate["candidate_digest"], checks=checks)
        try:
            for provider in ("codex", "workbuddy"):
                results.append(loop.run_until_complete(run(provider)))
        finally:
            loop.run_until_complete(loop.shutdown_default_executor())
            loop.close()
            # sqlite3 connections kept by legacy adapters are cyclic objects on Windows.
            gc.collect()
    assert snapshot(args) == original and {k:v for k,v in results[0].items() if k!="provider"}=={k:v for k,v in results[1].items() if k!="provider"}
    print(json.dumps(dict(revision=args.revision, proposal_sha256=args.proposal_sha, package_sha256=args.package_sha,
                          edits=len(prop["edits"]),original_checks=len(prop["checks"]),diagnostics=diagnostics,
                          edit_bytes=size, results=results, saved=False, live_sap=False, live_model=False), ensure_ascii=True))


if __name__ == "__main__":
    main()
