"""
agents/coala_decision.py — CoALA central decision node.

Implements the deliberation loop from the Cognitive Architecture for Language
Agents (CoALA) framework.  Unlike a fixed pipeline, the LLM planner reasons
about the full working-memory state and quality signals before choosing the
next action.  This enables:

  - Reconsideration: routing back to re_triage when the diagnosis contradicts
    the incident classification, or re_investigate when the runbook match is
    too weak to trust.
  - Deliberation: the planner explains its reasoning at every step.
  - Loop safety: reconsideration_count caps re-routing to COALA_MAX_RECONSIDERATIONS.

Action space:
  investigate     — run LATS (no diagnosis yet)
  re_investigate  — re-run LATS (weak diagnosis or poor runbook match)
  re_triage       — re-classify the incident (diagnosis contradicts type)
  remediate       — generate runbook-backed plan
  hitl            — human approval checkpoint
  execute         — run the plan via kubectl
  learn           — synthesise and store a new runbook
  end             — terminate
"""
from __future__ import annotations

from langchain_core.messages import HumanMessage, SystemMessage
from rich.console import Console
from rich.panel import Panel

import config
from agents.schemas import PlannerDecision
from agents.state import AgentState
from llm import get_structured_llm

_console = Console()

_SYSTEM_PLANNER = """You are the central decision-making component of a Kubernetes incident response agent.

Based on the current working-memory state and quality signals, choose the next action.

AVAILABLE ACTIONS:
- investigate     : Run LATS root-cause analysis. Use when no diagnosis exists yet.
- re_investigate  : Re-run LATS with fresh hypotheses. Use when:
                    (a) diagnosis confidence < 0.6, OR
                    (b) best runbook similarity < 0.4 suggesting diagnosis is off-target.
- re_triage       : Re-classify the incident type. Use when the LATS diagnosis clearly
                    describes a different incident type than what triage classified
                    (e.g. triage said OOMKilled but diagnosis is about a missing ConfigMap key).
- remediate       : Retrieve runbooks and generate a remediation plan. Use when diagnosis is confirmed.
- hitl            : Human approval checkpoint. Use only when requires_hitl is True and
                    hitl_approved is null.
- execute         : Execute the remediation plan. Use when plan is ready and HITL is resolved.
- learn           : Synthesise and store a new runbook. Use when outcome is set.
- end             : Terminate. Use only when learned is True.

CONSTRAINTS:
- Never use re_triage or re_investigate if reconsideration_count is at the limit.
- Never use 'investigate' if diagnosis is already set.
- Never use 'remediate' if remediation_plan is already set — use 'execute' (or 'hitl') instead.
- Never use re_triage or re_investigate if outcome is already set (execution is done — use 'learn' next, not reconsider).
- Never use re_triage or re_investigate if remediation_plan is not yet set (runbooks not retrieved yet — wait for remediate to run first, THEN reconsider if quality is poor).
- Never use re_investigate when diagnosis confidence >= 0.75 AND runbook similarity >= 0.5.
- Never use re_triage unless the diagnosis explicitly names a different failure mode.
- Follow the natural sequence: investigate → remediate → execute → learn → end.
- Provide clear, specific reasoning that references the quality signals.

Respond with a JSON object in exactly this format:
{"action": "<one of the actions above>", "reasoning": "<one sentence explaining why>"}
"""


