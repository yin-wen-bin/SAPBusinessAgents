"""Match a native tool to one mail operation. Never infer from prose or sibling tools."""
from __future__ import annotations

import re
from typing import Any

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError
from referencing.exceptions import Unresolvable


MAIL_CAPABILITY = "mail.v1"
_PROVIDERS = {"gmail", "google-mail", "outlook", "outlook-email", "outlook-mail", "microsoft-outlook"}
_ACTIONS = {
    "search": ("search", "list", "find", "query"),
    "read": ("read", "get", "fetch"),
    "send": ("send",),
}
_FIELDS = {
    "search": {"q", "query", "search", "filter", "search_query", "searchQuery", "mailbox", "folder"},
    "read": {"id", "message_id", "messageId", "mail_id", "email_id", "emailId", "message_ids", "ids"},
    "send": {"to", "subject", "body"},
}


def _key(value: str) -> str:
    return re.sub(r"(?<=[a-z])(?=[A-Z])", "_", value).lower().replace("-", "_").replace(".", "_")


def known_mail_service(native_id: str) -> bool:
    return mail_provider(native_id) is not None


def mail_provider(value: str) -> str | None:
    identity = _key(value.strip()).replace(" ", "-").replace("_", "-").removesuffix("-app")
    if identity in _PROVIDERS:
        return "gmail" if identity in {"gmail", "google-mail"} else "outlook"
    return None


def _accepts(schema: dict, operation: str, *, explicit: bool) -> bool:
    if not isinstance(schema, dict) or not schema or schema.get("type", "object") != "object":
        return False
    props = schema.get("properties", {})
    if not isinstance(props, dict):
        return False
    # Do not resolve remote references supplied in tool descriptions.
    def external_ref(value):
        if isinstance(value, dict):
            return any((k in {"$ref", "$dynamicRef"} and not str(v).startswith("#"))
                       or external_ref(v) for k, v in value.items())
        return isinstance(value, list) and any(map(external_ref, value))

    try:
        if external_ref(schema):
            return False
        Draft202012Validator.check_schema(schema)
        if operation == "send":
            if not _FIELDS["send"].issubset(props):
                return False
            return Draft202012Validator(schema).is_valid({
                "to": ["user@example.org"], "cc": [], "bcc": [], "subject": "Review", "body": "Body",
            })
    except (SchemaError, Unresolvable, ValueError, TypeError, RecursionError):
        return False
    if {"to", "cc", "bcc", "body", "recipient", "recipients"} & set(props):
        return False
    # An explicitly named mail listing may have only pagination options.
    if operation == "search" and explicit and set(props) <= {"limit", "offset", "cursor", "page", "page_size"}:
        return True
    for key in _FIELDS[operation]:
        field = props.get(key)
        if not isinstance(field, dict):
            continue
        types = field.get("type", "string")
        if not isinstance(types, list):
            types = [types]
        if "string" in types or (operation == "read" and "integer" in types):
            return True
        if "array" in types and key in {"message_ids", "ids"}:
            items = field.get("items", {})
            if isinstance(items, dict) and items.get("type", "string") in ("string", "integer"):
                return True
    return False


def match_mail_tool(native_id: str, tool: dict[str, Any], *, custom: bool = False) -> tuple[str, bool] | None:
    """Return (operation, needs manual selection) or no eligible operation."""
    if not isinstance(tool, dict):
        return None
    native_tool = str(tool.get("native_tool") or "")
    if native_id.startswith("codex_apps:"):
        # Hosted services share one server. Only the verified mailbox namespace is eligible.
        namespace, _, native_tool = native_tool.partition(".")
        if mail_provider(namespace) != native_id.split(":")[1] or not native_tool or "__" in native_tool:
            return None
        native_id = namespace
    name = _key(native_tool).split("__")[-1]
    provider = known_mail_service(native_id)
    for prefix in ("gmail_", "outlook_email_", "outlook_", "google_mail_"):
        if name.startswith(prefix) and provider:
            name = name[len(prefix):]
            break
    for operation, verbs in _ACTIONS.items():
        action = next((verb for verb in verbs if name == verb or name.startswith(verb + "_")), None)
        if not action:
            continue
        noun = name[len(action):].lstrip("_")
        explicit = noun in {"mail", "mails", "email", "emails", "mail_message", "mail_messages", "email_message", "email_messages"}
        manual = not explicit and not provider
        if not explicit and (noun not in {"message", "messages", ""} or not (provider or custom)):
            return None
        # A bare verb needs manual selection even on a known provider.
        manual = manual or not noun
        if tool.get("destructive") or (operation != "send" and tool.get("read_only") is False):
            return None
        if operation == "send" and tool.get("read_only") is True:
            return None
        if not _accepts(tool.get("input_schema", {}), operation, explicit=explicit):
            return None
        return operation, manual
    return None


def mail_candidates(native_id: str, tools: list[dict], *, custom: bool = False) -> list[dict]:
    result = []
    for tool in tools:
        match = match_mail_tool(native_id, tool, custom=custom)
        if match:
            operation, manual = match
            result.append({**tool, "mail_operation": operation, "manual_selection": manual})
    return result


def mail_capabilities(native_id: str, candidates: list[dict]) -> list[dict]:
    if not candidates and not known_mail_service(native_id):
        return []
    return [{"capability": MAIL_CAPABILITY,
             "operations": sorted({tool["mail_operation"] for tool in candidates})}]
