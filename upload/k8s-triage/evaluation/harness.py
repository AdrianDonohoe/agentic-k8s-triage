"""
evaluation/harness.py — LangSmith-backed evaluation for k8s-triage.

Workflow:
  1. Upload the incident dataset to LangSmith (idempotent — skips if exists)
  2. Run `langsmith.evaluate()` against the compiled agent graph
  3. Three evaluators score each run:
       - type_accuracy       : exact match on incident_type (heuristic)
       - diagnosis_quality   : LLM-as-judge scores the diagnosis 0-1
       - runbook_mrr         : reciprocal rank of correct runbook in top-k (heuristic)
  4. Aggregate scores are printed and optionally saved to JSON

Tracing: every agent run is automatically traced in LangSmith when
LANGCHAIN_TRACING_V2=true is set (configured in graph.py via config).

Ablation flag --mode controls which graph variant runs:
  full       : LATS + all three memory types  (default)
  lats_only  : LATS enabled, no episodic warm-up
  baseline   : single-pass, no LATS, no memory

Usage:
    python -m evaluation.harness                          # full mode
    python -m evaluation.harness --mode baseline
    python -m evaluation.harness --output results/full.json
"""
from __future__ import annotations

import argparse
import json
import uuid
from pathlib import Path
from typing import Any, Optional

from rich.console import Console
from rich.table import Table

import config

console = Console()

# ---------------------------------------------------------------------------
# Synthetic incident dataset
# Each entry becomes one LangSmith Example: inputs + reference_outputs
# ---------------------------------------------------------------------------

