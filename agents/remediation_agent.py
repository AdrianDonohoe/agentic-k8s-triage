"""
agents/remediation_agent.py — Remediation Agent node.

Responsibilities:
  1. Retrieve top-k runbooks from ProceduralMemory (similarity + success rate)
  2. Use the LLM to select the best runbook and generate a step-by-step plan
  3. Flag actions that require HITL approval
  4. Execute approved actions via KubectlTools
  5. Store the resolution in EpisodicMemory and update SemanticMemory
"""
from __future__ import annotations

import uuid

from langchain_core.messages import HumanMessage, SystemMessage

import config
from agents.schemas import RemediationPlan
from agents.state import AgentState
from agents.trace import execution_entries as _execution_entries, remediation_entries as _remediation_entries
from llm import get_structured_llm
from memory.episodic import EpisodicMemory, IncidentRecord
from memory.procedural import ProceduralMemory
from memory.semantic import SemanticMemory
from tools.kubectl import KubectlTools

_SYSTEM_PLAN = """You are a Kubernetes SRE. Given a confirmed diagnosis and relevant runbooks,
produce a concrete remediation plan. Follow the runbook mitigation steps closely.

Rules:
- Only use restart_deployment or scale_deployment if the affected resource is a Deployment. Never use them for a standalone Pod.
- Only use drain_node or cordon_node if a node is the root cause.
- For configuration errors (missing ConfigMap/Secret key): use observe_only to describe the manual fix the operator must perform, then delete_pod to force a restart after the fix.
- For OOMKilled on a standalone pod (Owner: <none>): use only observe_only to instruct the operator to delete and recreate the pod with increased memory limits. Do NOT use delete_pod — recreating from the original spec would apply the same limits and OOMKill again immediately.
- For OOMKilled on a Deployment-managed pod: use observe_only to instruct the operator to patch the Deployment's memory limit, then restart_deployment.
- For CrashLoopBackOff on a standalone pod (Owner: <none>): use only observe_only UNLESS the root cause is a ConfigMap or Secret that has been fixed. Recreating from the same spec will crash again for application-level issues.
- For ServiceEndpointsMissing with a selector mismatch: use patch_service_selector to fix the incorrect selector, then verify with observe_only.
- Use observe_only for any step that requires human judgment or cannot be automated.
- delete_pod is the correct action when a pod needs to be restarted after a config fix (not for resource limit changes).
- Prefer fewer, precise steps over broad, speculative ones.

Allowed actions: delete_pod, restart_deployment, drain_node, cordon_node, scale_deployment, patch_service_selector, observe_only.

Respond with a JSON object with exactly these keys:
{
  "selected_runbook": "<runbook title string>",
  "steps": [{"description": "<string>", "action": "<action>"}],
  "confidence": <float 0.0-1.0>,
  "rationale": "<string>"
}
"""


def _resolve_broken_selector(state: AgentState, resource: str, namespace: str, kubectl: KubectlTools) -> dict:
    """
    Return the service's current (broken) selector.
    Prefers the explicit 'selector' key in the alert payload (simple format).
    Falls back to reading the live service spec for Alertmanager-format alerts
    where the selector is not included in the payload.
    """
    selector = state.get("alert_payload", {}).get("selector", {})
    if selector:
        return selector
    if hasattr(kubectl, "_core"):
        try:
            svc_result = kubectl.get_service(resource, namespace)
            if svc_result.success and svc_result.raw:
                return svc_result.raw.get("spec", {}).get("selector", {}) or {}
        except Exception:
            pass
    return {}


def _standalone_note(kubectl: KubectlTools, resource: str, namespace: str) -> str:
    """
    Return a plain-text note for the LLM prompt if the affected resource is a
    standalone pod (no owning controller). Empty string when not applicable or
    in mock mode.
    """
    if not hasattr(kubectl, "_core"):
        return ""
    try:
        pods_result = kubectl.get_pods(namespace)
        if not pods_result.success or not pods_result.raw:
            return ""
        for pod in pods_result.raw:
            if pod.metadata.name == resource or pod.metadata.name.startswith(resource):
                if not pod.metadata.owner_references:
                    return (
                        f"IMPORTANT: {resource} is a standalone pod with no owning Deployment "
                        f"or ReplicaSet. This has two implications:\n"
                        f"1. For OOMKilled / resource limit issues: do NOT use delete_pod. "
                        f"Recreating from the original spec applies the same limits and OOMKills again. "
                        f"Use only observe_only to tell the operator to delete and recreate with updated limits.\n"
                        f"2. For CrashLoopBackOff / application crashes: do NOT use delete_pod unless "
                        f"the root cause is a ConfigMap or Secret that has already been fixed. "
                        f"Recreating from the same spec will crash again. Use observe_only to instruct "
                        f"the operator to fix the underlying issue (image, command, environment) and recreate."
                    )
                return ""
    except Exception:
        pass
    return ""


