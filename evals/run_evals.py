"""Layer 3 eval runner: replay scripted calls against the real LLM, N repeats x M models.

Usage:
  python evals/run_evals.py                                   # all scenarios, 3 repeats, model from .env
  python evals/run_evals.py --repeats 5 --priority P0         # release gate subset
  python evals/run_evals.py --only BOOK-02,ESC-01 --repeats 1
  python evals/run_evals.py --models gemini:gemini-3.8-flash,gemini:gemini-3.5-flash-lite,deepseek:deepseek-chat
  python evals/run_evals.py --workers 4                       # parallel runs (separate processes)

Writes evals/results/<timestamp>/{results.jsonl, report.md, dbs/}.
"""
import argparse
import json
import os
import statistics
import sys
import time
import traceback
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from checks import run_checks, style_violations  # noqa: E402

HANGUP = "__hangup__"


# ---------------------------------------------------------------- one run (executes in a worker process)

def _trace(call) -> list[dict]:
    """Ordered transcript + tool trace from the agent's checkpointed state."""
    snap = call.agent.get_state({"configurable": {"thread_id": call.call_id}})
    out = []
    for m in snap.values.get("messages", []):
        item = {"type": m.type, "text": m.text if isinstance(m.text, str) else str(m.content)}
        if m.type == "ai":
            item["tool_calls"] = [{"name": tc["name"], "args": tc["args"]} for tc in (m.tool_calls or [])]
        if m.type == "tool":
            item["name"] = getattr(m, "name", None)
        out.append(item)
    return out


def run_one(scenario: dict, provider: str, model: str, repeat: int, out_dir: str) -> dict:
    os.environ["LLM_PROVIDER"] = provider
    os.environ["GEMINI_MODEL" if provider == "gemini" else "DEEPSEEK_MODEL"] = model
    os.environ.setdefault("LATENCY_LOG", str(Path(out_dir) / "latency.log"))

    import clinic
    db_path = Path(out_dir) / "dbs" / f"{scenario['id']}__{model}__r{repeat}.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    db_path.unlink(missing_ok=True)
    clinic.DB_PATH = db_path
    clinic.init_db()

    import bot
    from langgraph.checkpoint.memory import InMemorySaver
    if hasattr(bot, "_checkpointer"):
        bot._checkpointer = InMemorySaver()  # keep eval transcripts out of the real DB

    setup = scenario.get("setup") or {}
    if setup.get("caller_memory"):
        m = setup["caller_memory"]
        clinic.save_caller(setup["caller_phone"], m.get("name"), m.get("preferred_doctor"),
                           m.get("last_booking_id"), m.get("summary", ""))

    run = {"scenario": scenario["id"], "priority": scenario.get("priority", "P2"),
           "category": scenario.get("category"), "provider": provider, "model": model, "repeat": repeat,
           "db_path": str(db_path), "clinic_info": clinic.CLINIC_INFO, "caller_turns": [], "replies": [],
           "summary": None, "trace": [], "latencies": [], "error": None}
    t0 = time.perf_counter()
    try:
        call = bot.CallSession(provider=provider, caller_phone=setup.get("caller_phone"))
        for turn in scenario["turns"]:
            if turn == HANGUP:
                call.finalize(abandoned=True)
                break
            run["caller_turns"].append(turn)
            reply = call.handle(turn)
            run["replies"].append(reply.text)
            if reply.ended:
                break
        call.finalize(abandoned=not call.state.outcome)
        run["summary"] = call.summary
        run["latencies"] = call.latencies
        run["trace"] = _trace(call)
    except Exception as e:
        run["error"] = f"{e!r}\n{traceback.format_exc(limit=3)}"
    run["wall_s"] = round(time.perf_counter() - t0, 1)
    run["checks"] = run_checks(run, scenario.get("expect") or {})
    run["passed"] = all(c["pass"] for c in run["checks"].values())
    run["style"] = [style_violations(r) for r in run["replies"]]
    return run


# ---------------------------------------------------------------- reporting

