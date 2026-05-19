"""
agents/investigator_agent.py — Investigator Agent node.

Runs the LATS engine to perform hypothesis-driven root-cause analysis.
Reads triage outputs from AgentState; writes investigation results back.
"""
from __future__ import annotations

from agents.lats import LATSEngine
from agents.state import AgentState
from agents.trace import lats_entries as _lats_entries
from tools.kubectl import KubectlTools


def investigator_node(state: AgentState, llm, kubectl: KubectlTools) -> AgentState:
    """LangGraph node: run LATS to diagnose the incident root cause."""

    engine = LATSEngine(llm=llm, kubectl=kubectl)
    results = engine.run(state)

    existing_trace = state.get("reasoning_trace", [])
    new_entries = _lats_entries(
        start_id=len(existing_trace) + 1,
        hypothesis_tree=results.get("hypothesis_tree", {}),
        confirmed_hypothesis=results.get("confirmed_hypothesis"),
    )

    return {
        **state,
        **results,
        "reasoning_trace": existing_trace + new_entries,
    }
