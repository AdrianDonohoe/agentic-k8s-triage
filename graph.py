"""
graph.py — CoALA-structured LangGraph orchestrator for k8s-triage.

Graph topology (CoALA decision loop):
  START
    → triage      (classify alert, enrich with memory)
    → decision    (CoALA action selector — central loop)
    ↙ ↓ ↓ ↓ ↓ ↘
  investigate  remediate  hitl  execute  learn
    ↘ ↙ ↙ ↙ ↙ ↗
    → decision   (loop back)
    → END        (when learned=True)

Each agent node returns to the decision node, which selects the next
action from the full action space based on current working memory state.
Memory stores and tools are injected via functools.partial.
"""
from __future__ import annotations

import functools
import os

from langgraph.graph import END, START, StateGraph

from agents.coala_decision import coala_decision_node, decide_next_action
from agents.hitl import hitl_node
from agents.investigator_agent import investigator_node
from agents.learn_agent import learn_node
from agents.remediation_agent import execution_node, remediation_node
from agents.state import AgentState
from agents.runbook_fetch_agent import runbook_fetch_node
from agents.triage_agent import triage_node
from llm import get_llm
from memory.episodic import EpisodicMemory
from memory.procedural import ProceduralMemory
from memory.semantic import SemanticMemory
from tools.kubectl import KubectlTools
import config

# Propagate LangSmith env vars so LangChain picks them up automatically
if config.LANGSMITH_API_KEY:
    os.environ.setdefault("LANGSMITH_API_KEY", config.LANGSMITH_API_KEY)
    os.environ.setdefault("LANGSMITH_PROJECT", config.LANGSMITH_PROJECT)
    os.environ.setdefault("LANGCHAIN_TRACING_V2", "true" if config.LANGCHAIN_TRACING_V2 else "false")


def _noop_investigate(state: AgentState) -> AgentState:
    """Baseline stub: skip LATS and set a minimal diagnosis from the triage classification."""
    return {
        **state,
        "diagnosis": f"{state.get('incident_type', 'Unknown')} on {state.get('affected_resource', 'unknown')}",
        "lats_iterations": 0,
    }


def build_graph(
    episodic: EpisodicMemory | None = None,
    procedural: ProceduralMemory | None = None,
    semantic: SemanticMemory | None = None,
    kubectl: KubectlTools | None = None,
    enable_lats: bool = True,
):
    """
    Construct and compile the CoALA agent graph.
    Injects memory and tool instances into each node.
    enable_lats=False replaces the LATS investigator with a stub that sets a
    minimal diagnosis from the triage classification (used for baseline ablation).
    """
    llm = get_llm()

    # Default to new instances if not injected (normal runtime path)
    episodic = episodic or EpisodicMemory()
    semantic = semantic or SemanticMemory()
    kubectl = kubectl or KubectlTools()

    # Wire episodic success rates into procedural memory for re-ranking
    success_rates = episodic.get_runbook_success_rates()
    procedural = procedural or ProceduralMemory(success_rates=success_rates)
    procedural.update_success_rates(success_rates)

    # Bind dependencies into each node function
    triage = functools.partial(triage_node, llm=llm, episodic=episodic, semantic=semantic)
    fetch_runbook = functools.partial(runbook_fetch_node, procedural=procedural)
    investigate = (
        functools.partial(investigator_node, llm=llm, kubectl=kubectl)
        if enable_lats
        else _noop_investigate
    )
    remediate = functools.partial(
        remediation_node,
        llm=llm,
        kubectl=kubectl,
        procedural=procedural,
        episodic=episodic,
        semantic=semantic,
    )
    execute = functools.partial(
        execution_node,
        kubectl=kubectl,
        episodic=episodic,
        semantic=semantic,
        procedural=procedural,
    )
    learn = functools.partial(learn_node, llm=llm, procedural=procedural)

    # Build CoALA decision-loop graph
    builder = StateGraph(AgentState)

    builder.add_node("triage", triage)
    builder.add_node("fetch_runbook", fetch_runbook)
    builder.add_node("decision", coala_decision_node)
    builder.add_node("investigate", investigate)
    builder.add_node("remediate", remediate)
    builder.add_node("hitl", hitl_node)
    builder.add_node("execute", execute)
    builder.add_node("learn", learn)

    # Triage always runs first, then fetch any alert runbook URL, then enter the decision loop
    builder.add_edge(START, "triage")
    builder.add_edge("triage", "fetch_runbook")
    builder.add_edge("fetch_runbook", "decision")

    # Central CoALA deliberation loop
    builder.add_conditional_edges(
        "decision",
        decide_next_action,
        {
            "investigate":    "investigate",
            "re_investigate": "investigate",  # re-uses same node; state cleared by decision
            "re_triage":      "triage",       # re-uses triage node; state cleared by decision
            "remediate":      "remediate",
            "hitl":           "hitl",
            "execute":        "execute",
            "learn":          "learn",
            "end":            END,
        },
    )

    # All agent nodes route back to the decision node
    builder.add_edge("investigate", "decision")
    builder.add_edge("remediate",   "decision")
    builder.add_edge("hitl",        "decision")
    builder.add_edge("execute",     "decision")
    builder.add_edge("learn",       "decision")

    return builder.compile()
