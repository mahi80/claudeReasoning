"""run_evals.py - replay a fixed task set and score it from the workspace and the trace.

Usage: AGENT_WORKSPACE=/tmp/eval-workspace python run_evals.py tasks.jsonl [repeats]
           [--effort low medium high ...] [--shard 0/3] [--delivery CONFIG]
           [--coding] [--dry-run]
Each line of tasks.jsonl is a JSON object with the keys:
  id, task, files (optional: {path: text}), and check (a shell command) or check_py
  (Python source)
The check runs in the workspace with the agent's final answer on stdin, as UTF-8; exit 0 = pass.
check_py runs in Python's UTF-8 mode, so open() reads the agent's files as the file tools write them.
The check's environment holds PYTHONUTF8=1, unless the operator set PYTHONUTF8, so the Python
programs a check starts run in UTF-8 mode too and their output decodes as they printed it. Python
started with -I or -E ignores PYTHONUTF8 and keeps the code page on Windows: a check that starts
such a child and reads its output as text must pass the child -X utf8, or decode its bytes itself.
evals/tasks.example.jsonl is a three-case sample; evals/tasks.agent.jsonl is the real set.
Name several effort levels to see what each one buys: pass rate against tokens spent.
--delivery loads an operator config (harness/delivery_tools.py; evals/delivery.evals.json
is a ready-made one) and gives the agent its checks through run_checks, and nothing else:
git tools in the config are not offered, since a case workspace is wiped per case. A check
whose program is "python" runs with this interpreter; any other program must be on PATH.
The config and its home folder must lie outside the eval workspace, and each check's argv
must make sense in a fresh case workspace.
--coding adds the full coding executor's required gates and independent review before grading.
--dry-run emits a manifest without inference, check execution or workspace changes.
AGENT_EVAL_CHECKPOINT and AGENT_EVAL_REVISION label operator-declared weights, not verified server identity.
Each case runs under its own run id (eval-<case>-<effort>), so records another process
writes to the same trace file cannot change its outcome. The report keeps only the type
of a run or grader failure; the full reason goes to stderr.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

from openai import APITimeoutError

import mini_harness as h


def diagnose(case: dict, stage: str, err: BaseException) -> None:
    """The full reason on stderr for the operator; the report keeps only the exception type."""
    print(f"run_evals: {case.get('id', '?')}: {stage} failed: {type(err).__name__}: {str(err)[:300]}",
          file=sys.stderr, flush=True)


def review_did_not_fit(events: list[dict]) -> bool:
    """Did the run's last independent review never start, because the task, the answer and the
    evidence summary could not fit the reviewer's context window? That is a harness limit, not a
    verdict on the work: review() returns FAIL and records a context_limit event for the reviewer.
    A review that does start makes a model call, so a later review supersedes one that did not fit."""
    reviewer = [e["event"] for e in events
                if e.get("agent") == "reviewer" and e["event"] in ("model", "context_limit")]
    return reviewer[-1:] == ["context_limit"]


def run_case(case: dict, effort: str = "medium", tools: list[str] | None = None,
             assisted: bool = False, coding_mode: bool = False) -> dict:
    assert "eval" in h.WORKSPACE.name, "point AGENT_WORKSPACE at a dedicated eval folder"
    if coding_mode and tools is not None:
        raise ValueError("Coding evals use the coding executor's fixed tool grants")
    offset = h.TRACE_FILE.stat().st_size if h.TRACE_FILE.exists() else 0
    started = time.monotonic()
    outcome, passed = "fail", False
    coding_result, coding_status = None, None
    # Its own run id tags every event of this case, so another process sharing the trace
    # file cannot change the outcome; the checkpoint key is the same id, overwritten by repeats.
    run_id = "eval-" + re.sub(r"[^A-Za-z0-9_.-]", "_", f"{case.get('id', 'case')}-{effort}")[:80]
    token = h.RUN_ID.set(run_id)
    try:
        shutil.rmtree(h.WORKSPACE, ignore_errors=True)
        h.WORKSPACE.mkdir(parents=True)
        for path, text in case.get("files", {}).items():
            h.write_file(path, text)
        if coding_mode:
            import coding
            coding_result = coding.run(case["task"], effort=effort)
            coding_status, answer = coding_result.status, coding_result.answer
            if coding_status == "failed":
                outcome = "timeout" if answer in {"Coding run failed: TimeoutError",
                                                   "Coding run failed: APITimeoutError"} else "invalid"
        else:
            granted = h.ORCHESTRATOR_TOOLS if tools is None else tools
            answer = h.run_agent(case["task"], h.orchestrator_system(), granted, effort=effort)
    except (TimeoutError, APITimeoutError) as err:
        outcome, answer = "timeout", f"RUN FAILED: {type(err).__name__}"
        if coding_mode:
            coding_status = "failed"
        diagnose(case, "run", err)
    except Exception as err:
        outcome, answer = "invalid", f"RUN FAILED: {type(err).__name__}"
        if coding_mode:
            coding_status = "failed"
        diagnose(case, "run", err)
    finally:
        h.RUN_ID.reset(token)
    seconds = round(time.monotonic() - started, 1)
    events, why = [], answer[:200]
    if h.TRACE_FILE.exists():
        try:
            with h.TRACE_FILE.open(encoding="utf-8") as stream:
                stream.seek(offset)
                events = [json.loads(line) for line in stream]
            # Records of another run are skipped; anything malformed still fails closed below.
            events = [e for e in events if not (isinstance(e, dict) and isinstance(e.get("run"), str)
                                                and e["run"] != run_id)]
            for event in events:
                if not isinstance(event, dict) or not isinstance(event.get("event"), str):
                    raise ValueError("invalid trace event")
                if event["event"] == "model" and (
                        not isinstance(event.get("agent"), str) or any(
                            type(event.get(key)) is not int or event[key] < 0
                            for key in ("output_tokens", "reasoning_chars"))):
                    raise ValueError("invalid model metrics")
                if event["event"] == "tool" and type(event.get("failed")) is not bool:
                    raise ValueError("invalid tool metrics")
                if event["event"] == "budget_limit" and any(
                        not isinstance(event.get(key), str) for key in ("agent", "reason")):
                    raise ValueError("invalid budget event")
                if event["event"] == "context_limit" and not isinstance(event.get("agent"), str):
                    raise ValueError("invalid context event")
        except (OSError, ValueError):
            events, outcome, why = [], "invalid", "RUN FAILED: invalid runtime trace"
    if outcome == "fail":
        if any(e["event"] == "budget_limit" and e.get("agent") in
               ({"main", "coding"} if coding_mode else {"main"})
               and e.get("reason") == "time budget" for e in events):
            outcome = "timeout"
        elif review_did_not_fit(events):
            outcome, why = "invalid", "RUN FAILED: the review did not fit the reviewer's context window"
        elif (not coding_mode or coding_status == "accepted") and not answer.startswith(("RUN FAILED:", "Stopped at")):
            try:
                if "check_py" in case:
                    compile(case["check_py"], "<eval grader>", "exec")
                    command = [sys.executable, "-I", "-X", "utf8", "-c", case["check_py"]]
                else:
                    command = case["check"]
                # the check's Python children run in UTF-8 mode too; check_py itself ignores it under -I
                utf8_mode = {**os.environ, "PYTHONUTF8": os.environ.get("PYTHONUTF8", "1")}
                check = subprocess.run(command, shell="check_py" not in case, cwd=h.WORKSPACE, input=answer,
                                       encoding="utf-8", errors="replace", capture_output=True, timeout=120,
                                       env=utf8_mode)
                passed = check.returncode == 0
                outcome = "pass" if passed else "invalid" if check.returncode < 0 else "fail"
                why = (check.stderr or check.stdout)[-200:].strip()
                if check.returncode < 0:
                    why = f"CHECK FAILED: grader terminated ({check.returncode})"
            except subprocess.TimeoutExpired:
                outcome, why = "timeout", "the check timed out"
            except Exception as err:
                outcome, why = "invalid", f"CHECK FAILED: {type(err).__name__}"
                diagnose(case, "grader", err)
    if passed and assisted:
        outcome = "assisted"
    tools = [e for e in events if e["event"] == "tool"]
    calls = [e for e in events if e["event"] == "model"]
    row = {"id": case["id"], "passed": passed, "outcome": outcome, "assisted": assisted,
           "steps": sum(e["agent"] == "main" for e in calls),
           "output_tokens": sum(e["output_tokens"] for e in calls),
           "reasoning_chars": sum(e["reasoning_chars"] for e in calls),
           "seconds": seconds,
           "tool_calls": len(tools), "tool_failures": sum(e["failed"] for e in tools),
           "hit_step_limit": any(e["event"] == "step_limit" for e in events),
           "why": "" if passed else why}
    if coding_mode:
        row.update(coding_status=coding_status,
                   checks=[{key: check[key] for key in ("name", "exit", "seconds")}
                           for check in coding_result.checks] if coding_result else [],
                   review_passed=bool(coding_result and coding_result.review.strip() and
                                      coding_result.review.strip().splitlines()[0].strip().upper() == "PASS"))
    return row


def eval_tools(registered: list[str]) -> list[str]:
    """Evals get the checks only: a case workspace is wiped per case and must never be committed."""
    return h.ORCHESTRATOR_TOOLS + [name for name in registered if name == "run_checks"]


# A check whose program is python or python3 runs with this interpreter, whatever PATH holds. The
# config is loaded with this map, so the loader looks up and checks this interpreter, not PATH's.
PYTHON = {"python": sys.executable, "python3": sys.executable}


def prepare_checks(config) -> None:
    """Make the config's checks runnable here: this interpreter for 'python', every program present."""
    for name, check in list(config.checks.items()):
        argv = list(check.argv)
        if argv[0] in PYTHON:
            argv[0] = sys.executable
            config.checks[name] = type(check)(check.name, tuple(argv), check.timeout, check.env)
        elif shutil.which(argv[0]) is None:
            raise SystemExit(f"check {name}: {argv[0]} is not on PATH, so the agent could never run it")


