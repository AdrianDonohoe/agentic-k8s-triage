"""
main.py — CLI entrypoint for k8s-triage.

Usage:
    python main.py --alert '{"pod_name": "crash-pod", "namespace": "default", "reason": "CrashLoopBackOff"}'
    python main.py --alert-file alerts/sample_crash.json
    python main.py --ingest-runbooks          # ingest runbook directory into ChromaDB
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import uuid

from rich.console import Console
from rich.markdown import Markdown
from rich.panel import Panel
from rich.tree import Tree

console = Console()


def cmd_ingest(args) -> None:
    from pathlib import Path
    from memory.procedural import ProceduralMemory

    runbooks_dir = Path(args.runbooks_dir)
    if not runbooks_dir.exists():
        console.print(f"[red]Directory not found: {runbooks_dir}[/red]")
        sys.exit(1)

    console.print(f"Ingesting runbooks from [cyan]{runbooks_dir}[/cyan] ...")
    mem = ProceduralMemory()
    ids = mem.ingest_directory(runbooks_dir)
    console.print(f"[green]✓ Ingested {len(ids)} runbooks. Total in store: {mem.count}[/green]")


def cmd_run(args) -> None:
    from graph import build_graph
    from tools.kubectl import make_kubectl

    # Parse alert payload
    if args.alert:
        payload = json.loads(args.alert)
    elif args.alert_file:
        with open(args.alert_file) as f:
            payload = json.load(f)
    else:
        # Default demo alert
        payload = {
            "pod_name": "crash-pod",
            "namespace": "default",
            "reason": "CrashLoopBackOff",
            "message": "Back-off restarting failed container",
            "container": "app",
            "restart_count": 7,
        }
        console.print("[dim]No alert supplied — using built-in demo alert (crash-pod)[/dim]")

    # Load optional manifest
    manifest_content = ""
    if getattr(args, "manifest", None):
        with open(args.manifest) as f:
            manifest_content = f.read()

    interactive = getattr(args, "interactive", False)

    console.print(Panel(
        json.dumps(payload, indent=2),
        title="[bold cyan]📨 Incoming Alert[/bold cyan]",
        border_style="cyan",
    ))

    if manifest_content:
        console.print(Panel(
            manifest_content,
            title="[bold cyan]📄 Manifest[/bold cyan]",
            border_style="cyan",
        ))

    if interactive:
        console.print(Panel(
            "[bold]Interactive mode[/bold] — the agent will suggest kubectl commands "
            "for you to run on your cluster.\n"
            "Paste each command's output back when prompted, then type [bold]---[/bold] "
            "and press Enter to continue.",
            title="[bold yellow]🖥  Remote Cluster Mode[/bold yellow]",
            border_style="yellow",
        ))

    kubectl = make_kubectl(interactive=interactive)

    start_ms = int(time.time() * 1000)

    # Initial state
    initial_state = {
        "alert_payload": payload,
        "incident_id": str(uuid.uuid4())[:8],
        "incident_type": "",
        "affected_resource": payload.get("pod", ""),
        "namespace": payload.get("namespace", "default"),
        "severity": "",
        "semantic_context": [],
        "similar_past_incidents": [],
        "hypothesis_tree": {},
        "root_hypothesis_id": "",
        "confirmed_hypothesis": None,
        "diagnosis": "",
        "lats_iterations": 0,
        "investigation_log": [],
        "matched_runbooks": [],
        "selected_runbook_title": "",
        "remediation_plan": [],
        "remediation_actions": [],
        "requires_hitl": False,
        "hitl_approved": None,
        "execution_results": [],
        "outcome": "",
        "error": None,
        "learned": False,
        "runbook_url": "",
        "manifest_content": manifest_content,
        "reasoning_trace": [],
    }

    graph = build_graph(kubectl=kubectl)

    console.print("\n[bold]Running k8s-triage agent...[/bold]\n")

    final_state = graph.invoke(initial_state)

    _print_summary(final_state)
    _write_trace(final_state, start_ms)


def _write_trace(state: dict, start_ms: int) -> None:
    from agents.trace import assemble_trace
    elapsed = int(time.time() * 1000) - start_ms
    trace = assemble_trace(state, elapsed)
    os.makedirs("traces", exist_ok=True)
    path = f"traces/{state.get('incident_id', 'unknown')}.json"
    with open(path, "w", encoding="utf-8") as f:
        json.dump(trace, f, indent=2)
    console.print(f"[dim]Reasoning trace → {path}[/dim]")


def _print_summary(state: dict) -> None:
    console.print(Panel(
        f"[bold]Incident type:[/bold]  {state.get('incident_type')}\n"
        f"[bold]Resource:[/bold]       {state.get('affected_resource')} ({state.get('namespace')})\n"
        f"[bold]Severity:[/bold]       {state.get('severity')}\n"
        f"[bold]Diagnosis:[/bold]      {state.get('diagnosis')}\n"
        f"[bold]LATS iterations:[/bold] {state.get('lats_iterations')}\n"
        f"[bold]Runbook used:[/bold]   {state.get('selected_runbook_title')}\n"
        f"[bold]HITL required:[/bold]  {state.get('requires_hitl')}\n"
        f"[bold]Outcome:[/bold]        {state.get('outcome')}",
        title=f"[bold green]✅ Triage Complete — {state.get('outcome', 'unknown').upper()}[/bold green]",
        border_style="green",
    ))

    # Print LATS investigation log
    if state.get("investigation_log"):
        console.print("\n[bold]Investigation log:[/bold]")
        for entry in state["investigation_log"]:
            console.print(f"  [dim]{entry}[/dim]")

    # Print remediation plan
    if state.get("remediation_plan"):
        console.print("\n[bold]Remediation plan:[/bold]")
        for i, step in enumerate(state["remediation_plan"], 1):
            console.print(f"  {i}. {step}")

    # Print execution results
    if state.get("execution_results"):
        console.print("\n[bold]Execution results:[/bold]")
        for r in state["execution_results"]:
            status = "✓" if r.get("success") else "✗"
            console.print(f"  {status} {r.get('action')}: {r.get('result', r.get('step', ''))[:80]}")


def cmd_runbooks(args) -> None:
    from rich.table import Table
    from memory.procedural import ProceduralMemory

    procedural = ProceduralMemory()
    runbooks = procedural.list_runbooks()

    if not runbooks:
        console.print("[yellow]No runbooks in store. Run: uv run main.py ingest[/yellow]")
        return

    # Split static vs learned
    learned = [r for r in runbooks if r["filename"].startswith("learned_")]
    static  = [r for r in runbooks if not r["filename"].startswith("learned_")]

    def _make_table(rows: list[dict], title: str) -> Table:
        table = Table(title=title, show_header=True, header_style="bold")
        table.add_column("#",            style="dim",  width=4)
        table.add_column("Title",                      width=44)
        table.add_column("Filename",      style="dim", width=34)
        table.add_column("Sections",      width=9)
        table.add_column("Success rate",  width=13)
        table.add_column("Created",       style="dim", width=17)
        table.add_column("Updated",       style="dim", width=17)
        for i, r in enumerate(rows, 1):
            rate = f"{r['success_rate']:.0%}" if r["success_rate"] is not None else "—"
            created = (r.get("created_at") or "—")[:16]
            updated = (r.get("updated_at") or "—")[:16]
            table.add_row(str(i), r["title"], r["filename"], str(r["section_count"]), rate, created, updated)
        return table

    console.print()
    console.print(_make_table(static,  f"Static runbooks ({len(static)})"))
    if learned:
        console.print()
        console.print(_make_table(learned, f"Learned runbooks ({len(learned)})"))

    if args.show:
        term = args.show.lower()
        match = next(
            (r for r in runbooks if term in r["title"].lower() or term in r["filename"].lower()),
            None,
        )
        if match is None:
            console.print(f"\n[red]No runbook matching '{args.show}'[/red]")
            return

        content = procedural.get_runbook_content(match["runbook_id"])
        if not content:
            console.print(f"\n[red]Content not cached for '{match['title']}' — re-ingest to reload.[/red]")
            return

        console.print()
        console.print(Panel(
            Markdown(content),
            title=f"[bold cyan]{match['title']}[/bold cyan]",
            border_style="cyan",
        ))

    if args.delete:
        term = args.delete.lower()
        matches = [r for r in runbooks if term in r["title"].lower() or term in r["filename"].lower()]
        if not matches:
            console.print(f"\n[red]No runbook matching '{args.delete}'[/red]")
            return
        for r in matches:
            n = procedural.delete_runbook(r["runbook_id"])
            console.print(f"[green]✓ Deleted '{r['title']}' ({n} sections removed)[/green]")

    if args.clear_learned:
        targets = [r for r in runbooks if r["filename"].startswith("learned_")]
        if not targets:
            console.print("[yellow]No learned runbooks to delete.[/yellow]")
            return
        for r in targets:
            n = procedural.delete_runbook(r["runbook_id"])
            console.print(f"[green]✓ Deleted '{r['title']}' ({n} sections removed)[/green]")
        console.print(f"\n[green]Cleared {len(targets)} learned runbook(s).[/green]")

    if args.clear_all:
        if not runbooks:
            console.print("[yellow]No runbooks to delete.[/yellow]")
            return
        for r in runbooks:
            n = procedural.delete_runbook(r["runbook_id"])
            console.print(f"[green]✓ Deleted '{r['title']}' ({n} sections removed)[/green]")
        console.print(f"\n[green]Cleared all {len(runbooks)} runbook(s). Run 'uv run main.py ingest' to reload static runbooks.[/green]")


def cmd_memory(args) -> None:
    from rich.table import Table
    from memory.episodic import EpisodicMemory
    from memory.semantic import SemanticMemory

    episodic = EpisodicMemory()
    semantic = SemanticMemory()

    if getattr(args, "reset", False):
        episodic.clear()
        semantic.clear()
        console.print("[bold yellow]Memory reset:[/bold yellow] episodic and semantic stores cleared.")
        return

    # --- Episodic ---
    console.print(f"\n[bold cyan]Episodic Memory[/bold cyan] (SQLite) — {episodic.count()} records\n")
    records = episodic.recent_incidents(limit=args.limit)
    if records:
        table = Table(show_header=True, header_style="bold")
        table.add_column("ID", style="dim", width=10)
        table.add_column("Timestamp", width=22)
        table.add_column("Type", width=28)
        table.add_column("Runbook", width=36)
        table.add_column("Outcome", width=10)
        table.add_column("Root cause")
        for r in records:
            outcome_color = "green" if r.outcome == "resolved" else "red" if r.outcome == "failed" else "yellow"
            table.add_row(
                r.incident_id,
                r.timestamp[:19],
                r.incident_type,
                r.runbook_used,
                f"[{outcome_color}]{r.outcome}[/{outcome_color}]",
                r.root_cause[:60],
            )
        console.print(table)
    else:
        console.print("[dim]  (no records yet)[/dim]")

    # --- Semantic ---
    console.print(f"\n[bold cyan]Semantic Memory[/bold cyan] (ChromaDB) — {semantic.count} entries\n")
    if semantic.count > 0:
        entries = semantic.query("kubernetes incident pattern", top_k=args.limit)
        table = Table(show_header=True, header_style="bold")
        table.add_column("Category", width=18)
        table.add_column("Summary", width=50)
        table.add_column("Score", width=7)
        for e in entries:
            table.add_row(e.category, e.summary, f"{e.relevance_score:.2f}")
        console.print(table)
    else:
        console.print("[dim]  (no entries yet)[/dim]")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="k8s-triage: Kubernetes incident triage agent"
    )
    subparsers = parser.add_subparsers(dest="command")

    # Ingest command
    ingest_p = subparsers.add_parser("ingest", help="Ingest runbooks into ChromaDB")
    ingest_p.add_argument("--runbooks-dir", default="runbooks", help="Path to runbook markdown directory")

    # Run command
    run_p = subparsers.add_parser("run", help="Triage an incident alert")
    run_p.add_argument("--alert", type=str, help="JSON string of alert payload")
    run_p.add_argument("--alert-file", type=str, help="Path to JSON alert file")
    run_p.add_argument("--manifest", type=str, help="Path to Kubernetes manifest YAML for the affected resource")
    run_p.add_argument(
        "--interactive", action="store_true",
        help="Interactive mode: agent suggests commands, you paste the output back",
    )

    # Memory command
    memory_p = subparsers.add_parser("memory", help="Inspect episodic and semantic memory")
    memory_p.add_argument("--limit", type=int, default=10, help="Max records to show per store")
    memory_p.add_argument("--reset", action="store_true", help="Clear all episodic and semantic memory (irreversible)")

    # Runbooks command
    runbooks_p = subparsers.add_parser("runbooks", help="List and inspect stored runbooks")
    runbooks_p.add_argument("--show", type=str, default=None, metavar="TERM",
                            help="Print full content of runbook whose title/filename contains TERM")
    runbooks_p.add_argument("--delete", type=str, default=None, metavar="TERM",
                            help="Delete all runbooks whose title/filename contains TERM")
    runbooks_p.add_argument("--clear-learned", action="store_true",
                            help="Delete all learned runbooks from the store")
    runbooks_p.add_argument("--clear-all", action="store_true",
                            help="Delete ALL runbooks from the store (static and learned)")

    args = parser.parse_args()

    if args.command == "ingest":
        cmd_ingest(args)
    elif args.command == "run":
        cmd_run(args)
    elif args.command == "memory":
        cmd_memory(args)
    elif args.command == "runbooks":
        cmd_runbooks(args)
    else:
        # Default: run with demo alert in mock mode
        args.alert = None
        args.alert_file = None
        args.interactive = False
        cmd_run(args)


if __name__ == "__main__":
    main()
