---
title: ImagePullBackOff
weight: 10
---
# ImagePullBackOff

## Meaning
The `ImagePullBackOff` condition means Kubernetes cannot pull the container image
from the registry. The pod remains in Pending state and no container will start.
Kubernetes backs off retry attempts exponentially.

## Impact
The affected pod never starts. The service is unavailable for that replica.
If all replicas are affected (e.g. a new deployment rollout), the service is
completely down. No application logs are produced because the container never runs.

## Diagnosis
Identify the specific pull error from the pod events:
```shell
kubectl describe pod <pod-name> -n <namespace>
# Read the Events section for the exact error message
```

Common error signatures:
- `401 Unauthorized` — registry authentication failure
- `404 Not Found` / `manifest unknown` — image tag does not exist
- `connection refused` / timeout — registry unreachable
- `429 Too Many Requests` — Docker Hub rate limit

Verify the image reference is correct:
```shell
kubectl get pod <pod-name> -o jsonpath='{.spec.containers[*].image}'
```

Check whether an imagePullSecret is configured and valid:
```shell
kubectl get pod <pod-name> -o jsonpath='{.spec.imagePullSecrets}'
kubectl get secret <secret-name> -n <namespace> -o yaml
```

Test registry connectivity from within the cluster:
```shell
kubectl run debug --image=curlimages/curl --rm -it -- \
  curl -I https://<registry-host>/v2/
```

## Mitigation
**Authentication failure (401):**
Re-create the imagePullSecret with current credentials, then patch the
service account or deployment to reference it:
```shell
kubectl create secret docker-registry regcred \
  --docker-server=<registry> \
  --docker-username=<user> \
  --docker-password=<password> \
  -n <namespace>
kubectl patch deployment <n> -n <namespace> \
  -p '{"spec":{"template":{"spec":{"imagePullSecrets":[{"name":"regcred"}]}}}}'
```

**Image or tag does not exist (404):**
Verify the image was built and pushed successfully in the CI pipeline.
Correct the image tag in the deployment spec.

**Registry unreachable:**
Check DNS resolution and NetworkPolicies for egress to the registry host.
Verify the registry pods are healthy if it is an internal registry.

**Docker Hub rate limit (429):**
Authenticate to Docker Hub using a pull secret to increase the rate limit.
Consider deploying a pull-through cache (e.g. registry mirror).

After fixing the root cause, delete the pod to force a fresh pull attempt:
```shell
kubectl delete pod <pod-name> -n <namespace>
```

## Escalation
- Escalate to the platform/infra team if the registry itself is down.
- Escalate to the CI/CD team if the image was never built or pushed.
