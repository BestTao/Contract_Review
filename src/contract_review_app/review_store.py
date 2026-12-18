from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any


class TaskConflictError(RuntimeError):
    pass


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _task(row: sqlite3.Row) -> dict[str, Any]:
    item = dict(row)
    item["payload"] = json.loads(item.pop("payload_json"))
    result = item.pop("result_json", None)
    item["result"] = json.loads(result) if result else None
    return item


def _job(row: sqlite3.Row) -> dict[str, Any]:
    item = dict(row)
    item["state"] = json.loads(item.pop("state_json") or "{}")
    error = item.pop("error_json", None)
    item["error"] = json.loads(error) if error else None
    return item


class ReviewStore:
    """Small SQLite-backed job queue with persistent tasks and leases."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path).expanduser().resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=30000")
        return conn

    def _initialize(self) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS jobs (
                        job_id TEXT PRIMARY KEY,
                        tenant_id TEXT NOT NULL,
                        owner_id TEXT NOT NULL,
                        spec_name TEXT NOT NULL,
                        contract_id TEXT,
                        status TEXT NOT NULL,
                        stage TEXT,
                        created_at REAL NOT NULL,
                        updated_at REAL NOT NULL,
                        expires_at REAL,
                        state_json TEXT NOT NULL,
                        error_json TEXT
                    );
                    CREATE TABLE IF NOT EXISTS tasks (
                        job_id TEXT NOT NULL,
                        task_id TEXT NOT NULL,
                        seq INTEGER NOT NULL,
                        type TEXT NOT NULL,
                        status TEXT NOT NULL DEFAULT 'PENDING',
                        payload_json TEXT NOT NULL,
                        result_json TEXT,
                        result_hash TEXT,
                        lease_owner TEXT,
                        lease_expires_at REAL,
                        attempts INTEGER NOT NULL DEFAULT 0,
                        created_at REAL NOT NULL,
                        updated_at REAL NOT NULL,
                        submitted_at REAL,
                        PRIMARY KEY (job_id, task_id),
                        FOREIGN KEY (job_id) REFERENCES jobs(job_id) ON DELETE CASCADE
                    );
                    CREATE INDEX IF NOT EXISTS idx_jobs_owner
                        ON jobs(tenant_id, owner_id, created_at);
                    CREATE INDEX IF NOT EXISTS idx_tasks_job_seq
                        ON tasks(job_id, seq);
                    """
                )
                conn.commit()
            finally:
                conn.close()

    def create_job(
        self,
        *,
        job_id: str,
        tenant_id: str,
        owner_id: str,
        spec_name: str,
        contract_id: str,
        state: dict[str, Any],
        ttl_seconds: float,
        now: float | None = None,
    ) -> dict[str, Any]:
        now = time.time() if now is None else now
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    INSERT INTO jobs
                    (job_id, tenant_id, owner_id, spec_name, contract_id, status, stage,
                     created_at, updated_at, expires_at, state_json)
                    VALUES (?, ?, ?, ?, ?, 'PREPARING', 'PREPARE', ?, ?, ?, ?)
                    """,
                    (
                        job_id, tenant_id, owner_id, spec_name, contract_id, now,
                        now, now + ttl_seconds, _json(state),
                    ),
                )
                conn.commit()
            finally:
                conn.close()
        return self.get_job(job_id)  # type: ignore[return-value]

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        conn = self._connect()
        try:
            row = conn.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()
            return _job(row) if row is not None else None
        finally:
            conn.close()

    def list_jobs(
        self, tenant_id: str, owner_id: str, *, limit: int = 100
    ) -> list[dict[str, Any]]:
        conn = self._connect()
        try:
            rows = conn.execute(
                """
                SELECT * FROM jobs WHERE tenant_id=? AND owner_id=?
                ORDER BY created_at DESC LIMIT ?
                """,
                (tenant_id, owner_id, limit),
            ).fetchall()
            return [_job(row) for row in rows]
        finally:
            conn.close()

    def update_job(
        self,
        job_id: str,
        *,
        status: str | None = None,
        stage: str | None = None,
        state: dict[str, Any] | None = None,
        error: dict[str, Any] | None = None,
    ) -> None:
        sets = ["updated_at=?"]
        values: list[Any] = [time.time()]
        if status is not None:
            sets.append("status=?")
            values.append(status)
        if stage is not None:
            sets.append("stage=?")
            values.append(stage)
        if state is not None:
            sets.append("state_json=?")
            values.append(_json(state))
        if error is not None:
            sets.append("error_json=?")
            values.append(_json(error))
        values.append(job_id)
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(f"UPDATE jobs SET {', '.join(sets)} WHERE job_id=?", values)
                conn.commit()
            finally:
                conn.close()

    def add_tasks(self, job_id: str, tasks: list[dict[str, Any]]) -> None:
        now = time.time()
        rows = []
        for task in tasks:
            rows.append(
                (
                    job_id,
                    task["task_id"],
                    int(task["seq"]),
                    task["type"],
                    _json(task["payload"]),
                    now,
                    now,
                )
            )
        if not rows:
            return
        with self._lock:
            conn = self._connect()
            try:
                conn.executemany(
                    """
                    INSERT OR IGNORE INTO tasks
                    (job_id, task_id, seq, type, payload_json, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    rows,
                )
                conn.execute("UPDATE jobs SET updated_at=? WHERE job_id=?", (now, job_id))
                conn.commit()
            finally:
                conn.close()

    def list_tasks(
        self, job_id: str, *, task_type: str | None = None
    ) -> list[dict[str, Any]]:
        conn = self._connect()
        try:
            if task_type:
                rows = conn.execute(
                    "SELECT * FROM tasks WHERE job_id=? AND type=? ORDER BY seq",
                    (job_id, task_type),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM tasks WHERE job_id=? ORDER BY seq", (job_id,)
                ).fetchall()
            return [_task(row) for row in rows]
        finally:
            conn.close()

    def get_task(self, job_id: str, task_id: str) -> dict[str, Any] | None:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM tasks WHERE job_id=? AND task_id=?", (job_id, task_id)
            ).fetchone()
            return _task(row) if row is not None else None
        finally:
            conn.close()

    def claim_next_task(
        self,
        job_id: str,
        *,
        lease_owner: str,
        lease_seconds: float,
        task_type: str | None = None,
    ) -> dict[str, Any] | None:
        now = time.time()
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                if task_type:
                    row = conn.execute(
                        """
                        SELECT * FROM tasks
                        WHERE job_id=? AND type=? AND status!='DONE'
                        ORDER BY seq LIMIT 1
                        """,
                        (job_id, task_type),
                    ).fetchone()
                else:
                    row = conn.execute(
                        """
                        SELECT * FROM tasks WHERE job_id=? AND status!='DONE'
                        ORDER BY seq LIMIT 1
                        """,
                        (job_id,),
                    ).fetchone()
                if row is None:
                    conn.commit()
                    return None
                item = _task(row)
                if item["status"] == "IN_FLIGHT" and (item["lease_expires_at"] or 0) > now:
                    conn.commit()
                    item["reissued"] = True
                    return item
                conn.execute(
                    """
                    UPDATE tasks
                    SET status='IN_FLIGHT', lease_owner=?, lease_expires_at=?,
                        attempts=attempts+1, updated_at=?
                    WHERE job_id=? AND task_id=?
                    """,
                    (
                        lease_owner,
                        now + lease_seconds,
                        now,
                        job_id,
                        item["task_id"],
                    ),
                )
                conn.commit()
                item["status"] = "IN_FLIGHT"
                item["lease_owner"] = lease_owner
                item["lease_expires_at"] = now + lease_seconds
                item["attempts"] = int(item.get("attempts") or 0) + 1
                item["reissued"] = False
                return item
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

    def submit_task(
        self, job_id: str, task_id: str, result: dict[str, Any]
    ) -> dict[str, Any]:
        payload_json = _json(result)
        now = time.time()
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT * FROM tasks WHERE job_id=? AND task_id=?", (job_id, task_id)
                ).fetchone()
                if row is None:
                    raise KeyError(task_id)
                task = _task(row)
                if task["status"] == "DONE":
                    if task.get("result_hash") != payload_json:
                        raise TaskConflictError(
                            "task already submitted with different content"
                        )
                    conn.commit()
                    return {"idempotent": True, "task_id": task_id}
                if task["status"] != "IN_FLIGHT":
                    raise TaskConflictError("task must be claimed before submit")
                conn.execute(
                    """
                    UPDATE tasks
                    SET status='DONE', result_json=?, result_hash=?, submitted_at=?,
                        updated_at=?, lease_expires_at=NULL
                    WHERE job_id=? AND task_id=?
                    """,
                    (payload_json, payload_json, now, now, job_id, task_id),
                )
                conn.execute("UPDATE jobs SET updated_at=? WHERE job_id=?", (now, job_id))
                conn.commit()
                return {"idempotent": False, "task_id": task_id}
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

    def count_tasks(self, job_id: str, *, status: str | None = None) -> int:
        conn = self._connect()
        try:
            if status:
                row = conn.execute(
                    "SELECT COUNT(*) AS n FROM tasks WHERE job_id=? AND status=?",
                    (job_id, status),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT COUNT(*) AS n FROM tasks WHERE job_id=?", (job_id,)
                ).fetchone()
            return int(row["n"])
        finally:
            conn.close()

    def all_tasks_done(self, job_id: str) -> bool:
        total = self.count_tasks(job_id)
        return total > 0 and self.count_tasks(job_id, status="DONE") == total

    def list_expired_jobs(self, now: float | None = None) -> list[dict[str, Any]]:
        now = time.time() if now is None else now
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT * FROM jobs WHERE expires_at IS NOT NULL AND expires_at <= ?",
                (now,),
            ).fetchall()
            return [_job(row) for row in rows]
        finally:
            conn.close()

    def delete_job(self, job_id: str) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("DELETE FROM tasks WHERE job_id=?", (job_id,))
                conn.execute("DELETE FROM jobs WHERE job_id=?", (job_id,))
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

    def reset_tasks(self, job_id: str, task_ids: list[str]) -> int:
        if not task_ids:
            return 0
        placeholders = ",".join("?" for _ in task_ids)
        now = time.time()
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                cursor = conn.execute(
                    f"""
                    UPDATE tasks
                    SET status='PENDING', result_json=NULL, result_hash=NULL,
                        lease_owner=NULL, lease_expires_at=NULL, submitted_at=NULL,
                        updated_at=?
                    WHERE job_id=? AND task_id IN ({placeholders})
                    """,
                    [now, job_id, *task_ids],
                )
                conn.execute("UPDATE jobs SET updated_at=? WHERE job_id=?", (now, job_id))
                conn.commit()
                return cursor.rowcount
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()
