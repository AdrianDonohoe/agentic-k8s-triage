# k8s-triage: Kubernetes Incident Triage Agent

A multi-agent AI system for Kubernetes incident diagnosis and remediation.
Built with LangGraph, LATS reasoning, three-tier persistent memory, a
CoALA (Cognitive Architecture for Language Agents) decision loop, and a
per-incident JSON reasoning trace.

**Module**: Advanced Agentic AI Systems  
**Domain**: Kubernetes / Site Reliability Engineering

---

## Architecture

k8s-triage implements the CoALA framework: a central decision node uses an
LLM planner to select the next action from a defined action space on every
iteration, replacing a fixed pipeline with a dynamic loop that can reason about
quality signals and reconsider previous decisions when the diagnosis or runbook
match is insufficient. Deterministic validation rules enforce forward progress
and prevent the planner from looping.

```
Alert Payload
     │
     ▼
┌─────────────┐    SemanticMemory + EpisodicMemory
│ Triage Agent│◄──────────────────────────────────
│             │  classify incident, enrich context
└──────┬──────┘
       │
       ▼
┌──────────────────────────────────────────────────────┐
│           Runbook Fetch Agent                        │
│  Checks alert payload for runbook_url.               │
│  If present and not already ingested, fetches the    │
│  URL and writes it into ProceduralMemory.            │
│  Idempotent — same URL is never fetched twice.       │
└──────┬───────────────────────────────────────────────┘
       │
       ▼
┌──────────────────────────────────────────────────────┐
│              CoALA Decision Node                     │
│  Reads working memory (AgentState) and selects       │
│  next action from the agent action space:            │
│                                                      │
│  no diagnosis?        → Investigator Agent           │
│  no plan?             → Remediation Agent            │
│  requires_hitl?       → HITL Node                    │
│  no outcome?          → Execute Node                 │
│  not learned?         → Learn Node                   │
│  learned?             → END                          │
└────┬─────┬─────┬──────┬──────┬───────────────────────┘
     │     │     │      │      │
     ▼     │     │      │      │
┌──────────────────┐    │      │      │
│ Investigator     │    │      │      │   Internal actions
│ Agent (LATS)     │    │      │      │   ├── generate hypotheses
│                  │    │      │      │   ├── gather kubectl evidence
└────────┬─────────┘    │      │      │   ├── score & reflect
         │ ◄────────────┘      │      │   └── confirm or backtrack
         │              │      │      │
         │        ┌─────────────────┐ │
         │        │ Remediation     │ │   Internal retrieval
         │        │ Agent           │ │   ├── ProceduralMemory (runbooks)
         │        │                 │ │   └── EpisodicMemory (success rates)
         │        └────────┬────────┘ │
         │                 │ ◄────────┘
         │                 │      │
         │                 │  ┌───────┐
         │                 │  │ HITL  │   Human approval checkpoint
         │                 │  │ Node  │   ├── Manual steps shown separately
         │                 │  └───┬───┘   └── Automated steps listed for review
         │                 │      │
         │          ┌──────────────────┐
         │          │  Execute Node    │   External actions (kubectl)
         │          │                  │   → EpisodicMemory (record outcome)
         │          │                  │   → SemanticMemory (cluster knowledge)
         │          │                  │   → ProceduralMemory (refresh success rates)
         │          └────────┬─────────┘
         │                   │
         │          ┌──────────────────┐
         │          │  Learn Node      │   CoALA learning
         └─────────►│                  │   → LLM synthesises new runbook
                    │                  │   → ProceduralMemory (write-back)
                    └────────┬─────────┘
                             │
                            END
```

All agent nodes route back to the CoALA Decision Node after completing,
forming a cycle. The decision node exits to END only when `learned=True`.

### CoALA Action Space

