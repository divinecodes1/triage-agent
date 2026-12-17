"""Generate experiments.yaml: 5 services x 5 fault types x 2 repetitions = 50 chaos experiments.

The fault is injected by us, so each experiment carries its exact ground truth (service + category).
  python experiments/generate.py > experiments/experiments.yaml
"""
import random

import yaml

SERVICES = ["gateway", "orders", "payments", "inventory", "notifications"]
FAULTS = [  # (kind, fault label, category, params)
    ("pod-failure", "pod_failure", "crash_restart", {}),
    ("network-delay", "network_delay", "network", {"latency": "2500ms"}),
    ("stress-cpu", "cpu_stress", "cpu_saturation", {}),
    ("http-abort", "http_abort", "http_errors", {}),
    ("app", "db_pool_exhausted", "resource_exhaustion", {}),
]
exps = []
for rep in range(2):
    for svc in SERVICES:
        for kind, fault, cat, params in FAULTS:
            exps.append({"service": svc, "kind": kind, "fault": fault, "category": cat, "params": dict(params),
                         "duration_s": 300, "observe_s": 180, "namespace": "shop",
                         "symptom": "error-rate / latency alert firing on gateway"})
random.Random(7).shuffle(exps)  # interleave so drift over the session doesn't line up with one fault type
for i, e in enumerate(exps, 1):
    e["id"] = f"exp-{i:03d}"
print(yaml.safe_dump({"experiments": [{"id": e.pop("id"), **e} for e in exps]}, sort_keys=False))
