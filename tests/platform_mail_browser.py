"""Launch the real local API and compiled site on fresh ports with mail transports replaced."""
import json
import gc
import mimetypes
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import replace
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

import uvicorn

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tests.test_integrations import _settings, _LocalPlugins, _SDKManager
from tests.test_platform_runtime import FakePlanner
from tests.test_platform_mail import prepare_workflow, create, workflow_for
from tests.test_workflow_factory import _p2p_ap_workflow, WorkflowSapProvider
from sap_business_agents_platform.app import create_app
from sap_business_agents_platform.models import RunStatus
from sap_business_agents_platform.integrations import IntegrationGateway, IntegrationStateStore
from sap_business_agents_platform import mail_transport
from sap_business_agents_test_agent.inventory import source_files
from sap_business_agents_test_agent.common import digest

DIST = Path(os.environ["SAPBA_BROWSER_DIST"]).resolve()
REPORT = Path(os.environ["SAPBA_BROWSER_REPORT"]).resolve()
REPORT.mkdir(parents=True, exist_ok=True)
events = []


def mock(account, credential, op, args):
    events.append(op)
    if account["address"]=="error@qq.com":
        mail_transport.fail("mail_authentication_failed")
    if op=="search":
        return {"messages":[{"message_id":"found","subject":"Business"}]}
    if op=="read":
        return {"message_id":"found","subject":"Business","body":"4500000001 "+"文"*700}
    if op=="send":
        return {"delivery":"accepted"}
    return {"status":"ready"}


class Site(BaseHTTPRequestHandler):
    def do_GET(self):
        name = self.path.removeprefix("/SAPBusinessAgents/").lstrip("/").split("?")[0]
        file = (DIST/name).resolve()
        if file.is_dir():
            file = file/"index.html"
        if not file.is_relative_to(DIST) or not file.is_file():
            self.send_error(404)
            return
        data = file.read_bytes()
        if file.suffix in (".html", ".js"):
            data=data.replace(b"http://127.0.0.1:8765", self.server.api.encode())
        self.send_response(200)
        self.send_header("Content-Type",mimetypes.guess_type(file)[0] or "application/octet-stream")
        self.send_header("Content-Length",str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self,*args):
        pass


def main():
    assert Path.cwd()==ROOT and not (ROOT/".env").exists()
    assert DIST == ROOT / "site/dist"
    page = (DIST/"zh/plugins/index.html").read_bytes()
    assert b"http://127.0.0.1:8765" in page and b"127.0.0.1:8767" not in page
    sha = digest(source_files(ROOT))
    print("source",sha,flush=True)
    mail_transport.protocol_call=mock
    async def deny(*a,**kw):
        raise AssertionError("Live HTTP transport forbidden")
    mail_transport.http=deny
    with tempfile.TemporaryDirectory(prefix="pm-ui-") as tmp, ThreadingHTTPServer(("127.0.0.1",0),Site) as web, socket.socket() as sock:
        sock.bind(("127.0.0.1",0))
        sock.listen(32)
        web.api="http://127.0.0.1:"+str(sock.getsockname()[1])
        site="http://127.0.0.1:"+str(web.server_port)
        data=Path(tmp)
        cfg=replace(_settings(data),local_ui_origins=(site,),internal_api_url=web.api,runtime_state_root=data/"runtime")
        gateway=IntegrationGateway(_LocalPlugins(),_SDKManager(),IntegrationStateStore(data/"mail.db"),[])
        app=create_app(cfg,planner=FakePlanner(),embedded_provider=WorkflowSapProvider(),integration_gateway=gateway,sdk_manager=_SDKManager())
        account=create(gateway)
        prepare_workflow(app,gateway,account["connection_id"])
        app.state.store.update_run("run-mail",status=RunStatus.completed)
        flow=_p2p_ap_workflow()
        inputs=workflow_for(gateway,account["connection_id"])["integrationInputs"]
        inputs[1].update(targetPort="purchase_orders",resultPointer="/purchase_orders")
        flow["inputSchema"]["properties"]["messages"]={"type":"array","items":{"type":"object"}}
        flow.update(integrationInputs=inputs)
        app.state.workflows.get=lambda key: flow
        app.state.workflows.get_runnable=lambda key: flow
        app.state.workflows.versions=lambda key: []
        app.state.workflows.catalog=lambda state: [{**flow,"node_count":2,"read_only":True,
            "publication":{"validation_status":"passed","evidence_gap_codes":[]},
            "lifecycle":{"state":"active","version_count":1,"business_run_count":0},
            "management":{"can_create_version":True,"blockers":[]}}]
        events.clear()
        server=uvicorn.Server(uvicorn.Config(app,log_level="warning",access_log=False))
        thread=threading.Thread(target=server.run,kwargs={"sockets":[sock]},daemon=True)
        thread.start()
        threading.Thread(target=web.serve_forever,daemon=True).start()
        try:
            deadline=time.monotonic()+90
            while not server.started and thread.is_alive() and time.monotonic()<deadline:
                time.sleep(.1)
            assert server.started
            draft=app.state.workflow_drafts.create(flow["title"],flow["description"],flow)
            subprocess.run(["node","site/tests/platform-mail.browser.mjs",web.api,site,draft.draft_id],check=True)
            assert events.count("send")==1 and events.count("search")==events.count("read")==1
            (REPORT/"transports.json").write_text(json.dumps({"source":sha,"simulated":events,"live":0}))
        finally:
            web.shutdown()
            server.should_exit=True
            thread.join(30)
            assert not thread.is_alive()
            gc.collect()


if __name__=="__main__":
    main()
