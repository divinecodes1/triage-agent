# 4. Measure accuracy on injected faults, not the synthetic generator

Status: Accepted · recorded December 2026, when the decision was implemented.

## Context

The synthetic replay scored 8/8 and 12/12 after a bug fix. A generator that we wrote decides what a fault looks like, so perfect scores say more about the generator than about the agent.

## Decision

Accuracy is reported from Chaos Mesh experiments on a kind cluster, where the harness injects each fault and the true root cause is known exactly. Synthetic replay stays as a regression test only.

## Consequences

- Real accuracy numbers need a Kubernetes environment with Docker; they are marked "not run yet" until then.
- Network delay and CPU stress are expected to be the hard cases, because the victim service logs nothing about itself.
