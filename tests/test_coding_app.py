from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
import unittest
from unittest.mock import patch

import httpx
import uvicorn
from coding_ui_fixture import Fixture, ROOT
import mock_integrations

with socket.socket() as sock:
    sock.bind(("127.0.0.1", 0))
    PORT = sock.getsockname()[1]
BASE = f"http://127.0.0.1:{PORT}"
FIXTURE = Fixture(BASE)
s = FIXTURE.server
HTTP = httpx.Client(headers=FIXTURE.headers)
WEB = uvicorn.Server(uvicorn.Config(s.app, host="127.0.0.1", port=PORT, log_level="error"))
THREAD = threading.Thread(target=WEB.run, daemon=True)
THREAD.start()
DEADLINE = time.monotonic() + 10
while not WEB.started and time.monotonic() < DEADLINE:
    time.sleep(0.01)
assert WEB.started, "fixture did not start"


def post(message: str, mode: str = "coding"):
    response = HTTP.post(BASE + "/chat", data={"message": message, "effort": "high", "mode": mode}, timeout=10)
    assert response.status_code == 200, response.text
    return re.search(r'sse-connect="/runs/(\w+)/events"', response.text).group(1), response.text


def events(run_id: str, callback=None, client=None, base=BASE):
    rows = []
    with (client or HTTP).stream("GET", base + f"/runs/{run_id}/events", timeout=40) as response:
        kind, lines = "", []
        for line in response.iter_lines():
            if line.startswith("event: "):
                kind = line[7:]
            elif line.startswith("data: "):
                lines.append(line[6:])
            elif line == "" and kind:
                text = "\n".join(lines)
                rows.append((kind, text))
                if callback:
                    callback(kind, text)
                if kind == "done":
                    break
                kind, lines = "", []
    return rows


def answer(rows):
    return next(text for kind, text in rows if kind == "answer")


def outcome(rows):
    return next(text for kind, text in rows if kind == "outcome")


