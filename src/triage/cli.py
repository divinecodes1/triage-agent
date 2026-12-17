"""triage CLI.

  triage run --symptom "checkout 5xx alert" [--start -30m] [--end now] [--services a,b]
      -> gathers evidence, writes the RCA, then PAUSES for approval (state saved in triage_state.sqlite)
  triage approve <thread_id> --reviewer alice [--note "..."]      -> resumes and files the ticket
  triage reject  <thread_id> --reviewer alice [--note "..."]
  triage show    <thread_id>
  triage eval-replay <loglens-synth-dir> [--out results/replay.jsonl]
  triage eval-chaos experiments/experiments.yaml [--out results/chaos.jsonl] [--only exp-001,exp-002]
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import uuid

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.types import Command

from .graph import build

DB = "triage_state.sqlite"


def _graph():
    return build(SqliteSaver(sqlite3.connect(DB, check_same_thread=False)))


def _print_pause(g, cfg, thread):
    st = g.get_state(cfg)
    if st.interrupts:
        payload = st.interrupts[0].value
        print(payload["report_markdown"])
        print(f"\n⏸  Waiting for approval. thread_id={thread}\n"
              f"   approve: triage approve {thread} --reviewer <you>\n   reject:  triage reject {thread} --reviewer <you>")
    else:
        v = st.values
        print(v["report"].markdown() if "report" in v else json.dumps(v, default=str)[:2000])
        if v.get("ticket"):
            print(f"\n🎫 ticket: {v['ticket']}")


def cmd_run(a):
    g = _graph()
    thread = a.thread or uuid.uuid4().hex[:12]
    cfg = {"configurable": {"thread_id": thread}}
    g.invoke({"symptom": a.symptom, "start": a.start, "end": a.end,
              "services": a.services.split(",") if a.services else None,
              "auto_approve": False if a.no_ticket else None}, cfg)
    _print_pause(g, cfg, thread)


def _resume(a, approved: bool):
    g = _graph()
    cfg = {"configurable": {"thread_id": a.thread_id}}
    if not g.get_state(cfg).interrupts:
        raise SystemExit("nothing waiting for approval on that thread")
    g.invoke(Command(resume={"approved": approved, "reviewer": a.reviewer, "note": a.note}), cfg)
    _print_pause(g, cfg, a.thread_id)


def cmd_show(a):
    g = _graph()
    _print_pause(g, {"configurable": {"thread_id": a.thread_id}}, a.thread_id)


def cmd_eval_replay(a):
    from .evaluation import replay

    print(json.dumps(replay(a.data_dir, a.out), indent=2))


def cmd_eval_chaos(a):
    from .evaluation import chaos

    print(json.dumps(chaos(a.experiments, a.out, only=a.only.split(",") if a.only else None,
                           cooldown_s=a.cooldown), indent=2))


def main(argv=None):
    p = argparse.ArgumentParser(prog="triage")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("run"); s.add_argument("--symptom", required=True); s.add_argument("--start", default="-30m")
    s.add_argument("--end", default="now"); s.add_argument("--services"); s.add_argument("--thread")
    s.add_argument("--no-ticket", action="store_true", help="never ask for approval / never file a ticket")
    s.set_defaults(fn=cmd_run)
    for name, approved in (("approve", True), ("reject", False)):
        s = sub.add_parser(name); s.add_argument("thread_id"); s.add_argument("--reviewer", required=True)
        s.add_argument("--note", default=""); s.set_defaults(fn=lambda a, ok=approved: _resume(a, ok))
    s = sub.add_parser("show"); s.add_argument("thread_id"); s.set_defaults(fn=cmd_show)
    s = sub.add_parser("eval-replay"); s.add_argument("data_dir"); s.add_argument("--out", default="results/replay.jsonl")
    s.set_defaults(fn=cmd_eval_replay)
    s = sub.add_parser("eval-chaos"); s.add_argument("experiments"); s.add_argument("--out", default="results/chaos.jsonl")
    s.add_argument("--only"); s.add_argument("--cooldown", type=int, default=180); s.set_defaults(fn=cmd_eval_chaos)
    a = p.parse_args(argv)
    a.fn(a)


if __name__ == "__main__":
    main()