def _build_state_summary(state: AgentState) -> str:
    """Summarise working-memory state and quality signals for the planner."""
    diagnosis = state.get("diagnosis", "")
    confirmed = state.get("confirmed_hypothesis") or {}
    diag_confidence = confirmed.get("confidence", 0.0) if confirmed else 0.0
    lats_iters = state.get("lats_iterations", 0)

    runbooks = state.get("matched_runbooks") or []
    plan = state.get("remediation_plan") or []
    recon = state.get("reconsideration_count", 0)
    max_recon = config.COALA_MAX_RECONSIDERATIONS

    if runbooks:
        top_sim = runbooks[0]["similarity"]
        runbook_line = f"{runbooks[0]['title']}  (similarity: {top_sim:.2f})"
    elif plan:
        runbook_line = "none matched (remediation ran but found no runbooks)"
    else:
        runbook_line = "not yet retrieved — remediate node has not run"

    lines = [
        f"Incident type    : {state.get('incident_type', 'unknown')} "
        f"(triage confidence: {state.get('triage_confidence', 0.0):.0%})",
        f"Resource         : {state.get('affected_resource', 'unknown')} / {state.get('namespace', 'default')}",
        f"Diagnosis        : {diagnosis[:120] if diagnosis else 'not yet determined'}",
        f"  LATS iterations: {lats_iters}  |  diagnosis confidence: {diag_confidence:.2f}",
        f"Best runbook     : {runbook_line}",
        f"Remediation plan : {'set (' + str(len(plan)) + ' steps)' if plan else 'not yet generated'}",
        f"HITL required    : {state.get('requires_hitl', False)}  |  approved: {state.get('hitl_approved')}",
        f"Outcome          : {state.get('outcome') or 'not yet executed'}",
        f"Learned          : {state.get('learned', False)}",
        f"Reconsiderations : {recon}/{max_recon}",
    ]
    return "\n".join(lines)


def _validate_action(action: str, state: AgentState) -> str | None:
    """
    Return None if the action is valid for the current state.
    Return an error string describing why it is invalid.
    """
    recon = state.get("reconsideration_count", 0)

    if action == "investigate" and state.get("diagnosis"):
        return "diagnosis already exists — use 'remediate' or 're_investigate', not 'investigate'"

    if action in ("re_triage", "re_investigate") and recon >= config.COALA_MAX_RECONSIDERATIONS:
        return f"reconsideration_count={recon} is at the limit ({config.COALA_MAX_RECONSIDERATIONS})"

    if action in ("re_triage", "re_investigate"):
        # Never reconsider after execution has already completed
        if state.get("outcome"):
            return "outcome already recorded — use 'learn' to proceed, not reconsider"
        # Can't judge runbook match quality or triage correctness before remediation has run —
        # empty matched_runbooks before the remediate node means "not retrieved yet",
        # not "poor match". Force remediate first.
        if not state.get("remediation_plan") and state.get("diagnosis"):
            return "remediation has not run yet — use 'remediate' before reconsidering"

    if action == "remediate" and state.get("remediation_plan"):
        return "remediation plan already exists — use 'execute' (or 'hitl' if approval needed)"

    if action == "re_investigate":
        confirmed = state.get("confirmed_hypothesis") or {}
        diag_conf = confirmed.get("confidence", 0.0) if confirmed else 0.0
        runbooks = state.get("matched_runbooks") or []
        top_sim = runbooks[0]["similarity"] if runbooks else 0.0
        # Block re_investigate unless BOTH diagnosis AND runbook quality are poor.
        # A strong diagnosis (even with no perfect runbook) means LATS found the root cause —
        # re-investigating won't change the diagnosis, only waste time.
        if diag_conf >= config.LATS_CONFIDENCE_THRESHOLD or top_sim >= 0.4:
            return (
                f"re_investigate not warranted — diagnosis confidence {diag_conf:.2f} "
                f"or runbook similarity {top_sim:.2f} is sufficient"
            )

    if action == "hitl" and state.get("hitl_approved") is not None:
        return "HITL already resolved — use 'execute' to proceed"

    if action == "execute" and not state.get("remediation_plan"):
        return "no remediation plan exists yet"

    if action == "execute" and state.get("outcome"):
        return "outcome already recorded — use 'learn' to proceed"

    if action == "learn" and not state.get("outcome"):
        return "no outcome recorded yet"

    if action == "learn" and state.get("learned"):
        return "already learned — use 'end'"

    if action == "end" and not state.get("learned"):
        return "learned is not True"

    return None


def _fallback_action(state: AgentState) -> str:
    """Deterministic fallback used when the LLM returns an invalid action."""
    if not state.get("diagnosis"):
        return "investigate"
    if not state.get("remediation_plan"):
        return "remediate"
    if state.get("requires_hitl") and state.get("hitl_approved") is None:
        return "hitl"
    if not state.get("outcome"):
        return "execute"
    if not state.get("learned"):
        return "learn"
    return "end"


