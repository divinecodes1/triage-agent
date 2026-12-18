# TriageAgent

A LangGraph agent for multi-service troubleshooting. It collects evidence from logs
([LogLens MCP](https://github.com/divinecodes1/loglens-mcp)), Prometheus metrics and perf regressions ([FrameScope](https://github.com/divinecodes1/framescope)),
forms root-cause hypotheses, checks them against known issues ([IssueMemory](https://github.com/divinecodes1/issue-memory)) and
writes an RCA report with confidence scores and evidence links. **It cannot open a ticket until a human approves.**

```
          ┌─ gather_logs ──── LogLens (MCP: timeline, clusters, deploys, window diff)
 intake ──┼─ gather_metrics ─ Prometheus (error ratio, p95, restarts, CPU: incident vs baseline)
          └─ gather_perf ──── FrameScope /regressions
                     │ (fan-in)
             hypothesize ─── Claude or NVIDIA NIM, structured HypothesisSet; evidence ids validated
                     │        (or the heuristic baseline: blame-edge propagation)
          check_known_issues ─ IssueMemory /api/search per hypothesis
                     │
               write_report ── RCAReport (JSON + markdown), cited evidence, missing data
                     │
                 approval ──── interrupt(): state checkpointed (SQLite), waits for a reviewer
                ┌────┴────┐
        create_ticket    END (rejected / invalid payload / eval mode)
     (GitHub / Jira / dry-run)
```

## Safety properties (all tested)

- The graph **pauses** before any ticket. It resumes only with `{"approved": true, "reviewer": …}`.
  A missing reviewer or malformed payload counts as a rejection.
- Evidence ids cited by the model are checked against the collected evidence. Invalid ones are dropped
  and listed in the report, and confidences are clamped and normalised.
- A dead data source (Prometheus down, no FrameScope) appears in the report under "would raise
  confidence"; it is never silently ignored.
- Every node is an OpenTelemetry span, exported to **Langfuse** via OTLP when
  `LANGFUSE_PUBLIC_KEY`/`LANGFUSE_SECRET_KEY` are set (or to any `OTEL_EXPORTER_OTLP_ENDPOINT`).

## Usage

```bash
pip install -e ".[dev]" "loglens-mcp @ git+https://github.com/divinecodes1/loglens-mcp"
export LOGLENS_MCP=http://localhost:8765/mcp PROMETHEUS_URL=http://localhost:9090 \
       ISSUEMEMORY_URL=http://localhost:8100 FRAMESCOPE_URL=http://localhost:8000
triage run --symptom "checkout 5xx alert on gateway" --start -30m
#   ... prints the RCA, then:  ⏸ Waiting for approval. thread_id=3f2a…
triage approve 3f2a… --reviewer alice --note "matches what we see in Grafana"
triage reject  3f2a… --reviewer alice
```

| env | meaning |
|---|---|
| `TRIAGE_HYPOTHESIZER` | `auto` (the LLM named by `TRIAGE_LLM`, falling back to the heuristic), `claude`, `nim`, or `heuristic` |
| `TRIAGE_LLM` | LLM used in `auto` mode: `claude` (default) or `nim` |
| `NVIDIA_API_KEY`, `NIM_BASE_URL`, `NIM_MODEL` | NVIDIA NIM backend: hosted at build.nvidia.com by default, or a self-hosted NIM (`NIM_BASE_URL=http://localhost:8000/v1`). Default model `nvidia/llama-3.3-nemotron-super-49b-v1.5` |
| `TRIAGE_MODEL` | default `claude-opus-5-5` (effort `high`, server-side refusal fallback on) |
| `TRIAGE_TICKETS` | `dryrun` (writes `tickets/*.md`), `github` (`GITHUB_REPO`, `GITHUB_TOKEN`) or `jira` (`JIRA_URL`, `JIRA_EMAIL`, `JIRA_API_TOKEN`, `JIRA_PROJECT`) |
| `TRIAGE_CALL_GRAPH` | YAML caller → callees (defaults to the demo shop) |

## Measuring accuracy with Chaos Mesh

Each failure is injected by the harness, so the true root cause is known exactly.

```bash
deploy/setup.sh                                   # kind (3 nodes) + shop + kube-prometheus-stack + Loki + Chaos Mesh
python experiments/generate.py > experiments/experiments.yaml    # 5 services × 5 faults × 2 = 50 (already generated)
triage eval-chaos experiments/experiments.yaml    # resumable; ~6–7 min per experiment incl. cool-down
```

| fault | mechanism | expected category |
|---|---|---|
| `pod_failure` | Chaos Mesh PodChaos | crash_restart |
| `network_delay` | NetworkChaos, 2.5 s delay | network |
| `cpu_stress` | StressChaos | cpu_saturation |
| `http_abort` | HTTPChaos abort | http_errors |
| `db_pool_exhausted` | app-level `/chaos`, applied via `kubectl exec` | resource_exhaustion |

Scores are top-1 service, top-3 service and top-1 category, each with a 95% Wilson interval, plus
mean confidence when right vs when wrong (a calibration check) and a per-fault breakdown.
Results append to `results/chaos.jsonl`.

### What has been measured so far

Only the **offline replay** has been run, using LogLens's synthetic incidents with the heuristic
hypothesizer and no metrics:

| run | top-1 | top-3 | category |
|---|---|---|---|
| seed 11 before the wildcard fix | 4/8 | 8/8 | 4/8 |
| seed 11 after the fix | 8/8 | 8/8 | 8/8 |
| seed 99 (held out, 12 incidents) | 12/12 | 12/12 | 12/12 |

The first row exposed a real bug: Drain3 replaced the blamed service with `<*>`, so callers looked
like the root cause. LogLens now reports which service each wildcard stood for. The perfect scores
after the fix mean **the synthetic generator is too easy**: it is useful as a regression test, but
it says little about real accuracy. The real number has to come from the 50 chaos experiments, which
**have not been run yet** (this machine has no Docker). Network delay and CPU stress are the hard
cases, because the victim service logs nothing about itself.

| chaos runs (50 planned, Chaos Mesh) | top-1 | top-3 | category | conf. right / wrong |
|---|---|---|---|---|
| heuristic | not run yet | | | |
| Claude (`claude-opus-5-5`) | not run yet | | | |
| NVIDIA NIM (Nemotron) | not run yet | | | |

## Design decisions

The key design decisions, with their context and trade-offs, are recorded as [architecture decision records](docs/adr/).
