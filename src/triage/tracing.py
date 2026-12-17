"""OpenTelemetry tracing for every graph node, exported to Langfuse (or any OTLP backend).

Langfuse accepts OTLP at {LANGFUSE_HOST}/api/public/otel with basic auth (public key : secret key), so
one OTel setup covers both "agent traces in Langfuse" and "spans in your normal tracing backend".
  LANGFUSE_PUBLIC_KEY, LANGFUSE_SECRET_KEY, LANGFUSE_HOST (default https://cloud.langfuse.com)
  or OTEL_EXPORTER_OTLP_ENDPOINT for a generic collector.
Without either, spans are created but not exported (no-op cost).
"""

from __future__ import annotations

import base64
import functools
import json
import os

from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

_configured = False


def setup() -> None:
    global _configured
    if _configured:
        return
    _configured = True
    provider = TracerProvider(resource=Resource.create({"service.name": "triage-agent"}))
    exporter = None
    if os.getenv("LANGFUSE_PUBLIC_KEY") and os.getenv("LANGFUSE_SECRET_KEY"):
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

        host = os.getenv("LANGFUSE_HOST", "https://cloud.langfuse.com").rstrip("/")
        token = base64.b64encode(f"{os.environ['LANGFUSE_PUBLIC_KEY']}:{os.environ['LANGFUSE_SECRET_KEY']}".encode()).decode()
        exporter = OTLPSpanExporter(endpoint=f"{host}/api/public/otel/v1/traces",
                                    headers={"Authorization": f"Basic {token}"})
    elif os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT"):
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

        exporter = OTLPSpanExporter()
    if exporter:
        provider.add_span_processor(BatchSpanProcessor(exporter))
    trace.set_tracer_provider(provider)


def tracer():
    setup()
    return trace.get_tracer("triage-agent")


def _short(v, n=4000) -> str:
    s = v if isinstance(v, str) else json.dumps(v, default=str)
    return s if len(s) <= n else s[:n] + "…"


def traced(name: str):
    """Decorator for LangGraph nodes: one span per node with input/output summaries."""

    def deco(fn):
        @functools.wraps(fn)
        def wrapper(state, *a, **kw):
            with tracer().start_as_current_span(f"node.{name}") as span:
                span.set_attribute("triage.incident_id", state.get("incident_id", ""))
                span.set_attribute("langfuse.observation.input", _short({k: state.get(k) for k in ("symptom", "start", "end")}))
                out = fn(state, *a, **kw)
                if isinstance(out, dict):
                    span.set_attribute("triage.output_keys", ",".join(out))
                    if "evidence" in out:
                        span.set_attribute("triage.evidence_count", len(out["evidence"]))
                    if "source_errors" in out and out["source_errors"]:
                        span.set_attribute("triage.source_errors", _short(out["source_errors"], 1000))
                    if "hypotheses" in out:
                        span.set_attribute("langfuse.observation.output", _short(out["hypotheses"].model_dump()))
                        span.set_attribute("gen_ai.request.model", out.get("hypothesizer", ""))
                return out
        return wrapper
    return deco