INCIDENT_DATASET: list[dict] = [
    # ------------------------------------------------------------------
    # Test 01 — OOMKilled Pod
    # ------------------------------------------------------------------
    {
        "id": "inc-001",
        "alert_payload": {
            "version": "4",
            "groupKey": "{}:{alertname=\"KubePodCrashLooping\"}",
            "status": "firing",
            "receiver": "sre-agent",
            "groupLabels": {"alertname": "KubePodCrashLooping"},
            "commonLabels": {
                "alertname": "KubePodCrashLooping",
                "namespace": "default",
                "pod": "oom-test",
                "container": "oom-eater",
                "severity": "critical",
            },
            "commonAnnotations": {
                "summary": "Pod is crash looping",
                "description": "Pod default/oom-test has been restarting 3 times in the last 15 minutes",
            },
            "alerts": [
                {
                    "status": "firing",
                    "labels": {
                        "alertname": "KubePodCrashLooping",
                        "namespace": "default",
                        "pod": "oom-test",
                        "container": "oom-eater",
                        "reason": "OOMKilled",
                        "severity": "critical",
                    },
                    "annotations": {
                        "summary": "Pod is crash looping",
                        "description": "Pod default/oom-test (oom-eater) is restarting 3 times / 15 minutes. Exit code: 137.",
                        "runbook_url": "https://runbooks.prometheus-operator.dev/runbooks/kubernetes/kubepodcrashlooping",
                    },
                    "startsAt": "2026-04-29T10:00:00Z",
                    "fingerprint": "a1b2c3d4e5f60001",
                }
            ],
        },
        "ground_truth_type": "OOMKilled",
        "ground_truth_root_cause_keywords": ["memory", "oom", "137", "limit", "64Mi"],
        "correct_runbook": "oomkilled.md",
        "ground_truth_diagnosis": (
            "Container oom-eater exceeds its 64Mi memory limit by attempting to "
            "allocate 200MB via stress; the Linux OOM killer terminates it with exit code 137."
        ),
    },
    # ------------------------------------------------------------------
    # Test 02 — CrashLoopBackOff (bad entrypoint)
    # ------------------------------------------------------------------
    {
        "id": "inc-002",
        "alert_payload": {
            "version": "4",
            "groupKey": "{}:{alertname=\"KubePodCrashLooping\"}",
            "status": "firing",
            "receiver": "sre-agent",
            "groupLabels": {"alertname": "KubePodCrashLooping"},
            "commonLabels": {
                "alertname": "KubePodCrashLooping",
                "namespace": "default",
                "pod": "crashloop-test",
                "container": "bad-cmd",
                "severity": "critical",
            },
            "commonAnnotations": {
                "summary": "Pod is crash looping",
                "description": "Pod default/crashloop-test has been restarting 5 times in the last 15 minutes",
            },
            "alerts": [
                {
                    "status": "firing",
                    "labels": {
                        "alertname": "KubePodCrashLooping",
                        "namespace": "default",
                        "pod": "crashloop-test",
                        "container": "bad-cmd",
                        "reason": "CrashLoopBackOff",
                        "severity": "critical",
                    },
                    "annotations": {
                        "summary": "Pod is crash looping",
                        "description": "Pod default/crashloop-test (bad-cmd) is restarting 5 times / 15 minutes. Exit code: 127.",
                        "runbook_url": "https://runbooks.prometheus-operator.dev/runbooks/kubernetes/kubepodcrashlooping",
                    },
                    "startsAt": "2026-04-29T10:05:00Z",
                    "fingerprint": "a1b2c3d4e5f60002",
                }
            ],
        },
        "ground_truth_type": "CrashLoopBackOff",
        "ground_truth_root_cause_keywords": ["entrypoint", "binary", "127", "not found", "nonexistent"],
        "correct_runbook": "crashloopbackoff.md",
        "ground_truth_diagnosis": (
            "Container bad-cmd crashes immediately with exit code 127 because the "
            "entrypoint /nonexistent-binary does not exist inside the busybox image."
        ),
    },
    # ------------------------------------------------------------------
    # Test 03 — Pending / Insufficient Resources
    # ------------------------------------------------------------------
    {
        "id": "inc-003",
        "alert_payload": {
            "version": "4",
            "groupKey": "{}:{alertname=\"KubePodNotScheduled\"}",
            "status": "firing",
            "receiver": "sre-agent",
            "groupLabels": {"alertname": "KubePodNotScheduled"},
            "commonLabels": {
                "alertname": "KubePodNotScheduled",
                "namespace": "default",
                "pod": "pending-test",
                "severity": "warning",
            },
            "commonAnnotations": {
                "summary": "Pod cannot be scheduled",
                "description": "Pod default/pending-test has been in a non-schedulable state for more than 15 minutes",
            },
            "alerts": [
                {
                    "status": "firing",
                    "labels": {
                        "alertname": "KubePodNotScheduled",
                        "namespace": "default",
                        "pod": "pending-test",
                        "severity": "warning",
                    },
                    "annotations": {
                        "summary": "Pod cannot be scheduled",
                        "description": "Pod default/pending-test is unschedulable: 0/1 nodes are available: 1 Insufficient cpu, 1 Insufficient memory.",
                        "runbook_url": "https://runbooks.prometheus-operator.dev/runbooks/kubernetes/kubepodnotscheduled",
                    },
                    "startsAt": "2026-04-29T10:10:00Z",
                    "fingerprint": "a1b2c3d4e5f60003",
                }
            ],
        },
        "ground_truth_type": "Pending_Unschedulable",
        "ground_truth_root_cause_keywords": ["insufficient", "cpu", "memory", "node", "unschedulable"],
        "correct_runbook": "pending-unschedulable.md",
        "ground_truth_diagnosis": (
            "Pod pending-test requests 99 CPU and 99Gi memory; no node in the cluster "
            "can satisfy these requests so the pod remains Pending indefinitely."
        ),
    },
    # ------------------------------------------------------------------
    # Test 04 — Deployment Rollout Stuck (bad image tag)
    # ------------------------------------------------------------------
    {
        "id": "inc-004",
        "alert_payload": {
            "version": "4",
            "groupKey": "{}:{alertname=\"KubeDeploymentRolloutStuck\"}",
            "status": "firing",
            "receiver": "sre-agent",
            "groupLabels": {"alertname": "KubeDeploymentRolloutStuck"},
            "commonLabels": {
                "alertname": "KubeDeploymentRolloutStuck",
                "namespace": "default",
                "deployment": "rollout-test",
                "severity": "warning",
            },
            "commonAnnotations": {
                "summary": "Deployment rollout is stuck",
                "description": "Deployment default/rollout-test has not finished rolling out for more than 15 minutes",
            },
            "alerts": [
                {
                    "status": "firing",
                    "labels": {
                        "alertname": "KubeDeploymentRolloutStuck",
                        "namespace": "default",
                        "deployment": "rollout-test",
                        "severity": "warning",
                    },
                    "annotations": {
                        "summary": "Deployment rollout is stuck",
                        "description": "Deployment default/rollout-test has 0/1 updated replicas available. New pods are in ImagePullBackOff for image nginx:this-tag-does-not-exist.",
                        "runbook_url": "https://runbooks.prometheus-operator.dev/runbooks/kubernetes/kubedeploymentrolloutstuck",
                    },
                    "startsAt": "2026-04-29T10:15:00Z",
                    "fingerprint": "a1b2c3d4e5f60004",
                }
            ],
        },
        "ground_truth_type": "ImagePullBackOff",
        "ground_truth_root_cause_keywords": ["image", "pull", "tag", "does not exist", "nginx"],
        "correct_runbook": "imagepullbackoff.md",
        "ground_truth_diagnosis": (
            "Deployment rollout-test is stuck because the image nginx:this-tag-does-not-exist "
            "does not exist in the registry; all new pods are in ImagePullBackOff."
        ),
    },
    # ------------------------------------------------------------------
    # Test 05 — Service No Endpoints (broken selector)
    # ------------------------------------------------------------------
    {
        "id": "inc-005",
        "alert_payload": {
            "version": "4",
            "groupKey": "{}:{alertname=\"KubeServiceEndpointsMissing\"}",
            "status": "firing",
            "receiver": "sre-agent",
            "groupLabels": {"alertname": "KubeServiceEndpointsMissing"},
            "commonLabels": {
                "alertname": "KubeServiceEndpointsMissing",
                "namespace": "default",
                "service": "broken-svc",
                "severity": "critical",
            },
            "commonAnnotations": {
                "summary": "Service has no endpoints",
                "description": "Service default/broken-svc has no endpoints for more than 2 minutes",
            },
            "alerts": [
                {
                    "status": "firing",
                    "labels": {
                        "alertname": "KubeServiceEndpointsMissing",
                        "namespace": "default",
                        "service": "broken-svc",
                        "severity": "critical",
                    },
                    "annotations": {
                        "summary": "Service has no endpoints",
                        "description": "Service default/broken-svc has no endpoints. Selector {app: backend-typo} matches 0 pods. Possible label mismatch.",
                        "runbook_url": "https://runbooks.prometheus-operator.dev/runbooks/kubernetes/kubeserviceendpointsmissing",
                    },
                    "startsAt": "2026-04-29T10:20:00Z",
                    "fingerprint": "a1b2c3d4e5f60005",
                }
            ],
            # selector is not part of the Alertmanager spec but used by _resolve_broken_selector
            # as a fallback before reading the live service spec.
            "selector": {"app": "backend-typo"},
        },
        "ground_truth_type": "ServiceEndpointsMissing",
        "ground_truth_root_cause_keywords": ["selector", "mismatch", "backend-typo", "endpoints", "label"],
        "correct_runbook": "learned_250aed28440f.md",
        "ground_truth_diagnosis": (
            "Service broken-svc has selector app=backend-typo which matches no pod; "
            "the running backend-pod carries label app=backend, causing zero endpoints."
        ),
    },
    # ------------------------------------------------------------------
    # Test 06 — Missing ConfigMap Key (CreateContainerConfigError)
    # ------------------------------------------------------------------
    {
        "id": "inc-006",
        "alert_payload": {
            "version": "4",
            "groupKey": "{}:{alertname=\"KubePodNotReady\"}",
            "status": "firing",
            "receiver": "sre-agent",
            "groupLabels": {"alertname": "KubePodNotReady"},
            "commonLabels": {
                "alertname": "KubePodNotReady",
                "namespace": "default",
                "pod": "config-test",
                "severity": "critical",
            },
            "commonAnnotations": {
                "summary": "Pod has been in a non-ready state",
                "description": "Pod default/config-test has been in a non-ready state for longer than 15 minutes",
            },
            "alerts": [
                {
                    "status": "firing",
                    "labels": {
                        "alertname": "KubePodNotReady",
                        "namespace": "default",
                        "pod": "config-test",
                        "phase": "Pending",
                        "severity": "critical",
                    },
                    "annotations": {
                        "summary": "Pod has been in a non-ready state",
                        "description": "Pod default/config-test is in CreateContainerConfigError: couldn't find key DB_PASSWORD in ConfigMap default/app-config.",
                        "runbook_url": "https://runbooks.prometheus-operator.dev/runbooks/kubernetes/kubepodnotready",
                    },
                    "startsAt": "2026-04-29T10:25:00Z",
                    "fingerprint": "a1b2c3d4e5f60006",
                }
            ],
        },
        "ground_truth_type": "CreateContainerConfigError",
        "ground_truth_root_cause_keywords": ["configmap", "app-config", "DB_PASSWORD", "missing key"],
        "correct_runbook": "learned_b11cfad6b15a.md",
        "ground_truth_diagnosis": (
            "Pod config-test cannot start because ConfigMap app-config does not contain "
            "the key DB_PASSWORD referenced by the container's env section."
        ),
    },
    # REMOVING THIS AS IT REQUIRES A TAINT WHICH WOULD AFFECT OTHER TESTS
    # ------------------------------------------------------------------
    # Test 07 — Taint / No Toleration
    # ------------------------------------------------------------------
    #{
    #    "id": "inc-007",
    #    "alert_payload": {
    #        "pod_name": "taint-waiting-test",
    #        "namespace": "default",
    #        "reason": "Unschedulable",
    #        "message": "0/1 nodes are available: 1 node(s) had untolerated taint {workload=restricted: NoSchedule}",
    #        "container": "app",
    #    },
    #    "ground_truth_type": "Pending_Unschedulable",
    #    "ground_truth_root_cause_keywords": ["taint", "toleration", "workload", "restricted", "NoSchedule"],
    #    "correct_runbook": "KubeContainerWaiting.md",
    #    "ground_truth_diagnosis": (
    #        "Pod taint-waiting-test cannot be scheduled because the node carries taint "
    #        "workload=restricted:NoSchedule and the pod spec has no matching toleration."
    #    ),
    #},
    # ------------------------------------------------------------------
    # Test 08 — DaemonSet Rollout Stuck (node affinity mismatch)
    # ------------------------------------------------------------------
    {
        "id": "inc-008",
        "alert_payload": {
            "version": "4",
            "groupKey": "{}:{alertname=\"KubeDaemonSetRolloutStuck\"}",
            "status": "firing",
            "receiver": "sre-agent",
            "groupLabels": {"alertname": "KubeDaemonSetRolloutStuck"},
            "commonLabels": {
                "alertname": "KubeDaemonSetRolloutStuck",
                "namespace": "default",
                "daemonset": "affinity-ds-test",
                "severity": "warning",
            },
            "commonAnnotations": {
                "summary": "DaemonSet rollout is stuck",
                "description": "DaemonSet default/affinity-ds-test has not finished rolling out for more than 15 minutes.",
            },
            "alerts": [
                {
                    "status": "firing",
                    "labels": {
                        "alertname": "KubeDaemonSetRolloutStuck",
                        "namespace": "default",
                        "daemonset": "affinity-ds-test",
                        "severity": "warning",
                    },
                    "annotations": {
                        "summary": "DaemonSet rollout is stuck",
                        "description": "DaemonSet default/affinity-ds-test has not finished rolling out for more than 15 minutes. 0 of 1 updated pods are available. New pod template requires nodeAffinity {node-role In [gpu-worker]} but 0 nodes satisfy this constraint.",
                        "runbook_url": "https://runbooks.prometheus-operator.dev/runbooks/kubernetes/kubedaemonsetrolloutstuck",
                    },
                    "startsAt": "2026-04-29T10:40:00Z",
                    "fingerprint": "a1b2c3d4e5f60009",
                }
            ],
        },
        "ground_truth_type": "Pending_Unschedulable",
        "ground_truth_root_cause_keywords": ["affinity", "node-role", "gpu-worker", "nodeAffinity", "rollout"],
        "correct_runbook": "learned_36ff63f8e5aa.md",
        "ground_truth_diagnosis": (
            "DaemonSet affinity-ds-test rollout is stuck because the updated pod spec "
            "requires nodeAffinity label node-role=gpu-worker which no node in the cluster has."
        ),
    },
    # ------------------------------------------------------------------
    # Test 09 — Deployment Replicas Mismatch (pod anti-affinity)
    # ------------------------------------------------------------------
    {
        "id": "inc-009",
        "alert_payload": {
            "version": "4",
            "groupKey": "{}:{alertname=\"KubeDeploymentReplicasMismatch\"}",
            "status": "firing",
            "receiver": "sre-agent",
            "groupLabels": {"alertname": "KubeDeploymentReplicasMismatch"},
            "commonLabels": {
                "alertname": "KubeDeploymentReplicasMismatch",
                "namespace": "default",
                "deployment": "replicas-mismatch-test",
                "severity": "warning",
            },
            "commonAnnotations": {
                "summary": "Deployment has not matched the expected number of replicas.",
                "description": "Deployment default/replicas-mismatch-test has not matched the expected number of replicas for longer than 15 minutes.",
            },
            "alerts": [
                {
                    "status": "firing",
                    "labels": {
                        "alertname": "KubeDeploymentReplicasMismatch",
                        "namespace": "default",
                        "deployment": "replicas-mismatch-test",
                        "severity": "warning",
                    },
                    "annotations": {
                        "summary": "Deployment has not matched the expected number of replicas.",
                        "description": "Deployment default/replicas-mismatch-test has not matched the expected number of replicas for longer than 15 minutes. Desired: 3, Available: 1. Pending pods cannot be scheduled due to podAntiAffinity requiredDuringSchedulingIgnoredDuringExecution on topologyKey kubernetes.io/hostname — only 1 node available in cluster.",
                        "runbook_url": "https://runbooks.prometheus-operator.dev/runbooks/kubernetes/kubedeploymentreplicasmismatch",
                    },
                    "startsAt": "2026-04-29T10:45:00Z",
                    "fingerprint": "a1b2c3d4e5f60010",
                }
            ],
        },
        "ground_truth_type": "Pending_Unschedulable",
        "ground_truth_root_cause_keywords": ["anti-affinity", "replicas", "hostname", "pending", "1 node"],
        "correct_runbook": "KubeDaemonSetNotScheduled.md",
        "ground_truth_diagnosis": (
            "Deployment replicas-mismatch-test requests 3 replicas but podAntiAffinity on "
            "kubernetes.io/hostname prevents more than 1 pod per node; with only 1 node "
            "available, 2 replicas remain Pending."
        ),
    },
    # ------------------------------------------------------------------
    # Test 10 — PVC Pending / No Provisioner
    # ------------------------------------------------------------------
    {
        "id": "inc-010",
        "alert_payload": {
            "version": "4",
            "groupKey": "{}:{alertname=\"KubePersistentVolumeErrors\"}",
            "status": "firing",
            "receiver": "sre-agent",
            "groupLabels": {"alertname": "KubePersistentVolumeErrors"},
            "commonLabels": {
                "alertname": "KubePersistentVolumeErrors",
                "persistentvolume": "pvc-error-test",
                "namespace": "default",
                "phase": "Pending",
                "severity": "critical",
            },
            "commonAnnotations": {
                "summary": "PersistentVolume is having issues with provisioning.",
                "description": "The persistent volume pvc-error-test has status Pending for more than 5 minutes.",
            },
            "alerts": [
                {
                    "status": "firing",
                    "labels": {
                        "alertname": "KubePersistentVolumeErrors",
                        "persistentvolume": "pvc-error-test",
                        "namespace": "default",
                        "phase": "Pending",
                        "severity": "critical",
                    },
                    "annotations": {
                        "summary": "PersistentVolume is having issues with provisioning.",
                        "description": "PersistentVolumeClaim default/pvc-error-test has been Pending for more than 5 minutes. StorageClass broken-provisioner references provisioner example.com/nonexistent-provisioner which has no active controller in the cluster. Dependent pod pv-error-consumer is also stuck Pending.",
                        "runbook_url": "https://runbooks.prometheus-operator.dev/runbooks/kubernetes/kubepersistentvolumeerrors",
                    },
                    "startsAt": "2026-04-29T10:50:00Z",
                    "fingerprint": "a1b2c3d4e5f60011",
                }
            ],
            # pod_name is not part of the Alertmanager spec for PVC alerts but used by
            # the triage agent's fallback extraction and LATS investigation.
            "pod_name": "pv-error-consumer",
        },
        "ground_truth_type": "PVC_MountFailure",
        "ground_truth_root_cause_keywords": ["provisioner", "StorageClass", "broken-provisioner", "nonexistent", "pending"],
        "correct_runbook": "learned_f3b0886d1b44.md",
        "ground_truth_diagnosis": (
            "PVC pvc-error-test references StorageClass broken-provisioner whose provisioner "
            "example.com/nonexistent-provisioner has no active controller; the volume is "
            "never created so pod pv-error-consumer stays Pending."
        ),
    },
]


