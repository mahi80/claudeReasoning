from __future__ import annotations

import json
import os
from pathlib import Path
import queue
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
CONSOLE_STATE = tempfile.TemporaryDirectory(prefix="code-cli-console-")
os.environ.update(AGENT_WORKSPACE=str(Path(CONSOLE_STATE.name) / "workspace"), AGENT_SKILLS=str(ROOT / "skills"),
                  AGENT_TRACE=str(Path(CONSOLE_STATE.name) / "trace.jsonl"),
                  AGENT_CHECKPOINTS=str(Path(CONSOLE_STATE.name) / "checkpoints"), LLM_API_KEY="EMPTY")
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT / "harness"))
import code_cli
import mini_harness as h
import mock_integrations
import mock_llm
import mock_runpod
import task_store

LLM, PORT = mock_llm.start()
PROVIDER, PROVIDER_PORT = mock_integrations.start()
CLI_OWNER = {"tenant": "local", "user": "cli"}


class CodeCliTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="code-cli-tests-")
        self.state = Path(self.temp.name)
        self.workspace = self.state / "workspace"
        self.workspace.mkdir()
        self.config = self.state / "checks.json"
        self.config.write_text(json.dumps({"checks": {"tests": {"argv": [sys.executable, "-I", "-c",
            "import runpy; m=runpy.run_path('app.py'); assert m['add'](2, 3)==5"], "timeout": 10}}, "gate": ["tests"]}))
        self.integrations = self.state / "integrations.json"
        self.integrations.write_text(json.dumps(mock_integrations.configuration(PROVIDER_PORT)))
        self.result = self.state / "result.json"
        self.sandbox_log = self.state / "sandbox.log"
        sandbox = json.dumps([sys.executable, str(ROOT / "tests" / "sandbox_shim.py"), str(self.sandbox_log)])
        self.env = {**os.environ, "LLM_BASE_URL": f"http://127.0.0.1:{PORT}/v1", "LLM_API_KEY": "test-key",
                    "LLM_MODEL": "mock", "AGENT_WORKSPACE": str(self.workspace), "AGENT_SKILLS": str(ROOT / "skills"),
                    "AGENT_TRACE": str(self.state / "trace.jsonl"), "AGENT_CHECKPOINTS": str(self.state / "checkpoints"),
                    "AGENT_DELIVERY_CONFIG": str(self.config), "AGENT_MCP_CONFIG": "", "AGENT_INTEGRATIONS_CONFIG": "",
                    "AGENT_SANDBOX_COMMAND": sandbox,
                    "RUNPOD_POD_ID": "", "NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost",
                    "FIXTURE_CONNECTOR_TOKEN": "fixture-token", "AGENT_AUTO_APPROVE": "0"}

    def tearDown(self):
        self.temp.cleanup()

    def run_cli(self, *args, stdin=None, env=None):
        return subprocess.run([sys.executable, str(ROOT / "harness" / "code_cli.py"), *args],
                              cwd=ROOT, env=env or self.env, input=stdin, capture_output=True, text=True, timeout=60)

    def test_cli_never_starts_or_stops_a_shared_gpu_pod(self):
        pod, port = mock_runpod.start()
        try:
            for running, expected in ((False, 3), (True, 0)):
                with self.subTest(running=running):
                    mock_runpod.STATE.update(running=running, polls_left=0, starts=0, stops=0)
                    process = self.run_cli("[scenario:coding] pod fixture", env=self.env | {
                        "RUNPOD_POD_ID": "pod123", "RUNPOD_API_KEY": "rp-key",
                        "RUNPOD_API": f"http://127.0.0.1:{port}/v1", "LLM_HEALTH_URL": f"http://127.0.0.1:{port}/health"})
                    self.assertEqual(process.returncode, expected, process.stdout + process.stderr)
                    self.assertEqual((mock_runpod.STATE["starts"], mock_runpod.STATE["stops"]), (0, 0))
                    if not running:
                        self.assertIn("already-running model pod", process.stderr)
        finally:
            pod.shutdown()
            pod.server_close()

    def test_one_shot_runs_real_tools_gates_review_and_structured_result(self):
        process = self.run_cli("--run-id", "cli-test", "--result", str(self.result), "[scenario:coding] implement addition")
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        result = json.loads(self.result.read_text())
        self.assertEqual(result["status"], "accepted")
        self.assertEqual(result["checks"][0]["exit"], 0)
        self.assertEqual(result["review"], "PASS")
        self.assertEqual(result["run"], "cli-test")
        self.assertIn("return a + b", (self.workspace / "app.py").read_text())
        self.assertIn("Coding: review", process.stderr)
        events = [json.loads(line) for line in (self.state / "trace.jsonl").read_text().splitlines()]
        self.assertTrue(any(event.get("agent") == "worker" for event in events))

    def test_gate_failure_has_nonzero_exit_and_rejected_result(self):
        process = self.run_cli("--result", str(self.result), "[scenario:coding] badgate")
        self.assertEqual(process.returncode, 1, process.stdout + process.stderr)
        result = json.loads(self.result.read_text())
        self.assertEqual(result["status"], "rejected")
        self.assertNotEqual(result["checks"][0]["exit"], 0)
        self.assertEqual(result["review"], "")

    def test_review_failure_cannot_exit_successfully(self):
        process = self.run_cli("--result", str(self.result), "[scenario:coding] reviewfail")
        self.assertEqual(process.returncode, 1, process.stdout + process.stderr)
        self.assertEqual(json.loads(self.result.read_text())["status"], "rejected")

    def test_execution_stop_has_distinct_exit_code(self):
        process = self.run_cli("--result", str(self.result), "[scenario:coding] stopped",
                               env=self.env | {"AGENT_MAX_TOTAL_TOKENS": "1"})
        self.assertEqual(process.returncode, 2, process.stdout + process.stderr)
        self.assertEqual(json.loads(self.result.read_text())["status"], "stopped")

    def test_interactive_tasks_get_separate_runs(self):
        process = self.run_cli("--interactive", stdin="[scenario:coding] first\n[scenario:coding] second\n/exit\n")
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        self.assertEqual(process.stdout.count("ACCEPTED ["), 2)
        events = [json.loads(line) for line in (self.state / "trace.jsonl").read_text().splitlines()]
        self.assertEqual(len({event["run"] for event in events if event["event"] == "coding_stage"}), 2)

    def test_bad_inputs_do_not_call_model(self):
        cases = [("--run-id", "../outside", "task"), ("--resume", "task"),
                 ("--interactive", "--run-id", "shared"), ("--result", str(self.workspace / "result.json"), "task"),
                 ("--effort", "turbo", "task")]
        before = len(mock_llm.REQUESTS)
        for args in cases:
            with self.subTest(args=args):
                self.assertEqual(self.run_cli(*args).returncode, 2)
        self.assertEqual(len(mock_llm.REQUESTS), before)

    def test_missing_or_workspace_owned_config_fails_closed(self):
        before = len(mock_llm.REQUESTS)
        process = self.run_cli("task", env=self.env | {"AGENT_DELIVERY_CONFIG": ""})
        self.assertEqual(process.returncode, 2)
        process = self.run_cli("--config", str(self.workspace / "checks.json"), "task")
        self.assertEqual(process.returncode, 3)
        self.assertEqual(len(mock_llm.REQUESTS), before)

    def test_one_shot_connectors_read_all_providers_and_deny_publication(self):
        before = len(mock_integrations.CALLS)
        process = self.run_cli("[scenario:coding] connectors", env=self.env | {
            "AGENT_INTEGRATIONS_CONFIG": str(self.integrations), "AGENT_AUTO_APPROVE": "1"})
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        calls = mock_integrations.CALLS[before:]
        self.assertEqual(len(calls), 3)
        self.assertTrue(all(call["method"] == "GET" and call["authenticated"] for call in calls))
        self.assertTrue(any(call["path"].startswith("/jira/search/jql") for call in calls))
        commands = [json.loads(line) for line in self.sandbox_log.read_text().splitlines()]
        self.assertIn(json.loads(self.config.read_text())["checks"]["tests"]["argv"], commands)

    def test_connectors_without_a_sandbox_are_refused_before_any_model_call(self):
        before, calls = len(mock_llm.REQUESTS), len(mock_integrations.CALLS)
        for sandbox, reason in (("", "Connectors need AGENT_SANDBOX_COMMAND"), ("[]", "JSON list of command-line words"),
                                ("not json", "Connector configuration refused"), ('["", "x"]', "JSON list of command-line words")):
            with self.subTest(sandbox=sandbox):
                process = self.run_cli("[scenario:coding] connectors", env=self.env | {
                    "AGENT_INTEGRATIONS_CONFIG": str(self.integrations), "AGENT_SANDBOX_COMMAND": sandbox})
                self.assertEqual(process.returncode, 3, process.stdout + process.stderr)
                self.assertIn(reason, process.stderr)
        self.assertEqual(len(mock_llm.REQUESTS), before)
        self.assertEqual(len(mock_integrations.CALLS), calls)

    def test_piped_interactive_input_cannot_approve_publication(self):
        for choice in ("no", "yes"):
            with self.subTest(choice=choice):
                before = len(mock_integrations.CALLS)
                process = self.run_cli("--interactive", stdin=f"[scenario:coding] connectors {choice}\n{choice}\n/exit\n",
                                       env=self.env | {"AGENT_INTEGRATIONS_CONFIG": str(self.integrations)})
                self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
                writes = [call for call in mock_integrations.CALLS[before:] if call["method"] != "GET"]
                self.assertEqual(writes, [])
                self.assertIn("github__create_request from", process.stderr)
                self.assertIn("denied: stdin is not a terminal", process.stderr)

    def test_provider_keys_are_not_in_model_requests_or_output(self):
        before = len(mock_llm.REQUESTS)
        process = self.run_cli("[scenario:coding] connectors secrecy", env=self.env | {
            "AGENT_INTEGRATIONS_CONFIG": str(self.integrations)})
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        self.assertNotIn("fixture-token", json.dumps(mock_llm.REQUESTS[before:]))
        self.assertNotIn("test-key", process.stdout + process.stderr)
        self.assertNotIn("fixture-token", process.stdout + process.stderr)

    def store(self):
        return task_store.TaskStore(self.state / "checkpoints" / "tasks", self.workspace)

    def test_stopped_task_is_listed_and_resumes_with_its_recorded_text_and_effort(self):
        process = self.run_cli("--run-id", "r1", "--effort", "medium", "[scenario:coding] resumable",
                               env=self.env | {"AGENT_MAX_TOTAL_TOKENS": "1"})
        self.assertEqual(process.returncode, 2, process.stdout + process.stderr)
        self.assertIn("Resume with: python harness/code_cli.py --resume --run-id r1", process.stderr)
        listing = self.run_cli("--tasks", env=self.env | {"AGENT_DELIVERY_CONFIG": ""})
        self.assertEqual(listing.returncode, 0, listing.stderr)
        self.assertRegex(listing.stdout, r"r1\s+stopped\s+attempt 1\s+medium")
        process = self.run_cli("--resume", "--run-id", "r1", "--result", str(self.result))
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        result = json.loads(self.result.read_text())
        self.assertEqual((result["status"], result["effort"]), ("accepted", "medium"))
        record = self.store().get("r1")
        self.assertEqual((record["status"], record["attempts"], record["task"]),
                         ("accepted", 2, "[scenario:coding] resumable"))
        self.assertEqual(record["review"], "PASS")

    def test_resume_and_run_id_misuse_fails_before_model_calls(self):
        store = self.store()
        store.create("done", CLI_OWNER, "cli", "coding", "high", "finished task")
        store.update("done", status="accepted")
        store.create("paused", CLI_OWNER, "cli", "coding", "high", "paused task")
        store.update("paused", status="stopped")
        store.create("web", {"tenant": "team", "user": "alice"}, "server", "coding", "high", "web task")
        store.update("web", status="stopped")
        cases = [("--resume", "--run-id", "done"), ("--resume", "--run-id", "missing"),
                 ("--resume", "--run-id", "missing", "explicit task"),
                 ("--resume", "--run-id", "paused", "different text"), ("--run-id", "paused", "paused task"),
                 ("--resume", "--run-id", "web"), ("--force", "task")]
        before = len(mock_llm.REQUESTS)
        for args in cases:
            with self.subTest(args=args):
                process = self.run_cli(*args)
                self.assertEqual(process.returncode, 2, process.stdout + process.stderr)
        self.assertEqual(len(mock_llm.REQUESTS), before)
        self.assertEqual(store.get("paused")["attempts"], 1)
        self.assertEqual(store.get("web")["status"], "stopped")

    def test_running_record_needs_force_after_a_crash(self):
        store = self.store()
        store.create("crashed", CLI_OWNER, "cli", "coding", "high", "[scenario:coding] crashed")
        store.update("crashed", status="running")
        process = self.run_cli("--resume", "--run-id", "crashed")
        self.assertEqual(process.returncode, 2)
        self.assertIn("--force", process.stderr)
        process = self.run_cli("--resume", "--force", "--run-id", "crashed")
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        self.assertEqual(store.get("crashed")["attempts"], 2)

    def test_sigint_at_a_completed_write_saves_the_checkpoint_and_resume_does_not_repeat_it(self):
        script = """import signal, sys
sys.path.insert(0, 'harness')
import code_cli
import mini_harness as h
def interrupt(record):
    if record['event'] == 'tool' and record['agent'] == 'main' and record['tool'] == 'write_file':
        signal.raise_signal(signal.SIGINT)
h.LISTENERS.append(interrupt)
sys.exit(code_cli.main(['--run-id', 'safe-interrupt', '[scenario:coding] safe interrupt']))
"""
        process = subprocess.run([sys.executable, "-c", script], cwd=ROOT, env=self.env,
                                 capture_output=True, text=True, timeout=60)
        self.assertEqual(process.returncode, 130, process.stdout + process.stderr)
        record = self.store().get("safe-interrupt")
        self.assertEqual(record["status"], "interrupted")
        self.assertGreater(record["tokens"], 0)
        checkpoint = json.loads((self.state / "checkpoints" / "safe-interrupt.json").read_text())
        self.assertEqual(checkpoint["format"], 2)
        process = self.run_cli("--resume", "--run-id", "safe-interrupt")
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        events = [json.loads(line) for line in (self.state / "trace.jsonl").read_text().splitlines()]
        self.assertEqual(sum(row["event"] == "tool" and row["tool"] == "write_file" for row in events), 1)
        self.assertEqual(self.store().get("safe-interrupt")["status"], "accepted")

    def test_keyboard_interrupt_records_an_interrupted_task_that_resumes(self):
        script = ("import sys; sys.path.insert(0, 'harness'); from unittest.mock import patch; import code_cli; "
                  "patch.object(code_cli.coding, 'run', side_effect=KeyboardInterrupt).start(); "
                  "sys.exit(code_cli.main(['--run-id', 'ctrl-c', '[scenario:coding] interrupted']))")
        process = subprocess.run([sys.executable, "-c", script], cwd=ROOT, env=self.env,
                                 capture_output=True, text=True, timeout=60)
        self.assertEqual(process.returncode, 130, process.stdout + process.stderr)
        self.assertIn("resume with: python harness/code_cli.py --resume --run-id ctrl-c", process.stderr)
        self.assertEqual(self.store().get("ctrl-c")["status"], "interrupted")
        process = self.run_cli("--resume", "--run-id", "ctrl-c")
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        self.assertEqual(self.store().get("ctrl-c")["status"], "accepted")