def _discover_correct_selector(kubectl: KubectlTools, namespace: str, broken_selector: dict) -> dict:
    """
    Find a running pod whose labels share the same keys as broken_selector
    and return its labels as the corrected selector.
    """
    pods_result = kubectl.get_pods(namespace)
    if not pods_result.success or not pods_result.raw:
        return {}
    selector_keys = set(broken_selector.keys())
    for pod in pods_result.raw:
        pod_labels = pod.metadata.labels or {}
        if selector_keys.issubset(pod_labels.keys()) and pod.status.phase == "Running":
            return {k: pod_labels[k] for k in selector_keys}
    return {}


def remediation_node(
    state: AgentState,
    llm,
    kubectl: KubectlTools,
    procedural: ProceduralMemory,
    episodic: EpisodicMemory,
    semantic: SemanticMemory,
) -> AgentState:
    """LangGraph node: select runbook, plan remediation, execute if approved."""

    diagnosis = state.get("diagnosis", "Unknown root cause")
    incident_type = state.get("incident_type", "Unknown")
    resource = state.get("affected_resource", "unknown")

    # --- 1. Retrieve relevant runbooks ---
    # incident_type leads the query so the embedding is anchored to the failure category;
    # diagnosis provides the semantic detail. resource is excluded — instance-specific names
    # (pod names, container names) don't appear in runbook content and add noise.
    query = f"{incident_type}: {diagnosis}"
    matches = procedural.retrieve(query, top_k=config.TOP_K_RUNBOOKS)

    matched_runbooks = [
        {
            "title": m.title,
            "filename": m.filename,
            "content": m.content[:800],   # truncated for LLM context
            "similarity": round(m.similarity_score, 3),
            "success_rate": round(m.success_rate, 3),
            "combined_score": round(m.combined_score, 3),
        }
        for m in matches
    ]

    # --- 2. LLM selects runbook and generates plan ---
    runbook_context = "\n\n---\n\n".join(
        f"RUNBOOK: {m['title']}\n{m['content']}" for m in matched_runbooks
    )

    # Detect standalone pod so the LLM generates the right plan
    namespace = state.get("namespace", "default")
    standalone_note = _standalone_note(kubectl, resource, namespace)

    prompt = (
        f"Diagnosis: {diagnosis[:300]}\n"
        f"Incident type: {incident_type}\n"
        f"Affected resource: {resource}\n"
        f"Namespace: {namespace}\n"
        f"{standalone_note}\n"
        f"Available runbooks:\n{runbook_context}"
    )

    plan_result: RemediationPlan = get_structured_llm().with_structured_output(
        RemediationPlan, method="json_mode"
    ).invoke([
        SystemMessage(content=_SYSTEM_PLAN),
        HumanMessage(content=prompt),
    ])

    remediation_plan = [s.description for s in plan_result.steps] or ["Investigate manually"]
    proposed_actions = [s.action for s in plan_result.steps]
    selected_runbook = plan_result.selected_runbook or (matched_runbooks[0]["title"] if matched_runbooks else "None")

    # Enrich patch_service_selector steps with the discovered correct selector so
    # the HITL panel shows exactly what will be patched before the operator approves.
    if "patch_service_selector" in proposed_actions and hasattr(kubectl, "_core"):
        broken_selector = _resolve_broken_selector(state, resource, namespace, kubectl)
        if broken_selector:
            correct = _discover_correct_selector(kubectl, state.get("namespace", "default"), broken_selector)
            if correct:
                remediation_plan = [
                    f"{step} — will patch selector from {broken_selector} → {correct}"
                    if action == "patch_service_selector" else step
                    for step, action in zip(remediation_plan, proposed_actions)
                ]

    # --- 3. Determine if HITL is needed ---
    requires_hitl = bool(set(proposed_actions) & config.HITL_REQUIRED_ACTIONS)

    existing_trace = state.get("reasoning_trace", [])
    new_entries = _remediation_entries(
        start_id=len(existing_trace) + 1,
        incident_type=incident_type,
        resource=resource,
        matched_runbooks=matched_runbooks,
        remediation_plan=remediation_plan,
    )

    return {
        **state,
        "matched_runbooks": matched_runbooks,
        "selected_runbook_title": selected_runbook,
        "remediation_plan": remediation_plan,
        "remediation_actions": proposed_actions,
        "requires_hitl": requires_hitl,
        "hitl_approved": None,          # HITL node will set this
        "execution_results": [],
        "reasoning_trace": existing_trace + new_entries,
    }


