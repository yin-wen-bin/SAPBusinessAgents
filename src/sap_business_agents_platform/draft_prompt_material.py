"""Lossless, request-only views of *already authorized* draft/review material.

References point into the same JSON document, never to disk or another revision.
Neither the views nor the runtime's token estimates are persistence/acceptance data.
"""
from __future__ import annotations

import json
import re
from collections import Counter
from typing import Any

from .runtime_contract import RuntimeContractError

REF = "$sapba_content_ref"
_EMBEDDED_REF = re.compile(r"""\{\s*(["'])\$sapba_content_ref\1\s*:\s*(["'])/[^\r\n"']*\2\s*\}""")
SECTIONS = frozenset({"draft", "history", "trial", "feedback", "instructions", "tools", "schema", "issues", "context"})
STAGES = {
    "draft_prompt_capacity_preflight": "preflight",
    "draft_prompt_provider_context_limit": "provider",
    "draft_prompt_transport_limit": "transport",
    "draft_prompt_workspace_limit": "workspace",
}


def _pointer(key: str) -> str:
    return key.replace("~", "~0").replace("/", "~1")


def compact_draft(package: dict, *, references: dict[str, str] | None = None) -> dict:
    """Do not deduplicate schema nodes, rule clauses or business records."""
    view = {k: v for k, v in package.items() if k != "binary_files"}
    seen: dict[str, str] = {}
    for key in ("rules", "readme"):
        value = view.get(key)
        if not isinstance(value, str):
            continue
        path = seen.get(value)
        if path and len(value) > len(path) + len(REF) + 10:
            view[key] = {REF: path}
            if references is not None:
                references["/" + key] = path
        else:
            seen.setdefault(value, "/" + key)
    if isinstance(view.get("files"), dict):
        files = {}
        for name, value in view["files"].items():
            location = seen.get(value) if isinstance(value, str) else None
            if location is not None and len(value) > len(location) + len(REF) + 10:
                files[name] = {REF: location}
                if references is not None:
                    references["/files/" + _pointer(name)] = location
            else:
                files[name] = value
                if isinstance(value, str):
                    seen.setdefault(value, "/files/" + _pointer(name))
        view["files"] = files
    return view


def compact_trial(public: dict, *, references: dict[str, str] | None = None) -> dict:
    """Only alias byte-equivalent *whole views*. Logical rows retain their order and multiplicity."""
    view = dict(public)
    seen: dict[str, str] = {}
    for key in ("output", "business_report", "presentation"):
        value = view.get(key)
        if not isinstance(value, (list, dict)):
            continue
        encoded = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        if len(encoded) > 64 and encoded in seen:
            view[key] = {REF: seen[encoded]}
            if references is not None:
                references["/" + key] = seen[encoded]
        else:
            seen[encoded] = "/" + key
    return view


def reject_projection_artifacts(candidate: Any, original: Any = None) -> None:
    """An output-only placeholder is not a rule, file, edit value or evidence."""
    if candidate is original:
        return
    if isinstance(candidate, dict):
        before = original if isinstance(original, dict) else {}
        if (set(candidate) == {REF} and isinstance(candidate[REF], str)
                and candidate[REF].startswith("/") and candidate != before):
            raise RuntimeContractError("runtime_agent_feedback_invalid")
        for key, value in candidate.items():
            reject_projection_artifacts(value, before.get(key))
    elif isinstance(candidate, list):
        before = original if isinstance(original, list) else []
        for i, value in enumerate(candidate):
            reject_projection_artifacts(value, before[i] if i < len(before) else None)
    elif isinstance(candidate, str) and REF in candidate and candidate != original:
        # Files are strings, including JSON files. Don't reject prose merely
        # mentioning the reserved key, or mutate a pre-existing unchanged file.
        def markers(s):
            return Counter(match[0] for match in _EMBEDDED_REF.finditer(s))
        if markers(candidate) - markers(original if isinstance(original, str) else ""):
            raise RuntimeContractError("runtime_agent_feedback_invalid")
        try:
            decoded = json.loads(candidate)
        except (ValueError, RecursionError):
            if candidate.strip() == REF:
                raise RuntimeContractError("runtime_agent_feedback_invalid") from None
            return
        if isinstance(decoded, (list, dict)):
            try:
                previous = json.loads(original) if isinstance(original, str) else None
            except (ValueError, RecursionError):
                previous = None
            reject_projection_artifacts(decoded, previous)


