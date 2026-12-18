"""No live SDK, SAP, real conversation or personal browser profile."""
import os
from pathlib import Path
import asyncio
import json
from types import SimpleNamespace

import pytest

from sap_business_agents_platform import work_assistant_tools as browser
from sap_business_agents_platform.startup_control import StartupBlocked, file_lock


@pytest.fixture(scope="session")
def browser_assets(tmp_path_factory):
    archive = os.environ.get("SAPBA_TEST_BROWSER_ZIP")
    if not archive:
        if os.environ.get("SAPBA_REQUIRE_TEST_BROWSER") == "1":
            pytest.fail("Provide the pinned, offline test browser archive")
        pytest.skip("optional native test requires SAPBA_TEST_BROWSER_ZIP; release must supply it")
    area = tmp_path_factory.mktemp("pinned-chromium")
    browser.stage_test_browser(archive, area)
    return area


@pytest.mark.skipif(os.name != "nt", reason="requires the supported Windows browser host")
def test_real_click_handoff_and_private_job_cleanup(tmp_path, browser_assets):
    sessions = browser.BrowserSessions(tmp_path, asset_root=browser_assets)
    target = {"kind":"page", "id":"settings"}
    key = sessions.key("original", target, target)
    other = sessions.key("other", target, target)
    def use(action, owner="first", scope=key):
        return sessions.use(scope, owner, {"action":action})
    try:
        first = use("open")
        profile = Path(sessions.sessions[key].page.chrome.profile.name)
        job = sessions.sessions[key].page.chrome.job
        assert not job.empty() and profile.is_dir() and first["count"] == 0
        click = use("click")
        assert click["count"] == 1 and click["trusted"] and click["receipt"]
        with pytest.raises(StartupBlocked):
            with file_lock(tmp_path / "startup-admission.lock", wait=0):
                pytest.fail("maintenance must not enter while browser is live")
        with pytest.raises(ValueError, match="busy"):
            use("read", "concurrent")
        with pytest.raises(ValueError, match="missing"):
            use("read", scope=other)
        use("handoff")
        sessions.finish(key, "first", True)
        assert use("read", "second") == click
        assert use("click", "second")["count"] == 2
        for count in range(3,68):
            assert use("click", "second")["count"] == count
        independent = use("open", scope=other)
        assert independent["count"] == 0 and independent["session"] != first["session"]
        sessions.finish(key, "second", False)
        assert not profile.exists() and job.handle is None and key not in sessions.sessions
        with pytest.raises(ValueError, match="missing"):
            use("read", "second")
        assert use("close", scope=other)["closed"]
        with file_lock(tmp_path / "startup-admission.lock", wait=0):
            pass
    finally:
        sessions.stop()


@pytest.mark.parametrize("args", [
    {"action":"open", "url":"https://example.invalid"}, {"action":"open", "path":"C:/"},
    {"action":"read", "session":"foreign"}, {"action":"click", "selector":"body"},
    {"action":"evaluate", "script":"0"}, {"action":[]},
])
def test_no_general_browser_or_host_access(tmp_path, args):
    pool = browser.BrowserSessions(tmp_path)
    with pytest.raises(ValueError, match="action_not_allowed"):
        pool.use(("local",), "turn", args)
    assert not pool.sessions


def test_incomplete_asset_and_foreign_object_are_not_usable(tmp_path):
    area = tmp_path / browser.BROWSER_ARCHIVE_SHA
    area.mkdir()
    (area / "chrome-headless-shell.exe").write_bytes(b"not a browser")
    with pytest.raises(ValueError, match="asset_unverified"):
        browser.test_browser_executable(tmp_path)
    keys = browser.BrowserSessions.key
    page = {"kind":"page","id":"settings"}
    draft = {"kind":"agent","id":"example","revision":1}
    assert len({keys("s",draft,page), keys("s",dict(draft,revision=2),page),
                keys("s",page,draft), keys("other",draft,page)}) == 4


def test_handoff_expiry_and_uncertain_cleanup_keep_admission_locked(tmp_path, monkeypatch):
    pool = browser.BrowserSessions(tmp_path)
    class Timer:
        def __init__(self, delay, callback):
            self.callback = callback
        def start(self): pass
        def cancel(self): pass
    class Page:
        fail = True
        def __init__(self, root): pass
        def start(self, check): pass
        def observe(self, check): return {"count":0}
        def close(self):
            if self.fail:
                raise OSError("synthetic transient file lock")
    monkeypatch.setattr(browser.threading,"Timer",Timer)
    monkeypatch.setattr(browser,"TestPage",Page)
    pool.use("s","a",{"action":"open"})
    pool.use("s","a",{"action":"handoff"})
    pool.finish("s","a",True)
    lease = pool.sessions["s"]
    lease.timer.callback()
    assert lease.closing
    with pytest.raises(StartupBlocked):
        with file_lock(tmp_path/"startup-admission.lock", wait=0): pass
    with pytest.raises(RuntimeError, match="cleanup_unconfirmed"):
        pool.use("s","b",{"action":"click"})
    lease.page.fail = False
    lease.timer.callback()
    assert not pool.sessions
    with file_lock(tmp_path/"startup-admission.lock", wait=0): pass


