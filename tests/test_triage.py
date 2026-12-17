import os
from datetime import timedelta

import pytest

os.environ["TRIAGE_HYPOTHESIZER"] = "heuristic"
os.environ["LOGLENS_MCP"] = "inprocess"
os.environ.pop("PROMETHEUS_URL", None)
os.environ.pop("ISSUEMEMORY_URL", None)
os.environ.pop("FRAMESCOPE_URL", None)

from langgraph.checkpoint.memory import InMemorySaver  # noqa: E402
from langgraph.types import Command  # noqa: E402

from triage import evaluation  # noqa: E402
from triage.graph import build  # noqa: E402
from triage.hypothesize import heuristic, validate_refs  # noqa: E402
from triage.models import Evidence, Hypothesis, HypothesisSet  # noqa: E402


def cl(i, svc, template, count, blames=None):
    edges = [(svc, blames, count)] if blames else []
    return Evidence(id=f"L{i}", source="logs", service=svc, summary=template,
                    data={"count": count, "template": template, "services": {svc: count}, "blame_edges": edges})


def test_blame_edges_from_wildcard_breakdown():
    from triage.sources.loglens import blame_edges

    c = {"template": "call to <*> timed out after <NUM>ms (req <HEX>)", "count": 30,
         "services": {"orders": 20, "gateway": 10},
         "param_breakdown": [{"service": "orders", "value": "payments", "count": 20},
                             {"service": "gateway", "value": "orders", "count": 10}]}
    assert blame_edges(c) == [("orders", "payments", 20), ("gateway", "orders", 10)]
    assert blame_edges({"template": "upstream inventory returned 503", "count": 5, "services": {"orders": 5}}) ==         [("orders", "inventory", 5)]


def test_heuristic_follows_blame_to_deepest_service():
    ev = [cl(1, "gateway", "upstream orders returned 502", 900, "orders"),
          cl(2, "orders", "call to payments timed out after <NUM>ms", 600, "payments"),
          cl(3, "payments", "db connection pool exhausted (active=<NUM>, max=<NUM>)", 150)]
    top = heuristic(ev).hypotheses[0]
    assert top.root_cause_service == "payments"
    assert top.category == "resource_exhaustion"


def test_heuristic_silent_victim_is_network():
    ev = [cl(1, "gateway", "upstream orders returned 504", 500, "orders"),
          cl(2, "orders", "call to inventory timed out after <NUM>ms", 400, "inventory")]
    top = heuristic(ev).hypotheses[0]
    assert top.root_cause_service == "inventory" and top.category == "network"


def test_deploy_signal_breaks_ties():
    ev = [cl(1, "orders", "NullPointerException at ProviderClient", 100),
          cl(2, "inventory", "low stock warning storm", 100),
          Evidence(id="D1", source="deploys", service="orders", summary="deploy", data={"suspicious": True})]
    top = heuristic(ev).hypotheses[0]
    assert top.root_cause_service == "orders" and top.category == "config_error"


def test_validate_refs_drops_unknown_and_normalises():
    hs = HypothesisSet(missing_data=[], hypotheses=[
        Hypothesis(root_cause_service="a", category="network", description="", confidence=0.9, evidence_ids=["L1", "X9"]),
        Hypothesis(root_cause_service="b", category="network", description="", confidence=0.6, evidence_ids=[])])
    dropped = validate_refs(hs, [Evidence(id="L1", source="logs", summary="")])
    assert dropped == ["X9"] and hs.hypotheses[0].evidence_ids == ["L1"]
    assert sum(h.confidence for h in hs.hypotheses) <= 1.0001


@pytest.fixture(scope="module")
def synth(tmp_path_factory):
    from loglens import server, synth
    from loglens.backends.file import FileBackend

    d = tmp_path_factory.mktemp("synth")
    truth = synth.generate(d, hours=4, n_incidents=4, seed=21, rate_scale=0.4)
    server.set_backend(FileBackend(d / "logs.jsonl", d / "deploys.jsonl"))
    return d, truth


def _inputs(inc, **kw):
    from datetime import datetime

    s = datetime.fromisoformat(inc["start"])
    return {"symptom": "5xx alert on gateway", "start": (s - timedelta(minutes=2)).isoformat(),
            "end": (s + timedelta(minutes=8)).isoformat(), "incident_id": inc["id"], **kw}


def test_graph_pauses_for_approval_then_files_ticket(synth, tmp_path, monkeypatch):
    monkeypatch.setenv("TRIAGE_TICKET_DIR", str(tmp_path / "tickets"))
    _, truth = synth
    g = build(InMemorySaver())
    cfg = {"configurable": {"thread_id": "t1"}}
    g.invoke(_inputs(truth["incidents"][0]), cfg)
    st = g.get_state(cfg)
    assert st.interrupts, "must pause before creating a ticket"
    assert "report" in st.values and "ticket" not in st.values
    assert not (tmp_path / "tickets").exists()
    g.invoke(Command(resume={"approved": True, "reviewer": "tester", "note": "lgtm"}), cfg)
    ticket = g.get_state(cfg).values["ticket"]
    assert ticket["system"] == "dryrun" and "Approved by tester" in open(ticket["url"], encoding="utf-8").read()


def test_rejection_and_bad_payload_create_no_ticket(synth, tmp_path, monkeypatch):
    monkeypatch.setenv("TRIAGE_TICKET_DIR", str(tmp_path / "tickets"))
    _, truth = synth
    g = build(InMemorySaver())
    for tid, resume in (("r1", {"approved": False, "reviewer": "x"}), ("r2", {"approved": True})):
        cfg = {"configurable": {"thread_id": tid}}
        g.invoke(_inputs(truth["incidents"][1]), cfg)
        g.invoke(Command(resume=resume), cfg)
        v = g.get_state(cfg).values
        assert "ticket" not in v and v["approval"]["approved"] is False
    assert not (tmp_path / "tickets").exists()


def test_report_cites_only_existing_evidence(synth):
    _, truth = synth
    st = build().invoke(_inputs(truth["incidents"][2], auto_approve=False))
    rep = st["report"]
    ids = {e.id for e in rep.evidence}
    assert rep.evidence and all(i in ids for h in rep.hypotheses for i in h.evidence_ids)
    assert any("prometheus" in m for m in rep.missing_data)  # unavailable source is surfaced, not hidden
    assert rep.markdown().startswith("# [RCA]")


def test_replay_eval_runs_and_scores(synth, tmp_path):
    d, _ = synth
    res = evaluation.replay(d, tmp_path / "replay.jsonl")
    assert res["n"] == 4 and res["synthetic"] is True
    assert 0 <= res["top1"]["rate"] <= 1 and res["top1"]["ci95"][0] <= res["top1"]["rate"]


def test_wilson():
    lo, hi = evaluation.wilson(39, 50)
    assert 0.64 < lo < 0.66 and 0.86 < hi < 0.88