def _chars(raw) -> dict:
    return {k: v for k, v in raw.items() if k in SECTIONS and type(v) is int and v >= 0} if isinstance(raw, dict) else {}


def check_request(prompt, *, window_tokens=None, exact_input_tokens=None, reserved_output_tokens=None,
                  source=None, section_chars=None):
    """Hard-reject only proven overflow for this final, provider-bound input.

    The adapters have no universally reliable first-turn tokenizer/window.
    A bundled catalog maximum, another session's usage, and len(prompt) are
    deliberately not substitutes for either operand. Missing output reservation
    is treated as zero for proving overflow, not as available output capacity.
    """
    if (source not in ("bound_runtime", "provider") or type(window_tokens) is not int or window_tokens <= 0
            or type(exact_input_tokens) is not int or exact_input_tokens < 0):
        return
    reserve_known = type(reserved_output_tokens) is int and reserved_output_tokens >= 0
    if exact_input_tokens + (reserved_output_tokens if reserve_known else 0) > window_tokens:
        error = RuntimeContractError("draft_prompt_capacity_preflight")
        error.detail.update(window_tokens=window_tokens, exact_input_tokens=exact_input_tokens,
                            section_chars=_chars(section_chars))
        if reserve_known:
            error.detail["reserved_output_tokens"] = reserved_output_tokens
        raise error


def annotate_failure(exc, section_chars) -> None:
    """Attach counts only; retaining the exception preserves cleanup precedence."""
    exc.draft_section_chars = _chars(section_chars)


def context_failure(exc):
    """Classify structured facts only. Never echo provider messages or input text."""
    counts = {}
    seen = set()
    while exc is not None and id(exc) not in seen and len(seen) < 8:
        seen.add(id(exc))
        code = getattr(exc, "code", None)
        detail = getattr(exc, "detail", None)
        detail = detail if isinstance(detail, dict) else {}
        if detail.get("cleanup_failure_code") or code in ("runtime_cleanup_incomplete", "runtime_cancelled",
                "agent_feedback_timeout", "agent_feedback_cleanup_failed") or isinstance(exc, TimeoutError):
            return None
        counts = counts or _chars(getattr(exc, "draft_section_chars", None)) or _chars(detail.get("section_chars"))
        if code in ("workbuddy_message_limit", "workbuddy_output_limit", "workbuddy_cli_command_too_long"):
            code = "draft_prompt_transport_limit"
        elif code == "agent_harness_source_too_large":
            code = "draft_prompt_workspace_limit"
        elif code not in tuple(STAGES):
            native = getattr(exc, "data", None)
            native = native if isinstance(native, dict) else {}
            if any(v in ("contextWindowExceeded", "context_length_exceeded") for v in
                   (("contextWindowExceeded" if code == "workbuddy_context_window_exceeded" else code),
                    detail.get("native_error_code"), detail.get("upstream_error_code"),
                    native.get("codexErrorInfo"), native.get("codex_error_info"), native.get("code"))):
                code = "draft_prompt_provider_context_limit"
        if isinstance(code, str) and code in STAGES:
            result = {"stage": STAGES[code], "section_chars": counts}
            for k in ("window_tokens", "exact_input_tokens", "reserved_output_tokens"):
                if type(detail.get(k)) is int and detail[k] >= 0:
                    result[k] = detail[k]
            return code, result
        exc = exc.__cause__
    return None
