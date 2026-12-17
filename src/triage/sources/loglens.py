"""LogLens over MCP.

LOGLENS_MCP selects the transport:
  http://localhost:8765/mcp     streamable HTTP (loglens-mcp --http)
  stdio                          spawn `loglens-mcp` as a subprocess
  inprocess                      import loglens.server directly (tests, offline replay)
"""

from __future__ import annotations

import asyncio
import os
import re

from fastmcp import Client

from ..models import Evidence

UPSTREAM = re.compile(r"(?:upstream|call to)\s+([a-z][\w-]*|<\*>)", re.I)


def _client() -> Client:
    target = os.getenv("LOGLENS_MCP", "http://localhost:8765/mcp")
    if target == "inprocess":
        from loglens.server import mcp

        return Client(mcp)
    if target == "stdio":
        return Client({"mcpServers": {"loglens": {"command": "loglens-mcp", "args": []}}})
    return Client(target)


async def _call_all(calls: list[tuple[str, dict]]) -> list[dict | Exception]:
    out: list[dict | Exception] = []
    async with _client() as c:
        for name, args in calls:
            try:
                r = await c.call_tool(name, args)
                out.append(r.data if r.data is not None else r.structured_content)
            except Exception as exc:  # noqa: BLE001 - one failing tool must not sink the triage
                out.append(exc)
    return out


def gather(start: str, end: str, baseline_start: str, baseline_end: str, services: list[str] | None) -> tuple[list[Evidence], list[str]]:
    svc = {"services": services} if services else {}
    calls = [
        ("error_timeline", {"start": baseline_start, "end": end, "bucket": "1min", **svc}),
        ("cluster_errors", {"start": start, "end": end, "top": 12, **svc}),
        ("correlate_with_deploys", {"start": baseline_start, "end": end, "window_minutes": 15, **svc}),
        ("compare_windows", {"incident_start": start, "incident_end": end, "baseline_start": baseline_start,
                             "baseline_end": baseline_end, "top": 12, **svc}),
    ]
    results = asyncio.run(_call_all(calls))
    return to_evidence(dict(zip([c[0] for c in calls], results)))


def blame_edges(c: dict) -> list[tuple[str, str, int]]:
    """(caller, callee, count) for clusters like 'call to X timed out' / 'upstream X returned 503'.

    Drain3 usually turns X into <*>, so the callee comes from LogLens's per-service param_breakdown."""
    m = UPSTREAM.search(c["template"])
    if not m:
        return []
    if m.group(1) != "<*>" and not m.group(1).startswith("<"):
        svc = max(c["services"], key=c["services"].get)
        return [(svc, m.group(1), c["count"])] if m.group(1) != svc else []
    return [(p["service"], p["value"], p["count"]) for p in c.get("param_breakdown", []) if p["service"] != p["value"]]


def to_evidence(r: dict) -> tuple[list[Evidence], list[str]]:
    ev: list[Evidence] = []
    errors = [f"loglens.{k}: {v}" for k, v in r.items() if isinstance(v, Exception)]
    n = 0

    def add(**kw):
        nonlocal n
        n += 1
        ev.append(Evidence(id=f"L{n}", **kw))

    tl = r.get("error_timeline")
    if isinstance(tl, dict) and tl.get("series"):
        totals = {s: sum(v) for s, v in tl["series"].items()}
        add(source="logs", summary="Error counts by service over incident+baseline: "
            + ", ".join(f"{s}={c}" for s, c in sorted(totals.items(), key=lambda x: -x[1])),
            data={"totals": totals, "spikes": tl.get("spikes", [])[:10]})
        for sp in tl.get("spikes", [])[:3]:
            add(source="logs", service=sp["top_service"],
                summary=f"Error spike at {sp['bucket']}: {sp['count']} errors/min (top: {sp['top_service']})", data=sp)

    cl = r.get("cluster_errors")
    if isinstance(cl, dict):
        for c in cl.get("clusters", [])[:8]:
            svc = max(c["services"], key=c["services"].get) if c["services"] else None
            edges = blame_edges(c)
            note = ""
            if edges:
                note = " (" + "; ".join(f"{a} -> {b} x{n}" for a, b, n in edges[:4]) + ")"
            add(source="logs", service=svc,
                summary=f"Error cluster x{c['count']} in {', '.join(c['services'])}: \"{c['template'][:160]}\"{note}; "
                        f"first {c['first_seen'][11:19]}",
                data={"count": c["count"], "services": c["services"], "template": c["template"],
                      "first_seen": c["first_seen"], "trace_ids": c.get("sample_trace_ids", []),
                      "blame_edges": edges})

    cw = r.get("compare_windows")
    if isinstance(cw, dict):
        for t in [t for t in cw.get("templates", []) if t.get("significant") and t["status"] in ("new", "up")][:5]:
            svc = max(t["services"], key=t["services"].get) if t["services"] else None
            add(source="logs", service=svc,
                summary=f"{t['status'].upper()} vs baseline: \"{t['template'][:140]}\" "
                        f"({t['rate_a_per_min']}/min -> {t['rate_b_per_min']}/min, q={t['q_value']:.2g})",
                data=t)

    dp = r.get("correlate_with_deploys")
    d_n = 0
    if isinstance(dp, dict):
        for d in dp.get("deploys", [])[:5]:
            d_n += 1
            flag = "SUSPICIOUS " if d["suspicious"] else ""
            ev.append(Evidence(
                id=f"D{d_n}", source="deploys", service=d["service"],
                summary=f"{flag}deploy {d['version']} of {d['service']} at {d['deploy_ts'][11:19]}: errors "
                        f"{d['errors_before']} -> {d['errors_after']} in ±{dp.get('window_minutes', 15)}m "
                        f"(x{d['rate_ratio']}, q={d['q_value']:.2g}); new templates: {len(d['new_error_templates'])}",
                data=d))
    return ev, errors
