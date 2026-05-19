"""
agents/learn_agent.py — CoALA learning node.

Implements the procedural memory write-back described in CoALA:
after a resolved incident, the agent synthesises a new runbook from
the confirmed diagnosis and remediation steps, then stores it in
ProceduralMemory so future incidents of the same type benefit.

Only fires when:
  - outcome == "resolved"
  - diagnosis is not the generic fallback string
"""
from __future__ import annotations

from langchain_core.messages import HumanMessage, SystemMessage
from rich.console import Console
from rich.markdown import Markdown
from rich.panel import Panel

from agents.state import AgentState
from memory.procedural import ProceduralMemory

_console = Console()

_SYSTEM_LEARN = """You are a Kubernetes SRE writing a runbook entry from a just-resolved incident.
Given the incident details, write a concise runbook in this exact markdown format:

---
title: <one-line title>
weight: 20
---

# <title>

## Meaning
<one sentence describing the incident pattern>

## Diagnosis
<bullet list of kubectl commands and signals that confirmed the root cause>

## Mitigation
<bullet list of exact steps taken to resolve it>

Be specific and reusable. Do not include names of specific pods or namespaces.
"""

_FALLBACK_DIAGNOSIS = "Unable to determine root cause"


def learn_node(state: AgentState, llm, procedural: ProceduralMemory) -> AgentState:
    """
    CoALA learning node: synthesise and store a new runbook entry if the
    incident was resolved with a concrete diagnosis.
    """
    outcome = state.get("outcome", "")
    diagnosis = state.get("diagnosis", "")

    if outcome != "resolved" or diagnosis == _FALLBACK_DIAGNOSIS or not diagnosis:
        _console.print("[dim]🧠 Learn node: no new knowledge to record (outcome not resolved or diagnosis unknown).[/dim]")
        return {**state, "learned": True}

    incident_type = state.get("incident_type", "Unknown")
    plan = state.get("remediation_plan", [])
    runbook_used = state.get("selected_runbook_title", "")

    prompt = (
        f"Incident type: {incident_type}\n"
        f"Root cause diagnosis: {diagnosis}\n"
        f"Remediation steps taken:\n"
        + "\n".join(f"  - {s}" for s in plan)
        + f"\nRunbook referenced: {runbook_used}"
    )

    response = llm.invoke([
        SystemMessage(content=_SYSTEM_LEARN),
        HumanMessage(content=prompt),
    ])
    runbook_text = response.content.strip()

    title = f"Learned: {incident_type} — {diagnosis[:60]}"
    procedural.ingest_text(title=title, content=runbook_text, stable_key=incident_type)

    _console.print(Panel(
        f"[bold]Title:[/bold] {title}\n"
        f"[bold]Incident type:[/bold] {incident_type}\n"
        f"[bold]Diagnosis:[/bold] {diagnosis}",
        title="[bold green]🧠 CoALA — New Runbook Synthesised[/bold green]",
        border_style="green",
    ))
    _console.print(Markdown(runbook_text))
    _console.print(
        "[dim]Stored in ProceduralMemory — will be retrieved for future incidents of this type.[/dim]\n"
    )

    return {**state, "learned": True}
