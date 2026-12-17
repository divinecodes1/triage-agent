"""Prometheus metrics: per-service error ratio, p95 latency, restarts and CPU, incident vs baseline.

PROMETHEUS_URL (default http://localhost:9090). Metric names match the demo services and
kube-prometheus-stack; override the queries with TRIAGE_PROMQL_FILE (YAML name -> query, `$w` = window).
"""

from __future__ import annotations

import os
from datetime import datetime

import httpx
import yaml

from ..models import Evidence

QUERIES = {
    "error_ratio": 'sum by (service) (rate(http_requests_total{code=~"5.."}[$w])) '
                   '/ sum by (service) (rate(http_requests_total[$w]))',
    "p95_latency_s": 'histogram_quantile(0.95, sum by (service, le) (rate(http_request_duration_seconds_bucket[$w])))',
    "restarts": 'sum by (container) (increase(kube_pod_container_status_restarts_total{namespace=~"$ns"}[$w]))',
    "cpu_cores": 'sum by (container) (rate(container_cpu_usage_seconds_total{namespace=~"$ns", container!=""}[$w]))',
}
THRESH = {"error_ratio": (0.02, 3.0), "p95_latency_s": (0.25, 2.0), "restarts": (1, 0), "cpu_cores": (0.3, 2.0)}


def _queries() -> dict[str, str]:
    path = os.getenv("TRIAGE_PROMQL_FILE")
    return yaml.safe_load(open(path)) if path else QUERIES


def _instant(http: httpx.Client, url: str, q: str, at: datetime) -> dict[str, float]:
    r = http.get(f"{url}/api/v1/query", params={"query": q, "time": at.timestamp()})
    r.raise_for_status()
    out = {}
    for s in r.json()["data"]["result"]:
        key = s["metric"].get("service") or s["metric"].get("container") or "all"
        try:
            v = float(s["value"][1])
        except ValueError:
            continue
        if v == v:  # drop NaN
            out[key] = v
    return out


def gather(start: datetime, end: datetime, baseline_start: datetime, baseline_end: datetime) -> tuple[list[Evidence], list[str]]:
    url = os.getenv("PROMETHEUS_URL", "http://localhost:9090").rstrip("/")
    ns = os.getenv("TRIAGE_NAMESPACE", "shop")
    w_inc = f"{max(int((end - start).total_seconds()), 60)}s"
    w_base = f"{max(int((baseline_end - baseline_start).total_seconds()), 60)}s"
    ev, errors, n = [], [], 0
    with httpx.Client(timeout=15) as http:
        for name, q in _queries().items():
            try:
                inc = _instant(http, url, q.replace("$w", w_inc).replace("$ns", ns), end)
                base = _instant(http, url, q.replace("$w", w_base).replace("$ns", ns), baseline_end)
            except Exception as exc:  # noqa: BLE001
                errors.append(f"prometheus.{name}: {exc}")
                continue
            floor, factor = THRESH.get(name, (0, 2.0))
            for svc, v in sorted(inc.items(), key=lambda x: -x[1]):
                b = base.get(svc, 0.0)
                notable = (v >= floor and (factor == 0 or v >= factor * max(b, 1e-9))) if name != "restarts" else v >= 1
                if notable:
                    n += 1
                    ev.append(Evidence(id=f"M{n}", source="metrics", service=svc,
                                       summary=f"{name} for {svc}: {v:.3g} during incident vs {b:.3g} baseline",
                                       data={"metric": name, "incident": v, "baseline": b, "query": q}))
    return ev, errors