def metadata(path: str, effort: str, coding_mode: bool) -> dict:
    level = h.EFFORTS[effort]
    output_tokens, prompt_budget = h.budgets(level)
    config = None
    if coding_mode:
        import delivery_tools
        config = delivery_tools.required()
        if not config.gate:
            raise ValueError("Coding evals require an operator-configured gate")
    return {
        "executor": "coding" if coding_mode else "orchestrator",
        "model_alias": h.MODEL,
        "declared_checkpoint": os.environ.get("AGENT_EVAL_CHECKPOINT", ""),
        "declared_revision": os.environ.get("AGENT_EVAL_REVISION", ""),
        "tasks_sha256": hashlib.sha256(Path(path).read_bytes()).hexdigest(),
        "delivery_sha256": hashlib.sha256(config.source.read_bytes()).hexdigest() if config else None,
        "required_checks": list(config.gate) if config else [],
        "limits": {"max_steps": min(level.max_steps, h.MAX_STEPS) if h.MAX_STEPS else level.max_steps,
                   "max_output_tokens_per_call": output_tokens, "prompt_budget": prompt_budget,
                   "context_window": h.CONTEXT_WINDOW, "max_total_tokens": h.RUN_MAX_TOKENS,
                   "max_seconds": h.RUN_MAX_SECONDS, "call_timeout_seconds": h.CALL_TIMEOUT,
                   "max_workers": level.workers, "max_model_cost_usd": h.RUN_MAX_COST},
        "token_prices_usd_per_million": {"input": h.INPUT_PRICE, "output": h.OUTPUT_PRICE},
        "temperature": h.TEMPERATURE, "thinking_scope": h.THINKING_SCOPE,
        "keep_reasoning": h.KEEP_REASONING,
        "thinking_config_sha256": hashlib.sha256(json.dumps(h.THINKING, sort_keys=True).encode()).hexdigest(),
        "extra_body_sha256": hashlib.sha256(json.dumps(h.EXTRA_BODY, sort_keys=True).encode()).hexdigest(),
    }


