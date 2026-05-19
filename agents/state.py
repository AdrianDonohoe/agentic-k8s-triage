"""
agents/state.py — Typed state schema shared across all LangGraph nodes.

A single AgentState TypedDict flows through the graph.  Each node reads
what it needs and writes back its outputs.  This makes the data flow
explicit and avoids hidden coupling between agents.
"""
from __future__ import annotations

from typing import Any, Optional
from typing_extensions import TypedDict


class HypothesisNode(TypedDict):
    """A single node in the LATS reasoning tree."""
    id: str
    hypothesis: str          # "Root cause is OOMKilled due to memory limit too low"
    evidence: list[str]      # kubectl outputs supporting / refuting
    confidence: float        # 0.0 – 1.0
    depth: int
    parent_id: Optional[str]
    children_ids: list[str]
    status: str              # "open" | "confirmed" | "pruned"
    reflection: str          # self-critique from the LLM


class AgentState(TypedDict):
    # --- Input ---
    alert_payload: dict[str, Any]          # raw alert from monitoring system

    # --- Triage Agent outputs ---
    incident_type: str                     # e.g. "CrashLoopBackOff"
    affected_resource: str                 # pod/node/deployment name
    namespace: str
    severity: str                          # "critical" | "high" | "medium" | "low"
    semantic_context: list[dict]           # relevant entries from SemanticMemory
    similar_past_incidents: list[dict]     # from EpisodicMemory

    # --- Investigator Agent outputs (LATS) ---
    hypothesis_tree: dict[str, HypothesisNode]
    root_hypothesis_id: str
    confirmed_hypothesis: Optional[HypothesisNode]
    diagnosis: str                         # final human-readable root cause
    lats_iterations: int                   # total iterations consumed
    investigation_log: list[str]           # step-by-step narrative

    # --- Remediation Agent outputs ---
    matched_runbooks: list[dict]           # top-k RunbookMatch dicts
    selected_runbook_title: str
    remediation_plan: list[str]            # ordered list of human-readable steps
    remediation_actions: list[str]         # structured action names for execution
    requires_hitl: bool                    # True if any action is high blast-radius
    hitl_approved: Optional[bool]          # None = not yet asked
    execution_results: list[dict]          # results of executed kubectl commands

    # --- Final outcome ---
    outcome: str                           # "resolved" | "escalated" | "failed"
    incident_id: str
    error: Optional[str]                   # set if an agent raises an exception

    # --- CoALA planner ---
    planner_action: str                    # action chosen by the LLM planner
    planner_reasoning: str                 # LLM's explanation for that choice
    reconsideration_count: int             # re_triage + re_investigate calls so far
    triage_confidence: float               # how confident triage was in its classification

    # --- CoALA learning ---
    learned: bool                          # True after learn_node has run

    # --- Runbook fetch ---
    runbook_url: str                       # URL extracted from alert payload (empty if none)

    # --- Manifest ---
    manifest_content: str                  # raw YAML of the K8s manifest supplied at run time (empty if none)

    # --- Reasoning trace ---
    reasoning_trace: list[dict]            # accumulated per-node trace entries; serialised to JSON at end of run
