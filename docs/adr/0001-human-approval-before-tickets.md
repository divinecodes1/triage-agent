# 1. A human approves every ticket

Status: Accepted · recorded December 2026, when the decision was implemented.

## Context

The agent writes root-cause reports from noisy, partial evidence. A wrong ticket sends an on-call engineer to the wrong team and erodes trust in the tool. Model confidence alone is not a safe trigger for an action with side effects.

## Decision

The LangGraph graph calls `interrupt()` before `create_ticket`. State is checkpointed to SQLite, so the run can resume later from the CLI (`triage approve <thread> --reviewer …`). Only a payload with `approved: true` and a reviewer resumes it; a missing reviewer or a malformed payload counts as a rejection.

## Consequences

- No incident gets a ticket faster than a person can read the report. That is intended: the agent shortens investigation, not decision.
- Every ticket has a named reviewer, which gives an audit trail.
- Evaluation mode stops before the gate, so accuracy can be measured without creating tickets.
