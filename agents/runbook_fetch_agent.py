"""
agents/runbook_fetch_agent.py — Runbook URL fetch node.

If the alert payload contains a runbook_url (Alertmanager commonAnnotations,
per-alert annotations, or a top-level key), fetch the URL and ingest it into
ProceduralMemory.  Idempotent: the URL's MD5 is used as stable_key, so
re-running the same alert never creates duplicates.
"""
from __future__ import annotations

import hashlib
import re
import urllib.request

from rich.console import Console

from agents.state import AgentState
from memory.procedural import ProceduralMemory

console = Console()

_TAG_RE = re.compile(r"<[^>]+>")


def _extract_runbook_url(payload: dict) -> str:
    """Return runbook_url from simple or Alertmanager-format payload."""
    if "runbook_url" in payload:
        return payload["runbook_url"]
    # Alertmanager commonAnnotations
    url = payload.get("commonAnnotations", {}).get("runbook_url", "")
    if url:
        return url
    # Alertmanager per-alert annotations (first alert wins)
    for alert in payload.get("alerts", []):
        url = alert.get("annotations", {}).get("runbook_url", "")
        if url:
            return url
    return ""


def _derive_title(url: str, content: str) -> str:
    """Best-effort title from content heading or URL path."""
    for line in content.splitlines():
        line = line.strip()
        if line.startswith("# "):
            return line[2:].strip()
    return url.rstrip("/").split("/")[-1].replace("-", " ").replace("_", " ").title()


def runbook_fetch_node(state: AgentState, procedural: ProceduralMemory) -> AgentState:
    """LangGraph node: fetch and ingest runbook from alert URL if present and new."""
    payload = state.get("alert_payload", {})
    url = _extract_runbook_url(payload)

    if not url:
        return {**state, "runbook_url": ""}

    runbook_id = hashlib.md5(url.encode()).hexdigest()[:12]

    if procedural.has_runbook(runbook_id):
        console.print(f"[dim]Runbook URL already ingested — skipping fetch: {url}[/dim]")
        return {**state, "runbook_url": url}

    console.print(f"[cyan]Fetching runbook from alert URL:[/cyan] {url}")
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "k8s-triage/1.0"})
        with urllib.request.urlopen(req, timeout=15) as resp:
            content_type = resp.headers.get("Content-Type", "")
            raw = resp.read().decode("utf-8", errors="replace")
    except Exception as exc:
        console.print(f"[yellow]Warning: could not fetch runbook URL ({exc}) — continuing without it[/yellow]")
        return {**state, "runbook_url": url}

    # Strip HTML tags if the response is an HTML page
    if "text/html" in content_type:
        raw = _TAG_RE.sub(" ", raw)

    title = _derive_title(url, raw)
    procedural.ingest_text(title=title, content=raw, stable_key=url)
    console.print(f"[green]✓ Ingested runbook:[/green] {title!r}")

    return {**state, "runbook_url": url}
