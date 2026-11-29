"""task_store.py - durable task records shared by the chat server and the coding CLI.

One JSON file per task, replaced atomically. The model's own state stays in the
checkpoint for the same run id; this record holds what a person needs to find, cancel
or resume the task: owner, task text, effort, status and the latest result.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import threading
import time
import uuid

ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
ACTIVE = {"queued", "running"}
RESUMABLE = {"stopped", "cancelled", "interrupted", "failed"}
ANSWER_LIMIT = 20000


class TaskError(ValueError):
    pass


class TaskStore:
    def __init__(self, root: str | Path, workspace: Path):
        self.root = Path(root).resolve()
        workspace = workspace.resolve()
        if self.root == workspace or self.root.is_relative_to(workspace):
            raise ValueError("The task store must be outside the workspace")
        self.lock = threading.RLock()

    def path(self, task_id: str) -> Path:
        if not isinstance(task_id, str) or not ID.fullmatch(task_id):
            raise TaskError("Task IDs contain 1-64 letters, digits, underscores or hyphens")
        return self.root / f"{task_id}.json"

    def write(self, record: dict) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        target = self.path(record["id"])
        draft = target.with_name(f".{record['id']}.{uuid.uuid4().hex}.tmp")
        with draft.open("w", encoding="utf-8") as stream:
            json.dump(record, stream, ensure_ascii=True)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(draft, target)

    def get(self, task_id: str) -> dict | None:
        target = self.path(task_id)
        with self.lock:
            try:
                return json.loads(target.read_text(encoding="utf-8"))
            except FileNotFoundError:
                return None

    def create(self, task_id: str, owner: dict, runner: str, mode: str, effort: str, task: str) -> dict:
        now = time.time()
        record = {"id": task_id, "owner": owner, "runner": runner, "mode": mode, "effort": effort,
                  "task": task, "status": "queued", "created": now, "updated": now, "attempts": 1,
                  "cancel_requested": False, "answer": "", "checks": [], "review": "", "tokens": 0}
        with self.lock:
            if self.path(task_id).exists():
                raise TaskError(f"Task {task_id} already exists")
            self.write(record)
        return record

    def update(self, task_id: str, **fields) -> dict:
        with self.lock:
            record = self.get(task_id)
            if record is None:
                raise TaskError(f"Unknown task {task_id}")
            if "answer" in fields:
                fields["answer"] = fields["answer"][:ANSWER_LIMIT]
            if "tokens" in fields:
                fields["tokens"] += record["tokens"]
            record.update(fields, updated=time.time())
            self.write(record)
            return record

    def claim_resume(self, task_id: str, force: bool = False) -> dict:
        """Mark a stopped, cancelled, interrupted or failed task queued for its next attempt."""
        with self.lock:
            record = self.get(task_id)
            if record is None:
                raise TaskError(f"Unknown task {task_id}")
            allowed = RESUMABLE | (ACTIVE if force else set())
            if record["status"] not in allowed:
                raise TaskError(f"Task {task_id} is {record['status']} and cannot be resumed")
            return self.update(task_id, status="queued", attempts=record["attempts"] + 1,
                               cancel_requested=False)

    def recover(self, runner: str) -> list[str]:
        """After a restart, no task of this runner is still executing."""
        moved = []
        with self.lock:
            for record in self.list(runner=runner):
                if record["status"] in ACTIVE:
                    self.update(record["id"], status="interrupted")
                    moved.append(record["id"])
        return moved

    def list(self, owner: dict | None = None, runner: str | None = None, limit: int = 0) -> list[dict]:
        records = []
        with self.lock:
            for path in self.root.glob("*.json"):
                try:
                    record = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                if (owner is None or record.get("owner") == owner) and (runner is None or record.get("runner") == runner):
                    records.append(record)
        records.sort(key=lambda row: row["updated"], reverse=True)
        return records[:limit] if limit else records


def from_env(workspace: Path, checkpoints: Path) -> TaskStore:
    return TaskStore(os.environ.get("AGENT_TASKS") or checkpoints / "tasks", workspace)
