# k8s-triage — End-to-End Flow

This document walks through a complete incident from raw alert to learned runbook, using **inc-001 (OOMKilled)** as the worked example. Every node, decision, and state transition is covered.

---

## The Example Alert

```
Alert:     KubePodCrashLooping
Pod:       oom-test  (container: oom-eater)
Namespace: default
Severity:  critical
Reason:    OOMKilled  (exit code 137)
runbook_url: https://runbooks.prometheus-operator.dev/runbooks/kubernetes/kubepodcrashlooping"
```

Source file: `alerts/OOMKilled_alertmanager.json`

---

## High-Level Pipeline

```
Alert JSON
    │
    ▼
┌─────────┐    ┌──────────────┐    ┌────────┐
│ Triage  │───▶│ RunbookFetch │───▶│ CoALA  │◀──────────────────────────┐
└─────────┘    └──────────────┘    └────┬───┘                           │
                                        │                                │
              ┌─────────────────────────┼──────────────────┐            │
              │             │           │          │        │            │
              ▼             ▼           ▼          ▼        ▼            │
       ┌────────────┐ ┌──────────┐ ┌──────┐ ┌────────┐ ┌───────┐       │
       │ Investigate│ │Remediate │ │ HITL │ │Execute │ │ Learn │       │
       │   (LATS)   │ │          │ │      │ │        │ │       │       │
       └─────┬──────┘ └────┬─────┘ └──┬───┘ └───┬────┘ └───┬───┘       │
             │             │          │          │          │            │
             └─────────────┴──────────┴──────────┴──────────┘           │
                                        │                                │
                                        ▼                                │
                                   (all nodes route back to CoALA) ──────┘
                                        │
                                    learned=True
                                        │
                                        ▼
                                      END
```

Every agent node writes back to a shared `AgentState` and returns to the CoALA decision node. CoALA uses an LLM planner to reason about the full working-memory state and quality signals before selecting the next action. Deterministic validation rules guard against invalid transitions.

---

## Step 1 — Triage

**Node:** `triage_node` (`agents/triage_agent.py`)  
**Model:** `llama-3.3-70b-versatile` (structured JSON via `get_structured_llm()`)

### What happens

1. The raw alert JSON is passed in as `state["alert_payload"]`.
2. The LLM classifies it using the `_SYSTEM_TRIAGE` prompt. A deterministic override table (`_ALERTNAME_OVERRIDE`) takes priority for unambiguous alertname→type mappings (e.g. `KubePersistentVolumeErrors` → always `PVC_MountFailure` regardless of what the LLM says).
3. For `KubePodCrashLooping` with `reason=OOMKilled`, the LLM correctly maps to `incident_type=OOMKilled`.
4. SemanticMemory is queried for cluster-level context (node pressure, quota history, recent changes).
5. EpisodicMemory is queried for similar past OOMKilled incidents and their outcomes.

### State after triage

```
incident_type:          "OOMKilled"
affected_resource:      "oom-test"
namespace:              "default"
severity:               "critical"
semantic_context:       [...]    # cluster-level facts
similar_past_incidents: [...]    # past OOMKilled records from SQLite
```

---

## Step 2 — Runbook Fetch

**Node:** `runbook_fetch_node` (`agents/runbook_fetch_agent.py`)

### What happens

The alert annotation includes:
```
runbook_url: https://runbooks.prometheus-operator.dev/runbooks/kubernetes/kubepodcrashlooping
```

1. The node extracts this URL from the alert payload.
2. It computes `MD5(url)[:12]` as a stable `runbook_id`.
3. If `ProceduralMemory.has_runbook(runbook_id)` is False, it fetches the URL over HTTP.
4. The fetched markdown is ingested into ChromaDB via `procedural.ingest_text()`, split by section (Meaning, Diagnosis, Mitigation, etc.) for fine-grained retrieval.
5. The URL is stored in `state["runbook_url"]`.

This step is idempotent: re-running the same alert skips the fetch.

---

## Step 3 — CoALA Decision (first pass)

**Node:** `coala_decision_node` / `decide_next_action` (`agents/coala_decision.py`)  
**Model:** `llama-3.3-70b-versatile` (structured JSON via `get_structured_llm()`)

### How the planner works

The LLM planner receives a summary of the current working-memory state and quality
signals, then returns `{"action": "<action>", "reasoning": "<one sentence>"}`.