@pytest.mark.skipif(os.name != "nt", reason="Windows job ownership")
def test_controller_crash_cannot_orphan_browser_processes(tmp_path, browser_assets):
    import subprocess
    import sys
    import time
    from sap_business_agents_platform.workbuddy_job import process_identity
    # An actual separate Python controller dies WITHOUT calling close. Only
    # record identities that the OS reported inside its private job.
    script = """
import json,os,sys,tempfile
from pathlib import Path
sys.path.insert(0,sys.argv[1]);tempfile.tempdir=sys.argv[2]
from sap_business_agents_platform.work_assistant_tools import TestPage
p=TestPage(Path(sys.argv[3]));p.start(None)
assert p.click(None)['trusted']
members=p.chrome.job.cli_processes(p.chrome.exe)
print(json.dumps(members),flush=True)
os._exit(31)
"""
    proc = subprocess.run([sys.executable,"-I","-B","-c",script,str(Path(browser.__file__).resolve().parents[1]),
                           str(tmp_path),str(browser_assets)],capture_output=True,text=True,timeout=40)
    assert proc.returncode == 31, proc.stderr
    members = json.loads(proc.stdout)
    assert members
    until = time.monotonic()+5
    while time.monotonic() < until and any(process_identity(int(pid)) == ident for pid,ident in members.items()):
        time.sleep(.05)
    assert all(process_identity(int(pid)) not in (ident,"unknown") for pid,ident in members.items())


@pytest.mark.skipif(os.name != "nt", reason="requires the supported Windows browser host")
def test_both_simulated_sdks_operate_one_actual_dom(tmp_path, monkeypatch, record_property, browser_assets):
    from sap_business_agents_platform.codex_planner import CodexPlanner
    from sap_business_agents_platform.workbuddy_planner import WorkBuddyPlanner
    from sap_business_agents_platform.work_assistant import Assistant
    from tests.test_work_assistant_flow import ask, finish, workflow_fixture
    from tests.test_work_assistant_runtime import codex_clients, Runtime, raw
    from tests.test_work_assistant_runtime import sdk_fixture
    def steps(*actions):
        return [*(raw("tool","test_browser",json.dumps({"action":a})) for a in actions),
                raw("answer", text="Finished the requested test step.")]
    codex = codex_clients(monkeypatch, steps("open", "click", "handoff") + steps("read", "close"))
    buddy = sdk_fixture(monkeypatch, steps("read", "click", "handoff"))
    planners = {"codex":CodexPlanner(tmp_path,"checked-model","high"),
                "workbuddy":WorkBuddyPlanner(tmp_path,"offline-model",runtime_snapshot={"model":"offline-model"})}
    service, _, _ = workflow_fixture(tmp_path)
    state = SimpleNamespace(settings=service.settings, store=service.store,
                            agent_lifecycle=SimpleNamespace(feedback_timeout_seconds=90))
    app = Assistant(state)
    app.browsers = browser.BrowserSessions(state.settings.data_root, asset_root=browser_assets)
    async def run():
        result = []
        try:
            for n, provider in enumerate(("codex", "workbuddy", "codex")):
                state.sdk_manager = state.agent_runtime = Runtime(provider, planners[provider])
                if provider == "workbuddy":
                    state.agent_runtime.binding.update(model="offline-model")
                req = ask("Use the isolated browser to exercise its button",request=f"dom-{n}")
                turn = await finish(app,req)
                assert turn["status"] == "completed" and not turn.get("lastIssue"), turn
                assert turn["provider"] == provider
                result.append([json.loads(app.source(req.sessionId,turn["turnId"],i)["text"])
                               for i in range(len(turn["references"]))])
            assert not app.browsers.sessions
        finally:
            await app.stop()
        return result
    a, b, c = asyncio.run(run())
    assert a[0]["count"] == 0 and a[1]["count"] == 1 and b[0] == a[1]
    assert b[1]["count"] == 2 and c[0] == b[1] and c[1]["closed"]
    assert a[1]["trusted"] and b[1]["trusted"] and a[0]["session"] == b[1]["session"]
    assert a[1]["receipt"] != b[1]["receipt"]
    assert a[1]["receipt"] in str(buddy[0].outputs) and b[1]["receipt"] in str(codex[-1].outputs)
    assert all(client.closed for client in [*codex, *buddy])
    for key, val in (("session", a[0]["session"]), ("codex_click", a[1]["receipt"]),
                     ("workbuddy_click", b[1]["receipt"]), ("counts", "0 -> 1 -> 2")):
        record_property(key,val)
