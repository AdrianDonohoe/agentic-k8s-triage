"""
agents/lats.py — Language Agent Tree Search engine.

LATS performs hypothesis-driven root-cause analysis:
  1. Generate branching hypotheses about root cause
  2. Gather evidence via kubectl tools
  3. Reflect: does evidence support or refute the hypothesis?
  4. Prune low-confidence branches; expand promising ones
  5. Backtrack when a branch is exhausted
  6. Return the confirmed hypothesis when confidence >= threshold

The engine is a pure Python class; it does NOT know about LangGraph.
The Investigator Agent node calls it and writes results back to AgentState.

Improvements implemented:
  1. UCT exploration term in candidate selection
  2. Visit count tracking throughout the tree
  3. Simulation/rollout phase for quick branch estimation
  4. Weighted backpropagation with visit counts
"""
from __future__ import annotations

import math
import uuid
from typing import Optional

from langchain_core.messages import HumanMessage, SystemMessage
from rich.console import Console
from rich.panel import Panel

import config

_console = Console()
from agents.schemas import EvidenceEval, HypothesesList, ReflectionAction
from llm import get_structured_llm
from agents.state import AgentState, HypothesisNode
from tools.kubectl import KubectlTools

# ---------------------------------------------------------------------------
# Prompts
# ---------------------------------------------------------------------------

_SYSTEM_HYPOTHESIS_GEN = """You are an expert Kubernetes SRE performing root-cause analysis.
Given an incident description and available evidence, generate hypotheses about the root cause.
Be specific. Reference Kubernetes concepts: pod states, resource limits, image pull, scheduling, networking, storage.
Return JSON with a single key "hypotheses" whose value is a list of plain strings (one string per hypothesis).
Example: {"hypotheses": ["Container exceeds its 64Mi memory limit by requesting 200MB", "Node memory pressure causing eviction"]}
"""

_SYSTEM_EVIDENCE_EVAL = """You are an expert Kubernetes SRE evaluating evidence for a hypothesis.
Given a hypothesis and kubectl output, score confidence (0.0-1.0), indicate whether the evidence supports the hypothesis, and provide a reflection.
Respond with JSON.
"""

_SYSTEM_REFLECTION = """You are an expert Kubernetes SRE.
A hypothesis has been evaluated. Based on all gathered evidence,
decide: CONFIRM (confidence >= threshold), PRUNE (evidence contradicts), or EXPAND (need more evidence).
Respond with JSON.
"""

_SYSTEM_DIAGNOSIS_SYNTHESIS = """You are an expert Kubernetes SRE writing a final incident diagnosis.

Given a confirmed hypothesis and the supporting evidence, rewrite the hypothesis as a precise,
evidence-backed diagnosis.

Your diagnosis MUST cite all of the following that appear in the evidence:
1. Exact resource name AND namespace (e.g. "pod oom-test in namespace default")
2. Specific exit code or error code verbatim (e.g. "exit code 137", "exit code 127")
3. Specific numerical values verbatim (e.g. "64Mi memory limit", "99Gi requested", "3 replicas")
4. Exact label keys and values for any selector or affinity mismatch
   (e.g. "nodeAffinity on node-role In [gpu-worker]", NOT "affinity rule")

Omitting any of the above that appear in the evidence is an error.

Do NOT generalise:
    WRONG: "exceeded its memory limit"  → RIGHT: "exceeded its 64Mi memory limit"
    WRONG: "non-zero exit code"         → RIGHT: "exit code 127"
    WRONG: "insufficient resources"     → RIGHT: "Insufficient cpu, Insufficient memory (99Gi requested)"
    WRONG: "affinity rule"              → RIGHT: "nodeAffinity on node-role In [gpu-worker]"
    WRONG: "missing provisioner"        → RIGHT: "StorageClass broken-provisioner has no active controller"

One or two sentences maximum.

End your response with this XML block:
<diagnosis>your one or two sentence diagnosis here</diagnosis>
"""

_SYSTEM_SIMULATION = """You are an expert Kubernetes SRE performing a quick mental simulation.

Given a hypothesis and current evidence, estimate the likelihood (0.0-1.0) that further investigation 
would confirm this hypothesis. Consider:
- Does current evidence strongly point toward this explanation?
- Are there obvious contradictions in the evidence?
- How typical is this failure pattern in Kubernetes?

Respond with ONLY a number between 0.0 and 1.0. No explanation needed.
"""


