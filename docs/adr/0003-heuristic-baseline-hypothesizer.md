# 3. Keep a non-LLM baseline hypothesizer

Status: Accepted · recorded December 2026, when the decision was implemented.

## Context

Without a baseline, an LLM's accuracy number has nothing to be compared against, and the tool stops working whenever the API is unavailable.

## Decision

`TRIAGE_HYPOTHESIZER=auto` uses the LLM and falls back to a heuristic (blame-edge propagation over the call graph). `heuristic` forces the baseline. Accuracy tables report both side by side.

## Consequences

- The LLM has to beat a simple, explainable method to justify its cost.
- The agent still produces a report offline or during an API outage.
- Two code paths to maintain and test.