class CodingAppTests(unittest.TestCase):
    def test_configured_page_defaults_to_coding_and_high_effort(self):
        page = HTTP.get(BASE + "/").text
        self.assertIn('name="mode" value="coding" checked', page)
        self.assertIn('value="high" selected', page)
        self.assertIn('aria-label="Task"', page)

    def test_http_coding_uses_real_executor_and_reports_verified_result(self):
        run, _ = post("[scenario:coding] HTTP addition")
        rows = events(run)
        text = answer(rows)
        self.assertTrue(outcome(rows).startswith("<strong>Accepted</strong>"), outcome(rows))
        self.assertIn("tests: passed (exit=0", outcome(rows))
        self.assertIn("Independent review:<br>PASS", text)
        self.assertIn("return a + b", (FIXTURE.workspace / "app.py").read_text())
        checks = json.loads((FIXTURE.state / "checks.json").read_text())
        sandboxed = [json.loads(line) for line in (FIXTURE.state / "sandbox.log").read_text().splitlines()]
        self.assertIn(checks["checks"]["tests"]["argv"], sandboxed)
        self.assertIn(("status", "Coding: checks"), rows)
        self.assertIn(("status", "Coding review: passed"), rows)
        self.assertEqual(rows[-1], ("done", "ok"))
        self.assertEqual(events(run), rows)

    def test_failing_gate_is_rejected_not_accepted(self):
        run, _ = post("[scenario:coding] HTTP badgate")
        rows = events(run)
        text = answer(rows)
        self.assertTrue(outcome(rows).startswith("<strong>Rejected</strong>"), outcome(rows))
        self.assertIn("tests: did not pass", outcome(rows))
        self.assertNotIn("Independent review:<br>PASS", text)

    def test_unavailable_check_is_rejected_with_an_explicit_missing_exit_code(self):
        with patch.object(s.delivery_tools, "run_check", return_value=(None, "check unavailable", 0)):
            run, _ = post("[scenario:coding] HTTP unavailable check")
            rows = events(run)
        self.assertTrue(outcome(rows).startswith("<strong>Rejected</strong>"), outcome(rows))
        self.assertIn("exit=none", outcome(rows))

    def test_failed_review_is_rejected(self):
        run, _ = post("[scenario:coding] HTTP reviewfail")
        rows = events(run)
        text = answer(rows)
        self.assertTrue(outcome(rows).startswith("<strong>Rejected</strong>"), outcome(rows))
        self.assertIn("Missing requested behavior", text)

    def test_stopped_budget_is_not_accepted(self):
        with patch.object(s.h, "RUN_MAX_TOKENS", 1):
            run, _ = post("[scenario:coding] HTTP stopped")
            rows = events(run)
        self.assertTrue(outcome(rows).startswith("<strong>Stopped</strong>"), outcome(rows))
        self.assertIn(("status", "Execution stopped: token budget"), rows)

    def test_general_mode_still_works(self):
        run, _ = post("[scenario:basic] HTTP general", "chat")
        rows = events(run)
        self.assertIn("DONE: hello", answer(rows))
        self.assertNotIn("outcome", [kind for kind, _ in rows])

    def test_invalid_modes_blank_tasks_and_unconfigured_coding_rejected(self):
        for data in ({"message": "x", "mode": "invalid"}, {"message": "   ", "mode": "coding"}):
            self.assertEqual(HTTP.post(BASE + "/chat", data=data).status_code, 422)
        with patch.object(s, "CODING_CONFIG", ""):
            self.assertEqual(HTTP.post(BASE + "/chat", data={"message": "x", "mode": "coding"}).status_code, 503)
            page = HTTP.get(BASE + "/").text
            self.assertIn('value="coding" disabled', page)
            self.assertIn('value="medium" selected', page)

    def test_user_report_and_review_text_are_escaped(self):
        run, fragment = post("[scenario:coding] HTTP xss <script>alert(1)</script>")
        text = answer(events(run))
        self.assertNotIn("<script>", fragment + text)
        self.assertIn("&lt;script&gt;", fragment)
        self.assertIn("&lt;script&gt;", text)

    def test_coding_failures_do_not_expose_provider_exception_text(self):
        with patch.object(s.coding, "run", side_effect=RuntimeError("private-provider-secret")):
            run, _ = post("[scenario:coding] HTTP exception")
            rows = events(run)
            text = answer(rows)
        self.assertEqual(outcome(rows), "<strong>Failed</strong>")
        self.assertIn("RuntimeError", text)
        self.assertNotIn("private-provider-secret", text)

    def test_general_tasks_cannot_modify_workspace_during_coding_gate(self):
        started, release, general = threading.Event(), threading.Event(), threading.Event()
        def coding_work(*args, **kwargs):
            started.set()
            assert release.wait(10)
            return s.coding.Result("accepted", "fixture")
        def general_work(*args, **kwargs):
            general.set()
            return "general fixture"
        with patch.object(s.coding, "run", side_effect=coding_work), patch.object(s.h, "run_agent", side_effect=general_work):
            first, _ = post("coding lock fixture")
            try:
                self.assertTrue(started.wait(5))
                second, _ = post("general lock fixture", "chat")
                queued = s.RUNS[second]
                with queued.changed:
                    self.assertTrue(queued.changed.wait_for(lambda: ("status", "Waiting for the shared workspace") in queued.events, timeout=5))
                self.assertFalse(general.is_set())
            finally:
                release.set()
            events(first)
            events(second)
            self.assertTrue(general.is_set())
            self.assertFalse(s.WORKSPACE_LOCK.locked())

    def test_workspace_queue_respects_deadline_without_releasing_another_runs_lock(self):
        s.WORKSPACE_LOCK.acquire()
        try:
            with patch.object(s.h, "RUN_MAX_SECONDS", 0.1), patch.object(s.coding, "run") as execute:
                run, _ = post("queued deadline")
                rows = events(run)
                self.assertEqual(outcome(rows), "<strong>Stopped</strong>")
                self.assertIn("workspace wait budget", answer(rows))
                execute.assert_not_called()
            self.assertTrue(s.WORKSPACE_LOCK.locked())
        finally:
            s.WORKSPACE_LOCK.release()
        run, _ = post("[scenario:coding] after queued deadline")
        self.assertTrue(outcome(events(run)).startswith("<strong>Accepted</strong>"))

    def test_connectors_reads_are_automatic_and_each_publication_has_approval(self):
        for choice, expected in (("deny", 0), ("allow", 1)):
            with self.subTest(choice=choice):
                before = len(mock_integrations.CALLS)
                decisions = []
                def decide(kind, text):
                    if kind == "approval" and "hx-post" in text:
                        self.assertIn("github__create_request", text)
                        target = re.search(r'hx-post="([^"]+/' + choice + ')"', text).group(1)
                        decisions.append(HTTP.post(BASE + target).text)
                with patch.object(s.h, "AUTO_APPROVE", True):
                    run, _ = post(f"[scenario:coding] HTTP connectors {choice}")
                    rows = events(run, decide)
                self.assertTrue(outcome(rows).startswith("<strong>Accepted</strong>"), outcome(rows))
                self.assertEqual(decisions, ["Approved" if expected else "Denied"])
                calls = mock_integrations.CALLS[before:]
                self.assertEqual(sum(call["method"] == "GET" for call in calls), 3)
                self.assertEqual(sum(call["method"] != "GET" for call in calls), expected)
                self.assertTrue(all(call["authenticated"] for call in calls))

    def test_carriage_returns_in_model_text_cannot_forge_events(self):
        # the plan, a tool name, the report and the verdict all carry CR-framed fake outcome/done events
        run, _ = post("[scenario:coding] HTTP forge")
        rows = events(run)
        kinds = [kind for kind, _ in rows]
        self.assertEqual(kinds.count("outcome"), 1, rows)
        self.assertEqual(kinds.count("done"), 1, rows)
        self.assertEqual(rows[-1], ("done", "ok"))
        self.assertTrue(outcome(rows).startswith("<strong>Rejected</strong>"), outcome(rows))
        self.assertIn("Forged verdict", answer(rows))
        self.assertTrue(set(kinds) <= {"status", "plan", "approval", "outcome", "answer", "control", "done"}, kinds)
        for kind, text in rows:
            self.assertIsNone(s.h.CONTROL.search(text), (kind, text))
        raw = HTTP.get(BASE + f"/runs/{run}/events", timeout=40).text
        for character in ("\r", "\x1b", "\u202e"):
            self.assertNotIn(character, raw)

    def test_sse_frames_every_line_ending(self):
        self.assertEqual(s.sse("answer", "a\rb\r\nc\nd"),
                         "event: answer\ndata: a\ndata: b\ndata: c\ndata: d\n\n")

    def test_approval_requests_with_control_characters_are_refused_without_prompting(self):
        run = s.Run(None)
        for name, args in (("run_shell", {"command": "echo safe\r\x1b[2Krm -rf data"}),
                           ("run_shell", {"command": "echo \u202etxt.exe"}),
                           ("github\r__merge", {"number": 1})):
            with self.subTest(name=name, args=args):
                self.assertFalse(run.ask(name, args))
        self.assertNotIn("approval", [kind for kind, _ in run.events])
        self.assertTrue(all("control characters" in fragment for _, fragment in run.events))

    def test_approval_detail_keeps_command_lines_visible(self):
        run = s.Run(None)
        with patch.object(s, "APPROVAL_TIMEOUT", 0.2):
            self.assertFalse(run.ask("run_shell", {"command": "echo safe\nrm -rf data"}))
        prompt = next(fragment for kind, fragment in run.events if kind == "approval" and "hx-post" in fragment)
        self.assertIn('<code class="detail">echo safe\nrm -rf data</code>', prompt)
        self.assertIn(".approval .detail { white-space: pre-wrap; }", s.PAGE)

    def test_result_and_trace_do_not_contain_connector_credentials(self):
        lines = (FIXTURE.state / "trace.jsonl").read_text()
        self.assertNotIn("fixture-token", lines)
        self.assertNotIn("test-key", lines)
        self.assertNotIn("fixture-token", json.dumps(s.EXTRA_TOOLS))

    def test_cancel_during_approval_then_resume_reaches_the_same_verified_result(self):
        before = len(mock_integrations.CALLS)
        replies = []
        def cancel(kind, text):
            if kind == "approval" and "hx-post" in text:
                replies.append(HTTP.post(BASE + f"/runs/{run}/cancel").text)
        with patch.object(s.h, "AUTO_APPROVE", True):
            run, fragment = post("[scenario:coding] HTTP connectors cancel and resume")
            self.assertIn(f'hx-post="/runs/{run}/cancel"', fragment)
            rows = events(run, cancel)
        self.assertEqual(replies, ["Cancelling after the current step"])
        self.assertEqual(outcome(rows), "<strong>Cancelled</strong>")
        self.assertTrue(answer(rows).startswith("Cancelled"), answer(rows))
        self.assertIn(f'hx-post="/runs/{run}/resume"', dict(rows)["control"])
        record = s.TASKS.get(run)
        self.assertEqual((record["status"], record["attempts"], record["cancel_requested"]), ("cancelled", 1, True))
        self.assertEqual(sum(call["method"] != "GET" for call in mock_integrations.CALLS[before:]), 0)
        self.assertEqual(HTTP.post(BASE + f"/runs/{run}/cancel").status_code, 409)

        def allow(kind, text):
            if kind == "approval" and "hx-post" in text:
                target = re.search(r'hx-post="([^"]+/allow)"', text).group(1)
                replies.append(HTTP.post(BASE + target).text)
        with patch.object(s.h, "AUTO_APPROVE", True):
            resumed = HTTP.post(BASE + f"/runs/{run}/resume")
            self.assertEqual(resumed.status_code, 200, resumed.text)
            self.assertIn(f'sse-connect="/runs/{run}/events"', resumed.text)
            self.assertIn("Resume (attempt 2)", resumed.text)
            rows = events(run, allow)
        self.assertTrue(outcome(rows).startswith("<strong>Accepted</strong>"), outcome(rows))
        self.assertEqual(replies[-1], "Approved")
        self.assertEqual(sum(call["method"] != "GET" for call in mock_integrations.CALLS[before:]), 1)
        record = s.TASKS.get(run)
        self.assertEqual((record["status"], record["attempts"], record["review"]), ("accepted", 2, "PASS"))
        self.assertGreater(record["tokens"], 0)
        trace = [json.loads(line) for line in (FIXTURE.state / "trace.jsonl").read_text().splitlines()]
        self.assertTrue(any(row["event"] == "resume" and row["run"] == run and row["turns"] > 0 for row in trace))
        self.assertEqual(HTTP.post(BASE + f"/runs/{run}/resume").status_code, 409)
        self.assertNotIn(f'/runs/{run}/resume"', dict(rows)["control"])

    def test_cancel_after_a_provider_write_preserves_evidence_and_never_repeats_the_write(self):
        before = len(mock_integrations.CALLS)
        published = s.h.record_publication
        def cancel_after_publication(tool, result):
            published(tool, result)
            s.current_run().cancel()
        def allow(kind, fragment):
            if kind == "approval" and "hx-post" in fragment:
                target = re.search(r'hx-post="([^"]+/allow)"', fragment).group(1)
                self.assertEqual(HTTP.post(BASE + target).text, "Approved")
        with patch.object(s.h, "record_publication", side_effect=cancel_after_publication):
            run, _ = post("[scenario:coding] HTTP connectors completed write")
            rows = events(run, allow)
        self.assertEqual(outcome(rows), "<strong>Cancelled</strong>")
        self.assertIn("Already sent to providers", answer(rows))
        checkpoint = json.loads((FIXTURE.state / "checkpoints" / f"{run}.json").read_text())
        self.assertEqual(checkpoint["format"], 2)
        journal_id = checkpoint["evidence"]["journal"]
        journal = FIXTURE.state / "checkpoints" / f"{run}-{journal_id}.evidence.jsonl"
        evidence = [json.loads(line) for line in journal.read_text().splitlines()]
        writes = [row for row in evidence if row["tool"] == "github__create_request"]
        self.assertEqual(len(writes), 1)
        self.assertTrue(json.loads(writes[0]["result"])["ok"])
        s.RUNS.pop(run)
        self.assertEqual(HTTP.post(BASE + f"/runs/{run}/resume").status_code, 200)
        resumed = events(run)
        self.assertTrue(outcome(resumed).startswith("<strong>Accepted</strong>"), outcome(resumed))
        self.assertEqual(sum(call["method"] != "GET" for call in mock_integrations.CALLS[before:]), 1)
        self.assertFalse(any(kind == "approval" and "hx-post" in fragment for kind, fragment in resumed))
        checkpoint = json.loads((FIXTURE.state / "checkpoints" / f"{run}.json").read_text())
        self.assertEqual(checkpoint["evidence"]["journal"], journal_id)
        evidence = [json.loads(line) for line in journal.read_text().splitlines()]
        self.assertEqual(sum(row["tool"] == "write_file" for row in evidence), 1)
        self.assertEqual(sum(row["tool"] == "github__create_request" for row in evidence), 1)
        self.assertEqual(s.TASKS.get(run)["review"], "PASS")

    def test_cancel_during_a_running_gate_stops_it_and_resume_reruns_checks(self):
        check_file = FIXTURE.state / "checks.json"
        original = check_file.read_text()
        flag = FIXTURE.workspace / "gate-started"
        checks = json.loads(original)
        program = "from pathlib import Path; import time; Path('gate-started').write_text('started'); time.sleep(60)"
        checks["checks"]["tests"]["argv"] = [s.sys.executable, "-I", "-c", program]
        checks["checks"]["tests"]["timeout"] = 90
        try:
            check_file.write_text(json.dumps(checks))
            s.coding.configure(str(check_file))
            with patch.object(s.h, "run_agent", return_value="Implemented addition"):
                run, _ = post("[scenario:coding] HTTP cancel active final gate")
                deadline = time.monotonic() + 10
                while not flag.exists() and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertTrue(flag.exists(), "the configured gate did not start")
                started = time.monotonic()
                self.assertEqual(HTTP.post(BASE + f"/runs/{run}/cancel").status_code, 200)
                rows = events(run)
                self.assertLess(time.monotonic() - started, 5)
            self.assertEqual(outcome(rows), "<strong>Cancelled</strong>")
            self.assertEqual(s.TASKS.get(run)["review"], "")
        finally:
            check_file.write_text(original)
            s.coding.configure(str(check_file))
        self.assertEqual(HTTP.post(BASE + f"/runs/{run}/resume").status_code, 200)
        resumed = events(run)
        self.assertTrue(outcome(resumed).startswith("<strong>Accepted</strong>"), outcome(resumed))
        self.assertEqual(s.TASKS.get(run)["checks"][0]["exit"], 0)
        self.assertEqual(s.TASKS.get(run)["review"], "PASS")

    def test_cancel_while_queued_never_starts_the_task(self):
        with patch.object(s.coding, "run") as coding_run:
            s.WORKSPACE_LOCK.acquire()
            try:
                run, _ = post("[scenario:coding] queued cancel")
                queued = s.RUNS[run]
                with queued.changed:
                    self.assertTrue(queued.changed.wait_for(
                        lambda: ("status", "Waiting for the shared workspace") in queued.events, timeout=5))
                self.assertEqual(s.TASKS.get(run)["status"], "queued")
                self.assertEqual(HTTP.post(BASE + f"/runs/{run}/cancel").status_code, 200)
                rows = events(run)
            finally:
                s.WORKSPACE_LOCK.release()
        coding_run.assert_not_called()
        self.assertEqual(outcome(rows), "<strong>Cancelled</strong>")
        self.assertTrue(answer(rows).startswith("Cancelled"))
        self.assertEqual(s.TASKS.get(run)["status"], "cancelled")

    def test_restart_marks_tasks_interrupted_and_they_resume_from_the_page(self):
        owner = {"tenant": "fixture-team", "user": "alice"}
        s.TASKS.create("restarted01", owner, "server", "coding", "high", "[scenario:coding] HTTP after restart")
        s.TASKS.update("restarted01", status="running")
        self.assertIn("restarted01", s.TASKS.recover("server"))
        page = HTTP.get(BASE + "/").text
        self.assertIn("Interrupted &middot; attempt 1", page)
        self.assertIn('hx-post="/runs/restarted01/resume"', page)
        bob = httpx.Client(headers={"Authorization": "Bearer " + FIXTURE.other_token})
        try:
            self.assertNotIn("restarted01", bob.get(BASE + "/").text)
            self.assertEqual(bob.post(BASE + "/runs/restarted01/resume").status_code, 404)
            self.assertEqual(s.TASKS.get("restarted01")["status"], "interrupted")
            self.assertEqual(HTTP.post(BASE + "/runs/restarted01/resume").status_code, 200)
            rows = events("restarted01")
            self.assertEqual(bob.post(BASE + "/runs/restarted01/cancel").status_code, 404)
        finally:
            bob.close()
        self.assertTrue(outcome(rows).startswith("<strong>Accepted</strong>"), outcome(rows))
        self.assertEqual(s.TASKS.get("restarted01")["attempts"], 2)
        page = HTTP.get(BASE + "/").text
        self.assertIn("Accepted &middot; attempt 2", page)

    def test_process_restart_recovers_a_pending_task_and_replays_only_its_checkpoint(self):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        base = f"http://127.0.0.1:{port}"
        state = FIXTURE.state / "restart"
        state.mkdir()
        access = json.loads(FIXTURE.auth_config.read_text())
        access["origin"] = base
        auth = state / "access.json"
        auth.write_text(json.dumps(access))
        env = {**os.environ, "AGENT_CHAT_AUTH_CONFIG": str(auth),
               "AGENT_CHECKPOINTS": str(state / "checkpoints"), "AGENT_TASKS": str(state / "tasks"),
               "AGENT_TRACE": str(state / "trace.jsonl")}
        client = httpx.Client(base_url=base, headers=FIXTURE.headers, timeout=10)
        store = s.task_store.TaskStore(state / "tasks", FIXTURE.workspace)
        process = None
        def launch():
            child = subprocess.Popen([sys.executable, "-m", "uvicorn", "server:app", "--app-dir", "app",
                                      "--host", "127.0.0.1", "--port", str(port), "--log-level", "error"],
                                     cwd=ROOT, env=env, stdin=subprocess.DEVNULL,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            deadline = time.monotonic() + 10
            while child.poll() is None and time.monotonic() < deadline:
                try:
                    if client.get("/").status_code == 200:
                        return child
                except httpx.TransportError:
                    pass
                time.sleep(0.02)
            child.terminate()
            child.wait(timeout=10)
            self.fail("restart fixture did not start")
        before = len(mock_integrations.CALLS)
        try:
            process = launch()
            response = client.post("/chat", data={"message": "[scenario:coding] HTTP connectors process restart",
                                                 "mode": "coding", "effort": "high"})
            self.assertEqual(response.status_code, 200, response.text)
            run = re.search(r'sse-connect="/runs/(\w+)/events"', response.text).group(1)
            with client.stream("GET", f"/runs/{run}/events", timeout=30) as stream:
                for line in stream.iter_lines():
                    if line.startswith("data: ") and 'hx-post=' in line:
                        break
                else:
                    self.fail("the pending approval was not reached")
            self.assertEqual(store.get(run)["status"], "running")
            saved = json.loads((state / "checkpoints" / f"{run}.json").read_text())
            self.assertEqual(saved["format"], 2)
            process.terminate()
            process.wait(timeout=10)
            process = launch()
            self.assertEqual(store.get(run)["status"], "interrupted")
            page = client.get("/").text
            self.assertIn(f'hx-post="/runs/{run}/resume"', page)
            self.assertIn("Interrupted &middot; attempt 1", page)
            self.assertEqual(client.post(f"/runs/{run}/resume").status_code, 200)
            approvals = []
            def allow(kind, fragment):
                if kind == "approval" and "hx-post" in fragment:
                    target = re.search(r'hx-post="([^"]+/allow)"', fragment).group(1)
                    approvals.append(client.post(target).text)
            rows = events(run, allow, client=client, base=base)
            self.assertEqual(approvals, ["Approved"])
            self.assertTrue(outcome(rows).startswith("<strong>Accepted</strong>"), outcome(rows))
            self.assertEqual((store.get(run)["status"], store.get(run)["attempts"]), ("accepted", 2))
            self.assertEqual(sum(call["method"] != "GET" for call in mock_integrations.CALLS[before:]), 1)
            trace = [json.loads(line) for line in (state / "trace.jsonl").read_text().splitlines()]
            self.assertEqual(sum(row["event"] == "tool" and row["tool"] == "write_file" for row in trace), 1)
            self.assertTrue(any(row["event"] == "resume" and row["turns"] > 0 for row in trace))
            page = client.get("/").text
            self.assertIn("tests: passed (exit=0", page)
            self.assertIn("Independent review:<br>PASS", page)
        finally:
            client.close()
            if process is not None and process.poll() is None:
                process.terminate()
                process.wait(timeout=10)

    def test_unknown_and_foreign_tasks_cannot_be_cancelled_or_resumed(self):
        for path in ("/runs/missing/cancel", "/runs/missing/resume", "/runs/..%2Fx/resume"):
            self.assertEqual(HTTP.post(BASE + path).status_code, 404, path)
        s.TASKS.create("cliowned01", {"tenant": "fixture-team", "user": "alice"}, "cli", "coding", "high", "terminal task")
        s.TASKS.update("cliowned01", status="stopped")
        self.assertEqual(HTTP.post(BASE + "/runs/cliowned01/resume").status_code, 404)
        self.assertEqual(s.TASKS.get("cliowned01")["status"], "stopped")


if __name__ == "__main__":
    try:
        unittest.main()
    finally:
        WEB.should_exit = True
        THREAD.join(10)
        FIXTURE.close()
