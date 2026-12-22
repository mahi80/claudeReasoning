from __future__ import annotations

import hashlib
import importlib
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "harness"))


class CheckpointTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with patch.dict(os.environ, {"LLM_API_KEY": "EMPTY", "LLM_BASE_URL": "http://127.0.0.1:9/v1",
                                     "AGENT_MAX_COST_USD": "0"}):
            cls.h = importlib.import_module("mini_harness")
        cls.addClassCleanup(cls.h.client.close)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="checkpoint-tests-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        for name, value in (("CHECKPOINT_DIR", self.root / "checkpoints"),
                            ("WORKSPACE", self.root / "workspace"),
                            ("TRACE_FILE", self.root / "trace.jsonl")):
            self.enterContext(patch.object(self.h, name, value))
        self.h.WORKSPACE.mkdir()
        self.enterContext(patch.object(self.h, "call_model", side_effect=AssertionError("No live model")))
        self.budget = self.h.RunBudget(self.h.EFFORTS["medium"])
        token = self.h.BUDGET.set(self.budget)
        run = self.h.RUN_ID.set("checkpoint-fixture")
        self.addCleanup(self.h.BUDGET.reset, token)
        self.addCleanup(self.h.RUN_ID.reset, run)
        self.task = "Resume a bounded checkpoint fixture"
        self.turns = [{"role": "assistant", "content": "Retained conversation"}]
        self.row = {"agent": "worker", "tool": "read_file", "arguments": '{"path":"fixture.txt"}',
                    "result": "retained 漢字 \" result\n" * 100}

    def test_calls_after_the_one_that_stopped_the_run_are_not_run_and_say_so(self):
        ran = []

        def execute(call, allowed, seen):
            ran.append(call["id"])
            if call["id"] == "w1":
                raise self.h.BudgetExceeded("time budget")
            return f"ran {call['id']}"
        calls = [{"id": f"w{n}", "name": "write_file", "arguments": json.dumps({"path": f"w{n}.txt", "content": "x"})}
                 for n in range(3)]
        with patch.object(self.h, "execute", side_effect=execute), patch.object(
                self.h, "call_model", return_value=self.h.Reply("", calls)):
            answer = self.h.run_agent(self.task, "fixture", ["write_file"], effort="low")
        self.assertTrue(answer.startswith("Stopped at the time budget"), answer)
        self.assertEqual(ran, ["w0", "w1"])                 # one by one: the call after the stop never runs
        state = json.loads(self.h.checkpoint_file(self.task).read_text(encoding="utf-8"))
        results = [turn["content"] for turn in state["turns"] if turn["role"] == "tool"]
        self.assertEqual([results[0], results[2]], ["ran w0", "ERROR: not run: the run had already stopped."])
        self.assertIn("during this call", results[1])

    def save(self):
        self.h.save_checkpoint(self.task, "Retained summary", self.turns)
        return json.loads(self.h.checkpoint_file(self.task).read_text(encoding="utf-8"))

    def journal(self, state):
        return self.h.checkpoint_file(self.task).with_name(
            f"checkpoint-fixture-{state['evidence']['journal']}.evidence.jsonl")

    def inspect(self, state):
        return self.h.EvidenceJournal(self.h.checkpoint_file(self.task)).restore(state["evidence"])

    def fresh_budget(self):
        budget = self.h.RunBudget(self.h.EFFORTS["medium"])
        token = self.h.BUDGET.set(budget)
        self.addCleanup(self.h.BUDGET.reset, token)
        return budget

    def test_checkpoint_size_does_not_follow_retained_evidence_size(self):
        self.budget.observations = [dict(self.row)]
        first = self.save()
        initial_size = self.h.checkpoint_file(self.task).stat().st_size
        self.budget.observations.extend(dict(self.row) for _ in range(999))
        final = self.save()
        self.assertTrue("observations" not in final)
        self.assertEqual(final["turns"], self.turns)
        self.assertEqual(final["summary"], "Retained summary")
        self.assertLess(self.h.checkpoint_file(self.task).stat().st_size, initial_size + 10)
        self.assertGreater(self.journal(final).stat().st_size, 1_000_000)
        self.assertEqual(first["evidence"]["journal"], final["evidence"]["journal"])
        self.assertEqual(self.inspect(final), self.budget.observations)

    def test_saves_append_each_observation_once_including_identical_records(self):
        self.budget.observations = [dict(self.row)]
        first = self.save()
        prefix = self.journal(first).read_bytes()
        self.budget.observations.append(dict(self.row))
        final = self.save()
        self.assertEqual(self.journal(final).read_bytes(), prefix + prefix)
        self.assertEqual(final["evidence"]["records"], 2)
        self.assertEqual(final["evidence"]["sha256"], hashlib.sha256(prefix + prefix).hexdigest())
        self.save()
        self.assertEqual(self.journal(final).read_bytes(), prefix + prefix)

    def test_same_budget_resume_does_not_duplicate_or_reset_accounting(self):
        self.budget.observations = [dict(self.row), dict(self.row)]
        self.budget.tokens, self.budget.cost, self.budget.workers = 123, 0.25, 1
        deadline = self.budget.deadline
        state = self.save()
        self.assertEqual(self.h.load_checkpoint(self.task), state)
        self.assertEqual(self.h.load_checkpoint(self.task), state)
        self.assertEqual(self.budget.observations, [self.row, self.row])
        self.assertEqual((self.budget.tokens, self.budget.cost, self.budget.workers), (123, 0.25, 1))
        self.assertEqual(self.budget.deadline, deadline)

    def test_fresh_budget_resume_loads_complete_evidence_and_reuses_journal(self):
        self.budget.observations = [dict(self.row)]
        original = self.save()
        budget = self.fresh_budget()
        self.h.load_checkpoint(self.task)
        self.assertEqual(budget.observations, [self.row])
        budget.observations.append(dict(self.row))
        final = self.save()
        self.assertEqual(original["evidence"]["journal"], final["evidence"]["journal"])
        self.assertEqual(self.inspect(final), [self.row, self.row])
        self.assertEqual(self.inspect(original), [self.row])

    def test_fresh_process_can_resume_without_model_or_workspace_reads(self):
        self.budget.observations = [dict(self.row)]
        self.save()
        code = ("import json, mini_harness as h; h.RUN_ID.set('checkpoint-fixture'); "
                "h.BUDGET.set(h.RunBudget(h.EFFORTS['medium'])); "
                f"h.load_checkpoint({self.task!r}); "
                "print(json.dumps(h.BUDGET.get().observations)); h.client.close()")
        env = dict(os.environ, PYTHONPATH=str(ROOT / "harness"), LLM_API_KEY="EMPTY",
                   LLM_BASE_URL="http://127.0.0.1:9/v1", AGENT_MAX_COST_USD="0",
                   AGENT_CHECKPOINTS=str(self.h.CHECKPOINT_DIR),
                   NO_PROXY="localhost,.localhost,127.0.0.1,::1",
                   no_proxy="localhost,.localhost,127.0.0.1,::1")
        result = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True,
                                text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), [self.row])

    def test_json_string_surrogates_and_clipping_markers_survive_resume(self):
        row = self.row | {"arguments": '{"content":"\ud800"}',
                          "result": "Retained \udfff text ... [100 characters clipped]"}
        self.budget.observations = [row]
        state = self.save()
        budget = self.fresh_budget()
        self.h.load_checkpoint(self.task)
        self.assertEqual(budget.observations, [row])
        self.assertEqual(self.inspect(state), [row])

    def test_missing_journal_stops_resume_before_model_or_tools(self):
        self.budget.observations = [dict(self.row)]
        state = self.save()
        self.journal(state).rename(self.journal(state).with_suffix(".held"))
        with self.assertRaisesRegex(ValueError, "evidence.*unavailable"):
            self.h.run_agent(self.task, "fixture", [], effort="medium", resume=True)
        self.h.call_model.assert_not_called()

    def test_modified_journal_is_rejected_without_loading_evidence(self):
        self.budget.observations = [dict(self.row)]
        state = self.save()
        self.journal(state).write_bytes(self.journal(state).read_bytes().replace(b"retained", b"tampered"))
        budget = self.fresh_budget()
        with self.assertRaisesRegex(ValueError, "evidence.*digest"):
            self.h.load_checkpoint(self.task)
        self.assertEqual(budget.observations, [])

    def test_truncated_and_malformed_journals_are_rejected(self):
        self.budget.observations = [dict(self.row)]
        state = self.save()
        original = self.journal(state).read_bytes()
        for data in (b"", original[:-1], b"not-json\n", b"\xff\n"):
            with self.subTest(data=data[:10]):
                self.journal(state).write_bytes(data)
                with self.assertRaisesRegex(ValueError, "evidence"):
                    self.h.load_checkpoint(self.task)

    def test_invalid_reference_cannot_select_arbitrary_files(self):
        state = self.save()
        original = state["evidence"]
        for key, value in (("journal", "../private"), ("journal", "f" * 31),
                           ("records", True), ("records", -1), ("records", "0"),
                           ("sha256", "not-a-digest")):
            with self.subTest(key=key, value=value):
                state["evidence"] = original | {key: value}
                self.h.checkpoint_file(self.task).write_text(json.dumps(state), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "evidence.*reference"):
                    self.h.load_checkpoint(self.task)

    def test_valid_digest_does_not_allow_invalid_observation_schema(self):
        state = self.save()
        for row in ({"agent": "worker"}, self.row | {"result": ["not text"]},
                    self.row | {"thought": "not review evidence"}):
            with self.subTest(row=row):
                data = (json.dumps(row) + "\n").encode()
                self.journal(state).write_bytes(data)
                state["evidence"].update(records=1, sha256=hashlib.sha256(data).hexdigest())
                self.h.checkpoint_file(self.task).write_text(json.dumps(state), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "evidence.*record"):
                    self.h.load_checkpoint(self.task)

    def test_uncommitted_crash_tail_is_not_resumed_and_is_removed_once_replaced(self):
        self.budget.observations = [dict(self.row)]
        original = self.save()
        with self.journal(original).open("ab") as stream:
            stream.write(b'{"partial":')
        original_bytes = self.journal(original).read_bytes()
        budget = self.fresh_budget()
        self.h.load_checkpoint(self.task)
        self.assertEqual(budget.observations, [self.row])
        budget.observations.append(dict(self.row))
        self.assertEqual(self.journal(original).read_bytes(), original_bytes)   # untouched until replaced
        final = self.save()
        self.assertNotEqual(original["evidence"]["journal"], final["evidence"]["journal"])
        self.assertFalse(self.journal(original).exists())
        self.assertEqual(self.inspect(final), [self.row, self.row])

    def test_in_process_resume_skips_a_checkpoint_that_names_another_journal(self):
        self.budget.observations = [self.row | {"result": "this run"}]
        self.save()
        other = self.fresh_budget()                         # another run takes over the same key
        other.observations = [self.row | {"result": "the other run"}]
        self.save()
        token = self.h.BUDGET.set(self.budget)
        try:
            with patch.object(self.h, "call_model", return_value=self.h.Reply("done", [])):
                result = self.h.run_agent(self.task, "fixture", ["read_file"], effort="medium", resume=True)
        finally:
            self.h.BUDGET.reset(token)
        self.assertEqual(result, "done")
        self.assertEqual([row["result"] for row in self.budget.observations], ["this run"])

    def test_two_runs_sharing_a_key_keep_their_evidence_resumable(self):
        first = self.fresh_budget()
        first.observations = [self.row | {"result": "a1"}]
        self.save()
        second = self.fresh_budget()
        second.observations = [self.row | {"result": "b1"}]
        self.save()                                         # deletes the journal the key named
        token = self.h.BUDGET.set(first)
        try:
            first.observations.append(self.row | {"result": "a2"})
            state = self.save()
        finally:
            self.h.BUDGET.reset(token)
        self.assertEqual([row["result"] for row in self.inspect(state)], ["a1", "a2"])

    def test_a_journal_that_cannot_be_deleted_does_not_fail_the_save(self):
        self.budget.observations = [dict(self.row)]
        self.save()
        self.fresh_budget().observations = [dict(self.row), dict(self.row)]
        with patch.object(Path, "unlink", side_effect=PermissionError("in use by another run")):
            state = self.save()
        self.assertEqual(self.inspect(state), [self.row, self.row])

    def test_a_new_run_of_the_same_task_leaves_one_journal(self):
        self.budget.observations = [dict(self.row)]
        first = self.save()
        budget = self.fresh_budget()
        budget.observations = [dict(self.row), dict(self.row)]
        second = self.save()
        journals = sorted(p.name for p in self.h.CHECKPOINT_DIR.glob("*.evidence.jsonl"))
        self.assertEqual(journals, [self.journal(second).name])
        self.assertNotEqual(first["evidence"]["journal"], second["evidence"]["journal"])
        self.assertEqual(self.inspect(second), [self.row, self.row])

    def test_escalation_never_resumes_a_checkpoint_this_run_did_not_write(self):
        for leftover in ({"task": self.task, "summary": "", "turns": [], "observations": []},   # format 1
                         None):                                                              # format 2
            with self.subTest(format=1 if leftover else 2):
                if leftover:
                    self.h.checkpoint_file(self.task).parent.mkdir(parents=True, exist_ok=True)
                    self.h.checkpoint_file(self.task).write_text(json.dumps(leftover), encoding="utf-8")
                else:
                    earlier = self.fresh_budget()               # the earlier process that left it
                    earlier.observations = [self.row | {"result": "an earlier process's evidence"}]
                    self.assertEqual(self.save()["evidence"]["records"], 1)
                budget = self.fresh_budget()
                replies = [self.h.Reply("", []), self.h.Reply("done", [])]     # low stalls before any tool
                with patch.object(self.h, "MAX_STEPS", 1), patch.object(self.h, "call_model", side_effect=replies):
                    result = self.h.run_escalating(self.task, "fixture", ["read_file"], start="low", stop="medium")
                self.assertEqual(result, "done")
                self.assertEqual(budget.observations, [])

    def test_checkpoint_publish_failure_preserves_previous_committed_prefix(self):
        self.budget.observations = [dict(self.row)]
        original = self.save()
        self.budget.observations.append(dict(self.row))
        with patch.object(Path, "replace", side_effect=OSError("fixture publication failure")):
            with self.assertRaises(OSError):
                self.save()
        self.assertEqual(json.loads(self.h.checkpoint_file(self.task).read_text()), original)
        self.assertEqual(self.inspect(original), [self.row])
        budget = self.fresh_budget()
        self.h.load_checkpoint(self.task)
        self.assertEqual(budget.observations, [self.row])

    def drafts(self):
        return sorted(p.name for p in self.h.CHECKPOINT_DIR.iterdir() if p.suffix == ".tmp")

    def test_two_runs_saving_one_key_at_once_each_publish_a_whole_checkpoint(self):
        # One task without a run id, or one run id twice: the second run saves while the first
        # is between writing its draft and publishing it. With one draft name for the key, the
        # second wrote into the first's draft and renamed it away, and the first save failed.
        second = self.h.RunBudget(self.h.EFFORTS["medium"])
        second.observations = [self.row | {"result": "the second run"}]
        self.budget.observations = [self.row | {"result": "the first run"}]
        real_replace, interleaved, published = Path.replace, [], []

        def replace(draft, target):
            if not interleaved:                             # the first run's rename, held back
                interleaved.append(draft.name)
                token = self.h.BUDGET.set(second)
                try:
                    self.h.save_checkpoint(self.task, "second run", [{"role": "assistant", "content": "second"}])
                finally:
                    self.h.BUDGET.reset(token)
                published.append(json.loads(target.read_text(encoding="utf-8"))["summary"])
            return real_replace(draft, target)

        with patch.object(Path, "replace", replace):
            self.h.save_checkpoint(self.task, "first run", self.turns)
        state = json.loads(self.h.checkpoint_file(self.task).read_text(encoding="utf-8"))
        self.assertEqual(published, ["second run"])
        self.assertEqual((state["summary"], state["turns"]), ("first run", self.turns))
        self.assertEqual([row["result"] for row in self.inspect(state)], ["the first run"])
        self.assertEqual(self.drafts(), [])

    def test_a_save_that_fails_leaves_no_draft(self):
        self.save()
        with patch.object(Path, "replace", side_effect=OSError("fixture publication failure")):
            with self.assertRaises(OSError):
                self.save()
        with self.assertRaises(TypeError):                  # fails part-way through the draft
            self.h.save_checkpoint(self.task, "Retained summary", [{"role": "tool", "content": object()}])
        self.assertEqual(self.drafts(), [])
        self.assertEqual(self.h.load_checkpoint(self.task)["summary"], "Retained summary")

    def test_a_run_removes_only_its_keys_drafts_that_a_crash_left(self):
        folder = self.h.CHECKPOINT_DIR
        folder.mkdir(parents=True)
        key = self.h.checkpoint_file(self.task).stem
        names = {"crashed": f"{key}.{'a' * 32}.tmp", "shared, from before": f"{key}.tmp",
                 "being written": f"{key}.{'b' * 32}.tmp", "another key's": f"{key}.v2.{'c' * 32}.tmp",
                 "another key's shared": f"{key}.v2.tmp", "not a draft": f"{key}.notes.tmp"}
        old = time.time() - 2 * 86400                       # long past any save's moment
        for label, name in names.items():
            (folder / name).write_text("draft", encoding="utf-8")
            if label != "being written":
                os.utime(folder / name, (old, old))
        self.save()
        self.assertEqual({label for label, name in names.items() if (folder / name).exists()},
                         {"being written", "another key's", "another key's shared", "not a draft"})

    def test_a_resumed_run_also_removes_its_keys_drafts_that_a_crash_left(self):
        # After a crash the run is resumed: it has its journal from the checkpoint before its
        # first save, and that save must still remove the drafts the crash left.
        self.save()
        key = self.h.checkpoint_file(self.task).stem
        crashed = self.h.CHECKPOINT_DIR / f"{key}.{'a' * 32}.tmp"
        writing = self.h.CHECKPOINT_DIR / f"{key}.{'b' * 32}.tmp"     # another run's, being written
        for draft in (crashed, writing):
            draft.write_text("draft", encoding="utf-8")
        old = time.time() - 2 * 86400                       # long past any save's moment
        os.utime(crashed, (old, old))
        self.fresh_budget()                                 # the run resumed, as in a new process
        call = {"id": "resumed", "name": "think", "arguments": '{"thought":"resumed"}'}
        replies = [self.h.Reply("", [call]), self.h.Reply("done", [])]       # one step, then the answer
        with patch.object(self.h, "call_model", side_effect=replies):
            answer = self.h.run_agent(self.task, "fixture", ["think"], effort="medium", resume=True)
        self.assertEqual(answer, "done")
        state = json.loads(self.h.checkpoint_file(self.task).read_text(encoding="utf-8"))
        self.assertEqual((state["turns"][:1], len(state["turns"])), (self.turns, 3))   # resumed, then saved
        self.assertEqual(self.drafts(), [writing.name])

    def test_a_save_waits_while_another_run_has_the_checkpoint_open(self):
        # Windows refuses to replace a file that is open, as it is for a moment while a run
        # sharing the key reads it to resume or replaces it with its own.
        self.save()
        reader = self.h.checkpoint_file(self.task).open("rb")
        self.addCleanup(reader.close)
        threading.Timer(0.3, reader.close).start()
        self.turns = [{"role": "assistant", "content": "a later step"}]
        self.assertEqual(self.save()["turns"], self.turns)
        self.assertEqual(self.drafts(), [])

    def test_conflicting_in_memory_evidence_is_not_silently_replaced(self):
        self.budget.observations = [dict(self.row)]
        self.save()
        self.budget.observations[0] = self.row | {"result": "different task evidence"}
        with self.assertRaisesRegex(ValueError, "conflicts"):
            self.h.load_checkpoint(self.task)
        self.assertEqual(self.budget.observations[0]["result"], "different task evidence")

    def test_same_budget_uncommitted_observations_are_not_discarded(self):
        self.budget.observations = [dict(self.row)]
        self.save()
        self.budget.observations.append(self.row | {"result": "later observation"})
        self.h.load_checkpoint(self.task)
        self.assertEqual(len(self.budget.observations), 2)
        self.assertEqual(self.inspect(self.save()), self.budget.observations)

    def test_wrong_task_and_unsupported_checkpoint_fail_before_model(self):
        state = self.save()
        for changes in ({"task": "another task"}, {"format": 999}):
            with self.subTest(changes=changes):
                self.h.checkpoint_file(self.task).write_text(json.dumps(state | changes), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "checkpoint|Checkpoint"):
                    self.h.run_agent(self.task, "fixture", [], effort="medium", resume=True)
        self.h.call_model.assert_not_called()

    def test_real_escalation_retains_two_actual_identical_observations_not_three(self):
        (self.h.WORKSPACE / "fixture.txt").write_text("actual result", encoding="utf-8")
        call = {"id": "fixture-call", "name": "read_file", "arguments": '{"path":"fixture.txt"}'}
        with patch.object(self.h, "MAX_STEPS", 1), patch.object(
                self.h, "call_model", side_effect=[self.h.Reply("", [call]), self.h.Reply("", [call])]):
            result = self.h.run_escalating(self.task, "fixture", ["read_file"], start="low", stop="medium")
        self.assertTrue(result.startswith("Stopped at the 1-step limit"))
        self.assertEqual(len(self.budget.observations), 2)
        self.assertEqual(self.budget.observations[0], self.budget.observations[1])
        state = json.loads(self.h.checkpoint_file(self.task).read_text())
        self.assertEqual(self.inspect(state), self.budget.observations)


if __name__ == "__main__":
    unittest.main()