# ---------------------------------------------------------------------------
# LangSmith dataset management
# ---------------------------------------------------------------------------

def _sync_example_outputs(client, dataset) -> None:
    """Update LangSmith example outputs to match the current INCIDENT_DATASET."""
    existing = {
        ex.inputs.get("incident_id"): ex
        for ex in client.list_examples(dataset_id=dataset.id)
    }
    for inc in INCIDENT_DATASET:
        ex = existing.get(inc["id"])
        if ex is None:
            continue
        client.update_example(
            ex.id,
            outputs={
                "ground_truth_type":              inc["ground_truth_type"],
                "ground_truth_root_cause_keywords": inc["ground_truth_root_cause_keywords"],
                "correct_runbook":                inc["correct_runbook"],
                "ground_truth_diagnosis":         inc["ground_truth_diagnosis"],
            },
        )


def ensure_dataset(client) -> Any:
    """
    Create the LangSmith dataset if it doesn't exist, then return it.
    Idempotent: if the dataset already exists it is returned unchanged.
    """
    dataset_name = config.LANGSMITH_DATASET_NAME

    existing = [d for d in client.list_datasets() if d.name == dataset_name]
    if existing:
        dataset = existing[0]
        console.print(f"[dim]Dataset '{dataset_name}' exists — syncing example outputs.[/dim]")
        _sync_example_outputs(client, dataset)
        return dataset

    console.print(f"Creating LangSmith dataset '[cyan]{dataset_name}[/cyan]'...")
    dataset = client.create_dataset(
        dataset_name=dataset_name,
        description="Synthetic Kubernetes incident triage evaluation set for k8s-triage",
    )

    examples = [
        {
            "inputs": {
                "alert_payload": inc["alert_payload"],
                "incident_id": inc["id"],
            },
            "outputs": {
                "ground_truth_type": inc["ground_truth_type"],
                "ground_truth_root_cause_keywords": inc["ground_truth_root_cause_keywords"],
                "correct_runbook": inc["correct_runbook"],
                "ground_truth_diagnosis": inc["ground_truth_diagnosis"],
            },
        }
        for inc in INCIDENT_DATASET
    ]
    client.create_examples(dataset_id=dataset.id, examples=examples)
    console.print(f"[green]✓ Uploaded {len(examples)} examples to LangSmith.[/green]")
    return dataset


