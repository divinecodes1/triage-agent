"""Turn evidence into ranked root-cause hypotheses.

Two implementations, so the eval can compare them:
  heuristic  follow "blame" edges (orders logs "call to payments timed out" -> blame payments) down to the
             deepest erroring service, plus deploy and metric signals; category from keyword rules.
  claude     Claude reads the same evidence list and returns a HypothesisSet (structured output).
  nim        the same prompt sent to an NVIDIA NIM endpoint (Nemotron by default; see nim.py).
             Evidence ids cited by either LLM are validated; invalid ones are dropped and reported.
TRIAGE_HYPOTHESIZER = claude | nim | heuristic | auto (the LLM named by TRIAGE_LLM, default claude,
falling back to heuristic on error).
"""

from __future__ import annotations

import json
import logging
import os
import re
from collections import defaultdict

from .models import Category, Evidence, Hypothesis, HypothesisSet

log = logging.getLogger(__name__)
MODEL = os.getenv("TRIAGE_MODEL", "claude-opus-5-5")

CATEGORY_RULES: list[tuple[str, Category]] = [
    (r"oomkilled|exit code 137|outofmemory|container restarted|back-off restarting", "crash_restart"),
    (r"pool exhausted|too many connections|disk full|no space left", "resource_exhaustion"),
    (r"config|nullpointer|missing key|invalid value", "config_error"),
    (r"event loop lag|cpu throttl|health check .* took", "cpu_saturation"),
    (r"redis|circuit breaker|kafka|database .* unavailable", "dependency_failure"),
    (r"connection reset|no route to host|packet loss|dns", "network"),
]


def categorize(texts: list[str], metric_names: set[str]) -> Category:
    blob = " ".join(texts).lower()
    for pat, cat in CATEGORY_RULES:
        if re.search(pat, blob):
            return cat
    if "restarts" in metric_names:
        return "crash_restart"
    if "cpu_cores" in metric_names:
        return "cpu_saturation"
    if "p95_latency_s" in metric_names and "error_ratio" not in metric_names:
        return "network"
    if "error_ratio" in metric_names:
        return "http_errors"
    return "unknown"


def heuristic(evidence: list[Evidence], services: list[str] | None = None) -> HypothesisSet:
    own = defaultdict(float)          # errors a service logs about itself
    blame_in = defaultdict(float)     # errors other services log about it
    blame_out = defaultdict(float)
    texts = defaultdict(list)
    refs = defaultdict(list)
    metrics = defaultdict(set)
    deploy = defaultdict(float)
    for e in evidence:
        if e.source == "logs" and "count" in e.data and "template" in e.data and e.service:  # clusters only
            cnt = float(e.data["count"])
            edges = e.data.get("blame_edges") or []
            if edges:  # "caller says callee failed": evidence against the callee, not the caller
                for caller, callee, n in edges:
                    blame_in[callee] += n
                    blame_out[caller] += n
                    refs[callee].append(e.id)
            else:
                own[e.service] += cnt
                texts[e.service].append(e.data["template"])
                refs[e.service].append(e.id)
        elif e.source == "deploys" and e.data.get("suspicious") and e.service:
            deploy[e.service] += 1
            refs[e.service].append(e.id)
        elif e.source == "metrics" and e.service:
            metrics[e.service].add(e.data.get("metric", ""))
            refs[e.service].append(e.id)
    cands = set(own) | set(blame_in) | set(deploy) | set(metrics)
    if services:
        cands &= set(services)
    if not cands:
        return HypothesisSet(hypotheses=[Hypothesis(root_cause_service="unknown", category="unknown",
                                                    description="No error, deploy or metric signal found.",
                                                    confidence=0.0, evidence_ids=[])],
                             missing_data=["logs for the incident window"])
    total = sum(own.values()) + sum(blame_in.values()) + 1.0
    score = {}
    for s in cands:
        # blame that is passed further down the chain does not count; victims shed score
        score[s] = (own[s] + blame_in[s] - 0.8 * blame_out[s]) / total + 0.6 * deploy[s] \
            + 0.15 * len(metrics[s] & {"restarts", "cpu_cores", "p95_latency_s"})
    ranked = sorted(cands, key=lambda s: score[s], reverse=True)
    pos = [max(score[s], 0.0) + 1e-3 for s in ranked]
    hyps = []
    for s, p in list(zip(ranked, pos))[:3]:
        cat = categorize(texts[s], metrics[s])
        if cat == "unknown" and blame_in[s] > 0 and own[s] == 0:
            cat = "network"  # callers time out but the service itself logs nothing
        hyps.append(Hypothesis(
            root_cause_service=s, category=cat, confidence=round(p / sum(pos), 3),
            description=f"{s}: own errors {own[s]:.0f}, blamed by callers {blame_in[s]:.0f}, blames others "
                        f"{blame_out[s]:.0f}, suspicious deploys {deploy[s]:.0f}, anomalous metrics "
                        f"{sorted(metrics[s]) or 'none'}.",
            evidence_ids=sorted(set(refs[s]))[:8]))
    return HypothesisSet(hypotheses=hyps, missing_data=[])