def execution_node(
    state: AgentState,
    kubectl: KubectlTools,
    episodic: EpisodicMemory,
    semantic: SemanticMemory,
    procedural: ProceduralMemory,
) -> AgentState:
    """
    Execute the remediation plan (after HITL if required).
    Records the incident outcome in episodic and semantic memory.
    """
    # If HITL was required and not approved, escalate
    if state.get("requires_hitl") and not state.get("hitl_approved"):
        outcome = "escalated"
        execution_results = [{"action": "escalated", "result": "Awaiting human intervention"}]
    else:
        execution_results, outcome = _execute_plan(state, kubectl)

    # --- Persist to episodic memory ---
    incident_id = state.get("incident_id") or str(uuid.uuid4())[:8]
    record = IncidentRecord(
        incident_id=incident_id,
        alert_payload=state.get("alert_payload", {}),
        incident_type=state.get("incident_type", "Unknown"),
        root_cause=state.get("diagnosis", ""),
        runbook_used=state.get("selected_runbook_title", ""),
        remediation_steps=state.get("remediation_plan", []),
        outcome=outcome,
        reasoning_steps=state.get("lats_iterations", 0),
    )
    episodic.record_incident(record)
    procedural.update_success_rates(episodic.get_runbook_success_rates())

    # --- Update semantic memory with new cluster knowledge ---
    if outcome == "resolved":
        incident_type = state.get("incident_type", "Unknown")
        raw_title = state.get("selected_runbook_title") or ""
        # Strip the diagnosis fragment from learned runbook titles so the summary
        # stays concise: "Learned: OOMKilled — Container ..." → "Learned: OOMKilled"
        runbook_label = raw_title.split(" — ")[0].strip() if " — " in raw_title else raw_title
        semantic.store(
            category="pattern",
            summary=f"{incident_type} resolved via {runbook_label}",
            detail=f"Resource: {state.get('affected_resource')}\nDiagnosis: {state.get('diagnosis')}\nPlan: {'; '.join(state.get('remediation_plan', []))}",
            key=f"pattern:{incident_type}",
        )

    existing_trace = state.get("reasoning_trace", [])
    new_entries = _execution_entries(
        start_id=len(existing_trace) + 1,
        execution_results=execution_results,
    )

    return {
        **state,
        "execution_results": execution_results,
        "outcome": outcome,
        "incident_id": incident_id,
        "reasoning_trace": existing_trace + new_entries,
    }


def _resolve_deployment(kubectl: KubectlTools, pod_name: str, namespace: str) -> str | None:
    """Walk pod -> ReplicaSet -> Deployment owner references.
    Returns the deployment name if found, or None if the resource has no owning deployment.
    In mock mode (no live API) the resource name is returned directly."""
    if not hasattr(kubectl, "_core"):
        return pod_name  # mock mode — assume the name is the deployment
    try:
        pod = kubectl._core.read_namespaced_pod(pod_name, namespace)
        for ref in (pod.metadata.owner_references or []):
            if ref.kind == "ReplicaSet":
                rs = kubectl._apps.read_namespaced_replica_set(ref.name, namespace)
                for rs_ref in (rs.metadata.owner_references or []):
                    if rs_ref.kind == "Deployment":
                        return rs_ref.name
    except Exception:
        pass
    # Fallback: resource name may itself be a deployment (alert came from Deployment, not Pod)
    try:
        kubectl._apps.read_namespaced_deployment(pod_name, namespace)
        return pod_name
    except Exception:
        pass
    return None  # standalone pod or unrecognised resource — no owning deployment


