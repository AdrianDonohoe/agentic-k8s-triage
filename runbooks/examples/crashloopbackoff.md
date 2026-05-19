---
title: CrashLoopBackOff
weight: 10
---
# CrashLoopBackOff

## Meaning
The `CrashLoopBackOff` alert fires when a container repeatedly crashes and
Kubernetes is backing off its restart attempts. The restart interval grows
exponentially until it reaches a maximum of 5 minutes.

## Impact
The affected pod is not serving traffic. Depending on the number of replicas,
the service may be fully or partially unavailable. Each crash–restart cycle
consumes node resources and may affect scheduling of other workloads.

## Diagnosis
Check the pod status and restart count:
```shell
kubectl get pods -n <namespace>
kubectl describe pod <pod-name> -n <namespace>
```

Look for `Last State: Terminated` and the exit code:
- **Exit 1**: application error — check logs
- **Exit 137**: OOMKilled — container exceeded memory limit
- **Exit 139**: segmentation fault
- **Exit 143**: SIGTERM — graceful shutdown (usually expected)

Inspect container logs (including the previous crashed instance):
```shell
kubectl logs <pod-name> -n <namespace> --previous
kubectl logs <pod-name> -n <namespace> --tail=100
```

Check resource limits and liveness/readiness probe configuration:
```shell
kubectl get pod <pod-name> -o yaml | grep -A10 resources
kubectl get pod <pod-name> -o yaml | grep -A10 livenessProbe
```

## Mitigation
**Application crash (exit 1):**
- Identify the error from logs and fix the root cause (missing config, bad env var, unreachable dependency).
- Verify environment variables and ConfigMap/Secret mounts are correct.

**OOMKilled (exit 137):**
- Increase the container memory limit in the deployment spec.
- Start with 2× the current limit and tune down after profiling.

**Misconfigured liveness probe:**
- Increase `initialDelaySeconds` to give the application time to start.
- Verify the probe endpoint is reachable from within the pod.

**Missing dependency:**
- Confirm the dependency (database, external service) is reachable.
- Check NetworkPolicies and DNS resolution from within the pod.

After applying the fix, delete the pod to trigger a clean restart:
```shell
kubectl delete pod <pod-name> -n <namespace>
kubectl get pods -w -n <namespace>
```

## Escalation
Escalate to the owning development team if the exit code indicates an
application-level bug that cannot be resolved through configuration changes.
