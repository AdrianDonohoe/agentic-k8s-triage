---
title: Pod Pending Unschedulable
weight: 10
---
# Pod Pending — Unschedulable

## Meaning
A pod is stuck in `Pending` state because the Kubernetes scheduler cannot
find a node that satisfies all of the pod's scheduling constraints. No
containers start until a suitable node is available.

## Impact
The affected pod is not running and not serving traffic. If this is a new
deployment or a restart of an existing pod, the service replica count is
reduced by the number of unschedulable pods. The situation persists until
cluster resources or scheduling constraints change.

## Diagnosis
Read the scheduler's rejection reason from the pod events:
```shell
kubectl describe pod <pod-name> -n <namespace>
# Events section → FailedScheduling — the message explains the constraint
```

Check node capacity and current allocation:
```shell
kubectl describe nodes | grep -A8 "Allocated resources"
kubectl top nodes
```

Inspect the pod's resource requests and scheduling constraints:
```shell
kubectl get pod <pod-name> -o yaml | grep -A10 resources
kubectl get pod <pod-name> -o yaml | grep -A10 nodeSelector
kubectl get pod <pod-name> -o yaml | grep -A20 affinity
kubectl get pod <pod-name> -o yaml | grep -A10 tolerations
```

List node labels and taints to identify mismatches:
```shell
kubectl get nodes --show-labels
kubectl describe nodes | grep -i taint
```

Check PVC status if storage is involved:
```shell
kubectl get pvc -n <namespace>
```

## Mitigation
**Insufficient CPU or memory across all nodes:**
- Scale up the node group (add nodes via cluster autoscaler or manually).
- Reduce the pod's resource requests if they are over-specified.
- Evict lower-priority pods to free capacity.

**Node selector or affinity mismatch:**
Add the required label to a suitable node, or update the pod spec:
```shell
kubectl label node <node-name> <key>=<value>
```

**Taint without toleration:**
Add the required toleration to the pod spec, or remove the taint from a node:
```shell
kubectl taint node <node-name> <key>=<value>:NoSchedule-
```

**PVC not bound:**
Check the StorageClass and PersistentVolume availability. Provision a PV or
correct the StorageClass name in the PVC spec.

The pod will reschedule automatically once the constraint is resolved.
If the situation is urgent, delete the pod to force immediate re-evaluation:
```shell
kubectl delete pod <pod-name> -n <namespace>
```

## Escalation
- Escalate to the platform team for node group scaling or autoscaler configuration.
- Escalate to the application team if resource requests appear incorrect.