```
State summary shown to the planner:
  Incident type    : OOMKilled (triage confidence: 80%)
  Resource         : oom-test / default
  Diagnosis        : not yet determined
  LATS iterations  : 0  |  diagnosis confidence: 0.00
  Best runbook     : not yet retrieved — remediate node has not run
  Remediation plan : not yet generated
  HITL required    : False  |  approved: None
  Outcome          : not yet executed
  Learned          : False
  Reconsiderations : 0/2
```

A `_validate_action` guard runs after the LLM responds. If the chosen action is
invalid for the current state, it is overridden by `_fallback_action` (deterministic
rules) with a warning logged. This prevents the LLM from looping.

### Validation rules (enforced regardless of LLM choice)

| Blocked action | Condition | Reason |
|---|---|---|
| `investigate` | `diagnosis` already set | Use `remediate` or `re_investigate` |
| `remediate` | `remediation_plan` already set | Use `execute` or `hitl` |
| `re_investigate` / `re_triage` | `outcome` already set | Use `learn` |
| `re_investigate` / `re_triage` | plan not yet set and diagnosis exists | Wait for `remediate` first |
| `re_investigate` | diagnosis confidence ≥ 0.75 **or** runbook similarity ≥ 0.4 | Quality is sufficient |
| `re_investigate` / `re_triage` | `reconsideration_count` ≥ `COALA_MAX_RECONSIDERATIONS` | Cap reached |
| `execute` | `outcome` already set | Use `learn` |
| `learn` | no `outcome` yet | Execute first |
| `learn` | `learned` already True | Use `end` |
| `end` | `learned` is False | Learn first |

### Full action space

```
investigate     — run LATS (no diagnosis yet)
re_investigate  — re-run LATS (weak diagnosis AND poor runbook match)
re_triage       — re-classify (diagnosis names a different failure mode)
remediate       — retrieve runbooks + generate plan
hitl            — await operator approval
execute         — run kubectl actions
learn           — synthesise + store new runbook
end             — terminate
```

First call: `state["diagnosis"]` is empty → planner chooses **investigate**.

---

## Step 4 — Investigator / LATS

**Node:** `investigator_node` (`agents/investigator_agent.py`)  
**Engine:** `LATSEngine` (`agents/lats.py`)  
**Models:**
- `qwen3-32b` via `get_llm()` —  diagnosis synthesis (free-text reasoning)
- `llama-3.3-70b-versatile` via `get_structured_llm()` — evidence evaluation, hypothesis generation, reflection (structured JSON)

Configuration:
```
LATS_MAX_ITERATIONS    = 12
LATS_MAX_DEPTH         = 4
LATS_BRANCHING_FACTOR  = 3
LATS_CONFIDENCE_THRESHOLD = 0.75
```

### 4a — Initial evidence gathering

Before any hypothesis is evaluated, the engine gathers evidence for the affected pod.
Events are filtered at the API level using `--field-selector='involvedObject.name=<resource>'`
so only the affected pod's events are fetched, not the entire namespace history.

```
kubectl describe pod oom-test -n default
kubectl logs oom-test -c oom-eater -n default
kubectl get events -n default --field-selector='involvedObject.name=oom-test'
```

Sample describe output:
```
Containers:
  oom-eater:
    Limits:   memory: 64Mi
    Last State: Terminated
      Reason:   OOMKilled
      Exit Code: 137
Conditions:
  Ready: False
Events:
  Killing  Stopping container oom-eater
```

Sample log output (previous run):
```
Allocating 100MB...
Allocated 50MB
Allocated 100MB
Killed
```

### 4b — Hypothesis generation

The reasoning model generates three root hypotheses from the incident description + initial evidence:

```
H1: Container oom-eater exceeds its 64Mi memory limit — allocates >64Mi and is killed by the OOM killer (exit code 137)
H2: Node-level memory pressure is causing pod eviction unrelated to the container limit
H3: A memory leak in the application progressively consumes all available memory
```

All three nodes are created in `self.tree` with `confidence=0.0`, `status="open"`.

### 4c — Phase 1: Evaluate all root hypotheses

