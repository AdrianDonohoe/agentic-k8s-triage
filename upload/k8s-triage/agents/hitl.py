"""
agents/hitl.py — Human-in-the-Loop checkpoint node.

This node fires when the Remediation Agent sets requires_hitl=True.
In interactive mode it blocks and waits for operator input.
In auto-approve mode (evaluation) it approves automatically.

The design decision to implement HITL here — rather than inside the
Remediation Agent — is deliberate: it keeps the execution path clean and
makes the checkpoint auditable as a discrete graph node.
"""
from __future__ import annotations

import os
import sys

from rich.console import Console
from rich.panel import Panel
from rich.table import Table

import config
from agents.state import AgentState
from agents.trace import hitl_entries as _hitl_entries

console = Console()


def _determine_approval(state: AgentState) -> bool:
    """Determine operator approval. Returns True (approved) or False (escalated)."""
    if config.HITL_AUTO_APPROVE or os.environ.get("HITL_AUTO_APPROVE", "").lower() == "true":
        console.print("[yellow]HITL_AUTO_APPROVE=true — auto-approving.[/yellow]")
        return True

    if not sys.stdin.isatty():
        console.print("[yellow]Non-interactive context — escalating HITL incident.[/yellow]")
        return False

    has_manual = any(a == "observe_only" for a in state.get("remediation_actions", []))
    if has_manual:
        console.print("\n[bold yellow]Complete the manual steps above first, then approve.[/bold yellow]")

    while True:
        answer = console.input(
            "\n[bold red]⚠ High blast-radius action detected.[/bold red]\n"
            "Approve remediation plan? ([green]yes[/green] / [red]no[/red] / [blue]skip[/blue]): "
        ).strip().lower()

        if answer in ("yes", "y"):
            console.print("[green]✓ Approved by operator.[/green]")
            return True
        if answer in ("no", "n"):
            console.print("[red]✗ Rejected by operator — escalating.[/red]")
            return False
        if answer in ("skip", "s"):
            console.print("[yellow]Skipped — escalating.[/yellow]")
            return False
        console.print("Please enter yes, no, or skip.")


def hitl_node(state: AgentState) -> AgentState:
    """
    LangGraph node: present remediation plan to the operator and request approval.
    Sets state["hitl_approved"] to True or False.
    """
    if not state.get("requires_hitl"):
        return {**state, "hitl_approved": True}

    _display_plan(state)
    approved = _determine_approval(state)

    existing_trace = state.get("reasoning_trace", [])
    new_entries = _hitl_entries(
        start_id=len(existing_trace) + 1,
        remediation_actions=state.get("remediation_actions", []),
        hitl_approved=approved,
        hitl_required_actions=set(config.HITL_REQUIRED_ACTIONS),
    )
    return {**state, "hitl_approved": approved, "reasoning_trace": existing_trace + new_entries}


def _display_plan(state: AgentState) -> None:
    """Render the remediation plan for the operator."""
    console.print(Panel(
        f"[bold]Incident:[/bold] {state.get('incident_type', 'Unknown')}\n"
        f"[bold]Resource:[/bold] {state.get('affected_resource', 'Unknown')}\n"
        f"[bold]Namespace:[/bold] {state.get('namespace', 'default')}\n"
        f"[bold]Diagnosis:[/bold] {state.get('diagnosis', 'Unknown')}\n"
        f"[bold]Runbook:[/bold] {state.get('selected_runbook_title', 'None')}",
        title="[bold yellow]🔍 HITL Checkpoint — Remediation Review[/bold yellow]",
        border_style="yellow",
    ))

    plan = state.get("remediation_plan", [])
    actions = state.get("remediation_actions", [])

    # Split into manual (observe_only) and automated steps
    manual_steps = [
        (i + 1, step)
        for i, (step, action) in enumerate(zip(plan, actions))
        if action == "observe_only"
    ]
    auto_steps = [
        (i + 1, step)
        for i, (step, action) in enumerate(zip(plan, actions))
        if action != "observe_only"
    ]

    if manual_steps:
        manual_table = Table(
            title="[bold yellow]Step 1 — Manual actions (complete these BEFORE approving)[/bold yellow]",
            show_header=True,
            border_style="yellow",
        )
        manual_table.add_column("#", style="dim", width=4)
        manual_table.add_column("Action required from operator")
        for num, step in manual_steps:
            manual_table.add_row(str(num), step)
        console.print(manual_table)

    if auto_steps:
        auto_table = Table(
            title="[bold cyan]Step 2 — Automated actions (agent will execute after approval)[/bold cyan]",
            show_header=True,
            border_style="cyan",
        )
        auto_table.add_column("#", style="dim", width=4)
        auto_table.add_column("Step")
        for num, step in auto_steps:
            auto_table.add_row(str(num), step)
        console.print(auto_table)
    elif not manual_steps:
        # Fallback: no action/action split available, show plain list
        table = Table(title="Proposed Remediation Steps", show_header=True)
        table.add_column("#", style="dim", width=4)
        table.add_column("Step")
        for i, step in enumerate(plan, 1):
            table.add_row(str(i), step)
        console.print(table)

    matched = [rb["title"] for rb in state.get("matched_runbooks", [])]
    if matched:
        console.print(f"\n[dim]Runbooks considered: {', '.join(matched)}[/dim]")

    console.print(
        "\n[bold red]⚠ The following actions require your approval:[/bold red]"
    )
    for step in plan:
        for action in config.HITL_REQUIRED_ACTIONS:
            if action.replace("_", " ") in step.lower():
                console.print(f"  • [red]{step}[/red]")
                break