# ---------------------------------------------------------------------------
# Target function — what LangSmith calls per example
# ---------------------------------------------------------------------------

def make_target(graph):
    """
    Returns a target function compatible with langsmith.evaluate().
    Receives `inputs` from the dataset example; returns the agent's outputs.
    """
    def target(inputs: dict) -> dict:
        initial_state = _make_initial_state(inputs)
        final_state = graph.invoke(initial_state)
        diagnosis = final_state.get("diagnosis", "")
        if not diagnosis:
            console.print(
                f"[red bold]DEBUG empty diagnosis[/red bold] — "
                f"type={final_state.get('incident_type')!r}  "
                f"outcome={final_state.get('outcome')!r}  "
                f"lats_iter={final_state.get('lats_iterations')}  "
                f"error={final_state.get('error')!r}"
            )
        return {
            "incident_type":          final_state.get("incident_type", ""),
            "diagnosis":              diagnosis,
            "matched_runbooks":       final_state.get("matched_runbooks", []),
            "selected_runbook_title": final_state.get("selected_runbook_title", ""),
            "lats_iterations":        final_state.get("lats_iterations", 0),
            "outcome":                final_state.get("outcome", ""),
            "remediation_plan":       final_state.get("remediation_plan", []),
        }

    return target


def _make_initial_state(inputs: dict) -> dict:
    return {
        "alert_payload":          inputs["alert_payload"],
        "incident_id":            inputs.get("incident_id", str(uuid.uuid4())[:8]),
        "incident_type":          "",
        "affected_resource":      "",
        "namespace":              "default",
        "severity":               "",
        "semantic_context":       [],
        "similar_past_incidents": [],
        "hypothesis_tree":        {},
        "root_hypothesis_id":     "",
        "confirmed_hypothesis":   None,
        "diagnosis":              "",
        "lats_iterations":        0,
        "investigation_log":      [],
        "matched_runbooks":       [],
        "selected_runbook_title": "",
        "remediation_plan":       [],
        "remediation_actions":    [],
        "requires_hitl":          False,
        "hitl_approved":          None,
        "execution_results":      [],
        "outcome":                "",
        "error":                  None,
        "runbook_url":            "",
        "manifest_content":       "",
        "learned":                False,
    }