```
Phase 1 loop (iterations 1–3, one per root):

iter 1 — H1 evaluation
  targeted evidence: kubectl get pod oom-test -o json → memory.limits, last_state, exit_code
  eval: confidence=0.91 | "OOMKilled exit code 137 confirmed, 64Mi limit too low for workload"
  action: CONFIRM (stored, not committed yet)
  backprop: H1 has no parent — no-op

iter 2 — H2 evaluation
  targeted evidence: kubectl describe node <node> → memory pressure conditions
  eval: confidence=0.22 | "Node shows no MemoryPressure taint, ample free memory"
  action: PRUNE → H2.status = "pruned"
  backprop: H2 has no parent — no-op

iter 3 — H3 evaluation
  targeted evidence: kubectl logs oom-test --previous → application memory pattern
  eval: confidence=0.35 | "Single spike allocation, not a slow leak pattern"
  action: PRUNE → H3.status = "pruned"
  backprop: H3 has no parent — no-op

After Phase 1:
  evaluated_roots = [H1]  # H2, H3 pruned
  best_root = H1  (confidence 0.91 ≥ 0.75)
  H1.status = "confirmed"
```

Backprop is a no-op for root nodes (depth=0, no parent). Its effect is felt in Phase 2 when children are evaluated and propagate values up to their parents.

### 4d — Phase 2: skipped

Because a root was confirmed in Phase 1, Phase 2 (depth expansion) is not entered.

Phase 2 runs only when no root reaches the confidence threshold — it expands the best open node into child hypotheses using branching_factor=3 and searches deeper.

### 4d′ — Phase 2 with backpropagation (illustrative)

To show how backprop works, here is what Phase 2 would look like if no root had confirmed:

```
Assume Phase 1 ended with H1(conf=0.55), H2(conf=0.22, pruned), H3(conf=0.35, pruned).
H1 is below threshold (0.75) but not pruned → enter Phase 2.

iter 4 — select H1 (only open root)
  action: EXPAND → children C1, C2, C3 created (depth=1, parent=H1)
  H1.status = "expanded"

iter 5 — select candidate
  Candidate score formula: node.confidence + 0.5 × parent.confidence − 0.1 × depth
  open nodes: C1(conf=0.0, score=0.0+0.5×0.55−0.1=0.175)
              C2(conf=0.0, score=0.175)
              C3(conf=0.0, score=0.175)
  → C1 selected (first among ties)

  eval C1: confidence=0.88
  backprop: C1 → H1
    H1.children scores = [0.88, 0.0, 0.0]
    H1.confidence = max([0.88, 0.0, 0.0]) = 0.88   ← updated via max-propagation
  action: CONFIRM → C1.status = "confirmed" ✓

  Now if C2 and C3 were still open and H1 had a parent (grandparent G):
    G.confidence = max(H1.confidence=0.88, ...) = 0.88
    → grandparent correctly reflects best result in its subtree
```

After backpropagation, sibling C2 scores `0.0 + 0.5×0.88 − 0.1 = 0.34` while a node in
a different subtree with parent conf=0.22 scores `0.0 + 0.5×0.22 − 0.1 = 0.01` — backprop
steers the search toward the most promising branch without needing visit counts.

### 4e — Diagnosis synthesis

The confirmed hypothesis and its evidence are passed to the reasoning model:

```
Prompt: Given H1 + evidence, write a precise one-sentence diagnosis.
        Quote exact numerical values. Cite exact resource names.

Output: "Container oom-eater in pod oom-test exceeded its 64Mi memory limit,
         allocating over 100MB and being terminated by the OOM killer with exit code 137."
```

The `<diagnosis>` XML tag is parsed out as `state["diagnosis"]`.

### LATS tree (final state)

All roots are depth=0 so backpropagation is a no-op here. Backprop only updates
nodes when children exist (Phase 2). The arrow shows the direction of propagation.

```
                   ┌──────────────────────────────────┐
                   │ H1: Container exceeds 64Mi limit  │  confidence=0.91
                   │     status=confirmed ✓             │  ← best root selected
                   └──────────────────────────────────┘
                   ┌──────────────────────────────────┐
                   │ H2: Node memory pressure          │  confidence=0.22
                   │     status=pruned ✗               │
                   └──────────────────────────────────┘
                   ┌──────────────────────────────────┐
                   │ H3: Application memory leak       │  confidence=0.35
                   │     status=pruned ✗               │
                   └──────────────────────────────────┘

Backprop in a deeper tree (Phase 2 example):

    H1 (expanded, conf=0.88) ◀─────────────────────────────┐
     │                                                      │ backprop
     ├── C1 (confirmed ✓, conf=0.88) ─── evaluated first ──┘
     ├── C2 (open,      conf=0.0 )   ─── score boosted by parent conf=0.88
     └── C3 (open,      conf=0.0 )   ─── score boosted by parent conf=0.88
```