def _clear_for_re_investigate(state: AgentState) -> dict:
    """Clear diagnosis and downstream fields so LATS runs fresh."""
    return {
        "diagnosis": "",
        "lats_iterations": 0,
        "confirmed_hypothesis": None,
        "hypothesis_tree": {},
        "investigation_log": [],
        "remediation_plan": [],
        "remediation_actions": [],
        "matched_runbooks": [],
        "selected_runbook_title": "",
        "requires_hitl": False,
        "hitl_approved": None,
        "execution_results": [],
        "outcome": "",
        "learned": False,
    }


def _clear_for_re_triage(state: AgentState) -> dict:
    """Clear triage classification and all downstream fields."""
    return {
        **_clear_for_re_investigate(state),
        "incident_type": "",
        "affected_resource": "",
        "namespace": "",
        "severity": "",
        "triage_confidence": 0.0,
        "semantic_context": [],
        "similar_past_incidents": [],
    }


def coala_decision_node(state: AgentState) -> AgentState:
    """
    CoALA deliberation node.

    Calls the LLM planner to reason about the current state and choose the
    next action.  Handles state-clearing for re_triage and re_investigate
    before the conditional edge fires.
    """
    # Debug: show key state fields so we can trace the decision loop
    _console.print(
        f"[dim]CoALA state: diagnosis={bool(state.get('diagnosis'))} "
        f"| plan={bool(state.get('remediation_plan'))} "
        f"| outcome={bool(state.get('outcome'))} "
        f"| learned={state.get('learned')} "
        f"| recon={state.get('reconsideration_count', 0)}/{config.COALA_MAX_RECONSIDERATIONS}[/dim]"
    )
    summary = _build_state_summary(state)

    try:
        decision: PlannerDecision = get_structured_llm().with_structured_output(
            PlannerDecision, method="json_mode"
        ).invoke([
            SystemMessage(content=_SYSTEM_PLANNER),
            HumanMessage(content=f"Current working-memory state:\n\n{summary}"),
        ])
        action = decision.action
        reasoning = decision.reasoning
    except Exception as exc:
        action = _fallback_action(state)
        reasoning = f"[planner error: {exc}] falling back to deterministic rules"

    # Validate — if the LLM chose something logically impossible, use the fallback
    error = _validate_action(action, state)
    if error:
        fallback = _fallback_action(state)
        _console.print(
            f"[yellow]CoALA planner chose '{action}' but it is invalid ({error}) "
            f"— overriding with '{fallback}'[/yellow]"
        )
        reasoning = f"[overridden: {error}] {reasoning}"
        action = fallback

    # Display planner decision
    _console.print(Panel(
        f"[bold]Action:[/bold] {action}\n"
        f"[bold]Reasoning:[/bold] {reasoning}",
        title="[bold magenta]CoALA Planner[/bold magenta]",
        border_style="magenta",
    ))

    # State updates
    recon = state.get("reconsideration_count", 0)
    updates: dict = {
        "planner_action": action,
        "planner_reasoning": reasoning,
    }

    if action == "re_investigate":
        updates.update(_clear_for_re_investigate(state))
        updates["reconsideration_count"] = recon + 1
        _console.print(f"[cyan]Re-investigating — cleared diagnosis and downstream state (reconsideration {recon + 1}/{config.COALA_MAX_RECONSIDERATIONS})[/cyan]")

    elif action == "re_triage":
        updates.update(_clear_for_re_triage(state))
        updates["reconsideration_count"] = recon + 1
        _console.print(f"[cyan]Re-triaging — cleared classification and all downstream state (reconsideration {recon + 1}/{config.COALA_MAX_RECONSIDERATIONS})[/cyan]")

    return {**state, **updates}


def decide_next_action(state: AgentState) -> str:
    """Conditional edge function — reads the planner's stored action from state."""
    return state.get("planner_action", "investigate")
