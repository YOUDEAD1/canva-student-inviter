from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class JobQueueStore:
    """Thread-safe SQLite store for queued invite jobs, worker heartbeat, and session cookies."""

    def __init__(self, db_path: str | Path = "queue.db") -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                PRAGMA journal_mode=WAL;

                CREATE TABLE IF NOT EXISTS jobs (
                    id TEXT PRIMARY KEY,
                    emails_json TEXT NOT NULL,
                    dry_run INTEGER NOT NULL DEFAULT 0,
                    skip_role_check INTEGER NOT NULL DEFAULT 0,
                    cookies_json TEXT,
                    status TEXT NOT NULL DEFAULT 'pending',
                    results_json TEXT,
                    error TEXT,
                    created_at_utc TEXT NOT NULL,
                    started_at_utc TEXT,
                    finished_at_utc TEXT
                );

                CREATE INDEX IF NOT EXISTS idx_jobs_status_created
                    ON jobs (status, created_at_utc);

                CREATE TABLE IF NOT EXISTS kv_state (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at_utc TEXT NOT NULL
                );
                """
            )
            self._conn.commit()

    def set_setting(self, key: str, value: str) -> str:
        now = _utc_now_iso()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO kv_state (key, value, updated_at_utc)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at_utc = excluded.updated_at_utc
                """,
                (key, value, now),
            )
            self._conn.commit()
        return now

    def get_setting(self, key: str) -> Optional[tuple[str, str]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT value, updated_at_utc FROM kv_state WHERE key = ?",
                (key,),
            ).fetchone()
        if row is None:
            return None
        return str(row["value"]), str(row["updated_at_utc"])

    def enqueue_job(
        self,
        emails: list[str],
        *,
        dry_run: bool = False,
        skip_role_check: bool = False,
        cookies_json: Optional[str] = None,
    ) -> dict[str, Any]:
        job_id = uuid.uuid4().hex[:12]
        now = _utc_now_iso()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO jobs (
                    id, emails_json, dry_run, skip_role_check, cookies_json,
                    status, created_at_utc
                ) VALUES (?, ?, ?, ?, ?, 'pending', ?)
                """,
                (
                    job_id,
                    json.dumps(emails, ensure_ascii=False),
                    1 if dry_run else 0,
                    1 if skip_role_check else 0,
                    cookies_json.strip() if cookies_json and cookies_json.strip() else None,
                    now,
                ),
            )
            self._conn.commit()
        return self.get_job(job_id, include_secrets=False)  # type: ignore[return-value]

    def claim_next_job(self, *, worker_name: str = "windows-pc") -> Optional[dict[str, Any]]:
        """Record worker heartbeat and atomically claim the oldest pending job."""
        now = _utc_now_iso()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO kv_state (key, value, updated_at_utc)
                VALUES ('worker_last_seen', ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at_utc = excluded.updated_at_utc
                """,
                (worker_name, now),
            )
            row = self._conn.execute(
                """
                SELECT * FROM jobs
                WHERE status = 'pending'
                ORDER BY created_at_utc ASC
                LIMIT 1
                """
            ).fetchone()
            if row is None:
                self._conn.commit()
                return None

            self._conn.execute(
                "UPDATE jobs SET status = 'processing', started_at_utc = ? WHERE id = ?",
                (now, row["id"]),
            )
            self._conn.commit()
            updated = self._conn.execute(
                "SELECT * FROM jobs WHERE id = ?", (row["id"],)
            ).fetchone()
        return self._row_to_dict(updated, include_secrets=True) if updated else None

    def complete_job(
        self,
        job_id: str,
        *,
        status: str,
        results: Optional[list[dict[str, Any]]] = None,
        error: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        if status not in ("completed", "failed"):
            raise ValueError(f"Invalid terminal status: {status!r}")
        now = _utc_now_iso()
        with self._lock:
            cur = self._conn.execute(
                """
                UPDATE jobs
                SET status = ?,
                    results_json = ?,
                    error = ?,
                    finished_at_utc = ?
                WHERE id = ?
                """,
                (
                    status,
                    json.dumps(results, ensure_ascii=False) if results is not None else None,
                    error,
                    now,
                    job_id,
                ),
            )
            self._conn.commit()
            if cur.rowcount == 0:
                return None
            row = self._conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return self._row_to_dict(row, include_secrets=False) if row else None

    def get_job(self, job_id: str, *, include_secrets: bool = False) -> Optional[dict[str, Any]]:
        with self._lock:
            row = self._conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return self._row_to_dict(row, include_secrets=include_secrets) if row else None

    def list_jobs(self, limit: int = 25) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM jobs ORDER BY created_at_utc DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
        return [self._row_to_dict(r, include_secrets=False) for r in rows]

    def _row_to_dict(self, row: sqlite3.Row, *, include_secrets: bool) -> dict[str, Any]:
        out: dict[str, Any] = {
            "id": str(row["id"]),
            "emails": json.loads(row["emails_json"]),
            "dry_run": bool(row["dry_run"]),
            "skip_role_check": bool(row["skip_role_check"]),
            "has_custom_cookies": bool(row["cookies_json"]),
            "status": str(row["status"]),
            "results": json.loads(row["results_json"]) if row["results_json"] else [],
            "error": row["error"],
            "created_at_utc": row["created_at_utc"],
            "started_at_utc": row["started_at_utc"],
            "finished_at_utc": row["finished_at_utc"],
        }
        if include_secrets:
            out["cookies_json"] = row["cookies_json"]
        return out