### State after investigation

```
diagnosis:          "Container oom-eater in pod oom-test exceeded its 64Mi memory limit..."
lats_iterations:    3
confirmed_hypothesis: H1 node dict
hypothesis_tree:    {H1: confirmed, H2: pruned, H3: pruned}
investigation_log:  ["Initial evidence gathered: 2 sources",
                     "[iter 1] Evaluating root: Container oom-eater exceeds...",
                     "  → confidence=0.91 | OOMKilled exit code 137 confirmed...",
                     "✓ Best root confirmed after full evaluation: Container oom-eater..."]
```

---

## Step 5 — CoALA (second pass)

`state["diagnosis"]` is now set — `investigate` is blocked by validation.  
`state["remediation_plan"]` is empty — `execute` is not yet available.  
Planner chooses **remediate**.

> **Reconsideration path (not taken here):** If diagnosis confidence were low AND runbook
> similarity were poor after remediation, the planner could choose `re_investigate` to
> run LATS again with fresh hypotheses. This is capped at `COALA_MAX_RECONSIDERATIONS=2`.

---

## Step 6 — Remediation

**Node:** `remediation_node` (`agents/remediation_agent.py`)  
**Model:** `llama-3.3-70b-versatile` (structured JSON via `get_structured_llm()`)

### What happens

1. **Runbook retrieval:** ProceduralMemory is queried with `"OOMKilled Container oom-eater exceeded 64Mi oom-test"`.
   - Embeddings are computed by `all-MiniLM-L6-v2` (local, no API key).
   - Top-3 sections are fetched from ChromaDB, de-duplicated by `runbook_id`.
   - Re-ranked by `combined_score = 0.7 × similarity + 0.3 × historical_success_rate`.
   - The fetched runbook from Step 2 will likely score highest.

2. **Pod ownership check:** `_standalone_note()` queries the live API (or mock) for owner references.
   - If `oom-test` has no owning Deployment, a note is injected: "do NOT use delete_pod for OOMKilled — recreating from the same spec will OOMKill again."

3. **Plan generation:** The LLM is given the diagnosis + runbooks + standalone note and returns:

```json
{
  "selected_runbook": "KubePodCrashLooping",
  "steps": [
    {"description": "Increase memory limit for oom-eater container beyond 100MB (current limit: 64Mi is too low)",
     "action": "observe_only"},
    {"description": "Delete and recreate oom-test pod with updated memory limits",
     "action": "observe_only"}
  ],
  "confidence": 0.92,
  "rationale": "Standalone pod — cannot patch limits in-place; operator must recreate with updated spec."
}
```

4. `requires_hitl`: Set to `True` if any action is in `HITL_REQUIRED_ACTIONS` (which includes `drain_node`, `cordon_node`, `restart_deployment`, `delete_pod`, `scale_deployment`, `patch_service_selector`). Since both steps are `observe_only`, `requires_hitl=False` for this incident.

### State after remediation

```
matched_runbooks:       [{title: "KubePodCrashLooping", similarity: 0.89, ...}, ...]
selected_runbook_title: "KubePodCrashLooping"
remediation_plan:       ["Increase memory limit...", "Delete and recreate..."]
remediation_actions:    ["observe_only", "observe_only"]
requires_hitl:          False
hitl_approved:          None
```

---

## Step 7 — CoALA (third pass)

`state["remediation_plan"]` is set — `remediate` is now blocked by validation.  
`requires_hitl=False` → `hitl` not needed.  
`state["outcome"]` is empty → planner chooses **execute**.

*(If `requires_hitl` were True the route would be **hitl** first. The HITL node presents the plan in a Rich table, splits steps into manual/automated, and blocks for operator input. `HITL_AUTO_APPROVE=true` approves automatically in evaluation runs.)*

---

## Step 8 — Execute

**Node:** `execution_node` (`agents/remediation_agent.py`)

### What happens

1. `requires_hitl=False` (or `hitl_approved=True`) → proceed with execution.
2. For each `(step, action)` pair:
   - `observe_only` → logged as `{"action": "observe", "step": "...", "success": True}`, no kubectl call.
   - Automated actions (`delete_pod`, `restart_deployment`, etc.) → kubectl called.
