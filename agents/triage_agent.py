"""
agents/triage_agent.py — Triage Agent node.

Responsibilities:
  1. Parse the raw alert payload
  2. Classify incident type (CrashLoopBackOff, OOMKilled, ImagePullBackOff, etc.)
  3. Extract affected resource and namespace
  4. Query SemanticMemory for cluster-level context
  5. Query EpisodicMemory for similar past incidents
  6. Write enriched classification back to AgentState
"""
from __future__ import annotations

import json

from langchain_core.messages import HumanMessage, SystemMessage

from agents.schemas import Classification
from agents.state import AgentState
from agents.trace import triage_entries as _triage_entries
from llm import get_structured_llm
from memory.episodic import EpisodicMemory
from memory.semantic import SemanticMemory

_SYSTEM_TRIAGE = """You are a Kubernetes SRE triaging an incident alert.
Given an alert payload, classify the incident and extract key fields.

## Incident type glossary

CrashLoopBackOff        — Container exits repeatedly; Kubernetes is back-off restarting it
OOMKilled               — Linux OOM killer terminated a container for exceeding its memory limit (exit code 137)
ImagePullBackOff        — Kubernetes cannot pull the container image (bad tag, missing credentials, registry unreachable)
Pending_Unschedulable   — Pod(s) cannot be scheduled: insufficient resources, node affinity/taint mismatch, anti-affinity, or DaemonSet rollout stuck due to node selector
NodeNotReady            — A cluster node has transitioned to NotReady
PVC_MountFailure        — Volume provisioning or mount failure — applies even when the symptom is a pod stuck Pending waiting for the volume; the root cause is storage, not scheduling
NetworkPolicy_Block     — Traffic dropped by a NetworkPolicy
ResourceQuota_Exceeded  — Namespace quota prevents new resources from being created
Liveness_Probe_Failure  — Container liveness probe failing, causing periodic restarts
ServiceEndpointsMissing — Service has no endpoints, usually due to a label selector mismatch between the Service and its Pods
CreateContainerConfigError — Container cannot start because a referenced ConfigMap or Secret key is missing
Unknown                 — Cannot determine from the available alert data

## Output field rules

- affected_resource: bare name only, no prefixes ("my-pod" not "pod/my-pod"). Use the "deployment" label for deployment alerts, "service" for service alerts, "pod" or "pod_name" for pod alerts.
- severity: exactly one of: critical, high, medium, low
- confidence: your certainty in the classification (0.0–1.0)
- classification_rationale: one sentence naming the specific signals that drove your choice

## Examples

Alert: alertname=KubePersistentVolumeErrors, phase=Pending, description="PVC pvc-error-test Pending for 5 min. StorageClass broken-provisioner references provisioner example.com/nonexistent-provisioner with no active controller. Pod pv-error-consumer is also stuck Pending."
Output: {"incident_type": "PVC_MountFailure", "affected_resource": "pvc-error-test", "namespace": "default", "severity": "critical", "summary": "PVC pvc-error-test is stuck Pending because its StorageClass provisioner has no active controller.", "confidence": 0.95, "classification_rationale": "KubePersistentVolumeErrors with a missing provisioner is a storage failure; the pending pod is a downstream effect, not a scheduling issue."}

Alert: alertname=KubeDeploymentRolloutStuck, deployment=rollout-test, description="Deployment rollout-test has 0/1 updated replicas. New pods are in ImagePullBackOff for image nginx:this-tag-does-not-exist."
Output: {"incident_type": "ImagePullBackOff", "affected_resource": "rollout-test", "namespace": "default", "severity": "warning", "summary": "Deployment rollout-test is stuck because image nginx:this-tag-does-not-exist cannot be pulled.", "confidence": 0.95, "classification_rationale": "Description explicitly states ImagePullBackOff as the reason the rollout is stuck."}

Alert: alertname=KubeDaemonSetRolloutStuck, daemonset=affinity-ds-test, description="DaemonSet affinity-ds-test rollout stuck. New pod template requires nodeAffinity {node-role In [gpu-worker]} but 0 nodes satisfy this constraint."
Output: {"incident_type": "Pending_Unschedulable", "affected_resource": "affinity-ds-test", "namespace": "default", "severity": "warning", "summary": "DaemonSet affinity-ds-test rollout is stuck because no node carries the required node-role=gpu-worker label.", "confidence": 0.95, "classification_rationale": "Node affinity constraint with no matching nodes is a scheduling failure."}

Alert: alertname=KubePodNotReady, pod=config-test, description="Pod config-test is in CreateContainerConfigError: couldn't find key DB_PASSWORD in ConfigMap default/app-config."
Output: {"incident_type": "CreateContainerConfigError", "affected_resource": "config-test", "namespace": "default", "severity": "critical", "summary": "Pod config-test cannot start because ConfigMap app-config is missing the key DB_PASSWORD.", "confidence": 0.98, "classification_rationale": "Description explicitly names CreateContainerConfigError and a missing ConfigMap key."}

Alert: alertname=KubeServiceEndpointsMissing, service=broken-svc, description="Service broken-svc has no endpoints. Selector {app: backend-typo} matches 0 pods. Possible label mismatch."
Output: {"incident_type": "ServiceEndpointsMissing", "affected_resource": "broken-svc", "namespace": "default", "severity": "critical", "summary": "Service broken-svc has no endpoints because selector app=backend-typo matches no running pods.", "confidence": 0.98, "classification_rationale": "Zero-endpoint service with a selector that matches no pods is always ServiceEndpointsMissing."}

Respond with a JSON object in exactly this format:
{"incident_type": "...", "affected_resource": "...", "namespace": "...", "severity": "...", "summary": "...", "confidence": 0.0, "classification_rationale": "..."}
"""


