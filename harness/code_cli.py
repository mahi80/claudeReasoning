from __future__ import annotations

import argparse
from dataclasses import asdict
import json
import os
from pathlib import Path
import queue
import re
import signal
import sys
import threading
import time
import uuid

import coding
import delivery_tools
import integrations
import mini_harness as h
import pod_manager
import task_store

EXIT = {"accepted": 0, "rejected": 1, "stopped": 2, "failed": 3}
OWNER = {"tenant": "local", "user": "cli"}
APPROVAL_TIMEOUT = float(os.environ.get("APPROVAL_TIMEOUT", "300"))


class Console:
    """One stdin reader per process; approvals are asked one at a time, on a terminal only."""

    def __init__(self, stream=None, out=None):
        self.stream, self.out = stream or sys.stdin, out or sys.stderr
        self.lines: queue.Queue[str] = queue.Queue()
        self.closed = threading.Event()
        self.interrupted = threading.Event()
        self.asking = threading.Lock()
        self.reader: threading.Thread | None = None

    def terminal(self) -> bool:
        return bool(self.stream) and self.stream.isatty()

    def start(self) -> None:
        if self.reader is None:
            self.reader = threading.Thread(target=self._read, daemon=True, name="stdin-reader")
            self.reader.start()

    def _read(self) -> None:
        for line in iter(self.stream.readline, ""):
            self.lines.put(line)
        self.closed.set()

    def discard(self) -> None:
        self.start()
        while True:
            try:
                self.lines.get_nowait()
            except queue.Empty:
                return

    def line(self, timeout: float | None = None) -> str | None:
        """The next line; None at end of input, on timeout or after an interrupt."""
        self.start()
        deadline = None if timeout is None else time.monotonic() + timeout
        while not self.interrupted.is_set():
            wait = 0.2 if deadline is None else min(0.2, deadline - time.monotonic())
            if wait <= 0:
                return None
            try:
                return self.lines.get(timeout=wait)
            except queue.Empty:
                if self.closed.is_set() and self.lines.empty():
                    return None
        return None

    def approve(self, name: str, arguments: dict) -> bool:
        agent, tool = h.printable(h.AGENT.get()), h.printable(name)
        if not self.terminal():
            print(f"Approval for {tool} from {agent} denied: stdin is not a terminal.", file=self.out, flush=True)
            return False
        if not self.asking.acquire(timeout=h.time_left(APPROVAL_TIMEOUT)):
            h.time_left(APPROVAL_TIMEOUT)
            return False
        try:
            if self.interrupted.is_set():
                return False
            request = uuid.uuid4().hex[:4]
            self.discard()                  # anything typed before the question is not an answer
            print(f"\nApproval request {request} from {agent}: {tool}\n{json.dumps(arguments, ensure_ascii=True)}\n"
                  f"Type 'yes {request}' to approve; anything else denies: ", end="", file=self.out, flush=True)
            answer = self.line(h.time_left(APPROVAL_TIMEOUT))
            h.time_left(APPROVAL_TIMEOUT)
            granted = (answer is not None and not self.interrupted.is_set()
                       and answer.lower().split() == ["yes", request])
            print(f"Request {request} " + ("approved" if granted else "denied"), file=self.out, flush=True)
            return granted
        finally:
            self.asking.release()

    def interrupt(self) -> None:
        self.interrupted.set()


def interrupt_handler(console: Console, running: dict):
    """Stop through the shared budget so a completed tool's result is checkpointed before exit."""
    def handle(signum, frame):
        console.interrupt()
        budget = running.get("budget")
        if budget is not None:
            with budget.lock:
                budget.stopped = budget.stopped or "interrupt"
        else:
            raise KeyboardInterrupt
    return handle


def progress(record: dict) -> None:
    event = record["event"]
    if event == "coding_stage":
        print(f"Coding: {record['stage']}", file=sys.stderr, flush=True)
    elif event == "check":
        print(f"Check {record['name']}: exit={record['exit']}", file=sys.stderr, flush=True)
    elif event == "coding_review":
        print("Review: " + ("passed" if record["passed"] else "rejected"), file=sys.stderr, flush=True)


