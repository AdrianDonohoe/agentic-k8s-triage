---
title: Kube Create Container Config Error
weight: 20
---

# KubeCreateContainerConfigError

## Meaning

A pod cannot start because Kubernetes cannot construct the container's configuration.
The most common causes are a missing key in a ConfigMap or Secret that is referenced
by an environment variable (`envFrom` / `valueFrom`) or a volume mount.

## Impact

The container never starts. The pod stays in `Pending` or `Waiting` state with reason
`CreateContainerConfigError`. The deployment replica count drops below desired.

## Diagnosis

1. Find the exact missing reference:
   ```
   kubectl -n $NAMESPACE describe pod $POD
   ```
   Look for events like:
   - `couldn't find key <KEY> in ConfigMap <NAMESPACE>/<NAME>`
   - `couldn't find key <KEY> in Secret <NAMESPACE>/<NAME>`
   - `error converting ConfigMap to pod env vars`

2. Check whether the ConfigMap or Secret exists:
   ```
   kubectl -n $NAMESPACE get configmap <NAME>
   kubectl -n $NAMESPACE get secret <NAME>
   ```

3. If it exists, check its keys:
   ```
   kubectl -n $NAMESPACE get configmap <NAME> -o jsonpath='{.data}'
   ```

4. Check the pod spec to confirm the key reference:
   ```
   kubectl -n $NAMESPACE get pod $POD -o yaml | grep -A5 valueFrom
   ```

## Mitigation

**Missing key in an existing ConfigMap/Secret** — add the key:
```
kubectl -n $NAMESPACE patch configmap <NAME> \
  --type merge -p '{"data":{"<KEY>":"<VALUE>"}}'
```
Then delete the pod so it is recreated:
```
kubectl -n $NAMESPACE delete pod $POD
```

**ConfigMap or Secret does not exist** — create it:
```
kubectl -n $NAMESPACE create configmap <NAME> --from-literal=<KEY>=<VALUE>
```

**Wrong key name in the pod spec** — update the Deployment to reference the correct key,
then roll it out:
```
kubectl -n $NAMESPACE set env deployment/<DEPLOYMENT> <ENV_VAR>=<VALUE>
```

After applying any fix, confirm the pod reaches `Running`:
```
kubectl -n $NAMESPACE get pod $POD
```