def triage_node(state: AgentState, llm, episodic: EpisodicMemory, semantic: SemanticMemory) -> AgentState:
    """LangGraph node: classify the incident and enrich with memory."""

    payload = state.get("alert_payload", {})
    payload_text = json.dumps(payload, indent=2)

    # --- LLM classification ---
    classification: Classification = get_structured_llm().with_structured_output(
        Classification, method="json_mode"
    ).invoke([
        SystemMessage(content=_SYSTEM_TRIAGE),
        HumanMessage(content=f"Alert payload:\n{payload_text}"),
    ])

    _RESOURCE_PREFIXES = ("pod/", "deployment/", "service/", "replicaset/", "statefulset/", "daemonset/", "job/")

    def _strip_prefix(name: str) -> str:
        for prefix in _RESOURCE_PREFIXES:
            if name.lower().startswith(prefix):
                return name[len(prefix):]
        return name

    incident_type = classification.incident_type
    triage_confidence = classification.confidence
    raw_resource = classification.affected_resource or payload.get("pod", payload.get("deployment", payload.get("service", "unknown")))
    affected_resource = _strip_prefix(raw_resource)
    namespace = classification.namespace or payload.get("namespace", "default")
    severity = classification.severity

    # --- SemanticMemory: cluster-level context ---
    query = f"{incident_type} {affected_resource} {payload_text[:200]}"
    semantic_entries = semantic.query(query, top_k=3)
    semantic_context = [
        {"category": e.category, "summary": e.summary, "detail": e.detail[:300]}
        for e in semantic_entries
    ]

    # --- EpisodicMemory: similar past incidents ---
    past = episodic.get_similar_incidents(incident_type, limit=3)
    past_context = [
        {
            "incident_id": r.incident_id,
            "root_cause": r.root_cause,
            "runbook_used": r.runbook_used,
            "outcome": r.outcome,
            "reasoning_steps": r.reasoning_steps,
        }
        for r in past
    ]

    existing_trace = state.get("reasoning_trace", [])
    new_entries = _triage_entries(
        start_id=len(existing_trace) + 1,
        incident_type=incident_type,
        resource=affected_resource,
        namespace=namespace,
        confidence=triage_confidence,
        semantic_context=semantic_context,
        similar_past_incidents=past_context,
    )

    return {
        **state,
        "incident_type": incident_type,
        "affected_resource": affected_resource,
        "namespace": namespace,
        "severity": severity,
        "triage_confidence": triage_confidence,
        "semantic_context": semantic_context,
        "similar_past_incidents": past_context,
        "reasoning_trace": existing_trace + new_entries,
    }