def main(path: str, repeats: int = 1, effort: str = "medium", shard: str = "0/1",
         tools: list[str] | None = None, assisted: bool = False,
         coding_mode: bool = False, dry_run: bool = False) -> dict:
    if repeats < 1:
        raise ValueError("repeats must be positive")
    part, parts = map(int, shard.split("/"))
    if not 0 <= part < parts:
        raise ValueError("shard must be I/N with 0 <= I < N")
    lines = Path(path).read_text(encoding="utf-8").splitlines()
    cases = [json.loads(line) for line in lines if line.strip()][part::parts]
    settings = metadata(path, effort, coding_mode)
    if coding_mode and tools is not None:
        raise ValueError("Coding evals use the coding executor's fixed tool grants")
    if dry_run:
        manifest = {"dry_run": True, "effort": effort, "planned_runs": len(cases) * repeats,
                    "case_ids": [case["id"] for case in cases], "assisted": assisted,
                    "metadata": settings}
        print(json.dumps(manifest, indent=2))
        return manifest
    rows = [run_case(c, effort, tools, assisted=assisted, coding_mode=coding_mode)
            for c in cases for _ in range(repeats)]
    outcomes = {name: sum(r["outcome"] == name for r in rows)
                for name in ("pass", "fail", "invalid", "timeout", "assisted")}
    runs, denominator = len(rows), len(rows) or 1
    calls = sum(r["tool_calls"] for r in rows) or 1
    report = {"effort": effort, "runs": runs, "outcomes": outcomes,
              "assisted_runs": sum(r["assisted"] for r in rows),
              "pass_rate": round(outcomes["pass"] / runs, 3) if runs else None,
              "avg_steps": round(sum(r["steps"] for r in rows) / denominator, 1),
              "avg_output_tokens": round(
                  sum(r["output_tokens"] for r in rows) / denominator),
              "avg_reasoning_chars": round(
                  sum(r["reasoning_chars"] for r in rows) / denominator),
              "avg_seconds": round(sum(r["seconds"] for r in rows) / denominator, 1),
              "tool_failure_rate": round(
                  sum(r["tool_failures"] for r in rows) / calls, 3),
              "step_limit_rate": round(
                  sum(r["hit_step_limit"] for r in rows) / denominator, 3),
              "metadata": settings,
              "rows": rows}
    if coding_mode:
        report["coding_outcomes"] = {status: sum(row["coding_status"] == status for row in rows)
                                     for status in ("accepted", "rejected", "stopped", "failed")}
    print(json.dumps(report, indent=2))
    return report


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description="Replay a task set and score it.")
    cli.add_argument("tasks", help="JSON Lines file, one task per line")
    cli.add_argument("repeats", nargs="?", type=int, default=1)
    cli.add_argument("--effort", nargs="+", choices=h.LADDER, default=["medium"])
    cli.add_argument("--shard", default="0/1", metavar="I/N",
                     help="run every Nth case starting at case I, to split a set over processes")
    cli.add_argument("--delivery", default="", metavar="CONFIG",
                     help="delivery config whose checks the agent may run through run_checks")
    cli.add_argument("--assisted", action="store_true",
                     help="mark these runs as operator-assisted; successful runs do not count as unassisted passes")
    cli.add_argument("--coding", action="store_true",
                     help="run the full coding executor, required gates and independent review; requires --delivery")
    cli.add_argument("--dry-run", action="store_true",
                     help="print planned cases and comparison settings without models, checks or workspace changes")
    args = cli.parse_args()
    if args.coding and not args.delivery:
        cli.error("--coding requires --delivery with at least one gate check")
    tools = None
    try:
        if args.delivery:
            import delivery_tools
            if args.coding:
                import coding
                coding.configure(args.delivery, programs=PYTHON)
            else:
                registered = delivery_tools.register(args.delivery, checks_only=True, programs=PYTHON)
                tools = eval_tools(registered)
            prepare_checks(delivery_tools.CONFIG)
        reports = [main(args.tasks, args.repeats, level, args.shard, tools, assisted=args.assisted,
                        coding_mode=args.coding, dry_run=args.dry_run) for level in args.effort]
    finally:
        if args.delivery:
            delivery_tools.close()
    if len(reports) > 1 and not args.dry_run:  # the trade-off, one line per level
        print(f"{'effort':8}{'pass rate':>10}{'avg steps':>11}{'avg output tokens':>19}"
              f"{'avg reasoning chars':>21}{'avg seconds':>13}")
        for r in reports:
            rate = r["pass_rate"] if r["pass_rate"] is not None else "n/a"
            print(f"{r['effort']:8}{rate:>10}{r['avg_steps']:>11}"
                  f"{r['avg_output_tokens']:>19}{r['avg_reasoning_chars']:>21}"
                  f"{r['avg_seconds']:>13}")
