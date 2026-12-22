from __future__ import annotations

import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "harness"))
import task_store  # noqa: E402

ALICE = {"tenant": "team", "user": "alice"}
BOB = {"tenant": "team", "user": "bob"}


class TaskStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="task-store-tests-")
        self.base = Path(self.temp.name)
        self.workspace = self.base / "workspace"
        self.workspace.mkdir()
        self.store = task_store.TaskStore(self.base / "tasks", self.workspace)

    def tearDown(self):
        self.temp.cleanup()

    def test_store_inside_workspace_is_rejected(self):
        for root in (self.workspace, self.workspace / "tasks", self.workspace / "a" / ".." / "tasks"):
            with self.subTest(root=root), self.assertRaises(ValueError):
                task_store.TaskStore(root, self.workspace)

    def test_default_location_follows_checkpoints_and_env_override(self):
        with patch.dict(os.environ, {"AGENT_TASKS": ""}):
            store = task_store.from_env(self.workspace, self.base / "checkpoints")
        self.assertEqual(store.root, (self.base / "checkpoints" / "tasks").resolve())
        with patch.dict(os.environ, {"AGENT_TASKS": str(self.base / "elsewhere")}):
            store = task_store.from_env(self.workspace, self.base / "checkpoints")
        self.assertEqual(store.root, (self.base / "elsewhere").resolve())
        with patch.dict(os.environ, {"AGENT_TASKS": str(self.workspace / "tasks")}), self.assertRaises(ValueError):
            task_store.from_env(self.workspace, self.base / "checkpoints")

    def test_task_ids_cannot_escape_the_store(self):
        for bad in ("../outside", "a/b", "", "x" * 65, "a.json"):
            with self.subTest(bad=bad), self.assertRaises(task_store.TaskError):
                self.store.get(bad)
        self.assertEqual(list(self.base.glob("*.json")), [])

    def test_create_update_and_duplicates(self):
        record = self.store.create("t1", ALICE, "server", "coding", "high", "implement addition")
        self.assertEqual((record["status"], record["attempts"]), ("queued", 1))
        with self.assertRaises(task_store.TaskError):
            self.store.create("t1", BOB, "server", "coding", "high", "other")
        self.store.update("t1", status="stopped", answer="x" * (task_store.ANSWER_LIMIT + 50), tokens=10)
        record = self.store.update("t1", tokens=5)
        self.assertEqual(len(record["answer"]), task_store.ANSWER_LIMIT)
        self.assertEqual(record["tokens"], 15)
        self.assertEqual(record["owner"], ALICE)
        self.assertEqual(self.store.get("t1"), record)
        self.assertEqual([p.name for p in self.store.root.iterdir()], ["t1.json"])
        with self.assertRaises(task_store.TaskError):
            self.store.update("missing", status="failed")

    def test_resume_claims_only_resumable_tasks(self):
        for status in ("stopped", "cancelled", "interrupted", "failed"):
            with self.subTest(status=status):
                self.store.create(status, ALICE, "cli", "coding", "high", "task")
                self.store.update(status, status=status, cancel_requested=True)
                record = self.store.claim_resume(status)
                self.assertEqual((record["status"], record["attempts"], record["cancel_requested"]), ("queued", 2, False))
        for status in ("accepted", "rejected", "finished", "running", "queued"):
            with self.subTest(status=status):
                self.store.create(status, ALICE, "cli", "coding", "high", "task")
                self.store.update(status, status=status)
                with self.assertRaises(task_store.TaskError):
                    self.store.claim_resume(status)
        self.assertEqual(self.store.claim_resume("running", force=True)["status"], "queued")
        with self.assertRaises(task_store.TaskError):
            self.store.claim_resume("accepted", force=True)

    def test_only_one_concurrent_resume_wins(self):
        self.store.create("race", ALICE, "server", "coding", "high", "task")
        self.store.update("race", status="stopped")
        wins, start = [], threading.Barrier(8)
        def claim():
            start.wait()
            try:
                wins.append(self.store.claim_resume("race"))
            except task_store.TaskError:
                pass
        threads = [threading.Thread(target=claim) for _ in range(8)]
        [thread.start() for thread in threads]
        [thread.join(5) for thread in threads]
        self.assertEqual(len(wins), 1)
        self.assertEqual(self.store.get("race")["attempts"], 2)

    def test_recover_interrupts_only_that_runners_active_tasks(self):
        for task_id, runner, status in (("s1", "server", "running"), ("s2", "server", "queued"),
                                        ("s3", "server", "accepted"), ("c1", "cli", "running")):
            self.store.create(task_id, ALICE, runner, "coding", "high", "task")
            self.store.update(task_id, status=status)
        self.assertEqual(sorted(self.store.recover("server")), ["s1", "s2"])
        statuses = {row["id"]: row["status"] for row in self.store.list()}
        self.assertEqual(statuses, {"s1": "interrupted", "s2": "interrupted", "s3": "accepted", "c1": "running"})

    def test_list_filters_owner_and_runner_newest_first(self):
        self.store.create("a1", ALICE, "server", "coding", "high", "first")
        self.store.create("b1", BOB, "server", "coding", "high", "bob")
        self.store.create("a2", ALICE, "cli", "coding", "high", "terminal")
        self.store.create("a3", ALICE, "server", "chat", "low", "third")
        self.store.update("a1", status="accepted")
        self.assertEqual([row["id"] for row in self.store.list(ALICE, "server")], ["a1", "a3"])
        self.assertEqual([row["id"] for row in self.store.list(ALICE, "server", limit=1)], ["a1"])
        self.assertEqual([row["id"] for row in self.store.list(BOB)], ["b1"])
        (self.store.root / "broken.json").write_text("{", encoding="utf-8")
        self.assertEqual(len(self.store.list()), 4)


if __name__ == "__main__":
    unittest.main()
