---
title: OOMKilled
weight: 10
---
# OOMKilled

## Meaning
The `OOMKilled` condition occurs when a container exceeds its configured memory
limit. The Linux kernel OOM killer terminates the process with exit code 137.
Kubernetes then restarts the container, which may result in CrashLoopBackOff.

## Impact
The affected container is terminated without a graceful shutdown. In-flight
requests are dropped. Depending on replica count the service may be degraded
or fully unavailable. Repeated OOMKills cause CrashLoopBackOff and extended
unavailability.

## Diagnosis
Confirm the OOMKill from the pod description:
```shell
kubectl describe pod <pod-name> -n <namespace>
# Look for: Last State: Terminated, Reason: OOMKilled, Exit Code: 137
```

Check current memory consumption against the configured limit:
```shell
kubectl top pods -n <namespace>
kubectl get pod <pod-name> -o jsonpath='{.spec.containers[*].resources}'
```

Review the application logs immediately before the kill to identify what
operation was consuming memory:
```shell
kubectl logs <pod-name> -n <namespace> --previous --tail=200
```

Check whether node-level memory pressure contributed to the kill:
```shell
kubectl describe node <node-name> | grep -A5 Conditions
# Look for: MemoryPressure: True
```

## Mitigation
**Memory limit too low (most common):**
Increase the memory limit in the deployment spec. A safe starting point is
2× the current limit; profile under load and reduce accordingly.
```shell
kubectl set resources deployment <name> -n <namespace> \
  --limits=memory=512Mi --requests=memory=256Mi
```

**Memory leak in application:**
Increase the limit as a temporary mitigation, then escalate to the
development team for a code-level fix.

**Large dataset loaded into memory:**
Work with the application team to stream data rather than loading it
entirely into memory. Consider increasing the limit as an interim measure.

**Node memory pressure:**
Cordon the node to stop new scheduling, then drain it to migrate workloads:
```shell
kubectl cordon <node-name>
kubectl drain <node-name> --ignore-daemonsets --delete-emptydir-data
```

Monitor the pod after remediation:
```shell
kubectl top pods -n <namespace> -w
```

## Escalation
- Escalate to the application team if a memory leak is suspected (code fix required).
- Escalate to the platform team if cluster-wide memory capacity is insufficient (capacity planning).