class LATSEngine:
    """
    Language Agent Tree Search for Kubernetes root-cause analysis.
    
    Enhanced with:
    - UCT (Upper Confidence bounds applied to Trees) for exploration/exploitation balance
    - Visit counting for proper statistical tracking
    - Lightweight simulation for branch estimation
    - Weighted backpropagation for accurate ancestor confidence
    """

    def __init__(self, llm, kubectl: KubectlTools) -> None:
        self.llm = llm
        self._structured_llm = get_structured_llm()
        self.kubectl = kubectl
        self.tree: dict[str, HypothesisNode] = {}
        self.total_visits: int = 0  # Global visit counter for UCT

    # ------------------------------------------------------------------
    # Public entry point
    # ------------------------------------------------------------------

    def run(self, state: AgentState) -> dict:
        """
        Run LATS from the initial alert.
        Returns a dict of updated AgentState fields.
        """
        self.tree = {}
        self.total_visits = 0
        log: list[str] = []
        iterations = 0

        incident_description = self._build_incident_description(state)

        _console.print(Panel(
            f"[bold]Type:[/bold] {state.get('incident_type', 'unknown')}  "
            f"[bold]Resource:[/bold] {state.get('affected_resource', 'unknown')}  "
            f"[bold]Namespace:[/bold] {state.get('namespace', 'default')}",
            title="[bold cyan]LATS Investigation[/bold cyan]",
            border_style="cyan",
        ))

        _console.print("[cyan]Gathering initial evidence...[/cyan]")
        initial_evidence = self._gather_initial_evidence(state)
        _console.print(f"[dim]  {len(initial_evidence)} source(s) collected[/dim]")
        log.append(f"Initial evidence gathered: {len(initial_evidence)} sources")

        # Generate root-level hypotheses
        _console.print("[cyan]Generating hypotheses...[/cyan]")
        root_hypotheses = self._generate_hypotheses(
            context=incident_description,
            evidence=initial_evidence,
        )
        log.append(f"Generated {len(root_hypotheses)} root hypotheses")
        for i, h in enumerate(root_hypotheses, 1):
            _console.print(f"  [bold]H{i}:[/bold] {h[:100]}")

        # Build root nodes
        for h in root_hypotheses:
            node = self._make_node(h, depth=0, parent_id=None, evidence=initial_evidence)
            self.tree[node["id"]] = node

        confirmed: Optional[HypothesisNode] = None

        # --- Phase 1: evaluate every root hypothesis before committing to any ---
        # This ensures the highest-confidence root wins, not the first one that
        # happens to exceed the threshold.  All roots start at confidence=0.0 so
        # selection order is arbitrary without this pass.
        _console.rule("[bold cyan]Phase 1 — evaluating all root hypotheses[/bold cyan]")
        root_ids = list(self.tree.keys())
        for i, root_id in enumerate(root_ids, 1):
            if iterations >= config.LATS_MAX_ITERATIONS:
                break
            iterations += 1
            self.total_visits += 1
            
            candidate = self.tree[root_id]
            candidate["visit_count"] += 1
            
            _console.print(f"\n[bold][{i}/{len(root_ids)}][/bold] {candidate['hypothesis'][:90]}")
            log.append(f"[iter {iterations}] Evaluating root: {candidate['hypothesis'][:80]}...")

            new_evidence = self._gather_targeted_evidence(candidate, state)
            candidate["evidence"].extend(new_evidence)
            if new_evidence:
                _console.print(f"  [dim]+ {len(new_evidence)} targeted evidence item(s)[/dim]")

            eval_result = self._evaluate_hypothesis(candidate)
            candidate["confidence"] = eval_result["confidence"]
            candidate["reflection"] = eval_result["reflection"]
            
            # Run simulation for this root before backpropagation
            sim_score = self._simulate_branch(candidate)
            candidate["simulated_value"] = sim_score
            _console.print(f"  [dim]simulated value: {sim_score:.2f}[/dim]")
            
            self._backpropagate(candidate["id"])

            action_result = self._reflect_action(candidate)
            candidate["_root_action"] = action_result["action"]
            log.append(f"  → confidence={candidate['confidence']:.2f} | {action_result['reason'][:60]}")

            action = action_result["action"]
            conf = candidate["confidence"]
            if action == "PRUNE":
                candidate["status"] = "pruned"
                _console.print(f"  [red]✗ PRUNE[/red]  confidence={conf:.2f}  {action_result['reason'][:70]}")
                log.append(f"✗ Pruned root: {candidate['hypothesis'][:60]}")
            elif action == "CONFIRM":
                _console.print(f"  [green]✓ CONFIRM[/green]  confidence={conf:.2f}  {action_result['reason'][:70]}")
            else:
                _console.print(f"  [yellow]~ {action}[/yellow]  confidence={conf:.2f}  {action_result['reason'][:70]}")

        # Pick the best root after all have been evaluated
        evaluated_roots = [
            self.tree[rid] for rid in root_ids if self.tree[rid]["status"] != "pruned"
        ]
        if evaluated_roots:
            best_root = max(evaluated_roots, key=lambda n: n["confidence"])
            if best_root["confidence"] >= config.LATS_CONFIDENCE_THRESHOLD:
                best_root["status"] = "confirmed"
                confirmed = best_root
                _console.print(f"\n[bold green]✓ Best root confirmed:[/bold green] {best_root['hypothesis'][:80]}  [dim](confidence={best_root['confidence']:.2f})[/dim]")
                log.append(f"✓ Best root confirmed after full evaluation: {best_root['hypothesis']}")
            else:
                _console.print(f"\n[yellow]No root reached threshold {config.LATS_CONFIDENCE_THRESHOLD} — entering Phase 2[/yellow]")
        else:
            _console.print(f"\n[yellow]All roots pruned — entering Phase 2[/yellow]")

        # --- Phase 2: expand and search deeper if no root confirmed ---
        if not confirmed:
            _console.rule("[bold cyan]Phase 2 — expanding search[/bold cyan]")

        while iterations < config.LATS_MAX_ITERATIONS and not confirmed:
            iterations += 1
            self.total_visits += 1

            # Select the most promising open node using UCT
            candidate = self._select_candidate()
            if candidate is None:
                _console.print("[dim]No open candidates remaining — search exhausted[/dim]")
                log.append("No open candidates remaining — search exhausted")
                break

            candidate["visit_count"] += 1
            
            parent_label = ""
            if candidate.get("parent_id") and candidate["parent_id"] in self.tree:
                parent_hyp = self.tree[candidate["parent_id"]]["hypothesis"][:40]
                parent_conf = self.tree[candidate["parent_id"]]["confidence"]
                parent_label = f"  [dim]parent: {parent_hyp}… (conf={parent_conf:.2f})[/dim]"

            _console.print(f"\n[bold][iter {iterations}][/bold] depth={candidate['depth']}  visits={candidate['visit_count']}  {candidate['hypothesis'][:80]}{parent_label}")
            log.append(f"[iter {iterations}] Evaluating: {candidate['hypothesis'][:80]}...")

            # Gather targeted evidence for this hypothesis
            new_evidence = self._gather_targeted_evidence(candidate, state)
            candidate["evidence"].extend(new_evidence)
            if new_evidence:
                _console.print(f"  [dim]+ {len(new_evidence)} targeted evidence item(s)[/dim]")

            # Evaluate hypothesis against evidence
            eval_result = self._evaluate_hypothesis(candidate)
            candidate["confidence"] = eval_result["confidence"]
            candidate["reflection"] = eval_result["reflection"]
            
            # Run simulation before backpropagation
            sim_score = self._simulate_branch(candidate)
            candidate["simulated_value"] = sim_score
            _console.print(f"  [dim]simulated value: {sim_score:.2f}[/dim]")
            
            self._backpropagate(candidate["id"])

            # Decide next action
            action_result = self._reflect_action(candidate)
            action = action_result["action"]
            conf = candidate["confidence"]
            log.append(f"  → Action: {action} | confidence={conf:.2f} | {action_result['reason'][:60]}")

            if action == "CONFIRM" and conf >= config.LATS_CONFIDENCE_THRESHOLD:
                candidate["status"] = "confirmed"
                confirmed = candidate
                _console.print(f"  [green]✓ CONFIRM[/green]  confidence={conf:.2f}  {action_result['reason'][:70]}")
                log.append(f"✓ Confirmed hypothesis: {candidate['hypothesis']}")

            elif action == "PRUNE":
                candidate["status"] = "pruned"
                _console.print(f"  [red]✗ PRUNE[/red]  confidence={conf:.2f}  {action_result['reason'][:70]}")
                log.append(f"✗ Pruned: {candidate['hypothesis'][:60]}")

            elif action == "EXPAND" and candidate["depth"] < config.LATS_MAX_DEPTH:
                _console.print(f"  [yellow]~ EXPAND[/yellow]  confidence={conf:.2f}  generating children...")
                candidate["expansion_count"] += 1
                
                # Generate child hypotheses
                children = self._generate_hypotheses(
                    context=f"{incident_description}\nCurrent hypothesis: {candidate['hypothesis']}\nEvidence: {chr(10).join(candidate['evidence'][-3:])}",
                    evidence=candidate["evidence"],
                )
                child_ids = []
                for ch in children[:config.LATS_BRANCHING_FACTOR]:
                    child_node = self._make_node(
                        ch, depth=candidate["depth"] + 1,
                        parent_id=candidate["id"],
                        evidence=candidate["evidence"].copy(),
                    )
                    self.tree[child_node["id"]] = child_node
                    child_ids.append(child_node["id"])
                    _console.print(f"    [dim]child: {ch[:80]}[/dim]")
                candidate["children_ids"] = child_ids
                candidate["status"] = "expanded"
                log.append(f"  → Expanded into {len(child_ids)} children")
            else:
                candidate["status"] = "pruned"
                _console.print(f"  [red]✗ PRUNE[/red]  confidence={conf:.2f}  (max depth or unhandled action)")

        # If nothing confirmed, pick best remaining node
        if not confirmed:
            confirmed = self._best_node()
            if confirmed:
                confirmed["status"] = "confirmed"
                _console.print(f"\n[yellow]No definitive confirmation — using best candidate:[/yellow] {confirmed['hypothesis'][:70]}  [dim](confidence={confirmed['confidence']:.2f})[/dim]")
                log.append(f"No definitive confirmation — using best candidate: {confirmed['hypothesis'][:60]}")

        _console.print(f"\n[cyan]Synthesising diagnosis...[/cyan]")
        diagnosis = (
            self._synthesize_diagnosis(confirmed)
            if confirmed else "Unable to determine root cause"
        )
        _console.print(Panel(
            diagnosis,
            title="[bold green]Diagnosis[/bold green]",
            border_style="green",
        ))
        
        # Print tree visualization at the end
        if config.LATS_DEBUG:
            _console.print("\n[dim]" + self.visualize_tree() + "[/dim]")

        return {
            "hypothesis_tree": self.tree,
            "root_hypothesis_id": list(self.tree.keys())[0] if self.tree else "",
            "confirmed_hypothesis": confirmed,
            "diagnosis": diagnosis,
            "lats_iterations": iterations,
            "investigation_log": log,
        }

    # ------------------------------------------------------------------
    # Evidence gathering
    # ------------------------------------------------------------------

    @staticmethod
    def _filter_events(raw_output: str, resource: str) -> str:
        """Keep only event lines that mention the resource name (or its prefix).
        Falls back to the full output if nothing matches, so we never return empty."""
        if not resource or resource == "unknown-pod":
            return raw_output
        lines = [l for l in raw_output.splitlines() if resource in l]
        return "\n".join(lines) if lines else raw_output

    def _gather_initial_evidence(self, state: AgentState) -> list[str]:
        incident_type = state.get("incident_type", "")
        resource = state.get("affected_resource", "unknown-pod")
        ns = state.get("namespace", "default")
        evidence = []

        # If a manifest was supplied at run time, treat it as authoritative ground-truth
        # about the intended spec (image, resources, env, selectors, etc.).
        manifest = state.get("manifest_content", "")
        if manifest:
            evidence.append(f"[manifest_spec]\n{manifest}")

        if incident_type == "ServiceEndpointsMissing":
            svc_result = self.kubectl.get_service(resource, ns)
            if svc_result.success:
                evidence.append(f"[get_service]\n{svc_result.output}")
            r = self.kubectl.get_endpoints(resource, ns)
            if r.success:
                evidence.append(f"[get_endpoints]\n{r.output}")
            # Query with the broken selector to confirm zero matches.
            # Prefer explicit selector from alert payload; fall back to live service spec.
            broken_selector = state.get("alert_payload", {}).get("selector", {})
            if not broken_selector and svc_result.success and svc_result.raw:
                broken_selector = svc_result.raw.get("spec", {}).get("selector", {}) or {}
            if broken_selector and isinstance(broken_selector, dict):
                label_sel = ",".join(f"{k}={v}" for k, v in broken_selector.items())
                r = self.kubectl.get_pods(ns, label_selector=label_sel)
                if r.success:
                    pods_output = r.output.strip() or "(no pods match this selector)"
                    evidence.append(f"[pods_matching_broken_selector({label_sel})]\n{pods_output}")
            # All pods with labels to show the actual label values in use
            r = self.kubectl.get_pods(ns)
            if r.success:
                evidence.append(f"[all_pods_with_labels]\n{r.output}")
            r = self.kubectl.get_events(ns)
            if r.success:
                evidence.append(f"[events]\n{self._filter_events(r.output, resource)}")
            return evidence

        # Pod-centric evidence for all other incident types

        # Try direct pod lookup; if it fails, find pod by name prefix (handles deployment pods)
        def _resolve_pod_name(resource: str, ns: str) -> str:
            pods_result = self.kubectl.get_pods(ns)
            if pods_result.success and pods_result.raw:
                for pod in pods_result.raw:
                    if pod.metadata.name.startswith(resource):
                        return pod.metadata.name
            return resource

        result = self.kubectl.describe_pod(resource, ns)
        if not result.success:
            pod_name = _resolve_pod_name(resource, ns)
            result = self.kubectl.describe_pod(pod_name, ns)
        if result.success:
            evidence.append(f"[describe_pod]\n{result.output}")

        result = self.kubectl.get_pod_logs(resource, ns)
        if not result.success:
            pod_name = _resolve_pod_name(resource, ns)
            result = self.kubectl.get_pod_logs(pod_name, ns)
        if result.success:
            evidence.append(f"[pod_logs]\n{result.output}")

        result = self.kubectl.get_events(ns, field_selector=f"involvedObject.name={resource}")
        if result.success:
            evidence.append(f"[events]\n{result.output}")
        return evidence

    def _gather_targeted_evidence(
        self, node: HypothesisNode, state: AgentState
    ) -> list[str]:
        """Fetch evidence targeted at a specific hypothesis."""
        hyp = node["hypothesis"].lower()
        resource = state.get("affected_resource", "unknown-pod")
        ns = state.get("namespace", "default")
        new_evidence = []

        if "oom" in hyp or "memory" in hyp:
            r = self.kubectl.top_pods(ns)
            if r.success:
                new_evidence.append(f"[top_pods]\n{r.output}")

        if "node" in hyp or "pressure" in hyp or "schedul" in hyp:
            nodes = self.kubectl.list_nodes()
            node_name = nodes[0] if nodes else "node-1"
            r = self.kubectl.get_node_status(node_name)
            if r.success:
                new_evidence.append(f"[node_status]\n{r.output}")

        if "image" in hyp or "pull" in hyp or "registry" in hyp:
            r = self.kubectl.describe_pod(resource, ns)
            if r.success:
                new_evidence.append(f"[describe_pod_retry]\n{r.output}")

        if "selector" in hyp or "endpoint" in hyp or "label" in hyp or "service" in hyp:
            svc_result = self.kubectl.get_service(resource, ns)
            if svc_result.success:
                new_evidence.append(f"[get_service]\n{svc_result.output}")
            r = self.kubectl.get_endpoints(resource, ns)
            if r.success:
                new_evidence.append(f"[get_endpoints]\n{r.output}")
            # Prefer explicit selector from alert payload; fall back to live service spec
            selector = state.get("alert_payload", {}).get("selector", {})
            if not selector and svc_result.success and svc_result.raw:
                selector = svc_result.raw.get("spec", {}).get("selector", {}) or {}
            if selector and isinstance(selector, dict):
                label_sel = ",".join(f"{k}={v}" for k, v in selector.items())
                r = self.kubectl.get_pods(ns, label_selector=label_sel)
                if r.success:
                    new_evidence.append(f"[pods_by_selector({label_sel})]\n{r.output}")

        return new_evidence

    # ------------------------------------------------------------------
    # LLM calls
    # ------------------------------------------------------------------

    # Keywords that indicate the model returned meta-commentary rather than a diagnosis
    _META_KEYWORDS = frozenset(["your diagnosis", "should cite", "must cite", "format", "template", "structure", "example:", "wrong:", "right:"])

    def _synthesize_diagnosis(self, node: HypothesisNode) -> str:
        """Rewrite the confirmed hypothesis as a specific, evidence-backed diagnosis sentence."""
        import re
        evidence_text = "\n---\n".join(e[:600] for e in node["evidence"][-6:])
        prompt = (
            f"Confirmed hypothesis: {node['hypothesis']}\n\n"
            f"Supporting evidence:\n{evidence_text}"
        )
        try:
            response = self.llm.invoke([
                SystemMessage(content=_SYSTEM_DIAGNOSIS_SYNTHESIS),
                HumanMessage(content=prompt),
            ])
            text = (response.content or "").strip()
            # Extract from <diagnosis> block — immune to reasoning-model chain-of-thought
            m = re.search(r"<diagnosis>\s*(.+?)\s*</diagnosis>", text, re.IGNORECASE | re.DOTALL)
            if m:
                return m.group(1).strip()[:300]
            # Fallback: take the last 300 chars of the response. Sanity-check that it is
            # an actual diagnosis and not meta-commentary (the model echoing the prompt
            # instructions back). If it looks like meta-commentary, use the hypothesis.
            tail = text[-300:].strip() if text else ""
            tail_lower = tail.lower()
            if any(kw in tail_lower for kw in self._META_KEYWORDS):
                return node["hypothesis"]
            return tail if tail else node["hypothesis"]
        except Exception:
            return node["hypothesis"]

    def _generate_hypotheses(self, context: str, evidence: list[str]) -> list[str]:
        evidence_text = "\n---\n".join(e[:800] for e in evidence[:5])
        prompt = f"Incident:\n{context}\n\nEvidence:\n{evidence_text}"
        result: HypothesesList = self._structured_llm.with_structured_output(
            HypothesesList, method="json_mode"
        ).invoke([
            SystemMessage(content=_SYSTEM_HYPOTHESIS_GEN),
            HumanMessage(content=prompt),
        ])
        return result.hypotheses[:config.LATS_BRANCHING_FACTOR] or ["Unable to generate hypothesis"]

    def _evaluate_hypothesis(self, node: HypothesisNode) -> dict:
        evidence_text = "\n---\n".join(e[:800] for e in node["evidence"][-5:])
        prompt = f"Hypothesis: {node['hypothesis']}\n\nEvidence:\n{evidence_text}"
        result: EvidenceEval = self._structured_llm.with_structured_output(
            EvidenceEval, method="json_mode"
        ).invoke([
            SystemMessage(content=_SYSTEM_EVIDENCE_EVAL),
            HumanMessage(content=prompt),
        ])
        return result.model_dump()

    def _reflect_action(self, node: HypothesisNode) -> dict:
        # Deterministic fast-path: confidence already above threshold → always CONFIRM
        if node["confidence"] >= config.LATS_CONFIDENCE_THRESHOLD:
            return {
                "action": "CONFIRM",
                "reason": f"Confidence {node['confidence']:.2f} >= threshold {config.LATS_CONFIDENCE_THRESHOLD}",
            }

        prompt = (
            f"Hypothesis: {node['hypothesis']}\n"
            f"Confidence: {node['confidence']}\n"
            f"Reflection: {node['reflection']}\n"
            f"Depth: {node['depth']}/{config.LATS_MAX_DEPTH}\n"
            f"Threshold: {config.LATS_CONFIDENCE_THRESHOLD}"
        )
        result: ReflectionAction = self._structured_llm.with_structured_output(
            ReflectionAction, method="json_mode"
        ).invoke([
            SystemMessage(content=_SYSTEM_REFLECTION),
            HumanMessage(content=prompt),
        ])
        return result.model_dump()

    # ------------------------------------------------------------------
    # NEW: Simulation/Rollout phase
    # ------------------------------------------------------------------

    def _simulate_branch(self, node: HypothesisNode) -> float:
        """
        Perform a lightweight simulation/rollout to estimate the value of this branch
        without full expansion and evaluation.
        
        Uses a quick LLM call to estimate how promising this branch is for further
        investigation. Falls back to heuristic if LLM call fails.
        
        Returns estimated confidence value (0.0-1.0) if this path were explored deeper.
        """
        # Skip simulation if we already have high confidence
        if node["confidence"] >= 0.8:
            return node["confidence"]
        
        try:
            # Use a quick LLM call for simulation
            evidence_sample = "\n---\n".join(
                e[:300] for e in node["evidence"][-3:]
            )
            sim_prompt = (
                f"Hypothesis: {node['hypothesis']}\n\n"
                f"Current evidence:\n{evidence_sample}\n\n"
                f"Current confidence: {node['confidence']:.2f}\n"
                f"Depth in search tree: {node['depth']}\n\n"
                f"Quick estimate: If we investigated 2 more levels deeper, "
                f"how likely is it that this path would lead to the root cause?"
            )
            
            response = self.llm.invoke([
                SystemMessage(content=_SYSTEM_SIMULATION),
                HumanMessage(content=sim_prompt),
            ])
            
            # Parse the numeric response
            text = (response.content or "").strip()
            try:
                sim_value = float(text)
                # Clamp to valid range and blend with current confidence
                sim_value = max(0.0, min(1.0, sim_value))
                # Blend: 70% current confidence, 30% simulation estimate
                blended = 0.7 * node["confidence"] + 0.3 * sim_value
                return blended
            except ValueError:
                # If parsing fails, use heuristic
                pass
        except Exception:
            # If LLM call fails, use heuristic
            pass
        
        # Heuristic fallback based on evidence quality and depth
        evidence_quality = self._estimate_evidence_quality(node["evidence"])
        depth_penalty = 0.05 * node["depth"]
        
        # Boost confidence slightly for promising branches, penalize for deep ones
        heuristic_value = (
            node["confidence"] * 0.8 +  # Base: current confidence
            evidence_quality * 0.2 -    # Bonus for good evidence
            depth_penalty               # Penalty for depth
        )
        
        return max(0.0, min(1.0, heuristic_value))

    def _estimate_evidence_quality(self, evidence: list[str]) -> float:
        """
        Heuristic to estimate evidence quality based on length and keyword density.
        Returns a score between 0.0 and 1.0.
        """
        if not evidence:
            return 0.0
        
        quality_indicators = [
            "error", "fail", "crash", "oom", "killed", "evicted",
            "backoff", "timeout", "refused", "unavailable", "pending",
            "containercreating", "crashloopbackoff", "imagepullbackoff"
        ]
        
        total_length = sum(len(e) for e in evidence)
        avg_length = total_length / len(evidence)
        
        # Longer evidence is generally better (more data)
        length_score = min(1.0, avg_length / 500)
        
        # Check for quality indicators
        combined_text = " ".join(evidence).lower()
        indicator_count = sum(1 for ind in quality_indicators if ind in combined_text)
        indicator_score = min(1.0, indicator_count / 5)
        
        # Blend scores
        return 0.4 * length_score + 0.6 * indicator_score

    # ------------------------------------------------------------------
    # Tree helpers - IMPROVED with UCT, visit counts, weighted backprop
    # ------------------------------------------------------------------

    def _make_node(self, hypothesis: str, depth: int, parent_id: Optional[str], evidence: list[str]) -> HypothesisNode:
        return HypothesisNode(
            id=str(uuid.uuid4())[:8],
            hypothesis=hypothesis,
            evidence=evidence.copy(),
            confidence=0.0,
            depth=depth,
            parent_id=parent_id,
            children_ids=[],
            status="open",
            reflection="",
            visit_count=0,      # NEW: Track visits for UCT
            expansion_count=0,  # NEW: Track expansions
            simulated_value=0.0, # NEW: Store simulation result
        )

    def _backpropagate(self, node_id: str) -> None:
        """
        Walk from node_id up to the root, updating each ancestor's confidence
        using weighted average of children's scores. Incorporates both actual
        confidence and simulated values.
        
        NEW: Weighted by visit counts for more accurate ancestor confidence.
        """
        node = self.tree.get(node_id)
        while node and node.get("parent_id"):
            parent = self.tree.get(node["parent_id"])
            if parent is None:
                break
            
            # Get all children that have been evaluated
            children = [
                self.tree[cid] 
                for cid in parent.get("children_ids", [])
                if cid in self.tree
            ]
            
            if children:
                # Weighted average by visit counts (minimum 1 to avoid division by zero)
                total_weight = 0
                weighted_sum = 0
                
                for child in children:
                    # Use visits as weight (more visited = more reliable estimate)
                    visits = max(1, child.get("visit_count", 1))
                    
                    # Blend actual confidence with simulated value
                    # More visits → rely more on actual confidence
                    # Less visits → rely more on simulation
                    if child["visit_count"] > 0:
                        sim_weight = 1.0 / (1.0 + child["visit_count"])
                        blended_confidence = (
                            (1.0 - sim_weight) * child["confidence"] + 
                            sim_weight * child.get("simulated_value", child["confidence"])
                        )
                    else:
                        blended_confidence = child["confidence"]
                    
                    weighted_sum += blended_confidence * visits
                    total_weight += visits
                
                if total_weight > 0:
                    old = parent["confidence"]
                    parent["confidence"] = weighted_sum / total_weight
                    
                    # Also update parent visit count
                    parent["visit_count"] = parent.get("visit_count", 0) + 1
                    
                    if abs(parent["confidence"] - old) > 0.01:  # Only log significant changes
                        _console.print(
                            f"  [dim]↑ backprop: {parent['hypothesis'][:50]}…  "
                            f"{old:.3f} → {parent['confidence']:.3f}  "
                            f"(weighted by {total_weight} visits)[/dim]"
                        )
            
            node = parent

    def _select_candidate(self) -> Optional[HypothesisNode]:
        """
        Select the most promising open node using UCT (Upper Confidence bounds 
        applied to Trees) to balance exploration and exploitation.
        
        NEW: Full UCT implementation with exploration constant C.
        """
        open_nodes = [n for n in self.tree.values() if n["status"] == "open"]
        if not open_nodes:
            return None

        # UCT exploration constant - higher = more exploration
        C = 1.4  

        def _uct_score(n: HypothesisNode) -> float:
            # Get parent's visit count for UCT formula
            parent_visits = 1  # Default to avoid log(0)
            if n.get("parent_id") and n["parent_id"] in self.tree:
                parent = self.tree[n["parent_id"]]
                parent_visits = max(1, parent.get("visit_count", 1))
            
            # Node's own visit count
            node_visits = max(1, n.get("visit_count", 1))  # Minimum 1 to avoid division by zero
            
            # Exploitation term: blend actual confidence with simulated value
            if n["visit_count"] > 1:
                # More visits → trust actual evaluation more
                sim_weight = 0.5 / n["visit_count"]  # Simulation weight decreases with visits
                exploitation = (
                    (1.0 - sim_weight) * n["confidence"] + 
                    sim_weight * n.get("simulated_value", n["confidence"])
                )
            else:
                # For unvisited nodes, rely more on simulation
                exploitation = n.get("simulated_value", 0.5)
            
            # Exploration term: UCB1 formula
            # Nodes with fewer visits get higher exploration bonus
            exploration = C * math.sqrt(math.log(parent_visits + 1) / node_visits)
            
            # Depth penalty: prefer shallower nodes slightly
            depth_penalty = 0.05 * n["depth"]
            
            # UCT score = exploitation + exploration - depth penalty
            uct_score = exploitation + exploration - depth_penalty
            
            return uct_score

        # Debug logging for selection
        if config.LATS_DEBUG:
            _console.print("\n[dim]UCT Selection Debug:[/dim]")
            for node in sorted(open_nodes, key=_uct_score, reverse=True)[:5]:
                parent_visits = (
                    self.tree[node["parent_id"]].get("visit_count", 1) 
                    if node.get("parent_id") and node["parent_id"] in self.tree 
                    else 1
                )
                exploitation = node["confidence"]
                exploration = C * math.sqrt(
                    math.log(parent_visits + 1) / max(1, node.get("visit_count", 1))
                )
                _console.print(
                    f"  [dim]{node['id']}: UCT={_uct_score(node):.3f} "
                    f"(exploit={exploitation:.3f}, explore={exploration:.3f}, "
                    f"visits={node.get('visit_count', 0)}, depth={node['depth']}) "
                    f"{node['hypothesis'][:50]}...[/dim]"
                )

        return max(open_nodes, key=_uct_score)

    def _best_node(self) -> Optional[HypothesisNode]:
        """
        Find the best node considering both confidence and visit counts.
        More visited nodes with high confidence are preferred.
        """
        candidates = [n for n in self.tree.values() if n["status"] != "pruned"]
        if not candidates:
            return None
        
        def _combined_score(n: HypothesisNode) -> float:
            # Higher confidence and more visits = better
            visit_bonus = min(0.1, 0.02 * n.get("visit_count", 0))  # Cap the bonus
            return n["confidence"] + visit_bonus - 0.05 * n["depth"]
        
        return max(candidates, key=_combined_score)

    def visualize_tree(self) -> str:
        """
        Generate a text-based tree visualization showing the search tree
        with confidence scores, visit counts, and node statuses.
        
        NEW: Enhanced visualization with visit counts and simulation values.
        """
        lines = [
            "LATS Search Tree:",
            "=" * 60,
            f"Total nodes: {len(self.tree)} | Total visits: {self.total_visits}",
            "=" * 60,
        ]
        
        def _print_subtree(node_id: str, prefix: str = "", is_last: bool = True):
            node = self.tree[node_id]
            connector = "└── " if is_last else "├── "
            
            # Status icons
            status_icon = {
                "open": "○",
                "confirmed": "✓",
                "pruned": "✗",
                "expanded": "↳"
            }.get(node["status"], "?")
            
            # Build node info string
            info_parts = [
                f"{status_icon} {node['hypothesis'][:60]}",
                f"conf: {node['confidence']:.2f}",
                f"visits: {node.get('visit_count', 0)}",
            ]
            
            if node.get("simulated_value", 0) > 0:
                info_parts.append(f"sim: {node['simulated_value']:.2f}")
            
            if node["depth"] > 0:
                info_parts.append(f"depth: {node['depth']}")
            
            node_info = " | ".join(info_parts)
            
            lines.append(f"{prefix}{connector}{node_info}")
            
            # Print children
            if node.get("children_ids"):
                for i, child_id in enumerate(node["children_ids"]):
                    if child_id in self.tree:
                        new_prefix = prefix + ("    " if is_last else "│   ")
                        is_last_child = (i == len(node["children_ids"]) - 1)
                        _print_subtree(child_id, new_prefix, is_last_child)
        
        # Find and print root nodes
        roots = [n for n in self.tree.values() if n.get("parent_id") is None]
        for i, root in enumerate(roots):
            is_last_root = (i == len(roots) - 1)
            _print_subtree(root["id"], "", is_last_root)
        
        lines.append("=" * 60)
        return "\n".join(lines)

    @staticmethod
    def _build_incident_description(state: AgentState) -> str:
        payload = state.get("alert_payload", {})
        # Extract only the key fields from the payload to keep the prompt compact.
        # Alertmanager webhooks are deeply nested; stringify and cap to avoid token overflow.
        import json as _json
        try:
            payload_summary = _json.dumps(payload, separators=(",", ":"))[:400]
        except Exception:
            payload_summary = str(payload)[:400]
        return (
            f"Incident type: {state.get('incident_type', 'unknown')}\n"
            f"Affected resource: {state.get('affected_resource', 'unknown')}\n"
            f"Namespace: {state.get('namespace', 'default')}\n"
            f"Severity: {state.get('severity', 'unknown')}\n"
            f"Alert: {payload_summary}\n"
        )