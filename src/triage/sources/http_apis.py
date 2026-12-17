"""FrameScope (gated perf regressions) and IssueMemory (known issues) over their HTTP APIs."""

from __future__ import annotations

import os

import httpx

from ..models import Evidence, KnownIssueMatch


def framescope_regressions(limit: int = 10) -> tuple[list[Evidence], list[str]]:
    url = os.getenv("FRAMESCOPE_URL")
    if not url:
        return [], []
    try:
        r = httpx.get(f"{url.rstrip('/')}/regressions", params={"limit": 5}, timeout=15)
        r.raise_for_status()
    except Exception as exc:  # noqa: BLE001
        return [], [f"framescope: {exc}"]
    ev = []
    for n, e in enumerate(r.json()[:limit], start=1):
        ev.append(Evidence(
            id=f"P{n}", source="perf",
            summary=f"Gated perf regression {e['metric']} {e['delta_pct']:+.2f}% "
                    f"(CI {e['ci_low']:+.1f}..{e['ci_high']:+.1f}) {e['baseline']} -> {e['candidate']} in {e['scenario']}",
            data=e, link=f"{os.getenv('FRAMESCOPE_UI', 'http://localhost:3000')}/#ev-{e['id']}"))
    return ev, []


def known_issues(queries: list[str], k: int = 3) -> tuple[list[KnownIssueMatch], list[str]]:
    url = os.getenv("ISSUEMEMORY_URL")
    if not url:
        return [], []
    out, errors = [], []
    for i, q in enumerate(queries):
        try:
            r = httpx.get(f"{url.rstrip('/')}/api/search", params={"q": q, "k": k}, timeout=20)
            r.raise_for_status()
        except Exception as exc:  # noqa: BLE001
            errors.append(f"issuememory: {exc}")
            continue
        for h in r.json()["results"]:
            out.append(KnownIssueMatch(hypothesis_index=i, issue_id=h["id"], title=h["title"], status=h["status"],
                                       url=h.get("url", ""), score=h["score"]))
    return out, errors
