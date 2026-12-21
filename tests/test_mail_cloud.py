"""Simulated Gmail API, MS Graph and actual temporary loopback callback."""
import asyncio
import base64
import hashlib
import json
from urllib.parse import urlparse, parse_qs

import httpx
import pytest

from sap_business_agents_platform import mail_transport as wire
from sap_business_agents_platform.integrations import IntegrationError, IntegrationGateway, IntegrationStateStore
from tests.test_integrations import _LocalPlugins, _SDKManager
from tests.test_mail_protocol import RAW, LETTER


@pytest.fixture(params=["gmail","outlook"], ids=["GM","MS"])
def cloud(request, monkeypatch, tmp_path):
    p = request.param
    gateway = IntegrationGateway(_LocalPlugins(), _SDKManager(), IntegrationStateStore(tmp_path/"platform.db"), [])
    service = gateway.mail
    service.client(p, {"client_id":"local-test-client","client_secret":"private-client-value"})
    calls = []
    owner = {"id":"stable-1","email":"mail@example.test","send":True}
    async def fake(method,url,**kwargs):
        calls.append((method,url,kwargs))
        def result(data, status=200):
            return httpx.Response(status,json=data)
        if "error" in owner:
            return result({"error":"mock"},owner["error"])
        _, token, api, read, send = wire.CLOUD[p]
        if url == token:
            assert method=="POST"
            data=kwargs["data"]
            if data["grant_type"]=="authorization_code":
                assert data["code"]=="test-code"
                challenge=hashlib.sha256(data["code_verifier"].encode()).digest()
                assert wire.encode(challenge)==owner["challenge"]
            else:
                assert data["refresh_token"]=="private-refresh"
            return result(dict(access_token="private-token",refresh_token="private-refresh",expires_in=owner.get("ttl",3600),
                               scope=read+(" "+send if owner["send"] else "")))
        assert kwargs["headers"]["Authorization"]=="Bearer private-token"
        if url.endswith("/userinfo") or url==api:
            return result({"email_verified":True,"email":owner["email"],"mail":owner["email"],
                           "id":owner["id"],"sub":owner["id"]})
        assert url.startswith(api)
        path=url[len(api):]
        if path=="/messages":
            return result({"messages":[{"id":"sample"}],"value":[{"id":"sample","subject":"采购确认"}]})
        if path=="/messages/sample":
            return result({"payload":{"headers":[{"name":"Subject","value":"采购确认"}]},
                           "raw":wire.encode(RAW),"body":{"content":"订单 4500000001"}})
        if path in {"/messages/send","/sendMail"}:
            return result({},202 if p=="outlook" else 200)
        raise AssertionError(path)
    monkeypatch.setattr(wire,"http",fake)
    return service,p,owner,calls


async def callback(cloud, *, error=False, cid=None):
    service,p,owner,calls=cloud
    data=await service.start({"provider":p,"send":owner["send"],"connection_id":cid})
    auth=urlparse(data["url"])
    query=parse_qs(auth.query)
    assert query["response_type"]==["code"] and query["code_challenge_method"]==["S256"]
    assert "client_secret" not in query and len(query["state"][0])>40
    owner["challenge"]=query["code_challenge"][0]
    assert wire.CLOUD[p][3] in query["scope"][0]
    assert (wire.CLOUD[p][4] in query["scope"][0])==owner["send"]
    if p=="outlook":
        assert "/common/" in auth.path and "offline_access" in query["scope"][0]
    uri=urlparse(query["redirect_uri"][0])
    assert uri.hostname=="127.0.0.1" and uri.port
    async def hit(state):
        reader,writer=await asyncio.open_connection(uri.hostname,uri.port)
        payload="error=access_denied&error_description=AADSTS65001" if error else "code=test-code"
        writer.write(f"GET /?state={state}&{payload} HTTP/1.1\r\nHost: localhost\r\n\r\n".encode())
        await writer.drain()
        response=await reader.read()
        writer.close()
        assert b"private" not in response and b"test-code" not in response
        return response
    assert b"400 Bad" in await hit("invalid")
    assert service.progress(data["session_id"])=={"status":"waiting"}
    response=await hit(query["state"][0])
    assert not service.sessions[data["session_id"]]["server"].is_serving()
    status=service.progress(data["session_id"])
    assert "private" not in json.dumps(status)
    assert (b"200 OK" in response)==(status["status"]=="ready")
    return status