| Category | Action | Node | When used |
|---|---|---|---|
| Pre-loop | fetch_runbook | Runbook Fetch | Fetch + ingest runbook URL from alert |
| Internal — reasoning | investigate | Investigator | LATS root-cause search (no diagnosis yet) |
| Internal — reconsideration | re_investigate | Investigator | Re-run LATS when diagnosis confidence and runbook similarity are both poor |
| Internal — reconsideration | re_triage | Triage | Re-classify when diagnosis names a different failure mode than triage |
| Internal — retrieval | remediate | Remediation | Runbook retrieval + plan (no plan yet) |
| Human-in-loop | hitl | HITL | Operator approval for high blast-radius actions |
| External | execute | Execute | kubectl commands |
| Learning | learn | Learn | Synthesise + store runbook |
| Terminal | end | — | Terminate (learned=True) |

Reconsideration is capped by `COALA_MAX_RECONSIDERATIONS` (default: 2) and guarded by
deterministic validation rules that prevent backwards movement once each phase is complete:
`investigate` is blocked when a diagnosis exists; `remediate` is blocked when a plan exists;
`re_triage`/`re_investigate` are blocked after execution completes; and so on.

### Memory Architecture

| Store | CoALA Type | Backend | Role |
|---|---|---|---|
| ProceduralMemory | Procedural | ChromaDB | Runbook retrieval (static files + fetched URLs + learned entries) |
| EpisodicMemory | Episodic | SQLite | Past incident records; success-rate re-ranking |
| SemanticMemory | Semantic | ChromaDB | Cluster knowledge (recurring misconfigs, patterns) |
| AgentState | Working | In-context | Current incident data flowing through the graph |

Memory is read at the start of each incident (Triage enrichment) and written
at the end (Execute + Learn nodes), closing the experience loop across sessions.
Success-rate re-ranking is also refreshed within a session after each execution.

### Reasoning Pattern: LATS

The Investigator Agent uses Language Agent Tree Search:
1. Generate branching root-cause hypotheses
2. Gather targeted kubectl evidence per hypothesis (events filtered to the affected pod via `--field-selector`)
3. Score confidence; if confidence ≥ threshold, confirm deterministically
4. Prune contradicted branches; expand promising ones
5. **Backpropagate** — after each evaluation, propagate the child's confidence up to its parent via max-propagation, so `_select_candidate` steers the search toward the most promising subtree
6. Backtrack and retry if a branch is exhausted
7. Confirm hypothesis when confidence ≥ threshold
8. Synthesise a final diagnosis sentence citing exact resource names, exit codes, and numerical values from the gathered evidence

### Runbook Fetch Agent

Before entering the CoALA decision loop, the Runbook Fetch Agent checks the
alert payload for a `runbook_url` field. This is supported in both the simple
alert format and the Alertmanager webhook format:

```json
// Simple format
{ "pod_name": "my-pod", "reason": "OOMKilled", "runbook_url": "https://..." }

// Alertmanager webhook format
{
  "commonAnnotations": { "runbook_url": "https://..." },
  "alerts": [{ "annotations": { "runbook_url": "https://..." } }]
}
```

If a URL is found and has not been ingested before, the agent fetches the page,
strips HTML tags if necessary, and ingests it into ProceduralMemory using the
URL as a stable key. The same URL is never fetched or stored twice — re-running
the same alert is fully idempotent. The fetched runbook is then available to the
Remediation Agent alongside static and learned runbooks.

### Manifest-Assisted Investigation

Pass a Kubernetes manifest for the affected resource via `--manifest` to give the
Investigator Agent authoritative ground-truth about the intended spec before it
begins gathering kubectl evidence:

```bash
python main.py run \
  --alert-file alerts/my_alert.json \
  --manifest manifests/test-01-oom-killed.yaml
```

The manifest is injected as the first evidence item (`[manifest_spec]`) in the LATS
evidence list. This means the LLM sees the declared memory limits, image tag, env var
references, volume mounts, and selectors *before* generating hypotheses — giving it a
more accurate starting point and reducing the number of iterations needed to confirm
a root cause.

The `manifests/` directory contains ready-made test manifests for all 10 built-in
scenarios (one file per test):

```
manifests/
├── test-01-oom-killed.yaml
├── test-02-crashloop.yaml
├── test-03-pending-unschedulable.yaml
├── test-04-bad-image-rollout.yaml
├── test-05-service-no-endpoints.yaml
├── test-06-missing-configmap-key.yaml
├── test-07-taint-no-toleration.yaml
├── test-08-daemonset-affinity.yaml
├── test-09-anti-affinity-mismatch.yaml
└── test-10-pvc-no-provisioner.yaml
```

