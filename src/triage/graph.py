"""The triage workflow as a LangGraph StateGraph.

  intake ─┬─ gather_logs (LogLens MCP) ──┐
          ├─ gather_metrics (Prometheus) ─┼─ hypothesize ─ check_known_issues ─ write_report ─ approval ─┬─ create_ticket
          └─ gather_perf (FrameScope) ────┘                                                         └─ END (rejected / eval)

`approval` calls langgraph.types.interrupt(): the run pauses with the RCA report and ticket draft, its
state is checkpointed (SQLite), and it resumes only with Command(resume={"approved": ..., "reviewer": ...}).
No ticket is ever created without that.
"""

from __future__ import annotations

import os
import uuid
from datetime import datetime, timedelta, timezone

import yaml
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from . import tickets
from .hypothesize import hypothesize
from .models import RCAReport, TriageState
from .sources import http_apis, loglens, prometheus
from .tracing import traced

DEFAULT_GRAPH = {"gateway": ["orders"], "orders": ["inventory", "payments"], "payments": ["notifications"],
                 "inventory": [], "notifications": []}


def call_graph() -> dict[str, list[str]]:
    p = os.getenv("TRIAGE_CALL_GRAPH")
    return yaml.safe_load(open(p)) if p else DEFAULT_GRAPH


def _parse(s: str | None, now: datetime) -> datetime:
    if not s or s == "now":
        return now
    s = s.strip()
    if s.startswith("-") and s[-1] in "smhd":
        unit = {"s": "seconds", "m": "minutes", "h": "hours", "d": "days"}[s[-1]]
        return now - timedelta(**{unit: int(s[1:-1])})
    d = datetime.fromisoformat(s.replace("Z", "+00:00"))
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


@traced("intake")
def intake(state: TriageState) -> dict:
    now = datetime.now(timezone.utc)
    end = _parse(state.get("end"), now)
    start = _parse(state.get("start") or "-30m", end)          # relative start counts back from `end`
    dur = end - start
    b_end = _parse(state.get("baseline_end"), start) if state.get("baseline_end") else start - timedelta(minutes=5)
    b_start = (_parse(state.get("baseline_start"), b_end) if state.get("baseline_start")
               else b_end - max(dur, timedelta(minutes=30)))
    return {"incident_id": state.get("incident_id") or f"inc-{now:%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:4]}",
            "start": start.isoformat(), "end": end.isoformat(),
            "baseline_start": b_start.isoformat(), "baseline_end": b_end.isoformat()}


@traced("gather_logs")
def gather_logs(state: TriageState) -> dict:
    try:
        ev, errs = loglens.gather(state["start"], state["end"], state["baseline_start"], state["baseline_end"],
                                  state.get("services"))
    except Exception as exc:  # noqa: BLE001 - a dead source is reported, not fatal
        ev, errs = [], [f"loglens: {type(exc).__name__}: {exc}"]
    return {"evidence": ev, "source_errors": errs}


@traced("gather_metrics")
def gather_metrics(state: TriageState) -> dict:
    if os.getenv("PROMETHEUS_URL") is None and os.getenv("TRIAGE_REQUIRE_PROMETHEUS") != "1":
        return {"evidence": [], "source_errors": ["prometheus: PROMETHEUS_URL not set (skipped)"]}
    ev, errs = prometheus.gather(*(datetime.fromisoformat(state[k]) for k in
                                   ("start", "end", "baseline_start", "baseline_end")))
    return {"evidence": ev, "source_errors": errs}


@traced("gather_perf")
def gather_perf(state: TriageState) -> dict:
    ev, errs = http_apis.framescope_regressions()
    return {"evidence": ev, "source_errors": errs}


@traced("hypothesize")
def hypothesize_node(state: TriageState) -> dict:
    evidence = sorted(state.get("evidence", []), key=lambda e: (e.source, len(e.id), e.id))
    hs, by, dropped = hypothesize(state["symptom"], evidence, call_graph(), state.get("services"))
    if dropped:
        hs.missing_data.append(f"(dropped invalid evidence refs: {', '.join(dropped)})")
    return {"hypotheses": hs, "hypothesizer": by}


