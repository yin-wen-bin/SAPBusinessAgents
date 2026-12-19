"""CodeBuddy SDK MCP callbacks in one bounded worker. Never resume a foreign session."""
import base64
import hashlib
import json
import secrets
import re
import tempfile
from contextlib import contextmanager
from pathlib import Path

from .runtime_contract import RuntimeContractError
from .work_assistant_runtime import RESULT_SCHEMA, record_usage


async def worker_tool(tools, name, arguments):
    """Web tools run in a public-only child in the *same* reserved worker.
    A private challenge passes only through the worker pipe, never through MCP.
    """
    if name == "_research_request" and "native_search" in tools.features:
        from .work_assistant_research import public_query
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
        return {"ok":True,"_ticket":challenge,"_query":query}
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


def project_path(key):
    if not isinstance(key, str) or not re.fullmatch("[0-9a-f]{32}", key):
        raise RuntimeContractError("runtime_execution_owner_mismatch")
    return Path(tempfile.gettempdir()).resolve() / ("sapba-work-native-" + key)


def project_name(directory):
    """Pinned CLI project key: collapse separators, keep spaces and Unicode."""
    raw = re.sub(r"^([A-Z]):", lambda match: match[0].lower(), str(directory))
    name = re.sub(r"[/\\:-]+", "-", raw).strip("-")
    encoded = name.encode("utf-8")
    if len(encoded) <= 255:
        return name
    # CLI shortens very long filesystem names by UTF-8 bytes, not characters.
    value = 5381
    for byte in encoded:
        value = ((value * 33) ^ byte) & 0xffffffff
    suffix = ""
    while value:
        value, digit = divmod(value, 36)
        suffix = "0123456789abcdefghijklmnopqrstuvwxyz"[digit] + suffix
    return encoded[:180].decode("utf-8", "ignore") + "-" + (suffix or "0")


def transcript_exists(key, session):
    """Read metadata only for this exact private handle. No cross-project search."""
    if not isinstance(session, str) or not re.fullmatch("[A-Za-z0-9_-]+", session):
        return False
    project = project_path(key)
    name = project_name(project)
    root = Path.home() / ".codebuddy" / "projects"
    path = root / name / (session + ".jsonl")
    try:
        return (path.is_file() and path.resolve(strict=True) == path and
                path.stat().st_nlink == 1 and path.stat().st_size > 0)
    except (OSError, RuntimeError):
        return False


def select_project(tools, previous):
    """A new send gets a new project unless its owned transcript can actually resume."""
    key = previous.get("project") if tools.resume else None
    if tools.resume and (not key or not transcript_exists(key, tools.resume)):
        tools.resume = None
    tools.project = key if tools.resume else secrets.token_hex(16)


@contextmanager
def project_directory(tools, cwd):
    if "resume" not in tools.features:
        yield cwd
        return
    project = project_path(tools.project)
    # Recreate only the empty SDK working directory. The CLI stores the
    # transcript separately under its project key, never in the code checkout.
    project.mkdir(mode=0o700, exist_ok=False)
    try:
        if tools.resume and not transcript_exists(tools.project, tools.resume):
            raise RuntimeContractError("workbuddy_session_missing")
        yield project
    finally:
        project.rmdir()


async def run(driver, owner, cwd, prompt, tools, images):
    with project_directory(tools, cwd) as directory:
        return await _run(driver, owner, directory, prompt, tools, images)


@contextmanager
def stage_images(owner, cwd, images, *, via_tool):
    """Only pass attachment references across the worker's bounded JSON pipe."""
    paths, entries = [], []
    try:
        for value in images or ():
            kind, _, data = value.partition(";base64,")
            extension = {"data:image/png": "png", "data:image/jpeg": "jpg"}.get(kind)
            if not extension or not data:
                raise RuntimeContractError("workbuddy_image_scope_invalid")
            content = base64.b64decode(data, validate=True)
            name = "attachment-" + secrets.token_hex(16) + "." + extension
            path = Path(cwd) / name
            with path.open("xb") as handle:
                paths.append(path)
                handle.write(content)
            entries.append({"name":name, "sha256":hashlib.sha256(content).hexdigest(),
                            "owner":owner, "via_tool":via_tool})
        yield entries
    finally:
        for path in paths:
            path.unlink(missing_ok=True)


async def _run(driver, owner, cwd, prompt, tools, images):
    with stage_images(owner, cwd, images, via_tool="view_image" in tools.features) as refs:
        return await _dispatch(driver, owner, cwd, prompt, tools, refs)


async def _dispatch(driver, owner, cwd, prompt, tools, images):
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
