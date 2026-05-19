"""
agents/trace.py — Reasoning trace utilities.

Each helper returns a list of new trace entries to append to
state["reasoning_trace"].  Nodes call these functions and extend the
accumulated list before returning their state update.
"""
from __future__ import annotations

import re
from typing import Optional

_TAG_RE = re.compile(r"^\[([^\]]+)\]")

_TAG_TO_CMD: dict[str, str] = {
    "describe_pod":           "kubectl describe pod",
    "describe_pod_retry":     "kubectl describe pod",
    "pod_logs":               "kubectl logs --previous",
    "top_pods":               "kubectl top pods",
    "node_status":            "kubectl describe node",
    "get_service":            "kubectl get service",
    "get_endpoints":          "kubectl get endpoints",
    "events":                 "kubectl get events --field-selector",
    "all_pods_with_labels":   "kubectl get pods --show-labels",
    "pods_matching_broken_selector": "kubectl get pods -l <selector>",
    "manifest_spec":          "[manifest provided]",
}


def _parse_evidence(ev: str) -> tuple[str, str]:
    """Return (kubectl_command, observation) from a '[tag]\ncontent' evidence string."""
    m = _TAG_RE.match(ev)
    if not m:
        return "gather_evidence", ev[:500]
    raw_tag = m.group(1)
    tag = raw_tag.split("(")[0]  # strip inline params e.g. pods_by_selector(app=foo)
    cmd = _TAG_TO_CMD.get(tag, f"kubectl {tag.replace('_', ' ')}")
    obs = ev[m.end():].strip()[:500]
    return cmd, obs


def triage_entries(
    start_id: int,
    incident_type: str,
    resource: str,
    namespace: str,
    confidence: float,
    semantic_context: list[dict],
    similar_past_incidents: list[dict],
) -> list[dict]:
    memory_hits = [
        {
            "type": "Episodic",
            "query": f"{incident_type} {resource}",
            "result": (
                f"{len(similar_past_incidents)} similar past incident(s) found"
                if similar_past_incidents
                else "No similar past incidents found"
            ),
        }
    ]
    if semantic_context:
        memory_hits.append({
            "type": "Semantic",
            "query": f"{incident_type} cluster patterns",
            "result": f"{len(semantic_context)} cluster pattern(s) retrieved",
        })
    return [{
        "node_id": start_id,
        "phase": "triage",
        "hypothesis": (
            f"Incident classified as {incident_type} "
            f"on '{resource}' in namespace '{namespace}'"
        ),
        "memory_hits": memory_hits,
        "score": round(confidence, 2),
        "status": "classified",
    }]


def lats_entries(
    start_id: int,
    hypothesis_tree: dict,
    confirmed_hypothesis: Optional[dict],
) -> list[dict]:
    """Convert the LATS hypothesis tree into sequential trace entries."""
    if not hypothesis_tree:
        return []

    entries: list[dict] = []
    uuid_to_nid: dict[str, int] = {}
    counter = start_id - 1
    confirmed_uuid = (confirmed_hypothesis or {}).get("id")

    _status_label = {
        "confirmed": "Winning Branch",
        "pruned":    "Pruned",
        "open":      "Open",
        "expanded":  "Branching",
    }

    # Root-first ordering ensures parent IDs are always mapped before children
    sorted_nodes = sorted(
        hypothesis_tree.values(),
        key=lambda n: (n["depth"], n.get("parent_id") or ""),
    )

    for node in sorted_nodes:
        counter += 1
        nid = counter
        uuid_to_nid[node["id"]] = nid

        # Use last non-manifest evidence item as the representative action
        non_manifest = [e for e in node.get("evidence", []) if not e.startswith("[manifest_spec]")]
        action, observation = (
            _parse_evidence(non_manifest[-1]) if non_manifest else ("gather_evidence", "")
        )

        is_winner = node["id"] == confirmed_uuid
        label = "Winning Branch" if is_winner else _status_label.get(node["status"], node["status"])

        entry: dict = {
            "node_id": nid,
            "phase": "investigate",
            "depth": node["depth"],
            "hypothesis": node["hypothesis"],
            "action": action,
            "observation": observation,
            "score": round(node["confidence"], 2),
            "status": label,
        }
        if node.get("parent_id") and node["parent_id"] in uuid_to_nid:
            entry["parent_id"] = uuid_to_nid[node["parent_id"]]
        if node.get("reflection"):
            entry["comment"] = node["reflection"][:200]

        entries.append(entry)

    return entries


def remediation_entries(
    start_id: int,
    incident_type: str,
    resource: str,
    matched_runbooks: list[dict],
    remediation_plan: list[str],
) -> list[dict]:
    top = matched_runbooks[0] if matched_runbooks else {}
    result_str = (
        f"{top['title']} (similarity: {top.get('similarity', 0):.2f}, "
        f"success_rate: {top.get('success_rate', 0):.2f})"
        if top else "No matching runbooks found"
    )
    return [{
        "node_id": start_id,
        "phase": "remediate",
        "hypothesis": f"Apply runbook: {top.get('title', 'none')}",
        "memory_hits": [{
            "type": "Procedural",
            "query": f"{incident_type} {resource}",
            "result": result_str,
        }],
        "action": "generate_plan",
        "observation": "; ".join(remediation_plan[:5]),
        "score": round(top.get("similarity", 0.0), 2),
        "status": "plan_ready",
    }]


def hitl_entries(
    start_id: int,
    remediation_actions: list[str],
    hitl_approved: Optional[bool],
    hitl_required_actions: set,
) -> list[dict]:
    requiring = [a for a in remediation_actions if a in hitl_required_actions]
    approved = bool(hitl_approved)
    return [{
        "node_id": start_id,
        "phase": "hitl",
        "governance_check": {
            "policy": "High blast-radius action requires human approval",
            "actions_requiring_approval": requiring,
            "status": "Approved" if approved else "Escalated",
            "detail": (
                "Operator approved automated steps"
                if approved
                else "Escalated — operator did not approve"
            ),
        },
        "action": "WAIT_FOR_USER_APPROVAL",
        "observation": (
            "Human approved the plan."
            if approved
            else "Escalated — no approval received."
        ),
        "status": "approved" if approved else "escalated",
    }]


def execution_entries(start_id: int, execution_results: list[dict]) -> list[dict]:
    entries = []
    for i, result in enumerate(execution_results):
        entries.append({
            "node_id": start_id + i,
            "phase": "execute",
            "action": result.get("command", result.get("action", "observe")),
            "observation": str(result.get("result", result.get("step", "")))[:400],
            "score": 1.0 if result.get("success", True) else 0.0,
            "status": "resolved" if result.get("success", True) else "failed",
        })
    return entries


def assemble_trace(state: dict, elapsed_ms: int) -> dict:
    """Combine accumulated trace entries into the final JSON structure."""
    return {
        "incident_id": state.get("incident_id", "unknown"),
        "symptom": (
            f"{state.get('affected_resource', 'unknown')} "
            f"in {state.get('incident_type', 'Unknown')}"
        ),
        "reasoning_pattern": "LATS (Language Agent Tree Search)",
        "trace": state.get("reasoning_trace", []),
        "final_resolution": state.get("diagnosis", ""),
        "outcome": state.get("outcome", ""),
        "execution_time_ms": elapsed_ms,
    }