3. `outcome = "resolved"` if all non-skipped actions succeed.
4. **EpisodicMemory:** An `IncidentRecord` is written to SQLite:
   ```
   incident_id:      "a1b2c3d4"
   incident_type:    "OOMKilled"
   root_cause:       "Container oom-eater exceeded its 64Mi memory limit..."
   runbook_used:     "KubePodCrashLooping"
   outcome:          "resolved"
   reasoning_steps:  3
   ```
5. `ProceduralMemory.update_success_rates()` is called — future retrievals factor in that this runbook succeeded.
6. **SemanticMemory:** A pattern entry is stored:
   ```
   category: "pattern"
   summary:  "OOMKilled resolved via KubePodCrashLooping"
   detail:   "Resource: oom-test\nDiagnosis: ...\nPlan: ..."
   key:      "pattern:OOMKilled"
   ```

### State after execution

```
execution_results: [{"action": "observe", "step": "Increase memory limit...", "success": True},
                    {"action": "observe", "step": "Delete and recreate...",    "success": True}]
outcome:           "resolved"
incident_id:       "a1b2c3d4"
```

---

## Step 9 — CoALA (fourth pass)

`state["outcome"] = "resolved"` — `execute` is now blocked; `re_investigate`/`re_triage` are also blocked.  
`state["learned"] = False` → planner chooses **learn**.

---

## Step 10 — Learn

**Node:** `learn_node` (`agents/learn_agent.py`)  
**Model:** `qwen3-32b` (free-text reasoning, no JSON mode)

### What happens

1. Only fires if `outcome == "resolved"` and `diagnosis != "Unable to determine root cause"`.
2. The reasoning model synthesises a new runbook from the incident:

```markdown
---
title: OOMKilled — Container Memory Limit Too Low
weight: 20
---

# OOMKilled — Container Memory Limit Too Low

## Meaning
A container was terminated by the OOM killer because its memory usage exceeded
the configured limit (exit code 137).

## Diagnosis
- `kubectl describe pod <name>` shows Last State Terminated with reason OOMKilled
- Container Limits show a memory ceiling lower than actual workload requirements
- Application logs (previous run) show memory allocation growing to or past the limit

## Mitigation
- For Deployment-managed pods: patch the Deployment's memory limit upward, then
  `kubectl rollout restart deployment/<name>`
- For standalone pods: delete the pod and recreate with an increased `resources.limits.memory`
- Monitor with `kubectl top pod` after restart to confirm stable consumption
```

3. Stored in ChromaDB via `procedural.ingest_text(title="Learned: OOMKilled — ...", stable_key="OOMKilled")`.
   - `stable_key=incident_type` means re-running the same incident type **overwrites** the entry rather than creating a duplicate.
4. Rich console output shows a green panel with the synthesised runbook.

### State after learn

```
learned: True
```

---

## Step 11 — CoALA (fifth pass) → END

`state["learned"] = True` → route to **end**. The graph terminates.

---

## Full State Progression

| Field | After Triage | After LATS | After Remediation | After Execute | After Learn |
|---|---|---|---|---|---|
| `incident_type` | OOMKilled | ← | ← | ← | ← |
| `affected_resource` | oom-test | ← | ← | ← | ← |
| `triage_confidence` | 0.80 | ← | ← | ← | ← |
| `diagnosis` | — | set ✓ | ← | ← | ← |
| `lats_iterations` | — | 3 | ← | ← | ← |
| `matched_runbooks` | — | — | set ✓ | ← | ← |
| `remediation_plan` | — | — | set ✓ | ← | ← |
| `requires_hitl` | — | — | False | ← | ← |
| `hitl_approved` | — | — | None | ← | ← |
| `outcome` | — | — | — | resolved ✓ | ← |
| `learned` | — | — | — | — | True ✓ |
| `planner_action` | — | investigate | remediate | execute | learn |
| `planner_reasoning` | — | "no diagnosis yet" | "diagnosis confirmed" | "plan ready" | "outcome set" |
| `reconsideration_count` | 0 | ← | ← | ← | ← |

`triage_confidence` is 0.95 for deterministic alertname overrides and 0.80 for LLM
classifications. It is shown in the CoALA state summary so the planner can factor in
how trustworthy the original classification is when deciding whether to `re_triage`.

