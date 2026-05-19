"""
tools/mock_fixtures.py — Synthetic kubectl responses for mock mode.

Keyed as MOCK_FIXTURES[operation][resource_name].
The "_default" key is the fallback for any unrecognised resource name.
"""

MOCK_FIXTURES: dict[str, dict[str, str]] = {

    # ------------------------------------------------------------------
    # describe_pod
    # ------------------------------------------------------------------
    "describe_pod": {
        "crash-pod": """
Name:         crash-pod
Namespace:    default
Status:       Running
Containers:
  app:
    Image:      myapp:v1.2
    State:      Waiting
      Reason:   CrashLoopBackOff
    Last State: Terminated
      Reason:   Error
      Exit Code: 1
    Restart Count: 7
    Limits:
      memory: 256Mi
      cpu:    250m
    Requests:
      memory: 128Mi
      cpu:    100m
Events:
  Warning  BackOff   2m   kubelet  Back-off restarting failed container
""",
        "oom-pod": """
Name:         oom-pod
Namespace:    default
Status:       Running
Containers:
  worker:
    Image:      myapp:v2.0
    State:      Waiting
      Reason:   CrashLoopBackOff
    Last State: Terminated
      Reason:   OOMKilled
      Exit Code: 137
    Restart Count: 3
    Limits:
      memory: 128Mi
      cpu:    500m
Events:
  Warning  OOMKilling  5m  kernel  Out of memory: Kill process 1234 (java) score 900
""",
        "imagepull-pod": """
Name:         imagepull-pod
Namespace:    default
Status:       Pending
Containers:
  app:
    Image:      registry.internal/myapp:latest
    State:      Waiting
      Reason:   ImagePullBackOff
    Message:    Back-off pulling image "registry.internal/myapp:latest"
Events:
  Warning  Failed     3m   kubelet  Failed to pull image: rpc error: code = Unknown \
desc = failed to pull and unpack image: failed to resolve reference \
"registry.internal/myapp:latest": unexpected status code 401 Unauthorized
  Warning  BackOff    2m   kubelet  Back-off pulling image "registry.internal/myapp:latest"
""",
        "pending-pod": """
Name:         pending-pod
Namespace:    default
Status:       Pending
Conditions:
  PodScheduled  False   Unschedulable
Events:
  Warning  FailedScheduling  10s  default-scheduler  \
0/3 nodes are available: 3 Insufficient memory. preemption: 0/3 nodes are available: \
3 No preemption victims found for incoming pod.
""",
        "config-test": """
Name:         config-test
Namespace:    default
Status:       Pending
Containers:
  app:
    Image:      myapp:v1.0
    State:      Waiting
      Reason:   CreateContainerConfigError
    Message:    couldn't find key DB_PASSWORD in ConfigMap default/app-config
    Restart Count: 0
Events:
  Warning  Failed     1m   kubelet  Error: couldn't find key DB_PASSWORD in ConfigMap default/app-config
""",
        "_default": """
Name:         unknown-pod
Namespace:    default
Status:       Running
Containers:
  app:
    Image:    myapp:latest
    State:    Running
    Restart Count: 0
""",
    },

    # ------------------------------------------------------------------
    # get_pod_logs
    # ------------------------------------------------------------------
    "get_pod_logs": {
        "crash-pod": """
2024-01-15T10:23:01Z ERROR Failed to connect to database at postgres:5432
2024-01-15T10:23:01Z ERROR connection refused
2024-01-15T10:23:01Z FATAL  Exiting with code 1
""",
        "oom-pod": """
2024-01-15T10:20:00Z INFO  Starting data processing pipeline
2024-01-15T10:20:05Z INFO  Loading dataset (2.4GB)
2024-01-15T10:20:30Z INFO  Processing batch 1/10
2024-01-15T10:20:45Z INFO  Processing batch 2/10
[process killed by OOMKiller]
""",
        "imagepull-pod": "(no logs — container never started)",
        "config-test": "(no logs — container failed to start due to missing ConfigMap key)",
        "_default": "INFO Application starting...\nINFO Ready to serve requests\n",
    },

    # ------------------------------------------------------------------
    # get_events
    # ------------------------------------------------------------------
    "get_events": {
        "default": """
LAST SEEN   TYPE      REASON              OBJECT              MESSAGE
2m          Warning   BackOff             pod/crash-pod       Back-off restarting failed container
3m          Warning   OOMKilling          pod/oom-pod         Out of memory: Kill process
5m          Warning   FailedScheduling    pod/pending-pod     0/3 nodes available: Insufficient memory
10m         Warning   ImagePullBackOff    pod/imagepull-pod   Back-off pulling image
1m          Warning   Failed              pod/config-test     Error: couldn't find key DB_PASSWORD in ConfigMap default/app-config
1m          Normal    Pulled              pod/healthy-pod     Successfully pulled image
""",
        "_default": "No events found in namespace.",
    },

    # ------------------------------------------------------------------
    # get_node_status
    # ------------------------------------------------------------------
    "get_node_status": {
        "node-1": """
Name:   node-1
Roles:  worker
Conditions:
  Type             Status  Reason
  MemoryPressure   True    KubeletHasInsufficientMemory
  DiskPressure     False   KubeletHasNoDiskPressure
  Ready            False   KubeletNotReady
Capacity:
  cpu:    4
  memory: 8Gi
Allocatable:
  cpu:    3800m
  memory: 7.5Gi
Non-terminated Pods: 32
""",
        "node-2": """
Name:   node-2
Roles:  worker
Conditions:
  Type             Status  Reason
  MemoryPressure   False   KubeletHasSufficientMemory
  DiskPressure     False   KubeletHasNoDiskPressure
  Ready            True    KubeletReady
Capacity:
  cpu:    4
  memory: 8Gi
""",
        "_default": """
Name:   unknown-node
Roles:  worker
Conditions:
  Type   Status  Reason
  Ready  True    KubeletReady
""",
    },

    # ------------------------------------------------------------------
    # get_pods
    # ------------------------------------------------------------------
    "get_pods": {
        "default": """
NAME              READY   STATUS                    RESTARTS   AGE
crash-pod         0/1     CrashLoopBackOff           7          15m
oom-pod           0/1     OOMKilled                  3          10m
imagepull-pod     0/1     ImagePullBackOff            0          5m
pending-pod       0/1     Pending                    0          2m
config-test       0/1     CreateContainerConfigError  0          3m
healthy-pod-abc   1/1     Running                    0          1h
""",
        "_default": "No pods found.",
    },

    # ------------------------------------------------------------------
    # top_pods
    # ------------------------------------------------------------------
    "top_pods": {
        "default": """
NAME              CPU(cores)   MEMORY(bytes)
crash-pod         10m          45Mi
oom-pod           450m         125Mi
healthy-pod-abc   25m          88Mi
""",
        "_default": "Metrics not available.",
    },
}