def list_tasks(store: task_store.TaskStore) -> int:
    for record in store.list(OWNER, "cli"):
        stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime(record["updated"]))
        task = " ".join(record["task"].split())
        print(f"{record['id']}  {record['status']:<11}  attempt {record['attempts']}  {record['effort']:<6}  "
              f"{stamp}  {task[:80]}", flush=True)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verified coding tasks using the configured DeepSeek/OpenAI-compatible endpoint.")
    parser.add_argument("task", nargs="*")
    parser.add_argument("--interactive", action="store_true", help="read successive tasks; /exit quits")
    parser.add_argument("--config", default=os.environ.get("AGENT_DELIVERY_CONFIG", ""), help="operator-owned checks config outside the workspace")
    parser.add_argument("--effort", choices=h.LADDER, help="default: high, or the recorded effort when resuming")
    parser.add_argument("--run-id", default="")
    parser.add_argument("--resume", action="store_true", help="continue a stopped, interrupted or failed task")
    parser.add_argument("--force", action="store_true", help="resume a task still recorded as running after a crash")
    parser.add_argument("--tasks", action="store_true", help="list recorded terminal tasks and exit")
    parser.add_argument("--result", default="", help="write the latest structured result outside the editable workspace")
    args = parser.parse_args(argv)
    initial = " ".join(args.task).strip()
    try:
        store = task_store.from_env(h.WORKSPACE, h.CHECKPOINT_DIR)
    except ValueError as err:
        parser.error(str(err))
    if args.tasks:
        return list_tasks(store)
    if not args.config:
        parser.error("--config or AGENT_DELIVERY_CONFIG is required")
    if args.run_id and not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", args.run_id):
        parser.error("--run-id must contain 1-64 letters, digits, underscores or hyphens")
    if args.resume and (not args.run_id or args.interactive):
        parser.error("--resume requires --run-id and a one-shot task")
    if args.force and not args.resume:
        parser.error("--force only applies to --resume")
    record = store.get(args.run_id) if args.run_id else None
    if args.resume and record is None:
        parser.error(f"unknown task {args.run_id}")
    if record and (record["owner"] != OWNER or record["runner"] != "cli" or record["mode"] != "coding"):
        parser.error(f"task {args.run_id} belongs to another client")
    if args.resume and record:
        if initial and initial != record["task"]:
            parser.error("a resumed task keeps its recorded text; omit the task or repeat it exactly")
        if record["status"] not in task_store.RESUMABLE | (task_store.ACTIVE if args.force else set()):
            hint = "; add --force if that process has exited" if record["status"] in task_store.ACTIVE else ""
            parser.error(f"task {args.run_id} is {record['status']} and cannot be resumed{hint}")
        initial, args.effort = record["task"], args.effort or record["effort"]
    elif record:
        parser.error(f"task {args.run_id} already exists; use --resume or another --run-id")
    args.effort = args.effort or "high"
    if not initial and not args.interactive:
        parser.error("a task or --interactive is required")
    if args.interactive and args.run_id:
        parser.error("interactive tasks get separate run IDs; --run-id is one-shot only")
    result_path = Path(args.result).resolve() if args.result else None
    if result_path and (result_path.is_relative_to(h.WORKSPACE.resolve()) or not result_path.parent.is_dir()):
        parser.error("--result must have an existing parent outside the workspace")

    console = Console()
    running: dict = {}
    old_operator, old_handler = h.ask_operator, None
    tools = []
    h.ask_operator = console.approve
    h.LISTENERS.append(progress)
    if threading.current_thread() is threading.main_thread():
        old_handler = signal.signal(signal.SIGINT, interrupt_handler(console, running))
    status = 0
    current = ""
    try:
        h.WORKSPACE.mkdir(parents=True, exist_ok=True)
        coding.configure(args.config)
        if h.MCP_CONFIG:
            import mcp_bridge
            tools.extend(mcp_bridge.load_config(h.MCP_CONFIG))
        config = os.environ.get("AGENT_INTEGRATIONS_CONFIG", "")
        if config:
            try:
                tools.extend(integrations.load_config(config))
            except ValueError as err:
                print(f"Connector configuration refused: {err}", file=sys.stderr)
                return 3
        message = initial
        while True:
            if not message:
                if not args.interactive:
                    break
                print("coding> ", end="", file=sys.stderr, flush=True)
                line = console.line()
                if line is None:
                    break
                message = line.strip()
                if message in {"/exit", "/quit"}:
                    break
                if not message:
                    continue
            if pod_manager.POD_ID and not pod_manager.healthy():
                print("Coding CLI requires an already-running model pod; it never starts or stops GPU billing.",
                      file=sys.stderr)
                return 3
            current = args.run_id or uuid.uuid4().hex[:12]
            if record:
                store.claim_resume(current, force=args.force)
            else:
                store.create(current, OWNER, "cli", "coding", args.effort, message)
            token = h.RUN_ID.set(current)
            running["run"] = current
            budget_token = None
            try:
                store.update(current, status="running")
                running["budget"] = budget = h.RunBudget(h.EFFORTS[args.effort])
                budget_token = h.BUDGET.set(budget)
                result = coding.run(message, effort=args.effort, resume=args.resume, extra_tools=tuple(tools))
                interrupted = console.interrupted.is_set()
                state = "interrupted" if interrupted else result.status
                store.update(current, status=state, answer=result.answer, checks=result.checks,
                             review=result.review, tokens=budget.tokens)
                print(f"{state.upper()} [{current}]\n{h.printable(result.answer)}", flush=True)
                for row in result.checks:
                    print(f"Check {row['name']}: exit={row['exit']} ({row['seconds']}s)", flush=True)
                if result.review:
                    print("Independent review:\n" + h.printable(h.clip(result.review, 2000)), flush=True)
                if result.status in task_store.RESUMABLE:
                    print(f"Resume with: python harness/code_cli.py --resume --run-id {current}", file=sys.stderr, flush=True)
                if result_path:
                    result_path.write_text(json.dumps({"run": current, "effort": args.effort,
                                                       **asdict(result)}, indent=2, ensure_ascii=True), encoding="utf-8")
                status = 130 if interrupted else EXIT[result.status]
                current = ""
                running.clear()
            finally:
                pod_manager.touch()
                running.pop("budget", None)
                if budget_token is not None:
                    h.BUDGET.reset(budget_token)
                h.RUN_ID.reset(token)
            if not args.interactive:
                break
            message = ""
        return status
    except KeyboardInterrupt:
        if current:
            store.update(current, status="interrupted", answer="Interrupted from the terminal.")
            print(f"Interrupted. Inspect workspace changes, then resume with: "
                  f"python harness/code_cli.py --resume --run-id {current}", file=sys.stderr)
        else:
            print("Interrupted.", file=sys.stderr)
        return 130
    except Exception as err:
        if current:
            store.update(current, status="failed", answer=f"Coding client failed: {type(err).__name__}")
        print(f"Coding client failed: {type(err).__name__}", file=sys.stderr)
        return 3
    finally:
        if old_handler is not None:
            signal.signal(signal.SIGINT, old_handler)
        h.ask_operator = old_operator
        h.LISTENERS.remove(progress)
        integrations.close()
        delivery_tools.close()
        if h.MCP_CONFIG:
            import mcp_bridge
            mcp_bridge.close()
        h.client.close()


if __name__ == "__main__":
    sys.exit(main())
