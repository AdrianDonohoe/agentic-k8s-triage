"""
config.py — Central configuration for k8s-triage.
All environment variables and tuneable constants live here.
"""
from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------
ROOT_DIR = Path(__file__).parent
RUNBOOKS_DIR = ROOT_DIR / "runbooks"
CHROMA_DIR = ROOT_DIR / ".chroma_db"
SQLITE_PATH = ROOT_DIR / ".episodic_memory.db"

# ---------------------------------------------------------------------------
# LLM
# ---------------------------------------------------------------------------
LLM_PROVIDER = os.getenv("LLM_PROVIDER", "groq")          # groq | openai | deepseek
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "")
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")

GROQ_MODEL = os.getenv("GROQ_MODEL", "qwen3-32b")
# Non-reasoning model for structured JSON output (json_mode) — reasoning models like
# qwen-qwq-32b produce long chain-of-thought that causes Groq to return failed_generation: ''
GROQ_FAST_MODEL = os.getenv("GROQ_FAST_MODEL", "llama-3.3-70b-versatile")
OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-4o")
DEEPSEEK_MODEL = os.getenv("DEEPSEEK_MODEL", "deepseek-chat")

# Temperature for reasoning steps — keep low for reliability
LLM_TEMPERATURE = float(os.getenv("LLM_TEMPERATURE", "0.2"))

# ---------------------------------------------------------------------------
# LATS (Language Agent Tree Search)
# ---------------------------------------------------------------------------
LATS_MAX_DEPTH = int(os.getenv("LATS_MAX_DEPTH", "4"))
LATS_BRANCHING_FACTOR = int(os.getenv("LATS_BRANCHING_FACTOR", "3"))
LATS_MAX_ITERATIONS = int(os.getenv("LATS_MAX_ITERATIONS", "12"))
LATS_CONFIDENCE_THRESHOLD = float(os.getenv("LATS_CONFIDENCE_THRESHOLD", "0.75"))

# ---------------------------------------------------------------------------
# Memory
# ---------------------------------------------------------------------------
CHROMA_COLLECTION_RUNBOOKS = "runbooks"
CHROMA_COLLECTION_SEMANTIC = "cluster_knowledge"
EMBEDDING_MODEL = "all-MiniLM-L6-v2"          # local, no API key needed
TOP_K_RUNBOOKS = int(os.getenv("TOP_K_RUNBOOKS", "3"))

# Minimum cosine similarity (0–1) for a result to be returned.
# Results below these floors are discarded as irrelevant noise.
MIN_RUNBOOK_SIMILARITY  = float(os.getenv("MIN_RUNBOOK_SIMILARITY",  "0.50"))
MIN_SEMANTIC_SIMILARITY = float(os.getenv("MIN_SEMANTIC_SIMILARITY", "0.40"))

# ---------------------------------------------------------------------------
# CoALA Planner
# ---------------------------------------------------------------------------
# Maximum times the planner may route back to re_triage or re_investigate.
# Prevents infinite reconsideration loops.
COALA_MAX_RECONSIDERATIONS = int(os.getenv("COALA_MAX_RECONSIDERATIONS", "2"))

# ---------------------------------------------------------------------------
# HITL (Human-in-the-Loop)
# ---------------------------------------------------------------------------
# Actions whose blast radius requires human confirmation before execution
HITL_REQUIRED_ACTIONS = {
    "delete_pod",
    "drain_node",
    "cordon_node",
    "restart_deployment",
    "scale_deployment",
    "patch_service_selector",
}
# In non-interactive mode (e.g. evaluation), auto-approve HITL prompts
HITL_AUTO_APPROVE = os.getenv("HITL_AUTO_APPROVE", "false").lower() == "true"

# ---------------------------------------------------------------------------
# Kubernetes
# ---------------------------------------------------------------------------
# Set to "mock" to use synthetic kubectl responses (for evaluation/demo without cluster)
K8S_MODE = os.getenv("K8S_MODE", "interactive")           # mock | live | interactive
K8S_NAMESPACE = os.getenv("K8S_NAMESPACE", "default")

# ---------------------------------------------------------------------------
# LangSmith
# ---------------------------------------------------------------------------
LANGSMITH_API_KEY = os.getenv("LANGSMITH_API_KEY", "")
LANGSMITH_PROJECT = os.getenv("LANGSMITH_PROJECT", "k8s-triage")
LANGSMITH_ENDPOINT = os.getenv("LANGSMITH_ENDPOINT", "https://api.smith.langchain.com")
LANGCHAIN_TRACING_V2 = os.getenv("LANGCHAIN_TRACING_V2", "false").lower() == "true"

# Dataset name used when uploading the evaluation set to LangSmith
LANGSMITH_DATASET_NAME = os.getenv("LANGSMITH_DATASET_NAME", "k8s-triage-incidents-v1")

# LATS Debug
LATS_DEBUG = True