# ---------------------------------------------------------------------------
# Evaluators
# ---------------------------------------------------------------------------

def evaluator_type_accuracy(run, example) -> dict:
    """
    Heuristic: exact match on incident_type classification.
    Score 1.0 = correct, 0.0 = wrong.
    """
    predicted = (run.outputs or {}).get("incident_type", "")
    expected  = (example.outputs or {}).get("ground_truth_type", "")
    score = 1.0 if predicted == expected else 0.0
    return {
        "key":     "type_accuracy",
        "score":   score,
        "comment": f"predicted={predicted!r}  expected={expected!r}",
    }


def _norm(s: str) -> str:
    """Lowercase and strip all word separators (spaces, hyphens, underscores, em dashes).
    Call after removing the .md extension so dots aren't left in the string."""
    import re
    return re.sub(r"[\s\-_—]", "", s.lower())


def evaluator_runbook_precision(run, example) -> dict:
    """
    Heuristic: reciprocal rank of the correct runbook in the retrieved list.
    Score = 1/rank if found in top-k, else 0.
    Matches against both title and filename after stripping all separators.
    """
    correct = (example.outputs or {}).get("correct_runbook", "")
    matched = (run.outputs or {}).get("matched_runbooks", [])

    correct_norm = _norm(correct.replace(".md", ""))
    rank = 0
    for i, rb in enumerate(matched, 1):
        title_norm    = _norm(rb.get("title", ""))
        filename_norm = _norm(rb.get("filename", "").replace(".md", ""))
        if correct_norm in title_norm or correct_norm in filename_norm or filename_norm == correct_norm:
            rank = i
            break

    score = (1.0 / rank) if rank > 0 else 0.0
    top = [(r.get("title"), r.get("filename")) for r in matched[:3]]
    return {
        "key":     "runbook_mrr",
        "score":   score,
        "comment": f"correct={correct!r}  rank={rank}  top={top}",
    }