@traced("check_known_issues")
def check_known_issues(state: TriageState) -> dict:
    qs = [f"{h.root_cause_service} {h.category.replace('_', ' ')}: {h.description}" for h in state["hypotheses"].hypotheses[:2]]
    matches, errs = http_apis.known_issues(qs)
    return {"known_issues": matches, "source_errors": errs}


@traced("write_report")
def write_report(state: TriageState) -> dict:
    hs = state["hypotheses"]
    top = hs.hypotheses[0]
    ev_ids = {e.id for e in state.get("evidence", [])}
    ref_errors = [m for m in hs.missing_data if m.startswith("(dropped")]
    actions = []
    if any(e.source == "deploys" and e.service == top.root_cause_service and e.data.get("suspicious")
           for e in state.get("evidence", [])):
        actions.append(f"Consider rolling back the most recent {top.root_cause_service} deploy.")
    actions.append(f"Inspect {top.root_cause_service} logs/traces for the cited evidence: "
                   f"{', '.join(i for i in top.evidence_ids if i in ev_ids) or 'n/a'}.")
    if any(k.status == "fixed" for k in state.get("known_issues", [])):
        actions.append("A matching known issue is marked fixed; check whether the fix version is deployed.")
    srcs = sorted({e.source for e in state.get("evidence", [])})
    report = RCAReport(
        incident_id=state["incident_id"],
        title=f"[RCA] {top.root_cause_service}: {top.category.replace('_', ' ')} ({state['symptom'][:60]})",
        window={"start": state["start"], "end": state["end"], "baseline_start": state["baseline_start"],
                "baseline_end": state["baseline_end"]},
        symptom=state["symptom"], root_cause_service=top.root_cause_service, category=top.category,
        confidence=top.confidence, summary=top.description, hypotheses=hs.hypotheses,
        evidence=state.get("evidence", []), known_issues=state.get("known_issues", []),
        recommended_actions=actions,
        missing_data=[m for m in hs.missing_data if not m.startswith("(dropped")] +
                     [f"source unavailable: {e}" for e in state.get("source_errors", [])],
        generated_by=f"{state.get('hypothesizer')} over {', '.join(srcs) or 'no'} evidence",
        evidence_ref_errors=ref_errors)
    return {"report": report}


@traced("approval")
def approval(state: TriageState) -> dict:
    auto = state.get("auto_approve")
    if auto is False:
        return {"approval": {"approved": False, "reviewer": "eval-mode", "note": "tickets disabled"}}
    decision = interrupt({"incident_id": state["incident_id"], "title": state["report"].title,
                          "report_markdown": state["report"].markdown(),
                          "question": "Create a ticket for this RCA? Resume with {'approved': bool, 'reviewer': str, 'note': str}"})
    if not isinstance(decision, dict) or "approved" not in decision or not decision.get("reviewer"):
        return {"approval": {"approved": False, "reviewer": None, "note": f"invalid approval payload: {decision!r}"}}
    return {"approval": {"approved": bool(decision["approved"]), "reviewer": decision["reviewer"],
                         "note": decision.get("note", "")}}


@traced("create_ticket")
def create_ticket(state: TriageState) -> dict:
    return {"ticket": tickets.create(state["report"], state["approval"])}


def build(checkpointer=None):
    g = StateGraph(TriageState)
    for name, fn in [("intake", intake), ("gather_logs", gather_logs), ("gather_metrics", gather_metrics),
                     ("gather_perf", gather_perf), ("hypothesize", hypothesize_node),
                     ("check_known_issues", check_known_issues), ("write_report", write_report),
                     ("approval", approval), ("create_ticket", create_ticket)]:
        g.add_node(name, fn)
    g.add_edge(START, "intake")
    for src in ("gather_logs", "gather_metrics", "gather_perf"):
        g.add_edge("intake", src)
    g.add_edge(["gather_logs", "gather_metrics", "gather_perf"], "hypothesize")  # waits for all three
    g.add_edge("hypothesize", "check_known_issues")
    g.add_edge("check_known_issues", "write_report")
    g.add_edge("write_report", "approval")
    g.add_conditional_edges("approval", lambda s: "create_ticket" if s["approval"]["approved"] else END,
                            ["create_ticket", END])
    g.add_edge("create_ticket", END)
    return g.compile(checkpointer=checkpointer)
