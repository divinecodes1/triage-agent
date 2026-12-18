"""NIM backend tests against a mocked OpenAI-compatible endpoint (no network, no API key)."""

import json

import httpx
import pytest

from triage import hypothesize as H
from triage import nim
from triage.models import Evidence, HypothesisSet

EVIDENCE = [Evidence(id="L1", source="logs", service="payments", summary="call to payments timed out"),
            Evidence(id="D1", source="deploys", service="payments", summary="deploy payments v2")]
GOOD = {"hypotheses": [{"root_cause_service": "payments", "category": "dependency_failure",
                        "description": "payments timed out after its deploy", "confidence": 0.7,
                        "evidence_ids": ["L1", "D1", "X9"]}],
        "missing_data": ["payments CPU metrics"]}


def _client(content: str, seen: list | None = None) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": content}}]})
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_structured_output_and_guided_json(monkeypatch):
    monkeypatch.setenv("NVIDIA_API_KEY", "test")
    seen: list = []
    hs = nim.chat_structured("sys", "user", HypothesisSet, client=_client(json.dumps(GOOD), seen))
    assert hs.hypotheses[0].root_cause_service == "payments"
    body = seen[0]
    assert body["model"] == nim.DEFAULT_MODEL
    assert body["nvext"]["guided_json"]["title"] == "HypothesisSet"


def test_fenced_json_is_accepted(monkeypatch):
    monkeypatch.setenv("NVIDIA_API_KEY", "test")
    text = "Here is the analysis:\n```json\n" + json.dumps(GOOD) + "\n```"
    assert nim.chat_structured("s", "u", HypothesisSet, client=_client(text)).missing_data


def test_invalid_output_raises(monkeypatch):
    monkeypatch.setenv("NVIDIA_API_KEY", "test")
    with pytest.raises(RuntimeError):
        nim.chat_structured("s", "u", HypothesisSet, client=_client('{"hypotheses": "nope"}'))


def test_hosted_endpoint_needs_key(monkeypatch):
    monkeypatch.delenv("NVIDIA_API_KEY", raising=False)
    monkeypatch.delenv("NIM_BASE_URL", raising=False)
    with pytest.raises(RuntimeError, match="NVIDIA_API_KEY"):
        nim.chat_structured("s", "u", HypothesisSet)


def test_nim_mode_validates_cited_evidence(monkeypatch):
    monkeypatch.setenv("TRIAGE_HYPOTHESIZER", "nim")
    monkeypatch.setattr(nim, "chat_structured", lambda *a, **k: HypothesisSet.model_validate(GOOD))
    hs, model, dropped = H.hypothesize("5xx on checkout", EVIDENCE, {"checkout": ["payments"]})
    assert model.startswith("nim:")
    assert dropped == ["X9"] and hs.hypotheses[0].evidence_ids == ["L1", "D1"]


def test_auto_falls_back_to_heuristic_when_nim_fails(monkeypatch):
    monkeypatch.setenv("TRIAGE_HYPOTHESIZER", "auto")
    monkeypatch.setenv("TRIAGE_LLM", "nim")
    monkeypatch.delenv("NVIDIA_API_KEY", raising=False)
    monkeypatch.delenv("NIM_BASE_URL", raising=False)
    _, model, _ = H.hypothesize("5xx on checkout", EVIDENCE, {"checkout": ["payments"]})
    assert model == "heuristic"