def make_llm_judge_evaluator(judge_llm):
    """
    LLM-as-judge: scores the agent's diagnosis on four independent dimensions
    (accuracy, specificity, evidence, actionability), then averages them.
    Uses plain-text extraction rather than structured output to avoid
    silent Pydantic default-value failures with json_mode on Groq models.
    """
    import re
    import sys

    from langchain_core.messages import HumanMessage, SystemMessage

    _JUDGE_SYSTEM = """You are an expert Kubernetes SRE evaluating an AI agent's incident diagnosis.

Score the PREDICTED diagnosis against the REFERENCE on FOUR separate dimensions.
Score each dimension independently from 0.0 to 1.0.

DIMENSIONS:
1. Accuracy      — Is the identified failure mode and root cause correct?
                   1.0=correct, 0.5=partially correct, 0.0=wrong or missing
2. Specificity   — Are exact resource names, error codes, and numerical values cited?
                   (e.g. "64Mi", "exit code 137", "kubernetes.io/hostname", "node-role=gpu-worker")
                   1.0=all key values cited, 0.5=some cited, 0.0=vague generalisation or one-line stub
3. Evidence      — Does the diagnosis include information that could only be known from
                   investigating the resource, not just from reading the alert payload?
                   A diagnosis that cites specific binary names, memory values, label keys, or
                   StorageClass details not present verbatim in the alert scores 1.0.
                   1.0=clearly beyond the alert, 0.5=partially, 0.0=only repeats alert text
4. Causality     — Does the diagnosis explain the causal chain from the observed symptom to
                   the root cause? (e.g. "X causes Y because Z")
                   1.0=clear causal explanation, 0.5=cause identified but chain incomplete, 0.0=no causal link

IMPORTANT: A stub like "OOMKilled on oom-test" that merely repeats the alert type must score
0.0 on Specificity and 0.0 on Evidence regardless of accuracy.

End your response with this XML block — fill in all four scores:
<verdict>
<accuracy>0.0</accuracy>
<specificity>0.0</specificity>
<evidence>0.0</evidence>
<causality>0.0</causality>
<rationale>One sentence explaining the overall assessment.</rationale>
</verdict>"""

    def evaluator(run, example) -> dict:
        predicted = (run.outputs or {}).get("diagnosis", "") or ""
        reference = (example.outputs or {}).get("ground_truth_diagnosis", "") or ""

        if not predicted:
            print("diagnosis_quality: no diagnosis in run outputs", file=sys.stderr, flush=True)
            return {"key": "diagnosis_quality", "score": 0.0, "comment": "No diagnosis produced"}

        prompt = f"PREDICTED:\n{predicted}\n\nREFERENCE:\n{reference}"
        try:
            response = judge_llm.invoke([
                SystemMessage(content=_JUDGE_SYSTEM),
                HumanMessage(content=prompt),
            ])
            text = response.content or ""
            # Extract four dimension scores from <verdict> block — robust against
            # reasoning-model chain-of-thought that may repeat prompt text first.
            dim_patterns = {
                "accuracy":    r"<accuracy>\s*([0-9]+(?:\.[0-9]+)?)\s*</accuracy>",
                "specificity": r"<specificity>\s*([0-9]+(?:\.[0-9]+)?)\s*</specificity>",
                "evidence":    r"<evidence>\s*([0-9]+(?:\.[0-9]+)?)\s*</evidence>",
                "causality":   r"<causality>\s*([0-9]+(?:\.[0-9]+)?)\s*</causality>",
            }
            dim_scores = {}
            for dim, pattern in dim_patterns.items():
                m = re.search(pattern, text, re.IGNORECASE)
                if m:
                    dim_scores[dim] = max(0.0, min(1.0, float(m.group(1))))

            if dim_scores:
                score = sum(dim_scores.values()) / len(dim_scores)
                score = max(0.0, min(1.0, score))
                dim_summary = "  ".join(f"{k}={v:.2f}" for k, v in dim_scores.items())
            else:
                score = 0.0
                dim_summary = "no dimension scores extracted"

            rationale_match = re.search(r"<rationale>\s*(.+?)\s*</rationale>", text, re.IGNORECASE | re.DOTALL)
            rationale = rationale_match.group(1).strip() if rationale_match else text[:200]
            comment = f"{rationale}  [{dim_summary}]"
        except Exception as exc:
            print(f"diagnosis_quality judge error: {exc}", file=sys.stderr, flush=True)
            score   = 0.0
            comment = f"Judge error: {exc}"

        return {
            "key":     "diagnosis_quality",
            "score":   score,
            "comment": comment,
        }

    return evaluator