Apply a test scenario and run the agent against it in one step:

```bash
kubectl apply -f manifests/test-01-oom-killed.yaml
python main.py run \
  --alert '{"pod_name": "oom-test", "namespace": "default", "reason": "OOMKilled"}' \
  --manifest manifests/test-01-oom-killed.yaml
```

### Learning Loop (CoALA)

After each resolved incident the Learn Node:
1. Uses the LLM to synthesise a concise runbook from the confirmed diagnosis and remediation steps
2. Writes it directly into ProceduralMemory (`ingest_text`)
3. Prints the synthesised runbook to the console
4. Future incidents of the same type retrieve this learned entry alongside static runbooks, and success-rate re-ranking promotes it if it keeps working

### HITL (Human-in-the-Loop)

When a remediation plan contains high blast-radius actions (e.g. `restart_deployment`,
`drain_node`, `patch_service_selector`), the HITL node pauses and presents the plan
in two clearly separated sections:

- **Manual actions** — steps the operator must complete themselves *before* approving
  (e.g. editing a ConfigMap, updating an image tag). These are shown first with a
  yellow warning.
- **Automated actions** — steps the agent will execute via kubectl after approval.

The operator types `yes` to approve, `no` to escalate, or `skip` to bypass a step.

**Evaluation runs** set `HITL_AUTO_APPROVE=true` automatically so all HITL
checkpoints are approved without blocking. This means every remediation plan —
including high blast-radius actions — is executed and recorded, giving the
evaluator a complete outcome to score.

In **non-interactive contexts without auto-approve** (e.g. CI pipelines where
`HITL_AUTO_APPROVE` is not set), the HITL node detects the absence of a TTY
and automatically escalates rather than blocking. HITL cases are recorded as
`"escalated"` in episodic memory.

### Triage Agent

The first node to run on every incident. Parses the alert payload, classifies the incident, and enriches the classification with long-term memory before the CoALA decision loop begins.

**Inputs from AgentState:** `alert_payload`

**Process:**
1. Pass the raw alert payload (simple or Alertmanager webhook format) to the structured LLM, which extracts `incident_type`, `affected_resource`, `namespace`, `severity`, and a one-sentence `summary`
2. Apply deterministic `alertname` overrides for cases where the LLM is prone to misclassification — e.g. `KubePersistentVolumeErrors` is always `PVC_MountFailure` regardless of payload labels; `KubeServiceEndpointsMissing` is always `ServiceEndpointsMissing`. Overrides carry a confidence of `0.95`; LLM classifications carry `0.80`
3. Strip resource-type prefixes from the extracted resource name (`pod/`, `deployment/`, `service/`, etc.) so downstream nodes always receive a bare name
4. Query SemanticMemory with `"{incident_type} {affected_resource} {payload}"` and retrieve up to 3 cluster-pattern entries — recurring misconfigs and past resolution summaries that provide cluster-level context
5. Query EpisodicMemory for up to 3 past incidents of the same `incident_type`, retrieving root cause, runbook used, outcome, and LATS iteration count

**Outputs written to AgentState:** `incident_type`, `affected_resource`, `namespace`, `severity`, `triage_confidence`, `semantic_context`, `similar_past_incidents`

The `semantic_context` and `similar_past_incidents` fields are the mechanism by which long-term memory influences the current incident — both are available to every subsequent node via the shared `AgentState`. For `re_triage`, the CoALA decision node clears the classification fields and all downstream state before routing back here, so the LLM reclassifies from scratch with the original alert payload.

### Investigator Agent

Triggered by the `investigate` and `re_investigate` actions. Runs the LATS engine
(`agents/lats.py`) to perform hypothesis-driven root-cause analysis.

**Inputs from AgentState:** `incident_type`, `affected_resource`, `namespace`, `alert_payload`, optionally `manifest_spec`