def _execute_plan(state: AgentState, kubectl: KubectlTools) -> tuple[list[dict], str]:
    """Execute structured actions from the remediation plan. Returns (results, outcome)."""
    results = []
    resource = state.get("affected_resource", "unknown")
    namespace = state.get("namespace", "default")
    actions = state.get("remediation_actions", [])
    plan = state.get("remediation_plan", [])

    for i, action in enumerate(actions):
        step = plan[i] if i < len(plan) else action

        if action == "delete_pod":
            pod_name = resource
            pod_obj = None
            pods_result = kubectl.get_pods(namespace)
            if pods_result.success and pods_result.raw:
                for pod in pods_result.raw:
                    if pod.metadata.name.startswith(resource):
                        pod_name = pod.metadata.name
                        pod_obj = pod
                        break

            # Standalone pods have no owner reference. For config errors, force-replace
            # so the pod restarts with the updated ConfigMap/Secret. For resource limit
            # issues (OOMKilled), do NOT recreate — the original spec has the same limits
            # and would OOMKill again. Block and surface this as an operator action.
            is_standalone = pod_obj is not None and not pod_obj.metadata.owner_references
            incident_type_lower = state.get("incident_type", "").lower()
            diagnosis_lower = state.get("diagnosis", "").lower()
            is_oom = "oom" in incident_type_lower or "oom" in diagnosis_lower
            is_crash = "crash" in incident_type_lower or "crashloop" in incident_type_lower
            is_config_fix = any(kw in diagnosis_lower for kw in ("configmap", "secret", "missing key", "config"))
            if is_standalone and is_oom:
                results.append({"action": "observe", "step": step + " (SKIPPED — standalone pod with resource limit issue; operator must recreate with updated spec)", "success": False})
            elif is_standalone and is_crash and not is_config_fix:
                results.append({"action": "observe", "step": step + " (SKIPPED — standalone pod with application crash; fix the underlying issue then recreate manually)", "success": False})
            elif is_standalone and hasattr(kubectl, "_core"):
                r = kubectl.recreate_pod(pod_obj, namespace)
                results.append({"action": action, "step": step + " (force-replaced standalone pod)", "command": r.command, "result": r.output, "success": r.success})
            else:
                r = kubectl.delete_pod(pod_name, namespace)
                results.append({"action": action, "step": step, "command": r.command, "result": r.output, "success": r.success})

        elif action == "restart_deployment":
            deployment_name = _resolve_deployment(kubectl, resource, namespace)
            if deployment_name is None:
                results.append({"action": action, "step": step, "command": "skipped",
                                 "result": "Pod has no owning Deployment; restart skipped", "success": False})
            else:
                r = kubectl.restart_deployment(deployment_name, namespace)
                results.append({"action": action, "step": step, "command": r.command, "result": r.output, "success": r.success})

        elif action == "drain_node":
            r = kubectl.drain_node(resource)
            results.append({"action": action, "step": step, "command": r.command, "result": r.output, "success": r.success})

        elif action == "cordon_node":
            r = kubectl.cordon_node(resource)
            results.append({"action": action, "step": step, "command": r.command, "result": r.output, "success": r.success})

        elif action == "scale_deployment":
            deployment_name = _resolve_deployment(kubectl, resource, namespace)
            if deployment_name is None:
                results.append({"action": action, "step": step, "command": "skipped",
                                 "result": "No owning Deployment found; scale skipped", "success": False})
            else:
                node_count = len(kubectl.list_nodes()) or 1
                r = kubectl.scale_deployment(deployment_name, namespace, replicas=node_count)
                results.append({"action": action, "step": step, "command": r.command, "result": r.output, "success": r.success})

        elif action == "patch_service_selector":
            broken_selector = _resolve_broken_selector(state, resource, namespace, kubectl)
            correct_selector = {}
            if broken_selector and hasattr(kubectl, "_core"):
                correct_selector = _discover_correct_selector(kubectl, namespace, broken_selector)
            if not correct_selector:
                results.append({"action": action, "step": step, "command": "skipped",
                                 "result": "Could not determine correct selector from running pods", "success": False})
            else:
                r = kubectl.patch_service_selector(resource, namespace, correct_selector)
                results.append({"action": action, "step": step, "command": r.command, "result": r.output, "success": r.success})

        else:  # observe_only or unknown
            results.append({"action": "observe", "step": step, "success": True})

    if not actions:
        for step in plan:
            results.append({"action": "observe", "step": step, "success": True})

    all_success = all(r.get("success", True) for r in results if r.get("command") != "skipped")
    outcome = "resolved" if all_success else "failed"
    return results, outcome

