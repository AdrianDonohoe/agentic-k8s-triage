"""
tools/kubectl.py — Kubernetes interaction layer.

Supports three modes:
  - "mock"        : returns synthetic responses from a fixture library
  - "live"        : uses the kubernetes Python client against a real cluster
  - "interactive" : prints each command for the user to run on their cluster
                    and reads the pasted output back from stdin. Use this when
                    the cluster is on a separate machine.

The LangGraph agents call KubectlTools methods; they never know which mode
is active. This design lets evaluation run without a live cluster and
enables unit testing.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from rich.console import Console
from rich.panel import Panel
from rich.syntax import Syntax

import config
from tools.mock_fixtures import MOCK_FIXTURES

_console = Console()


@dataclass
class CommandResult:
    command: str
    output: str
    success: bool
    raw: dict = None


# ---------------------------------------------------------------------------
# Interactive kubectl — asks the user to run commands and paste output back
# ---------------------------------------------------------------------------

class InteractiveKubectl:
    """
    Interactive mode: the agent suggests kubectl commands; the user runs them
    on their (remote) cluster and pastes the output back.

    Every method renders a highlighted command block and then collects
    multi-line input until the user enters the end-of-input sentinel (a line
    containing only '---' or a double blank line).

    Write operations (delete, drain, restart) additionally show a warning
    banner and require explicit confirmation before prompting for output,
    since the user is executing them manually.
    """

    _WRITE_OPERATIONS = {"delete_pod", "restart_deployment", "drain_node", "cordon_node"}
    _SENTINEL = "---"   # user types this alone on a line to finish pasting

    def __init__(self) -> None:
        self.mode = "interactive"
        self._namespace = config.K8S_NAMESPACE

    # ------------------------------------------------------------------
    # Read operations
    # ------------------------------------------------------------------

    def describe_pod(self, pod_name: str, namespace: str = None) -> CommandResult:
        cmd = f"kubectl describe pod {pod_name} -n {namespace or self._namespace}"
        return self._prompt(cmd)

    def get_pod_logs(self, pod_name: str, namespace: str = None, tail: int = 100) -> CommandResult:
        cmd = f"kubectl logs {pod_name} -n {namespace or self._namespace} --tail={tail}"
        return self._prompt(cmd)

    def get_events(self, namespace: str = None, field_selector: str = "") -> CommandResult:
        ns = namespace or self._namespace
        cmd = f"kubectl get events -n {ns} --sort-by='.lastTimestamp'"
        if field_selector:
            cmd += f" --field-selector='{field_selector}'"
        return self._prompt(cmd)

    def list_nodes(self) -> list[str]:
        """Return a list of node names in the cluster."""
        if self.mode == "mock":
            return ["node-1"]
        try:
            nodes = self._core.list_node()
            return [n.metadata.name for n in nodes.items]
        except Exception:
            return []

    def get_node_status(self, node_name: str) -> CommandResult:
        cmd = f"kubectl describe node {node_name}"
        return self._prompt(cmd)

    def get_pods(self, namespace: str = None, label_selector: str = "") -> CommandResult:
        ns = namespace or self._namespace
        cmd = f"kubectl get pods -n {ns} -o wide"
        if label_selector:
            cmd += f" -l '{label_selector}'"
        return self._prompt(cmd)

    def top_pods(self, namespace: str = None) -> CommandResult:
        cmd = f"kubectl top pods -n {namespace or self._namespace}"
        return self._prompt(cmd)

    def get_service(self, service_name: str, namespace: str = None) -> CommandResult:
        cmd = f"kubectl get service {service_name} -n {namespace or self._namespace} -o yaml"
        return self._prompt(cmd)

    def get_endpoints(self, service_name: str, namespace: str = None) -> CommandResult:
        cmd = f"kubectl get endpoints {service_name} -n {namespace or self._namespace}"
        return self._prompt(cmd)

    def patch_service_selector(self, service_name: str, namespace: str = None, new_selector: dict = None) -> CommandResult:
        if not new_selector:
            return CommandResult(command="", output="patch_service_selector: new_selector must not be empty", success=False)
        ns = namespace or self._namespace
        selector_json = json.dumps(new_selector)
        cmd = f"kubectl patch service {service_name} -n {ns} --type=merge -p '{{\"spec\":{{\"selector\":{selector_json}}}}}'"
        return self._prompt(cmd, is_write=True)

    # ------------------------------------------------------------------
    # Write operations — shown with a warning; user confirms before running
    # ------------------------------------------------------------------

    def delete_pod(self, pod_name: str, namespace: str = None) -> CommandResult:
        cmd = f"kubectl delete pod {pod_name} -n {namespace or self._namespace}"
        return self._prompt(cmd, is_write=True)

    def restart_deployment(self, deployment_name: str, namespace: str = None) -> CommandResult:
        cmd = f"kubectl rollout restart deployment/{deployment_name} -n {namespace or self._namespace}"
        return self._prompt(cmd, is_write=True)

    def drain_node(self, node_name: str) -> CommandResult:
        cmd = f"kubectl drain {node_name} --ignore-daemonsets --delete-emptydir-data"
        return self._prompt(cmd, is_write=True)

    # ------------------------------------------------------------------
    # Core prompt helper
    # ------------------------------------------------------------------

    def _prompt(self, cmd: str, is_write: bool = False) -> CommandResult:
        """
        Display the command and collect the user's pasted output.
        Input ends when the user types '---' on a line by itself, or
        submits two consecutive blank lines.
        """
        _console.print()

        if is_write:
            _console.print(Panel(
                f"[bold red]⚠ The agent wants to run a write operation.[/bold red]\n"
                f"Review the command carefully before executing it on your cluster.",
                border_style="red",
                title="Write Operation",
            ))

        # Render command in a syntax-highlighted block
        _console.print(Panel(
            Syntax(cmd, "bash", theme="monokai", word_wrap=True),
            title="[bold cyan]🤖 Agent suggests running this command[/bold cyan]",
            border_style="cyan",
        ))
        _console.print(
            f"[dim]Run this command on your cluster, then paste the output below.\n"
            f"Type [bold]---[/bold] on a line by itself and press Enter when done. "
            f"Leave blank and type [bold]---[/bold] to skip.[/dim]\n"
        )

        lines: list[str] = []
        consecutive_blanks = 0

        while True:
            try:
                line = input()
            except EOFError:
                break

            if line.strip() == self._SENTINEL:
                break

            if line == "":
                consecutive_blanks += 1
                if consecutive_blanks >= 2:
                    break
            else:
                consecutive_blanks = 0

            lines.append(line)

        output = "\n".join(lines).strip()
        skipped = output == ""

        if skipped:
            _console.print("[yellow]  (skipped — no output provided)[/yellow]")
            output = "(command skipped by user)"

        return CommandResult(command=cmd, output=output, success=not skipped)


# ---------------------------------------------------------------------------
# Formatting helpers
# ---------------------------------------------------------------------------

def _format_pod(pod) -> str:
    """Render a V1Pod object as concise human-readable text for LLM context."""
    meta = pod.metadata
    spec = pod.spec
    status = pod.status

    owner_refs = meta.owner_references or []
    if owner_refs:
        owners = ", ".join(f"{r.kind}/{r.name}" for r in owner_refs)
    else:
        owners = "<none> (standalone pod — no Deployment or ReplicaSet controller)"

    lines = [
        f"Name:       {meta.name}",
        f"Namespace:  {meta.namespace}",
        f"Node:       {spec.node_name or '<unscheduled>'}",
        f"Phase:      {status.phase}",
        f"Labels:     {meta.labels}",
        f"Owner:      {owners}",
    ]

    for cs in (status.container_statuses or []):
        lines.append(f"\nContainer: {cs.name}")
        lines.append(f"  Image:         {cs.image}")
        lines.append(f"  Ready:         {cs.ready}")
        lines.append(f"  Restart count: {cs.restart_count}")
        state = cs.state
        if state:
            if state.waiting:
                lines.append(f"  State:         Waiting — {state.waiting.reason}")
                if state.waiting.message:
                    lines.append(f"  Message:       {state.waiting.message[:300]}")
            elif state.running:
                lines.append(f"  State:         Running since {state.running.started_at}")
            elif state.terminated:
                t = state.terminated
                lines.append(f"  State:         Terminated — exit={t.exit_code} reason={t.reason}")
                if t.message:
                    lines.append(f"  Message:       {t.message[:300]}")

    for cond in (status.conditions or []):
        if cond.status != "True":
            lines.append(f"\nCondition {cond.type}: {cond.status} — {cond.reason}: {cond.message}")

    return "\n".join(lines)


def _format_node(node) -> str:
    """Render a V1Node object as concise human-readable text for LLM context."""
    meta = node.metadata
    spec = node.spec
    status = node.status

    label_str = ", ".join(f"{k}={v}" for k, v in (meta.labels or {}).items())
    lines = [
        f"Name:    {meta.name}",
        f"Labels:  {label_str}",
    ]

    taints = spec.taints or []
    if taints:
        lines.append("Taints:")
        for t in taints:
            kv = f"{t.key}={t.value}" if t.value else t.key
            lines.append(f"  {kv}:{t.effect}")
    else:
        lines.append("Taints:  <none>")

    lines.append("\nConditions:")
    for cond in (status.conditions or []):
        lines.append(f"  {cond.type}: {cond.status}  ({cond.reason}: {cond.message})")

    allocatable = status.allocatable or {}
    capacity = status.capacity or {}
    lines.append("\nCapacity:")
    for key in ("cpu", "memory", "pods", "ephemeral-storage"):
        if key in capacity:
            lines.append(f"  {key}: {capacity[key]}")
    lines.append("Allocatable:")
    for key in ("cpu", "memory", "pods", "ephemeral-storage"):
        if key in allocatable:
            lines.append(f"  {key}: {allocatable[key]}")

    info = status.node_info
    if info:
        lines.append(f"\nKubelet version:    {info.kubelet_version}")
        lines.append(f"Container runtime:  {info.container_runtime_version}")
        lines.append(f"OS:                 {info.os_image}")
        lines.append(f"Kernel:             {info.kernel_version}")

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Standard KubectlTools (mock + live)
# ---------------------------------------------------------------------------

class KubectlTools:
    """
    Wrapper around common kubectl operations.
    All methods return CommandResult so the agent can reason over output text.
    """

    def __init__(self, mode: str = config.K8S_MODE) -> None:
        self.mode = mode
        self._namespace = config.K8S_NAMESPACE

        if mode == "live":
            from kubernetes import client, config as k8s_config
            k8s_config.load_kube_config()
            self._core = client.CoreV1Api()
            self._apps = client.AppsV1Api()

    # ------------------------------------------------------------------
    # Read operations
    # ------------------------------------------------------------------

    def describe_pod(self, pod_name: str, namespace: str = None) -> CommandResult:
        ns = namespace or self._namespace
        cmd = f"kubectl describe pod {pod_name} -n {ns}"
        if self.mode == "mock":
            return self._mock(cmd, "describe_pod", pod_name)
        try:
            pod = self._core.read_namespaced_pod(pod_name, ns)
            result = CommandResult(command=cmd, output=_format_pod(pod), success=True, raw=pod.to_dict())
        except Exception as e:
            result = CommandResult(command=cmd, output=str(e), success=False)
        return self._log_result(result)

    def get_pod_logs(self, pod_name: str, namespace: str = None, tail: int = 100) -> CommandResult:
        ns = namespace or self._namespace
        cmd = f"kubectl logs {pod_name} -n {ns} --tail={tail}"
        if self.mode == "mock":
            return self._mock(cmd, "get_pod_logs", pod_name)
        try:
            logs = self._core.read_namespaced_pod_log(pod_name, ns, tail_lines=tail)
            result = CommandResult(command=cmd, output=logs, success=True)
        except Exception as e:
            result = CommandResult(command=cmd, output=str(e), success=False)
        return self._log_result(result)

    def get_events(self, namespace: str = None, field_selector: str = "") -> CommandResult:
        ns = namespace or self._namespace
        cmd = f"kubectl get events -n {ns}"
        if field_selector:
            cmd += f" --field-selector='{field_selector}'"
        if self.mode == "mock":
            return self._mock(cmd, "get_events", namespace or "default")
        events = self._core.list_namespaced_event(ns, field_selector=field_selector)
        output = "\n".join(f"{e.type} {e.reason}: {e.message}" for e in events.items)
        return self._log_result(CommandResult(command=cmd, output=output, success=True))

    def list_nodes(self) -> list[str]:
        """Return a list of node names in the cluster."""
        if self.mode == "mock":
            return ["node-1"]
        try:
            nodes = self._core.list_node()
            return [n.metadata.name for n in nodes.items]
        except Exception:
            return []

    def get_node_status(self, node_name: str) -> CommandResult:
        cmd = f"kubectl describe node {node_name}"
        if self.mode == "mock":
            return self._mock(cmd, "get_node_status", node_name)
        node = self._core.read_node(node_name)
        return self._log_result(CommandResult(command=cmd, output=_format_node(node), success=True, raw=node.to_dict()))

    def get_pods(self, namespace: str = None, label_selector: str = "") -> CommandResult:
        ns = namespace or self._namespace
        cmd = f"kubectl get pods -n {ns}"
        if label_selector:
            cmd += f" -l '{label_selector}'"
        if self.mode == "mock":
            return self._mock(cmd, "get_pods", ns)
        pods = self._core.list_namespaced_pod(ns, label_selector=label_selector)
        lines = [
            f"{p.metadata.name}\t{p.status.phase}\tlabels={p.metadata.labels}"
            for p in pods.items
        ]
        return CommandResult(command=cmd, output="\n".join(lines), success=True, raw=pods.items)

    def top_pods(self, namespace: str = None) -> CommandResult:
        ns = namespace or self._namespace
        cmd = f"kubectl top pods -n {ns}"
        return self._mock(cmd, "top_pods", ns)

    def get_service(self, service_name: str, namespace: str = None) -> CommandResult:
        ns = namespace or self._namespace
        cmd = f"kubectl get service {service_name} -n {ns} -o yaml"
        if self.mode == "mock":
            return self._mock(cmd, "get_service", service_name)
        try:
            svc = self._core.read_namespaced_service(service_name, ns)
            selector = svc.spec.selector or {}
            output = (
                f"Name: {svc.metadata.name}\n"
                f"Namespace: {svc.metadata.namespace}\n"
                f"Selector: {selector}\n"
                f"Ports: {[str(p.port) for p in (svc.spec.ports or [])]}"
            )
            return self._log_result(CommandResult(command=cmd, output=output, success=True, raw=svc.to_dict()))
        except Exception as e:
            return CommandResult(command=cmd, output=str(e), success=False)

    def patch_service_selector(self, service_name: str, namespace: str = None, new_selector: dict = None) -> CommandResult:
        if not new_selector:
            return CommandResult(command="", output="patch_service_selector: new_selector must not be empty", success=False)
        ns = namespace or self._namespace
        selector_json = json.dumps(new_selector)
        cmd = f"kubectl patch service {service_name} -n {ns} --type=merge -p '{{\"spec\":{{\"selector\":{selector_json}}}}}'"
        if self.mode == "mock":
            return CommandResult(command=cmd, output=f"service/{service_name} patched", success=True)
        try:
            body = {"spec": {"selector": new_selector}}
            self._core.patch_namespaced_service(service_name, ns, body)
            return self._log_result(CommandResult(
                command=cmd,
                output=f"service/{service_name} patched — selector updated to {new_selector}",
                success=True,
            ))
        except Exception as e:
            return CommandResult(command=cmd, output=str(e), success=False)

    def get_endpoints(self, service_name: str, namespace: str = None) -> CommandResult:
        ns = namespace or self._namespace
        cmd = f"kubectl get endpoints {service_name} -n {ns}"
        if self.mode == "mock":
            return self._mock(cmd, "get_endpoints", service_name)
        try:
            ep = self._core.read_namespaced_endpoints(service_name, ns)
            subsets = ep.subsets or []
            if not subsets:
                output = f"Endpoints/{service_name}: <no endpoints> — no pods match selector"
            else:
                addresses = [a.ip for s in subsets for a in (s.addresses or [])]
                output = f"Endpoints/{service_name}: {', '.join(addresses) if addresses else '<no ready endpoints>'}"
            return self._log_result(CommandResult(command=cmd, output=output, success=True, raw=ep.to_dict()))
        except Exception as e:
            return CommandResult(command=cmd, output=str(e), success=False)

    # ------------------------------------------------------------------
    # Write operations
    # ------------------------------------------------------------------

    def delete_pod(self, pod_name: str, namespace: str = None) -> CommandResult:
        ns = namespace or self._namespace
        cmd = f"kubectl delete pod {pod_name} -n {ns}"
        if self.mode == "mock":
            return CommandResult(command=cmd, output=f"pod '{pod_name}' deleted", success=True)
        try:
            self._core.delete_namespaced_pod(pod_name, ns)
            return CommandResult(command=cmd, output=f"pod '{pod_name}' deleted", success=True)
        except Exception as e:
            return CommandResult(command=cmd, output=str(e), success=False)

    def recreate_pod(self, pod_spec, namespace: str = None) -> CommandResult:
        """
        Force-replace a standalone pod so it restarts with the current ConfigMap/Secret values.
        Equivalent to: kubectl replace --force --grace-period=0 -f <pod-spec>
        """
        import time
        from kubernetes import client
        ns = namespace or self._namespace
        pod_name = pod_spec.metadata.name
        cmd = f"kubectl delete pod/{pod_name} -n {ns} --grace-period=0  # agent recreates from spec"
        if self.mode == "mock":
            return CommandResult(command=cmd, output=f"pod/{pod_name} replaced", success=True)
        try:
            new_pod = client.V1Pod(
                api_version="v1",
                kind="Pod",
                metadata=client.V1ObjectMeta(
                    name=pod_name,
                    namespace=ns,
                    labels=pod_spec.metadata.labels,
                    annotations={
                        k: v for k, v in (pod_spec.metadata.annotations or {}).items()
                        if not k.startswith("kubectl.kubernetes.io/")
                    },
                ),
                spec=pod_spec.spec,
            )
            try:
                self._core.delete_namespaced_pod(pod_name, ns, grace_period_seconds=0)
            except Exception:
                pass
            # Poll until the pod is gone (max 10 s)
            for _ in range(5):
                try:
                    self._core.read_namespaced_pod(pod_name, ns)
                    time.sleep(2)
                except Exception:
                    break
            self._core.create_namespaced_pod(ns, new_pod)
            return self._log_result(CommandResult(
                command=cmd,
                output=f"pod/{pod_name} recreated — will start with updated ConfigMap/Secret values",
                success=True,
            ))
        except Exception as e:
            return CommandResult(command=cmd, output=str(e), success=False)

    def restart_deployment(self, deployment_name: str, namespace: str = None) -> CommandResult:
        ns = namespace or self._namespace
        cmd = f"kubectl rollout restart deployment/{deployment_name} -n {ns}"
        if self.mode == "mock":
            return CommandResult(command=cmd, output=f"deployment.apps/{deployment_name} restarted", success=True)
        import datetime
        body = {"spec": {"template": {"metadata": {"annotations": {
            "kubectl.kubernetes.io/restartedAt": datetime.datetime.utcnow().isoformat()
        }}}}}
        self._apps.patch_namespaced_deployment(deployment_name, ns, body)
        return CommandResult(command=cmd, output=f"deployment.apps/{deployment_name} restarted", success=True)


    def cordon_node(self, node_name: str) -> CommandResult:
        cmd = f"kubectl cordon {node_name}"
        if self.mode == "mock":
            return CommandResult(command=cmd, output=f"node/{node_name} cordoned", success=True)
        try:
            body = {"spec": {"unschedulable": True}}
            self._core.patch_node(node_name, body)
            return CommandResult(command=cmd, output=f"node/{node_name} cordoned", success=True)
        except Exception as e:
            return CommandResult(command=cmd, output=str(e), success=False)

    def scale_deployment(self, deployment_name: str, namespace: str = None, replicas: int = 1) -> CommandResult:
        ns = namespace or self._namespace
        cmd = f"kubectl scale deployment/{deployment_name} --replicas={replicas} -n {ns}"
        if self.mode == "mock":
            return CommandResult(command=cmd, output=f"deployment.apps/{deployment_name} scaled", success=True)
        try:
            body = {"spec": {"replicas": replicas}}
            self._apps.patch_namespaced_deployment(deployment_name, ns, body)
            return CommandResult(command=cmd, output=f"deployment.apps/{deployment_name} scaled to {replicas}", success=True)
        except Exception as e:
            return CommandResult(command=cmd, output=str(e), success=False)

    def drain_node(self, node_name: str) -> CommandResult:
        cmd = f"kubectl drain {node_name} --ignore-daemonsets --delete-emptydir-data"
        if self.mode == "mock":
            return CommandResult(command=cmd, output=f"node/{node_name} drained", success=True)
        return CommandResult(command=cmd, output="Live drain not implemented — use kubectl directly", success=False)

    # ------------------------------------------------------------------
    # Internal
    # ------------------------------------------------------------------

    def _log_result(self, result: CommandResult) -> CommandResult:
        _console.print(Panel(
            Syntax(result.command, "bash", theme="monokai", word_wrap=True),
            title="[bold cyan]kubectl (live)[/bold cyan]",
            border_style="cyan",
        ))
        _console.print(result.output)
        return result

    def _mock(self, cmd: str, operation: str, key: str) -> CommandResult:
        fixtures = MOCK_FIXTURES.get(operation, {})
        output = fixtures.get(key) or fixtures.get("_default", f"<no mock for {operation}/{key}>")
        return CommandResult(command=cmd, output=output, success=True)


def make_kubectl(interactive: bool = False) -> KubectlTools | InteractiveKubectl:
    """
    Factory used by main.py.
    Returns InteractiveKubectl if interactive=True, otherwise KubectlTools.
    """
    if interactive:
        return InteractiveKubectl()
    return KubectlTools()
