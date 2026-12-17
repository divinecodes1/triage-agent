"""Measure how often the agent finds the injected root cause.

Two harnesses, same scoring:
  replay  offline: incidents from LogLens's synthetic generator (ground truth in incidents.json). No cluster,
          no metrics - a fast regression test for the reasoning, run in CI.
  chaos   the real thing: for each experiment, apply a Chaos Mesh manifest (or an app-level /chaos fault) to
          the kind cluster, wait, run the agent, remove the fault, cool down. Because the fault was injected
          by us, the root cause is known exactly.

Scores: top-1 service, top-3 service, top-1 category, mean confidence when right vs wrong (calibration),
each with a 95% Wilson interval. Results are appended to a JSONL file so runs can be resumed.
"""

from __future__ import annotations

import json
import math
import os
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml

from .graph import build

SYNTH_CATEGORY = {"db_pool_exhausted": "resource_exhaustion", "oom_restart": "crash_restart",
                  "dependency_timeout": "dependency_failure", "bad_config": "config_error",
                  "cpu_saturation": "cpu_saturation"}


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    if n == 0:
        return (0.0, 0.0)
    p = k / n
    d = 1 + z * z / n
    c = p + z * z / (2 * n)
    r = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return ((c - r) / d, (c + r) / d)


def score(report, truth_service: str, truth_category: str | None) -> dict:
    ranked = [h.root_cause_service for h in report.hypotheses]
    return {"predicted": ranked[0] if ranked else None, "predicted_category": report.category,
            "confidence": report.confidence, "top1": bool(ranked) and ranked[0] == truth_service,
            "top3": truth_service in ranked[:3],
            "category_ok": truth_category is None or report.category == truth_category}


def summarize(rows: list[dict]) -> dict:
    n = len(rows)
    out = {"n": n}
    for key in ("top1", "top3", "category_ok"):
        k = sum(r[key] for r in rows)
        lo, hi = wilson(k, n)
        out[key] = {"rate": k / n if n else 0.0, "k": k, "ci95": [round(lo, 3), round(hi, 3)]}
    right = [r["confidence"] for r in rows if r["top1"]]
    wrong = [r["confidence"] for r in rows if not r["top1"]]
    out["mean_confidence_when_right"] = sum(right) / len(right) if right else None
    out["mean_confidence_when_wrong"] = sum(wrong) / len(wrong) if wrong else None
    by_fault: dict[str, list[bool]] = {}
    for r in rows:
        by_fault.setdefault(r["fault"], []).append(r["top1"])
    out["top1_by_fault"] = {f: f"{sum(v)}/{len(v)}" for f, v in sorted(by_fault.items())}
    return out


def _run_agent(symptom: str, start: str, end: str, incident_id: str, services=None):
    graph = build()  # no checkpointer needed: auto_approve=False never interrupts
    state = graph.invoke({"symptom": symptom, "start": start, "end": end, "incident_id": incident_id,
                          "services": services, "auto_approve": False})
    return state["report"]


# ------------------------------------------------------------------------------------------- replay

def replay(data_dir: str | Path, out: str | Path) -> dict:
    """Offline eval on LogLens synthetic incidents (sets LOGLENS_MCP=inprocess)."""
    from loglens import server
    from loglens.backends.file import FileBackend

    data_dir = Path(data_dir)
    truth = json.loads((data_dir / "incidents.json").read_text())
    server.set_backend(FileBackend(data_dir / "logs.jsonl", data_dir / "deploys.jsonl"))
    os.environ["LOGLENS_MCP"] = "inprocess"
    rows = []
    for inc in truth["incidents"]:
        s = datetime.fromisoformat(inc["start"])
        e = min(datetime.fromisoformat(inc["end"]), s + timedelta(minutes=10))
        rep = _run_agent("error rate alert firing on the gateway", (s - timedelta(minutes=2)).isoformat(),
                         e.isoformat(), inc["id"])
        rows.append({"id": inc["id"], "fault": inc["fault_type"], "truth": inc["root_service"],
                     "generated_by": rep.generated_by,
                     **score(rep, inc["root_service"], SYNTH_CATEGORY.get(inc["fault_type"]))})
    Path(out).parent.mkdir(parents=True, exist_ok=True)
    Path(out).write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    return {"synthetic": True, **summarize(rows)}


# -------------------------------------------------------------------------------------------- chaos

def _kubectl(*args: str, stdin: str | None = None) -> str:
    r = subprocess.run(["kubectl", *args], input=stdin, capture_output=True, text=True, check=True)
    return r.stdout


def _render(template_path: Path, exp: dict) -> str:
    text = template_path.read_text()
    for k, v in {**exp.get("params", {}), "name": exp["id"], "service": exp["service"],
                 "duration": f"{exp['duration_s']}s", "namespace": exp.get("namespace", "shop")}.items():
        text = text.replace("{{" + k + "}}", str(v))
    return text


def chaos(experiments_file: str | Path, out: str | Path, *, chaos_dir: str | Path = "deploy/chaos",
          only: list[str] | None = None, cooldown_s: int = 180) -> dict:
    spec = yaml.safe_load(Path(experiments_file).read_text())
    done = set()
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    if out.exists():
        done = {json.loads(line)["id"] for line in out.read_text().splitlines() if line.strip()}
    for exp in spec["experiments"]:
        if exp["id"] in done or (only and exp["id"] not in only):
            continue
        t_start = datetime.now(timezone.utc)
        manifest = None
        if exp["kind"] == "app":
            # app-level fault via the service's /chaos endpoint, called from inside every pod of the service
            ns = exp.get("namespace", "shop")
            body = json.dumps({"fault": exp["fault"], "seconds": exp["duration_s"]})
            code = ("import urllib.request as u; u.urlopen(u.Request('http://localhost:8000/chaos', "
                    f"data={body!r}.encode(), headers={{'content-type': 'application/json'}}))")
            pods = _kubectl("get", "pods", "-n", ns, "-l", f"app={exp['service']}", "-o", "name").split()
            for pod in pods:
                _kubectl("exec", "-n", ns, pod, "--", "python", "-c", code)
        else:
            manifest = _render(Path(chaos_dir) / f"{exp['kind']}.yaml", exp)
            _kubectl("apply", "-f", "-", stdin=manifest)
        time.sleep(exp.get("observe_s", min(exp["duration_s"], 240)))
        t_end = datetime.now(timezone.utc)
        try:
            rep = _run_agent(exp.get("symptom", "error/latency alert firing on the gateway"),
                             (t_start - timedelta(minutes=1)).isoformat(), t_end.isoformat(), exp["id"])
            row = {"id": exp["id"], "fault": exp["fault"], "truth": exp["service"], "generated_by": rep.generated_by,
                   **score(rep, exp["service"], exp.get("category"))}
        finally:
            if manifest:
                _kubectl("delete", "-f", "-", "--ignore-not-found", stdin=manifest)
        with out.open("a") as fh:
            fh.write(json.dumps(row) + "\n")
        print(f"{exp['id']}: truth={exp['service']} predicted={row['predicted']} top1={row['top1']}")
        time.sleep(cooldown_s)
    rows = [json.loads(line) for line in out.read_text().splitlines() if line.strip()]
    return summarize(rows)
