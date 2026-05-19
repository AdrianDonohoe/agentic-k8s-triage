---
title: Kube Service Endpoints Missing
weight: 20
---
# Kube Service Endpoints Missing

## Meaning
A Kubernetes Service has no ready endpoints. This means its selector matches zero
running pods, so all traffic to the Service is dropped.

## Impact
The Service is completely unavailable. Any workload or external client routing
through it will receive connection-refused or timeout errors.

## Common causes
- Label selector in the Service spec does not match any pod labels (typo, wrong value)
- All matching pods are in a non-Running or not-Ready state
- Pods have been deleted or evicted and not yet rescheduled
- NetworkPolicy blocks traffic between the Service and its pods

## Diagnosis
```bash
# Check current endpoints
kubectl get endpoints <service> -n <namespace>

# Compare Service selector with pod labels
kubectl get svc <service> -n <namespace> -o jsonpath='{.spec.selector}'
kubectl get pods -n <namespace> --show-labels

# Describe the service for events
kubectl describe svc <service> -n <namespace>
```

If `kubectl get endpoints` shows `<none>`, the selector is mismatched or no pods are ready.

## Mitigation
1. Identify the mismatch between the Service selector and pod labels.
2. Patch the Service selector to match the actual pod labels:
   ```bash
   kubectl patch svc <service> -n <namespace> \
     -p '{"spec":{"selector":{"<key>":"<correct-value>"}}}'
   ```
3. Verify endpoints are now populated:
   ```bash
   kubectl get endpoints <service> -n <namespace>
   ```
4. If pods are not ready, investigate why (`kubectl describe pod`) and fix the
   underlying issue before re-checking endpoints.