class FakeTerminal:
    def __init__(self, tty=True):
        self.tty, self.typed = tty, queue.Queue()

    def isatty(self):
        return self.tty

    def readline(self):
        return self.typed.get()

    def type(self, text):
        self.typed.put(text + "\n")


class Screen:
    def __init__(self):
        self.text, self.changed = "", threading.Condition()

    def write(self, text):
        with self.changed:
            self.text += text
            self.changed.notify_all()

    def flush(self):
        pass

    def requests(self, count=1):
        with self.changed:
            found = self.changed.wait_for(lambda: len(PROMPT.findall(self.text)) >= count, 5)
            assert found, self.text
            return PROMPT.findall(self.text)


PROMPT = re.compile(r"Approval request ([0-9a-f]{4}) from (.+?): (\S+)")


class ConsoleApprovalTests(unittest.TestCase):
    def setUp(self):
        self.terminal, self.screen = FakeTerminal(), Screen()
        self.console = code_cli.Console(self.terminal, self.screen)
        self.results = {}

    def ask(self, agent, tool="github__merge_request", budget=None):
        def body():
            h.AGENT.set(agent)
            if budget is not None:
                h.BUDGET.set(budget)
            try:
                self.results[agent] = self.console.approve(tool, {"number": 7})
            except h.BudgetExceeded as err:
                self.results[agent] = err
        thread = threading.Thread(target=body)
        thread.start()
        return thread

    def test_concurrent_requests_are_asked_one_at_a_time_and_bound_to_their_id(self):
        first, second = self.ask("worker (merge)"), self.ask("worker (comment)", "github__comment")
        (request, agent, tool), = self.screen.requests(1)
        time.sleep(0.4)
        self.assertEqual(len(PROMPT.findall(self.screen.text)), 1, "a second prompt opened before the first was answered")
        self.terminal.type(f"yes {request}")
        _, (other, other_agent, _) = self.screen.requests(2)
        self.assertNotEqual(other, request)
        self.terminal.type(f"yes {request}")
        first.join(5), second.join(5)
        self.assertEqual(self.results[agent], True)
        self.assertEqual(self.results[other_agent], False)
        self.assertIn(f"Request {other} denied", self.screen.text)

    def test_plain_yes_and_lines_typed_before_the_prompt_do_not_approve(self):
        with patch.object(code_cli.uuid, "uuid4", return_value=Mock(hex="beef" * 8)), \
             patch.object(code_cli, "APPROVAL_TIMEOUT", 0.5):
            self.terminal.type("yes beef")
            self.console.start()
            deadline = time.monotonic() + 5
            while self.console.lines.empty() and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertFalse(self.console.approve("github__merge_request", {}))
            thread = self.ask("main")
            self.screen.requests(2)
            self.terminal.type("yes")
            thread.join(5)
        self.assertIs(self.results["main"], False)

    def test_unanswered_request_times_out_as_denied(self):
        with patch.object(code_cli, "APPROVAL_TIMEOUT", 0.3):
            started = time.monotonic()
            self.assertFalse(self.console.approve("github__merge_request", {}))
        self.assertLess(time.monotonic() - started, 3)
        self.assertIn("denied", self.screen.text)

    def test_interrupt_denies_the_open_request_and_stops_the_run(self):
        budget = h.RunBudget(h.EFFORTS["low"])
        thread = self.ask("worker (merge)", budget=budget)
        (request, _, _), = self.screen.requests(1)
        handler = code_cli.interrupt_handler(self.console, {"budget": budget})
        handler(signal.SIGINT, None)
        thread.join(5)
        self.assertEqual(budget.stopped, "interrupt")
        self.assertIsInstance(self.results["worker (merge)"], h.BudgetExceeded)
        self.terminal.type(f"yes {request}")
        self.assertFalse(self.console.approve("github__merge_request", {}))

    def test_answer_after_the_run_stopped_cannot_approve(self):
        budget = h.RunBudget(h.EFFORTS["low"])
        thread = self.ask("main", budget=budget)
        (request, _, _), = self.screen.requests(1)
        budget.stopped = "time budget"
        self.terminal.type(f"yes {request}")
        thread.join(5)
        self.assertIsInstance(self.results["main"], h.BudgetExceeded)

    def test_piped_stdin_denies_without_reading(self):
        console = code_cli.Console(FakeTerminal(tty=False), self.screen)
        self.assertFalse(console.approve("github__merge_request", {}))
        self.assertIsNone(console.reader)

    def test_interrupt_at_an_idle_prompt_exits_immediately(self):
        handler = code_cli.interrupt_handler(self.console, {})
        with self.assertRaises(KeyboardInterrupt):
            handler(signal.SIGINT, None)
        self.assertTrue(self.console.interrupted.is_set())

    def test_agent_and_tool_names_are_printed_without_control_characters(self):
        thread = self.ask("worker (x\rApproval request 0000 from main: github__comment\x1b[2K)")
        (request, agent, tool), = self.screen.requests(1)
        self.assertNotIn("\r", self.screen.text)
        self.assertNotIn("\x1b", self.screen.text)
        self.terminal.type("no")
        thread.join(5)


if __name__ == "__main__":
    try:
        unittest.main()
    finally:
        LLM.shutdown()
        PROVIDER.shutdown()