**Process:**
1. Collect initial evidence: if a manifest was supplied it becomes the first evidence item (`[manifest_spec]`); kubectl describe and events (scoped to the affected pod via `--field-selector=involvedObject.name=<pod>`) are always gathered
2. Generate `LATS_BRANCHING_FACTOR` root-cause hypotheses from the evidence
3. For each candidate, gather targeted kubectl evidence (logs, pod status, node conditions, etc.)
4. Score confidence; if confidence ≥ `LATS_CONFIDENCE_THRESHOLD` (default 0.75), confirm deterministically and stop
5. Backpropagate — propagate each child's confidence score up to its parent via max-propagation so the search steers toward the most promising subtree
6. Prune contradicted branches; expand the highest-scoring candidates
7. After confirmation, synthesise a single diagnosis sentence that cites exact resource names, exit codes, and numerical values from the gathered evidence

**Outputs written to AgentState:** `diagnosis`, `confirmed_hypothesis` (including `confidence` score), `lats_iterations`, `hypothesis_tree`, `investigation_log`

For `re_investigate`, the CoALA decision node clears `diagnosis` and all downstream fields before routing back here, so LATS starts with a clean slate and can explore different hypotheses.

### Remediation Agent

Triggered by the `remediate` action. Retrieves runbooks and generates a step-by-step plan.

**Inputs from AgentState:** `diagnosis`, `incident_type`, `affected_resource`, `namespace`, `alert_payload`

**Process:**
1. Query ProceduralMemory with `"{incident_type}: {diagnosis}"` and retrieve `TOP_K_RUNBOOKS` (default 3) results, ranked by a combined similarity + historical success-rate score. The incident type leads the query to anchor retrieval to the correct failure category; the resource name is excluded as it does not appear in runbook content
2. Detect standalone pods — in live mode, walks the pod's `ownerReferences` chain; injects a note into the LLM prompt if the resource has no owning Deployment, preventing unsafe actions like `delete_pod` on an OOMKilled standalone pod (recreating from the same spec applies the same limits and OOMKills again)
3. LLM selects the best-matching runbook and generates a structured plan; allowed actions are: `delete_pod`, `restart_deployment`, `drain_node`, `cordon_node`, `scale_deployment`, `patch_service_selector`, `observe_only`
4. For `patch_service_selector` steps: resolves the broken selector from the alert payload or live service spec, then discovers the correct selector by scanning running pod labels — enriches the plan description with `broken → correct` before HITL display
5. Sets `requires_hitl=True` if any plan action is in `HITL_REQUIRED_ACTIONS`

**Outputs written to AgentState:** `matched_runbooks`, `selected_runbook_title`, `remediation_plan`, `remediation_actions`, `requires_hitl`, `hitl_approved` (reset to `None`)

### Execute Node

Triggered by the `execute` action (after HITL approval if required). Dispatches each plan step via `KubectlTools` and records the outcome.

**Inputs from AgentState:** `remediation_plan`, `remediation_actions`, `affected_resource`, `namespace`, `requires_hitl`, `hitl_approved`

**Action dispatch:**

| Action | Behaviour |
|---|---|
| `delete_pod` | Resolves the exact pod name by prefix match; detects standalone pods — skips for OOMKilled/CrashLoop (no config fix), force-recreates (`recreate_pod`) for config errors |
| `restart_deployment` | Walks pod → ReplicaSet → Deployment owner references to find the owning Deployment; skips with a logged error if no Deployment is found |
| `drain_node` / `cordon_node` | Passes the resource name directly to `kubectl drain/cordon` |
| `scale_deployment` | Resolves owning Deployment, scales replicas to match current node count |
| `patch_service_selector` | Applies the `broken → correct` selector discovered by the Remediation Agent |
| `observe_only` | Surfaces the step description for the operator; counts as success (no kubectl call) |

After all steps complete, outcome is `"resolved"` if every executed step succeeded, `"failed"` otherwise. HITL escalations are recorded as `"escalated"`.

**Side effects:**
- Writes an `IncidentRecord` to EpisodicMemory (incident_id, type, diagnosis, runbook, plan, outcome, LATS iterations)
- Updates ProceduralMemory success rates from the latest episodic history
- On `"resolved"`: writes a `pattern:` entry to SemanticMemory so future triage sees that this incident type was resolved via this runbook

**Outputs written to AgentState:** `execution_results`, `outcome`, `incident_id`

