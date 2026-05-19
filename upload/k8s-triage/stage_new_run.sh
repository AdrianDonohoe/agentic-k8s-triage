#/bin/sh
kubectl delete pods,deployments,daemonsets,pvc,svc,configmaps,storageclasses   -l test-id --all-namespaces
kubectl apply -f manifests/
kubectl set image deployment/rollout-test nginx=nginx:this-tag-does-not-exist
kubectl patch daemonset affinity-ds-test --type=merge -p '{
  "spec": {
    "template": {
      "spec": {
        "affinity": {
          "nodeAffinity": {
            "requiredDuringSchedulingIgnoredDuringExecution": {
              "nodeSelectorTerms": [{
                "matchExpressions": [{
                  "key": "node-role",
                  "operator": "In",
                  "values": ["gpu-worker"]
                }]
              }]
            }
          }
        },
        "containers": [{
          "name": "agent",
          "image": "busybox:1.36",
          "command": ["sleep", "7200"]
        }]
      }
    }
  }
}'
