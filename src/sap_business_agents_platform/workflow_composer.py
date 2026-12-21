from __future__ import annotations

import hashlib
import json
import re
from copy import deepcopy
from typing import Any

from jsonschema import Draft202012Validator

from .workflows import normalize_workflow, validate_workflow
from .workflow_integration_capabilities import (
    WorkflowIntegrationCapability,
    workflow_integration_capability,
)


ALLOWED_PORT_TYPES = {"string", "integer", "number", "boolean", "object", "array"}
WORKFLOW_COMPILER_VERSION = 5


class WorkflowCompositionError(ValueError):
    def __init__(
        self,
        message: str,
        *,
        code: str = "workflow_composition_invalid",
        detail: Any = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.detail = detail


def compact_agent_catalog(agents: Any) -> dict[str, Any]:
    items: list[dict[str, Any]] = []
    for agent in sorted(agents.executable(), key=lambda item: str(item.get("slug") or "")):
        execution = agent.get("execution") or {}
        if not isinstance(execution.get("outputSchema"), dict):
            continue
        agent_id = str(agent.get("slug") or "")
        catalog_module = (
            agents.catalog_module(agent_id)
            if callable(getattr(agents, "catalog_module", None))
            else str(agent.get("module") or "Common")
        )
        items.append(
            {
                "agent_id": agent_id,
                "version": str(agent.get("version") or "0.0.0"),
                "module": catalog_module,
                "title": deepcopy(agent.get("title") or {}),
                "summary": deepcopy(agent.get("summary") or {}),
                "tags": [str(item) for item in agent.get("tags") or []],
                "guardrails": deepcopy(agent.get("guardrails") or {}),
                "input_schema": deepcopy(execution.get("inputSchema") or {}),
                "output_schema": deepcopy(execution.get("outputSchema") or {}),
            }
        )
    canonical = json.dumps(items, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return {
        "digest": "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest(),
        "items": items,
    }


def compile_workflow_proposal(
    *,
    workflow_id: str,
    requirement: str,
    locale: str,
    proposal: dict[str, Any],
    catalog: dict[str, Any],
    agents: Any,
    integration_catalog: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    raw_stages = proposal.get("stages")
    if not isinstance(raw_stages, list) or not raw_stages:
        raise WorkflowCompositionError("Codex composition must contain at least one stage.")

    eligible = {str(item["agent_id"]): item for item in catalog.get("items") or []}
    stages: list[dict[str, Any]] = []
    gaps: list[dict[str, Any]] = []
    used_ids: set[str] = set()
    selected_by_stage: dict[str, dict[str, Any]] = {}

    for index, raw in enumerate(raw_stages, start=1):
        if not isinstance(raw, dict):
            raise WorkflowCompositionError(f"Composition stage {index} must be an object.")
        stage_id = _unique_stage_id(str(raw.get("id") or f"stage_{index}"), used_ids)
        agent_id = str(raw.get("agent_id") or "")
        confidence = str(raw.get("confidence") or "low").lower()
        # Confidence is explanatory. Explicit design confirmation binds the user's choice.
        selected = agent_id in eligible
        runtime_requested_outputs = _deduplicate(
            [str(item) for item in raw.get("requested_outputs") or []]
        )
        stage = {
            "id": stage_id,
            "capability": _localized(raw.get("capability"), fallback=f"Stage {index}"),
            "agent_id": agent_id if selected else None,
            "confidence": confidence if confidence in {"high", "medium", "low"} else "low",
            "reason": _localized(raw.get("reason"), fallback=""),
            "bindings": deepcopy(raw.get("bindings") or []),
            "requested_outputs": runtime_requested_outputs,
            "runtime_requested_outputs": deepcopy(runtime_requested_outputs),
        }
        stages.append(stage)
        if selected:
            selected_by_stage[stage_id] = agents.get(agent_id)
            continue
        gap = {
            "gap_id": f"gap-{stage_id.replace('_', '-')}",
            "gap_type": "agent_missing",
            "resolution_target": "free_query",
            "stage_id": stage_id,
            "title": _localized(raw.get("gap_title") or raw.get("capability"), fallback=f"Missing Agent {index}"),
            "description": _localized(raw.get("gap_description") or raw.get("capability"), fallback=""),
            "required_inputs": _sanitize_port_specs(raw.get("required_inputs")),
            "required_outputs": _sanitize_port_specs(raw.get("required_outputs")),
            "guardrails": _localized_list(raw.get("guardrails")),
            "acceptance": _localized(raw.get("acceptance"), fallback="Requires an approved, executable Agent with matching inputs and outputs."),
            "status": "open",
            "agent_draft_id": None,
        }
        gaps.append(gap)

    nodes: list[dict[str, Any]] = []
    for index, stage in enumerate(stages):
        agent_id = stage.get("agent_id")
        if not agent_id:
            continue
        nodes.append(
            {
                "id": stage["id"],
                "agentId": agent_id,
                "position": {"x": 100 + index * 360, "y": 120},
            }
        )

    input_schema: dict[str, Any] = {
        "type": "object",
        "properties": {},
        "required": [],
        "additionalProperties": False,
    }
    connections: list[dict[str, Any]] = []
    accepted_sources: set[str] = set()
    processed_stage_ids: set[str] = set()

    node_by_stage = {str(item["id"]): item for item in nodes}
    guarded_stage_ids: set[str] = set()
    for stage in stages:
        agent = selected_by_stage.get(stage["id"])
        if agent is None:
            continue
        agent_input = agent["execution"]["inputSchema"]
        properties = agent_input.get("properties") or {}
        top_level_required = {str(item) for item in agent_input.get("required") or []}
        bindings = {
            str(item.get("input_port") or ""): item
            for item in stage.get("bindings") or []
            if isinstance(item, dict)
        }
        available_sources = {
            str(port): _available_source(
                binding=bindings.get(str(port)),
                target_port=str(port),
                target_schema=port_schema,
                selected_by_stage=selected_by_stage,
                allowed_source_ids=processed_stage_ids,
            )
            for port, port_schema in properties.items()
        }
        branch = _select_input_branch(
            agent_input,
            available_sources=available_sources,
            explicit_binding_ports={port for port in bindings if port},
            node_id=str(stage["id"]),
        )
        if branch is None:
            active_ports = list(properties)
            required = set(top_level_required)
            constants: dict[str, Any] = {}
        else:
            branch_required = {str(item) for item in branch.get("required") or []}
            constants = {
                str(port): constraint["const"]
                for port, constraint in (branch.get("properties") or {}).items()
                if isinstance(constraint, dict) and "const" in constraint
            }
            active = top_level_required | branch_required | set(constants)
            active_ports = [str(port) for port in properties if str(port) in active]
            required = top_level_required | branch_required

        non_empty_guards: list[dict[str, Any]] = []
        for port in active_ports:
            port_schema = properties[port]
            source = available_sources.get(port)
            if port in constants:
                source = {"scope": "constant", "value": constants[port]}
            if source is not None:
                if source.get("scope") == "node_output":
                    accepted_sources.add(str(source["nodeId"]))
                connections.append(
                    {
                        "from": source,
                        "to": {"nodeId": stage["id"], "port": str(port)},
                        "transform": {"type": "identity"},
                    }
                )
                if _requires_non_empty_guard(
                    target_schema=port_schema,
                    source=source,
                    selected_by_stage=selected_by_stage,
                ):
                    non_empty_guards.append(deepcopy(source))
                continue
            public_name = _public_input_name(
                input_schema["properties"], str(port), stage["id"], port_schema
            )
            input_schema["properties"].setdefault(public_name, deepcopy(port_schema))
            if str(port) in required and public_name not in input_schema["required"]:
                input_schema["required"].append(public_name)
            connections.append(
                {
                    "from": {"scope": "workflow_input", "port": public_name},
                    "to": {"nodeId": stage["id"], "port": str(port)},
                    "transform": {"type": "identity"},
                }
            )
        if len(non_empty_guards) > 1:
            raise WorkflowCompositionError(
                f"Node {stage['id']} requires more than one independent non-empty guard.",
                code="workflow_non_empty_guard_ambiguous",
                detail={"node_id": stage["id"], "sources": non_empty_guards},
            )
        if non_empty_guards:
            node_by_stage[str(stage["id"])]["runIf"] = {
                "source": non_empty_guards[0],
                "operator": "non_empty",
            }
            guarded_stage_ids.add(str(stage["id"]))
        processed_stage_ids.add(stage["id"])

    terminal_ids = [
        stage["id"]
        for stage in stages
        if stage["id"] in selected_by_stage and stage["id"] not in accepted_sources
    ]
    if not terminal_ids and selected_by_stage:
        terminal_ids = [next(reversed(selected_by_stage))]

    consumed_output_ports: dict[str, set[str]] = {}
    for connection in connections:
        source = connection.get("from") or {}
        if source.get("scope") != "node_output":
            continue
        consumed_output_ports.setdefault(str(source.get("nodeId") or ""), set()).add(
            str(source.get("port") or "")
        )

    output_schema: dict[str, Any] = {
        "type": "object",
        "properties": {},
        "required": [],
        "additionalProperties": False,
    }
    outputs: list[dict[str, Any]] = []
    dismissed_requested_outputs: list[dict[str, str]] = []
    for stage in stages:
        agent = selected_by_stage.get(stage["id"])
        if agent is None:
            continue
        available = agent["execution"]["outputSchema"].get("properties") or {}
        agent_input_properties = set(
            (agent["execution"].get("inputSchema") or {}).get("properties") or {}
        )
        agent_required_outputs = [
            str(item)
            for item in agent["execution"]["outputSchema"].get("required") or []
        ]
        runtime_requested = list(stage.get("runtime_requested_outputs") or [])
        requested = list(runtime_requested)
        if stage["id"] in terminal_ids:
            requested = [
                *requested,
                *(
                    port
                    for port in agent_required_outputs
                    if port not in agent_input_properties
                ),
                "business_status",
                "business_report",
            ]
        effective_requested: list[str] = []
        for port in _deduplicate(requested):
            if port not in available:
                if port not in runtime_requested:
                    continue
                gaps.append({
                    "gap_id": f"output-{stage['id']}-{port}",
                    "gap_type": "output_missing", "resolution_target": "design",
                    "stage_id": stage["id"], "port": port, "agent_id": stage["agent_id"],
                    "title": {"zh": f"缺少输出：{port}", "en": f"Missing output: {port}"},
                    "description": {"zh": "请核对所选 Agent 或调整输出要求。", "en": "Check the selected Agent or revise the output request."},
                    "status": "open",
                })
                continue
            if (
                stage["id"] in guarded_stage_ids
                and port in agent_input_properties
                and port not in consumed_output_ports.get(str(stage["id"]), set())
            ):
                if port in runtime_requested:
                    dismissed_requested_outputs.append(
                        {
                            "stage_id": str(stage["id"]),
                            "port": port,
                            "reason_code": "conditional_context_echo_not_terminal",
                        }
                    )
                continue
            effective_requested.append(port)
            name = f"{stage['id']}_{port}"
            output_schema["properties"][name] = deepcopy(available[port])
            if stage["id"] not in guarded_stage_ids or stage["id"] in terminal_ids:
                output_schema["required"].append(name)
            outputs.append(
                {
                    "name": name,
                    "source": {"scope": "node_output", "nodeId": stage["id"], "port": port},
                    "transform": {"type": "identity"},
                }
            )
        stage["requested_outputs"] = effective_requested
        if stage["id"] in guarded_stage_ids:
            guard_source = (
                (node_by_stage[str(stage["id"])].get("runIf") or {}).get("source")
                or {}
            )
            guard_port = str(guard_source.get("port") or "")
            reason_code = (
                f"no_{guard_port}"
                if re.fullmatch(r"[a-z][a-z0-9_]*", guard_port)
                else "empty_upstream_collection"
            )
            skip_outputs: dict[str, Any] = {}
            skip_ports = [
                *(
                    effective_requested
                    if stage["id"] in terminal_ids
                    else []
                ),
                *sorted(consumed_output_ports.get(str(stage["id"]), set())),
            ]
            for port in _deduplicate(skip_ports):
                port_schema = available.get(port)
                if not isinstance(port_schema, dict):
                    continue
                skip_outputs[port] = _safe_conditional_skip_value(
                    port=port,
                    schema=port_schema,
                    node_id=str(stage["id"]),
                    reason_code=reason_code,
                )
            if skip_outputs:
                node_by_stage[str(stage["id"])]["onSkip"] = {
                    "reasonCode": reason_code,
                    "outputs": skip_outputs,
                }

    title = _localized(proposal.get("title"), fallback=requirement[:80])
    description = _localized(proposal.get("description"), fallback=requirement)
    integration_inputs, output_actions, integration_gaps = _compile_integrations(
        proposal=proposal,
        integration_catalog=integration_catalog or {"items": [], "bindings": []},
        connections=connections,
    )
    gaps.extend(integration_gaps)
    workflow = {
        "schemaVersion": 2,
        "id": workflow_id,
        "version": "0.1.0",
        "title": title,
        "description": description,
        "mode": "deterministic",
        "readOnly": True,
        "inputSchema": input_schema,
        "outputSchema": output_schema,
        "nodes": nodes,
        "connections": connections,
        "outputs": outputs,
        "integrationInputs": integration_inputs,
        "outputActions": output_actions,
        "policies": {"onInconclusive": "continue_if_required_outputs_present"},
    }
    workflow = normalize_workflow(workflow, agents)
    if nodes:
        validate_workflow(workflow, agents, source="generated-workflow", require_pins=True)
    defaults = proposal.get("validation_defaults")
    safe_defaults = {
        str(key): value
        for key, value in (defaults.items() if isinstance(defaults, dict) else [])
        if str(key) in input_schema["properties"]
    }
    composition = {
        "requirement": requirement,
        "locale": locale if locale in {"zh", "en"} else "zh",
        "intent": _localized(proposal.get("intent"), fallback=requirement),
        "catalog_digest": str(catalog.get("digest") or ""),
        "integration_catalog_digest": str(
            (integration_catalog or {}).get("digest") or ""
        ),
        "stages": stages,
        "gaps": gaps,
        "validation_defaults": safe_defaults,
        "clarification_question": "",
        "error": None,
        "compiler_version": WORKFLOW_COMPILER_VERSION,
        "proposal_snapshot": deepcopy(proposal),
        "output_normalization": {
            "dismissed_requested_outputs": dismissed_requested_outputs,
        },
    }
    return workflow, composition


def _compile_integrations(
    *,
    proposal: dict[str, Any],
    integration_catalog: dict[str, Any],
    connections: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    bindings = {
        str(item.get("binding_id") or ""): item
        for item in integration_catalog.get("bindings") or []
        if isinstance(item, dict) and item.get("binding_id")
    }
    catalog_items = [
        item
        for item in integration_catalog.get("items") or []
        if isinstance(item, dict)
    ]
    integration_inputs: list[dict[str, Any]] = []
    output_actions: list[dict[str, Any]] = []
    gaps: list[dict[str, Any]] = []
    used_ids: set[str] = set()

    for index, raw in enumerate(proposal.get("integration_inputs") or [], start=1):
        if not isinstance(raw, dict):
            continue
        capability_id = str(raw.get("capability") or "mail.v1")
        capability = workflow_integration_capability(capability_id)
        item_id = _unique_stage_id(
            str(raw.get("id") or f"{capability_id.split('.')[0]}_input_{index}"), used_ids
        )
        operation = str(raw.get("operation") or "")
        if capability is None or operation not in capability.input_operations:
            raise WorkflowCompositionError(
                f"Integration input {item_id} has an unsupported operation.",
                code="workflow_integration_operation_invalid",
            )
        binding, gap_type = _available_integration_binding(
            raw,
            bindings=bindings,
            catalog_items=catalog_items,
            capability=capability,
            operation=operation,
        )
        if binding is None:
            gaps.append(_integration_gap(raw, item_id, gap_type, capability, operation))
            continue
        target_stage = str(raw.get("target_stage_id") or "")
        target_agent_port = str(raw.get("target_input_port") or "")
        target_port = next(
            (
                str(source.get("port") or "")
                for connection in connections
                if str((connection.get("to") or {}).get("nodeId") or "")
                == target_stage
                and str((connection.get("to") or {}).get("port") or "")
                == target_agent_port
                and (source := connection.get("from") or {}).get("scope")
                == "workflow_input"
            ),
            "",
        )
        if not target_port:
            raise WorkflowCompositionError(
                f"Integration input {item_id} does not target an exposed workflow input.",
                code="workflow_integration_target_invalid",
                detail={
                    "target_stage_id": target_stage,
                    "target_input_port": target_agent_port,
                },
            )
        integration_inputs.append(
            {
                "id": item_id,
                "capability": capability.capability,
                "operation": operation,
                "connectionId": binding["connection_id"],
                "integrationBackendId": binding["integration_backend_id"],
                "bindingId": binding["binding_id"],
                "nativeServer": binding["native_server"],
                "nativeTool": binding["native_tool"],
                "schemaHash": binding["schema_hash"],
                "targetPort": target_port,
                "arguments": deepcopy(raw.get("arguments") or {}),
                **(
                    {"resultPointer": str(raw.get("result_pointer"))}
                    if raw.get("result_pointer")
                    else {}
                ),
                "bindingSnapshot": _binding_snapshot(binding),
            }
        )

    for index, raw in enumerate(proposal.get("output_actions") or [], start=1):
        if not isinstance(raw, dict):
            continue
        capability_id = str(raw.get("capability") or "mail.v1")
        capability = workflow_integration_capability(capability_id)
        item_id = _unique_stage_id(
            str(raw.get("id") or f"{capability_id.split('.')[0]}_action_{index}"), used_ids
        )
        operation = str(raw.get("operation") or "draft")
        if capability is None or operation not in capability.output_operations:
            raise WorkflowCompositionError(
                f"Output action {item_id} has an unsupported operation.",
                code="workflow_integration_operation_invalid",
            )
        action = {
            "id": item_id,
            "capability": capability.capability,
            "operation": operation,
            "draftMapping": deepcopy(raw.get("draft_mapping") or {}),
        }
        if not capability.requires_output_binding(operation):
            output_actions.append(action)
            continue
        binding, gap_type = _available_integration_binding(
            raw,
            bindings=bindings,
            catalog_items=catalog_items,
            capability=capability,
            operation=operation,
        )
        if binding is None:
            gaps.append(_integration_gap(raw, item_id, gap_type, capability, operation))
            continue
        action.update(
            {
                "connectionId": binding["connection_id"],
                "integrationBackendId": binding["integration_backend_id"],
                "bindingId": binding["binding_id"],
                "nativeServer": binding["native_server"],
                "nativeTool": binding["native_tool"],
                "schemaHash": binding["schema_hash"],
                "approvalPolicy": "always" if capability.requires_approval(operation) else "none",
                "bindingSnapshot": _binding_snapshot(binding),
            }
        )
        output_actions.append(action)

    for index, raw in enumerate(proposal.get("integration_gaps") or [], start=1):
        if not isinstance(raw, dict):
            continue
        item_id = _unique_stage_id(
            str(raw.get("id") or f"integration_gap_{index}"), used_ids
        )
        requested_type = str(raw.get("gap_type") or "plugin_missing")
        if requested_type not in {
            "plugin_missing",
            "connection_required",
            "reauthentication_required",
            "permission_required",
            "runtime_adapter_unavailable",
            "tool_contract_changed",
        }:
            requested_type = "plugin_missing"
        capability = workflow_integration_capability(str(raw.get("capability") or "mail.v1"))
        if capability is None:
            raise WorkflowCompositionError(
                f"Integration gap {item_id} has an unsupported capability.",
                code="workflow_integration_operation_invalid",
            )
        gaps.append(
            _integration_gap(
                raw,
                item_id,
                requested_type,
                capability,
                str(raw.get("operation") or "search"),
            )
        )
    return integration_inputs, output_actions, gaps


def _available_integration_binding(
    raw: dict[str, Any],
    *,
    bindings: dict[str, dict[str, Any]],
    catalog_items: list[dict[str, Any]],
    capability: WorkflowIntegrationCapability,
    operation: str,
) -> tuple[dict[str, Any] | None, str]:
    binding_id = str(raw.get("binding_id") or "")
    binding = bindings.get(binding_id)
    if binding is None or binding.get("capability") != capability.capability or binding.get(
        "operation"
    ) != operation:
        capability_items = [
            item
            for item in catalog_items
            if any(
                isinstance(entry, dict)
                and entry.get("capability") == capability.capability
                for entry in item.get("capabilities") or []
            )
        ]
        if not capability_items:
            return None, "plugin_missing"
        if any(
            not (item.get("compatibility") or {}).get("supported", False)
            for item in capability_items
        ):
            return None, "runtime_adapter_unavailable"
        if any(item.get("auth_status") in {"expired", "not_logged_in"} for item in capability_items):
            return None, "reauthentication_required"
        return None, "connection_required"
    if binding.get("connection_status") == "authentication_required":
        return None, "reauthentication_required"
    if binding.get("connection_status") != "ready" or not binding.get(
        "connection_enabled"
    ):
        return None, "connection_required"
    if not binding.get("enabled"):
        return None, "permission_required"
    if operation in capability.read_only_input_operations and not binding.get("read_only"):
        return None, "permission_required"
    return binding, ""


def _binding_snapshot(binding: dict[str, Any]) -> dict[str, Any]:
    return {
        "connectionId": binding["connection_id"],
        "integrationBackendId": binding["integration_backend_id"],
        "runtimeProviderId": binding.get("runtime_provider_id"),
        **({"adapterVersion": binding["adapter_version"]} if binding.get("adapter_version") else {}),
        "nativeServer": binding["native_server"],
        "nativeTool": binding["native_tool"],
        "schemaHash": binding["schema_hash"],
        "inputSchema": deepcopy(binding.get("input_schema") or {}),
        "outputSchema": deepcopy(binding.get("output_schema") or {}),
        "readOnly": bool(binding.get("read_only")),
        "sideEffect": bool(binding.get("side_effect")),
        "approvalPolicy": binding.get("approval_policy") or "none",
    }


def _integration_gap(
    raw: dict[str, Any],
    gap_id: str,
    gap_type: str,
    capability: WorkflowIntegrationCapability,
    operation: str,
) -> dict[str, Any]:
    default_title = (
        {"zh": "需要邮件连接能力", "en": "Mail connection capability required"}
        if capability.capability == "mail.v1"
        else {"zh": "需要外部连接能力", "en": "External connection capability required"}
    )
    title = raw.get("gap_title") or raw.get("title") or default_title
    description = raw.get("gap_description") or raw.get("description") or {
        "zh": f"工作流需要 {capability.capability}/{operation}，请在插件页面完成配置。",
        "en": f"This workflow requires {capability.capability}/{operation}; configure it on Plugins.",
    }
    return {
        "gap_id": f"gap-{gap_id.replace('_', '-')}",
        "gap_type": gap_type,
        "resolution_target": "plugins",
        "required_capability": capability.capability,
        "required_operation": operation,
        "target_runtime_provider_id": raw.get("runtime_provider_id"),
        "title": _localized(title, fallback="Mail integration required"),
        "description": _localized(description, fallback="Mail integration is not ready."),
        "status": "open",
    }


def _safe_conditional_skip_value(
    *, port: str, schema: dict[str, Any], node_id: str, reason_code: str
) -> Any:
    if "const" in schema:
        candidate: Any = deepcopy(schema["const"])
    elif schema.get("type") == "array":
        candidate = []
    elif port == "business_status" and schema.get("type") == "string":
        allowed = schema.get("enum")
        if isinstance(allowed, list) and "inconclusive" not in allowed:
            candidate = None
        else:
            candidate = "inconclusive"
    elif schema.get("type") == "boolean" and (
        port in {"source_complete", "evidence_complete", "business_complete"}
        or port.endswith("_evidence_complete")
    ):
        candidate = False
    elif port == "business_report" and schema.get("type") == "object":
        candidate = {
            "status": "inconclusive",
            "reason_code": reason_code,
            "summary": {
                "zh": (
                    "P2P 未生成可供付款准备复核的应付证据分组，AP 阶段未执行。"
                    if reason_code == "no_ap_payment_scopes"
                    else "上游未生成可供最终阶段复核的业务证据，条件阶段未执行。"
                ),
                "en": (
                    "P2P produced no AP evidence scope for payment-readiness review, so the AP stage was not executed."
                    if reason_code == "no_ap_payment_scopes"
                    else "The upstream stage produced no business evidence for final review, so the conditional stage was not executed."
                ),
            },
        }
    else:
        candidate = None
    if candidate is None or not Draft202012Validator(schema).is_valid(candidate):
        raise WorkflowCompositionError(
            f"Node {node_id} cannot derive a safe skipped value for output {port}.",
            code="workflow_conditional_skip_output_unavailable",
            detail={"node_id": node_id, "port": port},
        )
    return candidate


def gap_free_query_prompt(gap: dict[str, Any], *, locale: str) -> str:
    if str(gap.get("gap_type") or "agent_missing") != "agent_missing":
        raise WorkflowCompositionError(
            "Only Agent gaps can be opened in free query.",
            code="workflow_gap_resolution_invalid",
            detail={
                "gap_type": gap.get("gap_type"),
                "resolution_target": gap.get("resolution_target"),
            },
        )
    title = _localized(gap.get("title"), fallback="Missing Agent")
    description = _localized(gap.get("description"), fallback="")
    guardrails = _localized_list(gap.get("guardrails"))
    acceptance = _localized(gap.get("acceptance"), fallback="")
    language = "zh" if locale == "zh" else "en"
    if language == "zh":
        return (
            f"为缺口 Agent 调研并执行一次严格只读的 SAP 自由查询：{title['zh']}。\n"
            f"功能要求：{description['zh']}\n"
            f"期望输入端口：{json.dumps(gap.get('required_inputs') or [], ensure_ascii=False)}\n"
            f"期望输出端口：{json.dumps(gap.get('required_outputs') or [], ensure_ascii=False)}\n"
            f"安全边界：{'；'.join(guardrails['zh']) or '仅允许 GET 和已批准的只读 Skill'}。\n"
            f"验收要求：{acceptance['zh']}。不得创建或修改 SAP 业务数据。"
        )
    return (
        f"Research and execute one strictly read-only SAP free query for this missing Agent: {title['en']}.\n"
        f"Required capability: {description['en']}\n"
        f"Expected input ports: {json.dumps(gap.get('required_inputs') or [])}\n"
        f"Expected output ports: {json.dumps(gap.get('required_outputs') or [])}\n"
        f"Guardrails: {'; '.join(guardrails['en']) or 'GET and approved read-only Skills only'}.\n"
        f"Acceptance: {acceptance['en']}. Never create or modify SAP business data."
    )


def _validated_binding_source(
    binding: Any,
    *,
    target_port: str,
    target_schema: dict[str, Any],
    selected_by_stage: dict[str, dict[str, Any]],
    allowed_source_ids: set[str],
) -> dict[str, Any] | None:
    if not isinstance(binding, dict):
        return None
    source_stage = str(binding.get("source_stage_id") or "")
    source_port = str(binding.get("source_output_port") or "")
    if (
        source_port != target_port
        or source_stage not in selected_by_stage
        or source_stage not in allowed_source_ids
    ):
        return None
    output_schema = selected_by_stage[source_stage]["execution"]["outputSchema"]
    source_schema = (output_schema.get("properties") or {}).get(source_port)
    if not isinstance(source_schema, dict):
        return None
    source_type = str(source_schema.get("type") or "")
    target_type = str(target_schema.get("type") or "")
    if source_type != target_type and not (source_type == "integer" and target_type == "number"):
        return None
    return {"scope": "node_output", "nodeId": source_stage, "port": source_port}


def _available_source(
    *,
    binding: Any,
    target_port: str,
    target_schema: dict[str, Any],
    selected_by_stage: dict[str, dict[str, Any]],
    allowed_source_ids: set[str],
) -> dict[str, Any] | None:
    return _validated_binding_source(
        binding,
        target_port=target_port,
        target_schema=target_schema,
        selected_by_stage=selected_by_stage,
        allowed_source_ids=allowed_source_ids,
    ) or _unique_compatible_source(
        target_port=target_port,
        target_schema=target_schema,
        selected_by_stage=selected_by_stage,
        allowed_source_ids=allowed_source_ids,
    )


def _select_input_branch(
    input_schema: dict[str, Any],
    *,
    available_sources: dict[str, dict[str, Any] | None],
    explicit_binding_ports: set[str],
    node_id: str,
) -> dict[str, Any] | None:
    branches = input_schema.get("oneOf")
    if not isinstance(branches, list) or not branches:
        return None
    top_required = {str(item) for item in input_schema.get("required") or []}
    candidates: list[tuple[int, int, dict[str, Any]]] = []
    for index, raw_branch in enumerate(branches):
        if not isinstance(raw_branch, dict):
            continue
        required = {str(item) for item in raw_branch.get("required") or []}
        constants = {
            str(port): value["const"]
            for port, value in (raw_branch.get("properties") or {}).items()
            if isinstance(value, dict) and "const" in value
        }
        forbidden = {
            str(item)
            for item in ((raw_branch.get("not") or {}).get("required") or [])
        }
        relevant = top_required | required | set(constants)
        if any(available_sources.get(port) is not None for port in forbidden):
            continue
        if any(port not in relevant for port in explicit_binding_ports):
            continue
        upstream_score = sum(
            1
            for port in required
            if (available_sources.get(port) or {}).get("scope") == "node_output"
        )
        explicit_score = sum(1 for port in required if port in explicit_binding_ports)
        candidates.append((upstream_score, explicit_score, raw_branch))
    if not candidates:
        raise WorkflowCompositionError(
            f"Node {node_id} does not satisfy any oneOf input branch.",
            code="workflow_branch_unmatched",
            detail={"node_id": node_id},
        )
    best_score = max((item[0], item[1]) for item in candidates)
    best = [item[2] for item in candidates if (item[0], item[1]) == best_score]
    if len(best) == 1:
        return best[0]
    direct = [
        branch
        for branch in best
        if any(
            isinstance(value, dict) and value.get("const") == "direct"
            for value in (branch.get("properties") or {}).values()
        )
    ]
    if best_score == (0, 0) and len(direct) == 1:
        return direct[0]
    raise WorkflowCompositionError(
        f"Node {node_id} has an ambiguous oneOf input branch.",
        code="workflow_branch_ambiguous",
        detail={"node_id": node_id, "candidate_count": len(best)},
    )


def _requires_non_empty_guard(
    *,
    target_schema: dict[str, Any],
    source: dict[str, Any],
    selected_by_stage: dict[str, dict[str, Any]],
) -> bool:
    if source.get("scope") != "node_output":
        return False
    if str(target_schema.get("type") or "") != "array" or int(target_schema.get("minItems") or 0) < 1:
        return False
    source_node = str(source.get("nodeId") or "")
    source_port = str(source.get("port") or "")
    agent = selected_by_stage.get(source_node) or {}
    source_schema = (
        ((agent.get("execution") or {}).get("outputSchema") or {}).get("properties") or {}
    ).get(source_port)
    if not isinstance(source_schema, dict) or str(source_schema.get("type") or "") != "array":
        return False
    return int(source_schema.get("minItems") or 0) < int(target_schema.get("minItems") or 0)


def _unique_compatible_source(
    *,
    target_port: str,
    target_schema: dict[str, Any],
    selected_by_stage: dict[str, dict[str, Any]],
    allowed_source_ids: set[str],
) -> dict[str, Any] | None:
    candidates: list[dict[str, Any]] = []
    for stage_id, agent in selected_by_stage.items():
        if stage_id not in allowed_source_ids:
            continue
        output_schema = agent["execution"]["outputSchema"]
        source_schema = (output_schema.get("properties") or {}).get(target_port)
        if not isinstance(source_schema, dict):
            continue
        source_type = str(source_schema.get("type") or "")
        target_type = str(target_schema.get("type") or "")
        if source_type == target_type or (source_type == "integer" and target_type == "number"):
            candidates.append(
                {"scope": "node_output", "nodeId": stage_id, "port": target_port}
            )
    return candidates[0] if len(candidates) == 1 else None


def _public_input_name(
    properties: dict[str, Any], port: str, stage_id: str, schema: dict[str, Any]
) -> str:
    if port not in properties:
        return port
    if _schema_signature(properties[port]) == _schema_signature(schema):
        return port
    candidate = f"{stage_id}_{port}"
    index = 1
    while candidate in properties:
        index += 1
        candidate = f"{stage_id}_{port}_{index}"
    return candidate


def _schema_signature(schema: Any) -> str:
    if not isinstance(schema, dict):
        return ""
    relevant = {
        key: schema[key]
        for key in ("type", "format", "pattern", "enum", "minLength", "maxLength")
        if key in schema
    }
    return json.dumps(relevant, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _unique_stage_id(value: str, used: set[str]) -> str:
    normalized = re.sub(r"[^a-z0-9_]+", "_", value.lower()).strip("_") or "stage"
    if not normalized[0].isalpha():
        normalized = f"stage_{normalized}"
    candidate = normalized
    index = 1
    while candidate in used:
        index += 1
        candidate = f"{normalized}_{index}"
    used.add(candidate)
    return candidate


def _localized(value: Any, *, fallback: str) -> dict[str, str]:
    if isinstance(value, dict):
        zh = str(value.get("zh") or value.get("en") or fallback)
        en = str(value.get("en") or value.get("zh") or fallback)
        return {"zh": zh, "en": en}
    text = str(value or fallback)
    return {"zh": text, "en": text}


def _localized_list(value: Any) -> dict[str, list[str]]:
    if isinstance(value, dict):
        zh = [str(item) for item in value.get("zh") or value.get("en") or []]
        en = [str(item) for item in value.get("en") or value.get("zh") or []]
        return {"zh": zh, "en": en}
    if isinstance(value, list):
        items = [str(item) for item in value]
        return {"zh": items, "en": items}
    return {"zh": [], "en": []}


def _sanitize_port_specs(value: Any) -> list[dict[str, Any]]:
    specs: list[dict[str, Any]] = []
    if not isinstance(value, list):
        return specs
    for item in value:
        if not isinstance(item, dict):
            continue
        name = re.sub(r"[^a-z0-9_]+", "_", str(item.get("name") or "").lower()).strip("_")
        kind = str(item.get("type") or "string")
        if not name or kind not in ALLOWED_PORT_TYPES:
            continue
        specs.append(
            {
                "name": name,
                "type": kind,
                "description": _localized(item.get("description"), fallback=name),
                "required": bool(item.get("required", True)),
            }
        )
    return specs


def _deduplicate(values: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for value in values:
        if value and value not in seen:
            seen.add(value)
            result.append(value)
    return result