### Learn Node

Triggered by the `learn` action after `outcome` is set. Implements the CoALA procedural memory write-back.

**Inputs from AgentState:** `outcome`, `diagnosis`, `incident_type`, `remediation_plan`, `selected_runbook_title`

**Process:**
1. Skip silently if `outcome != "resolved"` or `diagnosis` is the generic fallback — `learned` is set to `True` regardless so the graph can terminate
2. Invoke the reasoning LLM with the incident type, diagnosis, and remediation steps to synthesise a structured runbook in a fixed markdown format (frontmatter, `Meaning`, `Diagnosis`, `Mitigation` sections)
3. Store the runbook via `procedural.ingest_text(title, content, stable_key=incident_type)` — the `stable_key` means repeated incidents of the same type overwrite the previous learned entry rather than accumulating near-duplicates
4. Print the synthesised runbook to the console as formatted markdown

The stored entry becomes immediately available for future incidents. Success-rate re-ranking (updated at Execute time) promotes the learned runbook if it keeps resolving the same failure mode.

**Outputs written to AgentState:** `learned=True`

### Reasoning Trace

After every run, the agent writes a structured JSON trace to `traces/{incident_id}.json`. The trace captures every decision step across all phases in a single document, making the agent's reasoning auditable without reading console output or LangSmith.

**Top-level structure:**

```json
{
  "incident_id": "a1b2c3d4",
  "symptom": "auth-api in CrashLoopBackOff",
  "reasoning_pattern": "LATS (Language Agent Tree Search)",
  "trace": [...],
  "final_resolution": "Container auth-api exceeded its 256Mi memory limit ...",
  "outcome": "resolved",
  "execution_time_ms": 4821
}
```

**Trace entry fields by phase:**

| Field | Phases present | Description |
|---|---|---|
| `node_id` | all | Globally sequential integer across all phases |
| `phase` | all | `triage` \| `investigate` \| `remediate` \| `hitl` \| `execute` |
| `hypothesis` | triage, investigate, remediate | Classification result or hypothesis text |
| `depth` | investigate | Depth in the LATS hypothesis tree |
| `parent_id` | investigate (child nodes) | `node_id` of the parent hypothesis |
| `memory_hits` | triage, remediate | Memory stores queried, queries issued, and result summaries |
| `governance_check` | hitl | Policy name, actions requiring approval, approval status |
| `action` | all | kubectl command run, `generate_plan`, or `WAIT_FOR_USER_APPROVAL` |
| `observation` | all | Command output or plan text (truncated to 500 chars) |
| `score` | all | Confidence score (0.0–1.0) at this step |
| `status` | all | e.g. `classified`, `Winning Branch`, `Pruned`, `plan_ready`, `approved`, `resolved` |
| `comment` | investigate | LATS reflection text when present |

The `investigate` entries mirror the LATS tree exactly — root hypotheses have no `parent_id`; branched children point back to their parent's `node_id`. The `status` field on the confirmed hypothesis is always `"Winning Branch"`.

The trace is built incrementally in `agents/trace.py` and accumulated in `AgentState["reasoning_trace"]` as the graph runs. `main.py` assembles and writes it after `graph.invoke()` completes.

---

## Quickstart

### 1. Prerequisites

- Python 3.11+
- A Groq API key (or OpenAI key as fallback)
- Optional: `kubectl` configured against a `kind`/`minikube` cluster (for live mode)

### 2. Install

```bash
unzip <repo_zip_file>
cd k8s-triage
uv sync   # will install all dependencies from pyporject.toml
```

### 3. Configure

```bash
cp .env.example .env
# Edit .env and set your GROQ_API_KEY (or OPENAI_API_KEY)
```

### 4. Ingest your runbooks

Drop your runbook `.md` files into the `runbooks/` directory (or any subdirectory), then:

```bash
python main.py ingest --runbooks-dir runbooks
```

This embeds and stores all runbooks in ChromaDB (persisted in `.chroma_db/`).
Example runbooks are provided in `runbooks/examples/`.

### 5. Run the agent