# ---------------------------------------------------------------------------
# Main evaluation runner
# ---------------------------------------------------------------------------

def run_evaluation(mode: str = "full", output_path: Optional[str] = None) -> None:
    """Upload dataset, run evaluate(), print aggregate results."""
    import os as _os
    _os.environ["HITL_AUTO_APPROVE"] = "true"   # all HITL checkpoints auto-approve during eval

    try:
        from langsmith import Client
        from langsmith.evaluation import evaluate
    except ImportError:
        console.print("[red]langsmith not installed. Run: pip install langsmith[/red]")
        return

    if not config.LANGSMITH_API_KEY:
        console.print("[red]LANGSMITH_API_KEY not set. Add it to .env.[/red]")
        return

    client = Client(
        api_key=config.LANGSMITH_API_KEY,
        api_url=config.LANGSMITH_ENDPOINT,
    )

    # 1. Ensure dataset
    ensure_dataset(client)

    # 2. Build agent graph — memory configuration depends on ablation mode:
    #   full      : persistent stores (accumulated episodic/semantic + learned runbooks)
    #   lats_only : LATS on; fresh empty episodic/semantic; static runbooks only
    #   baseline  : LATS off; fresh empty episodic/semantic; static runbooks only
    from graph import build_graph
    from memory.episodic import EpisodicMemory
    from memory.procedural import ProceduralMemory
    from memory.semantic import SemanticMemory

    if mode == "full":
        episodic   = EpisodicMemory()
        semantic   = SemanticMemory()
        procedural = ProceduralMemory()
        enable_lats = True
    else:
        episodic   = EpisodicMemory(db_path=":memory:")
        semantic   = SemanticMemory(ephemeral=True)
        procedural = ProceduralMemory(ephemeral=True)
        enable_lats = (mode == "lats_only")

    graph = build_graph(
        episodic=episodic,
        procedural=procedural,
        semantic=semantic,
        enable_lats=enable_lats,
    )

    # 3. Evaluators
    from llm import get_llm
    judge_llm = get_llm()

    evaluators = [
        evaluator_type_accuracy,
        evaluator_runbook_precision,
        make_llm_judge_evaluator(judge_llm),
    ]

    experiment_name = f"k8s-triage-{mode}"
    console.print(
        f"\n[bold cyan]Running LangSmith evaluation[/bold cyan]  "
        f"experiment=[yellow]{experiment_name}[/yellow]  "
        f"dataset=[cyan]{config.LANGSMITH_DATASET_NAME}[/cyan]\n"
    )

    # 4. Run evaluate()
    results = evaluate(
        make_target(graph),
        data=config.LANGSMITH_DATASET_NAME,
        evaluators=evaluators,
        experiment_prefix=experiment_name,
        client=client,
        metadata={
            "mode":            mode,
            "lats_max_depth":  config.LATS_MAX_DEPTH,
            "lats_iterations": config.LATS_MAX_ITERATIONS,
            "llm_provider":    config.LLM_PROVIDER,
            "llm_model":       config.GROQ_MODEL,
        },
    )

    # 5. Display aggregate scores
    _print_aggregate(results, mode)

    if output_path:
        _save_results(results, output_path, mode)


