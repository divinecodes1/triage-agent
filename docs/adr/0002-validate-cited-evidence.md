# 2. Validate every evidence id the model cites

Status: Accepted · recorded December 2026, when the decision was implemented.

## Context

The hypothesizer is an LLM returning structured hypotheses with evidence ids. A model can cite ids that do not exist or over-state confidence, and a report that looks sourced but is not is worse than an unsourced one.

## Decision

Cited evidence ids are checked against the evidence actually collected. Invalid ids are dropped and listed in the report; confidences are clamped and normalised. Data sources that were unavailable appear under "would raise confidence" instead of being silently ignored.

## Consequences

- Reports can show fewer citations than the model produced, and say so.
- A missing data source lowers visible certainty rather than hiding the gap.
- Validation is deterministic and covered by tests, independent of the model used.