SYSTEM = """You are an SRE doing root-cause analysis for a microservice system. You get a symptom, the
service call graph, and a numbered list of evidence (log clusters, new-vs-baseline log templates, deploys,
metrics, perf regressions). Produce 1-4 ranked root-cause hypotheses.

How to reason:
- The loudest service is often a victim. Errors like "call to X timed out" or "upstream X returned 503"
  point AT X; follow them down the call graph to the deepest service that has its own problem.
- A service whose callers time out but which logs no errors of its own suggests network latency/loss,
  CPU starvation, or a hang - check its latency, CPU and restart metrics.
- A deploy of the root-cause service shortly before the errors start is strong supporting evidence;
  a deploy of an unrelated service is not.
- Restarts / exit code 137 / OOMKilled -> crash_restart. Pool exhaustion -> resource_exhaustion.
  Bad config / NullPointerException right after a deploy -> config_error.
- Cite only evidence ids from the list. Confidence is your probability that the hypothesis is the root cause;
  confidences across hypotheses should sum to at most 1. If evidence is thin, say so via low confidence and
  missing_data rather than guessing."""


def _evidence_text(evidence: list[Evidence]) -> str:
    return "\n".join(f"[{e.id}] ({e.source}{', ' + e.service if e.service else ''}) {e.summary}" for e in evidence)


def claude(symptom: str, evidence: list[Evidence], call_graph: dict[str, list[str]]) -> HypothesisSet:
    import anthropic

    client = anthropic.Anthropic()
    prompt = (f"Symptom: {symptom}\n\nCall graph (caller -> callees):\n{json.dumps(call_graph)}\n\n"
              f"Evidence:\n{_evidence_text(evidence)}")
    resp = client.beta.messages.parse(
        model=MODEL, max_tokens=16000,
        betas=["server-side-fallback-2026-07-01"], fallbacks="default",
        output_config={"effort": "high"},
        system=SYSTEM, messages=[{"role": "user", "content": prompt}], output_format=HypothesisSet)
    if resp.stop_reason == "refusal":
        raise RuntimeError("model declined")
    if resp.parsed_output is None:
        raise RuntimeError(f"no parsed output (stop_reason={resp.stop_reason})")
    return resp.parsed_output


def nim(symptom: str, evidence: list[Evidence], call_graph: dict[str, list[str]]) -> HypothesisSet:
    from . import nim as nim_backend

    prompt = (f"Symptom: {symptom}\n\nCall graph (caller -> callees):\n{json.dumps(call_graph)}\n\n"
              f"Evidence:\n{_evidence_text(evidence)}")
    return nim_backend.chat_structured(SYSTEM, prompt, HypothesisSet, max_tokens=8000)


def validate_refs(hs: HypothesisSet, evidence: list[Evidence]) -> list[str]:
    """Drop evidence ids that don't exist; clamp and normalise confidences. Returns the dropped ids."""
    ids = {e.id for e in evidence}
    dropped = []
    for h in hs.hypotheses:
        bad = [i for i in h.evidence_ids if i not in ids]
        dropped += bad
        h.evidence_ids = [i for i in h.evidence_ids if i in ids]
        h.confidence = min(max(h.confidence, 0.0), 1.0)
    s = sum(h.confidence for h in hs.hypotheses)
    if s > 1.0:
        for h in hs.hypotheses:
            h.confidence = round(h.confidence / s, 3)
    return dropped


def hypothesize(symptom: str, evidence: list[Evidence], call_graph: dict[str, list[str]],
                services: list[str] | None = None) -> tuple[HypothesisSet, str, list[str]]:
    mode = os.getenv("TRIAGE_HYPOTHESIZER", "auto").lower()
    llm = mode if mode in ("claude", "nim") else os.getenv("TRIAGE_LLM", "claude").lower()
    if mode in ("claude", "nim", "auto"):
        try:
            if llm == "nim":
                from . import nim as nim_backend
                hs, name = nim(symptom, evidence, call_graph), f"nim:{nim_backend.model_name()}"
            else:
                hs, name = claude(symptom, evidence, call_graph), MODEL
            return hs, name, validate_refs(hs, evidence)
        except Exception as exc:  # noqa: BLE001
            if mode != "auto":
                raise
            log.warning("%s hypothesizer unavailable (%s: %s); using heuristic", llm, type(exc).__name__, exc)
    hs = heuristic(evidence, services)
    return hs, "heuristic", validate_refs(hs, evidence)