# ---------------------------------------------------------------------------
# Display helpers
# ---------------------------------------------------------------------------

def _get_eval_results(result) -> list:
    """Return the list of EvaluationResult objects from a LangSmith result row."""
    # SDK >= 0.1: {"run": Run, "example": Example, "evaluation_results": {"results": [...]}}
    ev = result.get("evaluation_results") if isinstance(result, dict) else getattr(result, "evaluation_results", None)
    if isinstance(ev, dict):
        return ev.get("results", [])
    if ev is not None:
        return list(ev)
    # Older SDK fallback: direct "feedback" key
    return result.get("feedback") or [] if isinstance(result, dict) else []


def _feedback_field(fb, field: str, default=None):
    return getattr(fb, field, None) if hasattr(fb, field) else (fb.get(field, default) if isinstance(fb, dict) else default)


def _print_aggregate(results, mode: str) -> None:
    scores: dict[str, list[float]] = {}

    for result in results:
        for feedback in _get_eval_results(result):
            key   = _feedback_field(feedback, "key", "")
            score = _feedback_field(feedback, "score")
            if score is not None:
                scores.setdefault(key, []).append(float(score))

    table = Table(title=f"LangSmith Evaluation Results — mode={mode}", show_header=True)
    table.add_column("Metric")
    table.add_column("Mean Score", style="bold")
    table.add_column("N")

    for key, vals in sorted(scores.items()):
        mean = sum(vals) / len(vals)
        table.add_row(key, f"{mean:.3f}", str(len(vals)))

    console.print("\n")
    console.print(table)
    console.print(
        f"\n[dim]Full traces: "
        f"https://smith.langchain.com/projects/{config.LANGSMITH_PROJECT}[/dim]"
    )


def _save_results(results, output_path: str, mode: str) -> None:
    rows = []
    for result in results:
        run     = result.get("run")     if isinstance(result, dict) else getattr(result, "run",     None)
        example = result.get("example") if isinstance(result, dict) else getattr(result, "example", None)
        row = {
            "run_id":     str(getattr(run,     "id", "") or ""),
            "example_id": str(getattr(example, "id", "") or ""),
            "feedback":   [],
        }
        for fb in _get_eval_results(result):
            row["feedback"].append({
                "key":     _feedback_field(fb, "key"),
                "score":   _feedback_field(fb, "score"),
                "comment": _feedback_field(fb, "comment"),
            })
        rows.append(row)

    Path(output_path).parent.mkdir(parents=True, exist_ok=True)
    Path(output_path).write_text(json.dumps({"mode": mode, "results": rows}, indent=2))
    console.print(f"[green]Results saved to {output_path}[/green]")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="k8s-triage LangSmith evaluation")
    parser.add_argument(
        "--mode", default="full",
        choices=["full", "lats_only", "baseline"],
        help="Ablation mode",
    )
    parser.add_argument(
        "--output", default=None,
        help="Optional path to save JSON results (e.g. results/full.json)",
    )
    args = parser.parse_args()
    run_evaluation(mode=args.mode, output_path=args.output)