def test_pkce_refresh_and_upgrade(cloud):
    service,p,owner,calls=cloud
    async def scenario():
        owner.update(send=False,ttl=1)
        result=await callback(cloud)
        assert result["available_operations"]==["search","read"]
        conn=service.save({"ticket":result["ticket"],"permissions":["read"]})
        cid=conn["connection_id"]
        with pytest.raises(IntegrationError,match="Mail service"):
            service.permissions(cid,["read","send"])
        assert [i["operation"] for i in service.get(cid)["bindings"] if i["enabled"]]==["read"]
        owner.update(ttl=3600)
        await service.execute(cid,"test",{})
        assert sum(c[2].get("data",{}).get("grant_type")=="refresh_token" for c in calls)==1
        owner["send"]=True
        result=await callback(cloud,cid=cid)
        assert "send" in result["available_operations"]
        updated=service.save({"ticket":result["ticket"],"permissions":["read","send"]})
        assert updated["connection_id"]==cid
        owner["id"]="different"
        assert (await callback(cloud,cid=cid))["code"]=="mail_identity_mismatch"
        assert service.account(cid)["owner"]=="stable-1"
        assert b"private-" not in service.state.path.read_bytes()
    asyncio.run(scenario())


def test_oauth_reject_policy(cloud):
    result=asyncio.run(callback(cloud,error=True))
    assert result=={"status":"failed","code":"mail_organization_denied"}
    assert not cloud[0].pending


def test_cloud_envelopes(cloud):
    service,p,owner,calls=cloud
    async def scenario():
        result=await callback(cloud)
        cid=service.save({"ticket":result["ticket"],"permissions":["search","read","send"]})["connection_id"]
        acc=service.account(cid)
        assert acc["owner"]=="stable-1"
        creds=await service.credentials(acc)
        found=await wire.cloud_call(acc,creds,"search",{"query":"采购","limit":2})
        assert found["messages"][0]["subject"]=="采购确认"
        mid=found["messages"][0]["message_id"]
        msg=await wire.cloud_call(acc,creds,"read",{"message_id":mid})
        assert msg["message_id"]==mid and "4500000001" in str(msg["body"])
        with pytest.raises(IntegrationError):
            await wire.cloud_call({**acc,"id":"other"},creds,"read",{"message_id":mid})
        response=await wire.cloud_call(acc,creds,"send",LETTER)
        assert response=={"delivery":"accepted"}
        payload=calls[-1][2]["json"]
        if p=="gmail":
            raw=base64.urlsafe_b64decode(payload["raw"]+"===")
            assert wire.parse_message(raw)["subject"]=="采购确认" and b"Bcc: c@example.test" in raw
        else:
            msg=payload["message"]
            assert msg["body"]=={"contentType":"Text","content":LETTER["body"]}
            assert all(msg[k+"Recipients"][0]["emailAddress"]["address"]==LETTER[k][0] for k in ("to","cc","bcc"))
        owner["id"]="attacker"
        with pytest.raises(IntegrationError) as exc:
            await wire.cloud_call(acc,creds,"send",LETTER)
        assert exc.value.code=="mail_identity_mismatch"
        assert sum(c[1].endswith(("/messages/send","/sendMail")) for c in calls)==1
    asyncio.run(scenario())


@pytest.mark.parametrize("error,code",[(401,"mail_reauthorization_required"),(429,"mail_rate_limited"),(503,"mail_provider_rejected")])
def test_cloud_errors(cloud,error,code):
    service,p,owner,calls=cloud
    async def scenario():
        result=await callback(cloud)
        cid=service.save({"ticket":result["ticket"],"permissions":["read"]})["connection_id"]
        owner["error"]=error
        with pytest.raises(IntegrationError) as exc:
            await service.execute(cid,"test",{})
        assert exc.value.code==code
        summary=service.get(cid)
        assert not summary["ready"] and (summary["auth_status"]=="expired")== (error==401)
    asyncio.run(scenario())