---

## Two-Model Architecture

```
┌─────────────────────────────────────────────────────────────┐
│                   LLM call classification                   │
├──────────────────────────────┬──────────────────────────────┤
│  get_llm()                   │  get_structured_llm()        │
│  qwen3-32b                   │  llama-3.3-70b-versatile     │
│  (reasoning model)           │  (non-reasoning, fast)       │
├──────────────────────────────┼──────────────────────────────┤
│  Triage classification       │                              │
│  Hypothesis generation       │                              │
│  Diagnosis synthesis         │  Evidence evaluation (JSON)  │
│  Runbook synthesis (learn)   │  Reflection action (JSON)    │
│                              │  Remediation planning (JSON) │
└──────────────────────────────┴──────────────────────────────┘
```

`qwen3-32b` generates long chain-of-thought before responding. Groq fails with `json_validate_failed` when a reasoning model is used in `json_mode`. All structured JSON calls use `llama-3.3-70b-versatile` to avoid this.

---

## Memory Architecture

```
┌──────────────────────────────────────────────────────────┐
│  Three memory stores — all read/written during one run   │
├─────────────────┬──────────────────┬─────────────────────┤
│  Episodic       │  Semantic        │  Procedural         │
│  (SQLite)       │  (ChromaDB)      │  (ChromaDB)         │
├─────────────────┼──────────────────┼─────────────────────┤
│  Past incident  │  Cluster-level   │  Runbook sections   │
│  records:       │  facts:          │  (static + learned) │
│  alert→outcome  │  node pressure,  │                     │
│  runbook used   │  quota history,  │  Retrieved by:      │
│  reasoning_steps│  resolved pats   │  cosine similarity  │
│                 │                  │  + success rate     │
├─────────────────┼──────────────────┼─────────────────────┤
│  Read by:       │  Read by:        │  Read by:           │
│  Triage         │  Triage          │  Remediation        │
│  Write by:      │  Write by:       │  Write by:          │
│  Execute        │  Execute         │  RunbookFetch       │
│                 │                  │  Learn              │
└─────────────────┴──────────────────┴─────────────────────┘
```

---

## Ablation Modes

The evaluation harness runs the pipeline in three isolation levels:

| Mode | LATS | Episodic | Semantic | Runbooks |
|---|---|---|---|---|
| `full` | ✓ | persistent SQLite | persistent ChromaDB | static + learned |
| `lats_only` | ✓ | empty (`:memory:`) | empty (ephemeral) | none (ephemeral ChromaDB) |
| `baseline` | ✗ (stub diagnosis) | empty (`:memory:`) | empty (ephemeral) | none (ephemeral ChromaDB) |

MRR is always 0 for `lats_only` and `baseline` because no runbooks are loaded — this is correct and expected, demonstrating that the full learning loop is required for runbook retrieval to work.

In `baseline` mode, `investigator_node` is replaced by `_noop_investigate`, which simply sets `diagnosis = "{incident_type} on {affected_resource}"` with 0 LATS iterations.

---

## CoALA Decision Logic (complete)

### LLM Planner

The decision node calls the structured LLM on every iteration with a summary of the
working-memory state. The planner returns one action from the full action space and a
one-sentence reasoning string, which is displayed in the console.

### Deterministic Fallback (`_fallback_action`)

If the LLM's choice is blocked by `_validate_action`, `_fallback_action` selects the
correct action based on state fields alone:

```python
def _fallback_action(state: AgentState) -> str:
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
```

The fallback is pure state-machine logic — no LLM call. It is only invoked when the
LLM makes an invalid choice; in the normal path the LLM selects the correct action.

### Reconsideration State Transitions

`re_investigate` and `re_triage` trigger state-clearing before the graph re-routes:

| Action | State cleared | Fields preserved |
|---|---|---|
| `re_investigate` | diagnosis, plan, runbooks, HITL, outcome, learned | incident_type, triage, reconsideration_count+1 |
| `re_triage` | everything above + incident_type, triage fields | alert_payload, reconsideration_count+1 |

After clearing, the graph routes `re_investigate → investigate node` and
`re_triage → triage node`, so the full pipeline re-runs from the cleared point.
The `reconsideration_count` increments each time and is capped at
`COALA_MAX_RECONSIDERATIONS` (default 2), after which both actions are permanently blocked.
