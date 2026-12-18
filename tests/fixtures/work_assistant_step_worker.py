"""Synthetic process speaking just the bounded WorkBuddy work-step protocol."""
import hashlib
import json
import sys
import time

sys.stdin.reconfigure(encoding="utf-8")
request = json.loads(sys.stdin.readline())
ids = {key: request[key] for key in ("task_id", "attempt_id")}


def emit(kind, **fields):
    print(json.dumps({"kind": kind, **ids, **fields}), flush=True)


emit("hello", **{k: request[k] for k in (
    "protocol", "operation", "environment_digest", "runtime_digest", "deadline", "terminal_contract")})
payload = request["payload"]
assert request["mode"] == "bounded" and request["operation"] == "review_agent_feedback"
assert payload.get("tools") and list(payload["output_schema"]["properties"]) == ["data"]
value = {"data":{"outcome":"complete","text":"checked"}}
for i, event in enumerate(payload["fixture_actions"]):
    if event == "wait":
        time.sleep(60)
        sys.exit(1)
    if "outcome" in event:
        value["data"] = event
        break
    assert event["name"] in {s["name"] for s in payload["tools"]}
    emit("tool_call",tool=event["name"],arguments={"arguments_json":event["arguments_json"]},call_id=str(i))
    receipt = json.loads(sys.stdin.readline())
    assert receipt["kind"] == "tool_result" and receipt["call_id"] == str(i) and receipt["result"]["ok"]
for phase, origin in [("native_candidate", "formatter_hook"), ("native_terminal", "native_terminal")]:
    emit("schema_check", value=value, phase=phase, origin=origin,
         call_id=hashlib.sha256(origin.encode()).hexdigest()[:32],
         submission_id=hashlib.sha256(phase.encode()).hexdigest() if origin == "formatter_hook" else None)
    assert json.loads(sys.stdin.readline())["schema_valid"]
emit("result", result={"text": json.dumps(value), "output_format": "native_json_schema",
                       "actual_model": request["snapshot"]["model"], "model_identity_source": "assistant_message"})