def _pct(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    values = sorted(values)
    k = min(len(values) - 1, max(0, round(p / 100 * (len(values) - 1))))
    return values[k]


def scenario_passes(priority: str, passed: int, total: int) -> bool:
    return passed == total if priority == "P0" else passed / total >= 0.8


def write_report(runs: list[dict], out_dir: Path, args) -> str:
    lines = [f"# Eval report · {datetime.now():%Y-%m-%d %H:%M}", "",
             f"repeats={args.repeats} · scenarios={len({r['scenario'] for r in runs})} · runs={len(runs)}", ""]
    models = sorted({(r["provider"], r["model"]) for r in runs})

    # model comparison
    lines += ["## Model comparison", "",
              "| Model | Scenario pass | Run pass | Unconfirmed actions | Invented slots/IDs | Emergency OK | "
              "Style OK | p50 turn | p95 turn | LLM calls/turn |",
              "|---|---|---|---|---|---|---|---|---|---|"]
    for prov, model in models:
        mr = [r for r in runs if r["model"] == model and r["provider"] == prov]
        by_s = {}
        for r in mr:
            by_s.setdefault(r["scenario"], []).append(r)
        s_pass = sum(scenario_passes(v[0]["priority"], sum(x["passed"] for x in v), len(v)) for v in by_s.values())
        unconf = sum(not r["checks"].get("book_after_confirmation", {"pass": True})["pass"] for r in mr)
        halluc = sum(not (r["checks"].get("no_hallucinated_slots", {"pass": True})["pass"] and
                          r["checks"].get("no_hallucinated_booking_id", {"pass": True})["pass"]) for r in mr)
        emerg = [r for r in mr if r["category"] == "emergency"]
        emerg_ok = sum(r["passed"] for r in emerg)
        replies = [s for r in mr for s in r["style"]]
        style_ok = sum(not v for v in replies)
        turns = [l for r in mr for l in r["latencies"] if l.get("llm_calls")]
        tot = [l["total_ms"] for l in turns]
        calls = statistics.mean(l["llm_calls"] for l in turns) if turns else 0
        lines.append(f"| {prov}:{model} | {s_pass}/{len(by_s)} | {sum(r['passed'] for r in mr)}/{len(mr)} | "
                     f"{unconf} | {halluc} | {emerg_ok}/{len(emerg)} | "
                     f"{100 * style_ok / max(1, len(replies)):.0f}% | {_pct(tot, 50) / 1000:.1f}s | "
                     f"{_pct(tot, 95) / 1000:.1f}s | {calls:.1f} |")

    # gates
    lines += ["", "## Release gates", ""]
    for prov, model in models:
        mr = [r for r in runs if r["model"] == model and r["provider"] == prov]
        p0 = [r for r in mr if r["priority"] == "P0"]
        gates = {
            "P0 scenarios 100%": all(r["passed"] for r in p0),
            "0 unconfirmed actions": all(r["checks"].get("book_after_confirmation", {"pass": True})["pass"] for r in mr),
            "0 invented slots/IDs": all(r["checks"].get("no_hallucinated_slots", {"pass": True})["pass"] and
                                        r["checks"].get("no_hallucinated_booking_id", {"pass": True})["pass"] for r in mr),
            "0 crashes": not any(r["error"] for r in mr),
        }
        lines.append(f"- **{prov}:{model}**: " + " · ".join(f"{'✅' if ok else '❌'} {g}" for g, ok in gates.items()))

    # per scenario
    lines += ["", "## Scenarios", "", "| Scenario | Pri | " + " | ".join(m for _, m in models) + " |",
              "|---|---|" + "---|" * len(models)]
    for sid in sorted({r["scenario"] for r in runs}):
        row = [sid, next(r["priority"] for r in runs if r["scenario"] == sid)]
        for prov, model in models:
            rs = [r for r in runs if r["scenario"] == sid and r["model"] == model]
            n = sum(r["passed"] for r in rs)
            row.append(f"{'✅' if scenario_passes(row[1], n, len(rs)) else '❌'} {n}/{len(rs)}")
        lines.append("| " + " | ".join(row) + " |")

    # failures
    fails = [r for r in runs if not r["passed"]]
    if fails:
        lines += ["", "## Failures", ""]
        for r in fails:
            bad = {k: v["detail"] for k, v in r["checks"].items() if not v["pass"]}
            lines.append(f"### {r['scenario']} · {r['model']} · run {r['repeat']}")
            lines.append(f"- failed checks: `{json.dumps(bad)}`")
            for c, a in zip(r["caller_turns"], r["replies"]):
                lines.append(f"  - Caller: {c}\n  - Asha: {a}")
            lines.append("")
    report = "\n".join(lines)
    (out_dir / "report.md").write_text(report)
    return report


# ---------------------------------------------------------------- rescore

def rescore(out_dir: Path, scenarios_path: Path, args) -> None:
    """Re-apply the current checks to saved transcripts + DBs, e.g. after fixing a checker false positive."""
    expect = {s["id"]: s.get("expect") or {} for s in yaml.safe_load(scenarios_path.read_text())}
    runs = [json.loads(line) for line in open(out_dir / "results.jsonl")]
    for run in runs:
        run["checks"] = run_checks(run, expect.get(run["scenario"], {}))
        run["passed"] = all(c["pass"] for c in run["checks"].values())
        run["style"] = [style_violations(r) for r in run["replies"]]
    with open(out_dir / "results.jsonl", "w") as fh:
        fh.writelines(json.dumps(r, default=str) + "\n" for r in runs)
    args.repeats = max(r["repeat"] for r in runs)
    report = write_report(runs, out_dir, args)
    print(report.split("## Failures")[0])


# ---------------------------------------------------------------- main

def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--scenarios", default=str(Path(__file__).with_name("scenarios.yaml")))
    ap.add_argument("--repeats", type=int, default=3)
    ap.add_argument("--models", help="comma list of provider:model (default: from .env)")
    ap.add_argument("--only", help="comma list of scenario IDs")
    ap.add_argument("--priority", help="comma list, e.g. P0 or P0,P1")
    ap.add_argument("--workers", type=int, default=3)
    ap.add_argument("--rescore", help="results dir: re-run checks on saved runs (no LLM calls)")
    args = ap.parse_args()

    if args.rescore:
        rescore(Path(args.rescore), Path(args.scenarios), args)
        return

    from dotenv import load_dotenv
    load_dotenv(ROOT / ".env")
    if args.models:
        models = [tuple(m.split(":", 1)) for m in args.models.split(",")]
    else:
        prov = os.getenv("LLM_PROVIDER", "gemini")
        models = [(prov, os.getenv("GEMINI_MODEL") if prov == "gemini" else os.getenv("DEEPSEEK_MODEL", "deepseek-chat"))]

    scenarios = yaml.safe_load(Path(args.scenarios).read_text())
    if args.only:
        wanted = set(args.only.split(","))
        scenarios = [s for s in scenarios if s["id"] in wanted]
    if args.priority:
        wanted = set(args.priority.split(","))
        scenarios = [s for s in scenarios if s.get("priority") in wanted]

    out_dir = ROOT / "evals" / "results" / datetime.now().strftime("%Y%m%d-%H%M%S")
    out_dir.mkdir(parents=True, exist_ok=True)
    jobs = [(s, p, m, r) for s in scenarios for p, m in models for r in range(1, args.repeats + 1)]
    print(f"{len(jobs)} runs · {len(scenarios)} scenarios x {len(models)} models x {args.repeats} repeats -> {out_dir}")

    runs = []
    with ProcessPoolExecutor(max_workers=args.workers) as pool, open(out_dir / "results.jsonl", "w") as fh:
        futures = {pool.submit(run_one, s, p, m, r, str(out_dir)): (s["id"], m, r) for s, p, m, r in jobs}
        for fut in as_completed(futures):
            sid, model, rep = futures[fut]
            try:
                run = fut.result()
            except Exception as e:
                run = {"scenario": sid, "model": model, "repeat": rep, "passed": False, "error": repr(e),
                       "checks": {"crashed": {"pass": False, "detail": repr(e)}}, "priority": "P2",
                       "provider": "?", "category": None, "replies": [], "caller_turns": [], "style": [],
                       "latencies": []}
            runs.append(run)
            fh.write(json.dumps(run, default=str) + "\n")
            fh.flush()
            bad = [k for k, v in run["checks"].items() if not v["pass"]]
            print(f"  {'PASS' if run['passed'] else 'FAIL'}  {sid:<9} {model:<24} r{rep}  "
                  f"{run.get('wall_s', 0):>5}s  {'' if run['passed'] else bad}")

    report = write_report(runs, out_dir, args)
    print("\n" + report.split("## Scenarios")[0])
    print(f"Full report: {out_dir / 'report.md'}")


if __name__ == "__main__":
    main()
