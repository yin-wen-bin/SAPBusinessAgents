"""CodeBuddy SDK MCP callbacks in one bounded worker. Never resume a foreign session."""
import json
import secrets

from .runtime_contract import RuntimeContractError
from .work_assistant_runtime import RESULT_SCHEMA, record_usage


async def worker_tool(tools, name, arguments):
    """Web tools run in a public-only child in the *same* reserved worker.
    A private challenge passes only through the worker pipe, never through MCP.
    """
    if name == "_research_request" and "native_search" in tools.features:
        from .work_assistant_research import public_query, research_prompt
        try:
            args = arguments
            if set(args) == {"arguments_json"}:
                args = json.loads(args["arguments_json"])
            if not isinstance(args,dict) or set(args)!={"query"}:
                raise ValueError("work_search_public_concepts_only")
            query = public_query(args["query"])
        except (TypeError,ValueError):
            return {"ok":False,"code":"work_search_public_concepts_only"}
        challenge = secrets.token_hex(24)
        tools.challenge = (challenge, query)
        tools.notify("web")
        tools.research_calls += 1
        return {"ok":True,"_ticket":challenge,"_prompt":research_prompt(query)}
    if name == "_research_result":
        pending = getattr(tools, "challenge", None)
        tools.challenge = None
        if not pending or arguments.get("ticket") != pending[0]:
            raise RuntimeContractError("runtime_execution_owner_mismatch")
        receipt = arguments["receipt"]
        tools.research_tokens.append(receipt.get("tokens"))
        async def deliver(query):
            if query != pending[1]:
                raise RuntimeContractError("runtime_execution_owner_mismatch")
            return receipt
        tools.research = deliver
        try:
            return await tools.invoke("native_search", {"query":pending[1]},call_id=pending[0])
        finally:
            tools.research = None
    return await tools.invoke(name, arguments)


async def run(driver, owner, cwd, prompt, tools, images):
    planner = driver.owner
    if (images and "image_input" not in tools.features) or not planner.runtime_snapshot or planner._operation.get() != "review_agent_feedback":
        raise RuntimeContractError("work_assistant_context_invalid")
    async with driver.feedback_session(workspace=None, cwd=cwd, operation_id=owner,
                                       profile={"full_access": False}, tool_session=None):
        token = planner._authoring.set({"mode": "bounded", "native_work": tools, "work_images":images})
        try:
            result, _ = await planner._structured_turn(
                prompt, RESULT_SCHEMA, thread_id=None, native_schema=True, allow_repair=False,
                system_prompt="Use the supplied sapba SDK MCP tools as needed. StructuredOutput is for final delivery only.")
            result_metadata = planner._last_result or {}
            if "resume" in tools.features:
                tools.session = result_metadata.get("session_id")
                if tools.resume and tools.session != tools.resume:
                    raise RuntimeContractError("runtime_execution_owner_mismatch")
            record_usage(result_metadata.get("usage"))
            return result
        finally:
            planner._authoring.reset(token)
