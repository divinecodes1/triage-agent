"""Ticket creation, only ever called after human approval.

TRIAGE_TICKETS = dryrun (default: write markdown to ./tickets/) | github | jira
  github: GITHUB_REPO=owner/name, GITHUB_TOKEN
  jira:   JIRA_URL, JIRA_EMAIL, JIRA_API_TOKEN, JIRA_PROJECT (issue type "Bug")
"""

from __future__ import annotations

import os
import re
from pathlib import Path

import httpx

from .models import RCAReport


def create(report: RCAReport, approval: dict) -> dict:
    kind = os.getenv("TRIAGE_TICKETS", "dryrun").lower()
    body = report.markdown() + f"\n\n---\nApproved by {approval.get('reviewer', '?')}: {approval.get('note', '')}"
    labels = ["rca", f"service:{report.root_cause_service}", f"category:{report.category}"]
    if kind == "github":
        r = httpx.post(f"https://api.github.com/repos/{os.environ['GITHUB_REPO']}/issues",
                       headers={"authorization": f"Bearer {os.environ['GITHUB_TOKEN']}",
                                "accept": "application/vnd.github+json"},
                       json={"title": report.title, "body": body, "labels": labels}, timeout=30)
        r.raise_for_status()
        return {"system": "github", "id": r.json()["number"], "url": r.json()["html_url"]}
    if kind == "jira":
        r = httpx.post(f"{os.environ['JIRA_URL'].rstrip('/')}/rest/api/2/issue",
                       auth=(os.environ["JIRA_EMAIL"], os.environ["JIRA_API_TOKEN"]),
                       json={"fields": {"project": {"key": os.environ["JIRA_PROJECT"]}, "summary": report.title,
                                        "description": body, "issuetype": {"name": "Bug"},
                                        "labels": [re.sub(r"[^\w:-]", "_", lb) for lb in labels]}}, timeout=30)
        r.raise_for_status()
        key = r.json()["key"]
        return {"system": "jira", "id": key, "url": f"{os.environ['JIRA_URL'].rstrip('/')}/browse/{key}"}
    out = Path(os.getenv("TRIAGE_TICKET_DIR", "tickets"))
    out.mkdir(parents=True, exist_ok=True)
    p = out / f"{report.incident_id}.md"
    p.write_text(body, encoding="utf-8")
    return {"system": "dryrun", "id": report.incident_id, "url": str(p.resolve())}