```bash
# Demo incident (CrashLoopBackOff, mock kubectl)
python main.py run

# Custom alert payload
python main.py run --alert '{"pod_name": "oom-pod", "namespace": "default", "reason": "OOMKilled", "exit_code": 137}'

# From a JSON file
python main.py run --alert-file alerts/my_alert.json

# With a manifest — agent uses the resource spec as ground-truth evidence
python main.py run --alert-file alerts/my_alert.json --manifest manifests/test-01-oom-killed.yaml

# Alert with a runbook URL (fetched and ingested automatically)
python main.py run --alert '{"pod_name": "my-pod", "reason": "CrashLoopBackOff", "runbook_url": "https://runbooks.example.com/crashloopbackoff.md"}'

# Interactive mode — cluster is on a separate machine
python main.py run --interactive --alert '{"pod_name": "my-pod", "namespace": "prod", "reason": "CrashLoopBackOff"}'
```

After each run a reasoning trace is written to `traces/{incident_id}.json`. It captures every triage, hypothesis, runbook retrieval, HITL, and execution step in a single JSON document — see [Reasoning Trace](#reasoning-trace) for the full schema.

### 6. Inspect memory

```bash
# Show recent episodic records and semantic knowledge entries
python main.py memory

# Show more records
python main.py memory --limit 20

# Clear all episodic and semantic memory (irreversible)
python main.py memory --reset
```

Episodic memory (SQLite) records every incident regardless of outcome.
Semantic memory (ChromaDB) and learned runbooks are only written on resolved incidents.

Use `--reset` to wipe accumulated stale patterns after a batch of test runs.
Semantic memory deduplicates by incident type — repeated runs overwrite the
existing pattern entry rather than accumulating near-duplicates.

### 7. Inspect and manage runbooks

```bash
# List all static, fetched, and learned runbooks in the store
python main.py runbooks

# Show the full content of a runbook whose title or filename contains TERM
python main.py runbooks --show OOMKilled
python main.py runbooks --show learned

# Delete a specific runbook (substring match on title or filename)
python main.py runbooks --delete OOMKilled

# Delete all learned runbooks (keeps static and fetched runbooks intact)
python main.py runbooks --clear-learned

# Delete every runbook in the store
python main.py runbooks --clear-all
```

The table is split into **Static runbooks** (ingested from `.md` files) and **Learned runbooks**
(synthesised by the agent after resolved incidents). Runbooks fetched from alert URLs appear
as static entries titled after the page content or URL path. Each row shows the title, filename,
section count, creation timestamp, and historical success rate.

`--show` and `--delete` do a case-insensitive substring match against both the title and filename,
so `--delete OOMKilled` will remove all entries whose title or filename contains that string.

After `--clear-all`, re-ingest static runbooks with:

```bash
python main.py ingest --runbooks-dir runbooks
```

Learned runbook content is persisted across restarts in `.chroma_db/learned_content.json`.
Episodic memory (incident history in `.episodic_memory.db`) is never affected by runbook deletions.

### Interactive mode (remote cluster)

Use `--interactive` when your Kubernetes cluster is not on the same machine as
the agent. Instead of executing kubectl directly, the agent prints each command
it wants to run in a highlighted panel. You run it on your cluster and paste
the output back.

```
╭─ 🤖 Agent suggests running this command ──────────────────────────╮
│ kubectl describe pod my-pod -n prod                                │
╰────────────────────────────────────────────────────────────────────╯

Run this command on your cluster, then paste the output below.
Type --- on a line by itself and press Enter when done.

<paste kubectl output here>
---
```

Write operations (delete pod, drain node, restart deployment) are shown
with a red warning banner so you can review them before executing.
Type `---` immediately (without pasting anything) to skip a command.

### 8. Run evaluation (LangSmith)

Before each evaluation run against a live cluster, reset the cluster state to a known baseline:

```bash
# Stage the cluster — run this manually before every evaluation run
./stage_new_run.sh
```

This script deletes all resources with a `test-id` label across all namespaces, then re-applies every manifest in `manifests/` to create a clean set of test scenarios. It also applies two post-apply patches that cannot be expressed in static YAML:

- Sets the `rollout-test` deployment's image to a non-existent tag to trigger `ImagePullBackOff`
- Patches the `affinity-ds-test` DaemonSet with a node affinity rule requiring a `gpu-worker` node (which does not exist in the test cluster) to trigger `Pending_Unschedulable`

Without running this script first, resources from a previous run may still be present — pods that were deleted, patched, or restarted by the agent will be in an inconsistent state and the evaluation will produce unreliable results.

```bash
# Full system (LATS + all memory)
python -m evaluation.harness --mode full --output results/full.json

# Ablation: LATS only (no episodic warm-up)
python -m evaluation.harness --mode lats_only

# Ablation: baseline (no LATS, no memory)
python -m evaluation.harness --mode baseline
```

Results appear in your LangSmith project at `https://smith.langchain.com/projects/k8s-triage`.

**Requires** `LANGSMITH_API_KEY` in `.env`. Get a free key at [smith.langchain.com](https://smith.langchain.com).

---

## Configuration Reference

All options are set via environment variables (see `.env.example`):

| Variable | Default | Description |
|---|---|---|
| `LLM_PROVIDER` | `groq` | `groq` \| `openai` \| `deepseek` |
| `GROQ_API_KEY` | — | Groq API key |
| `GROQ_MODEL` | `qwen-qwq-32b` | Reasoning model (used for LATS and free-text generation) |
| `GROQ_FAST_MODEL` | `llama-3.3-70b-versatile` | Non-reasoning model for structured JSON output (json_mode) |
| `K8S_MODE` | `mock` | `mock` \| `live` |
| `LATS_MAX_DEPTH` | `4` | Max hypothesis tree depth |
| `LATS_BRANCHING_FACTOR` | `3` | Hypotheses generated per expansion |
| `LATS_MAX_ITERATIONS` | `12` | Max LATS loop iterations |
| `LATS_CONFIDENCE_THRESHOLD` | `0.75` | Confidence required to confirm a hypothesis |
| `TOP_K_RUNBOOKS` | `3` | Runbooks retrieved per incident |
| `COALA_MAX_RECONSIDERATIONS` | `2` | Maximum re_triage + re_investigate cycles allowed per incident |
| `HITL_AUTO_APPROVE` | `false` | Force-approve all HITL checkpoints; set automatically to `true` by the evaluation harness |

---

## Live Kubernetes Mode

To run against a real cluster:

```bash
# Start a local kind cluster
kind create cluster --name k8s-triage-demo

# Set mode to live
K8S_MODE=live python main.py run --alert '{"pod_name": "my-pod", "namespace": "default", "reason": "CrashLoopBackOff"}'
```

Ensure `kubectl` is configured and your current context points to the target cluster.

---

## Placing Your Runbooks

k8s-triage works best with your own scraped runbooks. Place `.md` files anywhere under `runbooks/`:

```
runbooks/
├── examples/           # bundled examples
├── crashloops/
│   └── my-runbook.md
├── networking/
│   └── network-policy.md
└── storage/
    └── pvc-issues.md
```

Then re-run `python main.py ingest --runbooks-dir runbooks` to update the store.

Runbooks can also be ingested automatically at alert time by including a `runbook_url`
in the alert payload — see [Runbook Fetch Agent](#runbook-fetch-agent) above.

---

## Project Structure

```
k8s-triage/
├── agents/
│   ├── state.py               # Shared LangGraph state schema (AgentState = working memory)
│   ├── coala_decision.py      # CoALA central decision node + action selector
│   ├── triage_agent.py        # Incident classification + memory enrichment
│   ├── runbook_fetch_agent.py # Fetch + ingest runbook URL from alert payload
│   ├── investigator_agent.py  # LATS orchestration (internal reasoning action)
│   ├── lats.py                # LATS engine
│   ├── remediation_agent.py   # Runbook retrieval + plan generation + execution
│   ├── learn_agent.py         # CoALA learning node — synthesises + stores new runbooks
│   ├── hitl.py                # Human-in-the-loop checkpoint
│   └── trace.py               # Reasoning trace builders (one helper per phase)
├── memory/
│   ├── procedural.py          # ChromaDB runbook store (static files + learned entries)
│   ├── episodic.py            # SQLite incident records
│   └── semantic.py            # ChromaDB cluster knowledge
├── tools/
│   ├── kubectl.py             # Kubernetes command wrapper (mock + live)
│   └── mock_fixtures.py       # Synthetic kubectl responses
├── evaluation/
│   └── harness.py             # Evaluation harness + metrics
├── manifests/                 # Per-test Kubernetes manifests (test-01 … test-10)
├── runbooks/                  # Static runbook markdown files
├── traces/                    # Per-incident reasoning traces (written after each run)
├── graph.py                   # CoALA LangGraph graph (decision loop)
├── llm.py                     # LLM factory (Groq / OpenAI / DeepSeek)
├── config.py                  # All configuration constants
├── main.py                    # CLI entrypoint (run / ingest / memory / runbooks)
├── stage_new_run.sh           # Reset cluster to clean baseline before each evaluation run
├── requirements.txt
└── .env.example
```

---

## Evaluation (LangSmith)

The evaluation harness uses [LangSmith](https://smith.langchain.com) for dataset management, experiment tracking.

### How it works

1. **Dataset upload** — the 9-incident synthetic dataset is uploaded to LangSmith on first run and **synced on every subsequent run** so that `correct_runbook` and `ground_truth_diagnosis` updates are always reflected without needing to delete and recreate the dataset. Alert payloads use the real **Alertmanager webhook format** (same JSON your Prometheus stack sends), making classification and evidence gathering faithful to production alerts.
2. **HITL auto-approve** — the harness sets `HITL_AUTO_APPROVE=true` before invoking the graph, so all HITL checkpoints are approved automatically and every remediation action is executed and recorded.
3. **`langsmith.evaluate()`** — runs the full agent graph against every example. Each run is automatically traced in LangSmith.
4. **Three evaluators** score each run independently:

| Evaluator | Method | What it measures |
|---|---|---|
| `type_accuracy` | Heuristic (exact match) | Was `incident_type` classified correctly? |
| `runbook_mrr` | Heuristic (reciprocal rank) | Was the correct runbook retrieved? At what rank? |
| `diagnosis_quality` | LLM-as-judge (0–1) | Average of four independent dimension scores (see below) |

`diagnosis_quality` is the mean of four scores each rated 0–1 by the judge:

| Dimension | What it measures |
|---|---|
| Accuracy | Is the identified failure mode and root cause correct? |
| Specificity | Are exact resource names, error codes, and numerical values cited? (e.g. `64Mi`, `exit code 137`, `node-role=gpu-worker`) |
| Evidence | Does the diagnosis include information that could only be known from investigating the resource, not just from reading the alert payload? |
| Causality | Does the diagnosis explain the causal chain from the observed symptom to the root cause? |

A one-line stub that merely repeats the alert type scores 0.0 on Specificity and Evidence regardless of accuracy. The comment field in results JSON includes the per-dimension breakdown alongside the rationale.

### Ablation study

Run all three modes to compare:

```bash
python -m evaluation.harness --mode full     --output results/full.json
python -m evaluation.harness --mode lats_only --output results/lats_only.json
python -m evaluation.harness --mode baseline  --output results/baseline.json
```

Each mode is fully isolated so results are comparable:

| Mode | LATS | Episodic memory | Semantic memory | Runbooks |
|---|---|---|---|---|
| `full` | ✓ | persistent (prior incidents) | persistent (prior patterns) | static + learned |
| `lats_only` | ✓ | empty (in-memory) | empty (ephemeral) | none (ephemeral) |
| `baseline` | ✗ (stub diagnosis) | empty (in-memory) | empty (ephemeral) | none (ephemeral) |

- **`full` vs `lats_only`** isolates the value of accumulated memory: episodic warm-up, semantic cluster knowledge, and learned runbooks synthesised from prior incidents.
- **`lats_only` vs `baseline`** isolates the value of LATS reasoning: hypothesis generation, kubectl evidence gathering, and evidence-backed diagnosis synthesis.

`runbook_mrr` is always 0 in `lats_only` and `baseline` because no runbooks are loaded — this is intentional. The metric only has meaning in `full` mode where ProceduralMemory is populated.

Experiment results are grouped by prefix in LangSmith for direct comparison.
