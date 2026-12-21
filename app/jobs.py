import json
import logging
import os
import sqlite3
import threading
from abc import ABC, abstractmethod
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Dict, List, Optional

import shortuuid

from app.database import _from_dynamo_item, _to_dynamo_item

logger = logging.getLogger(__name__)

JOB_PRIORITY_MAP: Dict[str, int] = {
    "render": 1,
    "post_upload": 2,
    "preview": 3,
}

VALID_JOB_TYPES = frozenset(JOB_PRIORITY_MAP.keys())
VALID_JOB_STATUSES = frozenset({"queued", "running", "completed", "failed", "cancelled"})
DEDUP_PREFIX = "dedup#"
TERMINAL_TTL_DAYS = 14
STATUS_PRIORITY_INDEX = "status-priority-index"

_PATH_LOCKS_GUARD = threading.Lock()
_PATH_LOCKS: Dict[str, threading.Lock] = {}


def _get_path_lock(db_path: str) -> threading.Lock:
    resolved = os.path.realpath(db_path)
    with _PATH_LOCKS_GUARD:
        lock = _PATH_LOCKS.get(resolved)
        if lock is None:
            lock = threading.Lock()
            _PATH_LOCKS[resolved] = lock
        return lock


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _format_iso_utc(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _parse_iso_utc(value: Optional[str]) -> Optional[datetime]:
    if not value or not isinstance(value, str):
        return None
    normalized = value.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _terminal_ttl_epoch(now: Optional[datetime] = None) -> int:
    base = now or _utc_now()
    return int((base + timedelta(days=TERMINAL_TTL_DAYS)).timestamp())


def _is_dedup_item(item: Optional[Dict[str, Any]]) -> bool:
    if not item:
        return False
    return str(item.get("job_id", "")).startswith(DEDUP_PREFIX)


def _is_job_lease_expired(job: Dict[str, Any], now: datetime, stale_after_seconds: int) -> bool:
    lease_dt = _parse_iso_utc(job.get("lease_until"))
    if lease_dt is not None:
        return lease_dt <= now

    hb_dt = _parse_iso_utc(job.get("heartbeat_at"))
    if hb_dt is not None:
        return (hb_dt + timedelta(seconds=stale_after_seconds)) <= now

    updated_dt = _parse_iso_utc(job.get("updated_at")) or _parse_iso_utc(job.get("created_at"))
    if updated_dt is not None:
        return (updated_dt + timedelta(seconds=stale_after_seconds)) <= now

    return True


def _sanitize_job_for_stats(job: Dict[str, Any]) -> Dict[str, Any]:
    """Returns a sanitized snapshot of a job excluding raw payload details and raw error text."""
    return {
        "job_id": job.get("job_id"),
        "type": job.get("type"),
        "priority": job.get("priority"),
        "match_id": job.get("match_id"),
        "render_id": job.get("render_id"),
        "status": job.get("status"),
        "attempts": job.get("attempts", 0),
        "max_attempts": job.get("max_attempts", 3),
        "worker_id": job.get("worker_id"),
        "heartbeat_at": job.get("heartbeat_at"),
        "lease_until": job.get("lease_until"),
        "cancel_requested": bool(job.get("cancel_requested", False)),
        "has_error": bool(job.get("error")),
        "created_at": job.get("created_at"),
        "updated_at": job.get("updated_at"),
    }


def _to_ddb_attr_value(val: Any) -> Dict[str, Any]:
    """Serializes Python values into DynamoDB low-level client AttributeValue dicts."""
    if val is None:
        return {"NULL": True}
    if isinstance(val, bool):
        return {"BOOL": val}
    if isinstance(val, (int, float, Decimal)):
        return {"N": str(val)}
    if isinstance(val, str):
        return {"S": val}
    if isinstance(val, list):
        return {"L": [_to_ddb_attr_value(v) for v in val]}
    if isinstance(val, dict):
        return {"M": {k: _to_ddb_attr_value(v) for k, v in val.items()}}
    return {"S": str(val)}


def _to_ddb_attr_map(mapping: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    return {k: _to_ddb_attr_value(v) for k, v in mapping.items()}


def _safe_rollback(conn: sqlite3.Connection) -> None:
    if conn.in_transaction:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass


class JobRepository(ABC):
    """
    Durable job queue repository supporting priority scheduling, deduplication,
    atomic lease claiming, heartbeats, cooperative cancellation, and stale crash recovery.

    `attempts` counts crash/error retries and is incremented only on stale lease reclaim
    or explicit `release_job(..., increment_attempts=True)`. Normal graceful pauses for
    deploys or higher-priority preemption pass `increment_attempts=False`.
    """

    @abstractmethod
    def enqueue_job(
        self,
        job_type: str,
        match_id: str,
        priority: Optional[int] = None,
        render_id: Optional[str] = None,
        payload: Optional[dict] = None,
        max_attempts: int = 3,
        dedup_key: Optional[str] = None,
    ) -> dict:
        pass

    @abstractmethod
    def get_job(self, job_id: str) -> Optional[dict]:
        pass

    @abstractmethod
    def list_jobs(
        self,
        status: Optional[str] = None,
        match_id: Optional[str] = None,
        job_type: Optional[str] = None,
    ) -> list[dict]:
        pass

    @abstractmethod
    def claim_next_job(self, worker_id: str, lease_seconds: int = 90) -> Optional[dict]:
        pass

    @abstractmethod
    def heartbeat_job(self, job_id: str, worker_id: str, lease_seconds: int = 90) -> bool:
        pass

    @abstractmethod
    def release_job(
        self,
        job_id: str,
        worker_id: str,
        error: Optional[str] = None,
        increment_attempts: bool = False,
    ) -> bool:
        pass

    @abstractmethod
    def complete_job(self, job_id: str, worker_id: Optional[str] = None) -> bool:
        pass

    @abstractmethod
    def fail_job(
        self,
        job_id: str,
        error: str,
        worker_id: Optional[str] = None,
        cancelled: bool = False,
    ) -> bool:
        pass

    @abstractmethod
    def request_cancel(
        self,
        job_id: Optional[str] = None,
        match_id: Optional[str] = None,
        render_id: Optional[str] = None,
    ) -> int:
        pass

    @abstractmethod
    def is_cancel_requested(self, job_id: str) -> bool:
        pass

    @abstractmethod
    def has_queued_higher_priority(self, current_priority: int) -> bool:
        pass

    @abstractmethod
    def reclaim_stale_jobs(self, stale_after_seconds: int = 90) -> list[dict]:
        pass

    @abstractmethod
    def get_queue_stats(self) -> dict:
        pass


class SQLiteJobRepository(JobRepository):
    """SQLite-backed durable job queue with WAL mode and atomic BEGIN IMMEDIATE transactions."""

    def __init__(self, db_path: str = "storage/metadata.db"):
        self.db_path = db_path
        self._is_memory = db_path == ":memory:"
        self._mem_lock = threading.Lock()
        self._mem_conn: Optional[sqlite3.Connection] = None

        if not self._is_memory and os.path.dirname(self.db_path):
            os.makedirs(os.path.dirname(self.db_path), exist_ok=True)
        self._init_db()

    def _get_lock(self) -> threading.Lock:
        if self._is_memory:
            return self._mem_lock
        return _get_path_lock(self.db_path)

    def _open_connection(self) -> sqlite3.Connection:
        if self._is_memory:
            if self._mem_conn is None:
                self._mem_conn = sqlite3.connect(":memory:", timeout=30.0, check_same_thread=False, isolation_level=None)
                self._mem_conn.row_factory = sqlite3.Row
            return self._mem_conn

        if os.path.dirname(self.db_path):
            os.makedirs(os.path.dirname(self.db_path), exist_ok=True)
        conn = sqlite3.connect(self.db_path, timeout=30.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA busy_timeout=30000;")
        except sqlite3.Error:
            pass
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
        except sqlite3.Error:
            pass
        return conn

    def _close_if_needed(self, conn: sqlite3.Connection) -> None:
        if not self._is_memory:
            conn.close()

    def _row_to_dict(self, row: Optional[sqlite3.Row]) -> Optional[dict]:
        if row is None:
            return None
        item = dict(row)
        raw_payload = item.get("payload")
        if isinstance(raw_payload, str):
            try:
                item["payload"] = json.loads(raw_payload)
            except (json.JSONDecodeError, TypeError):
                item["payload"] = {}
        elif raw_payload is None:
            item["payload"] = {}
        item["cancel_requested"] = bool(item.get("cancel_requested", 0))
        item["attempts"] = int(item.get("attempts", 0))
        item["max_attempts"] = int(item.get("max_attempts", 3))
        item["priority"] = int(item.get("priority", 3))
        return item

    def _init_db(self) -> None:
        with self._get_lock():
            conn = self._open_connection()
            try:
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS jobs (
                        job_id TEXT PRIMARY KEY,
                        type TEXT NOT NULL,
                        priority INTEGER NOT NULL,
                        match_id TEXT NOT NULL,
                        render_id TEXT,
                        status TEXT NOT NULL,
                        payload TEXT NOT NULL DEFAULT '{}',
                        attempts INTEGER NOT NULL DEFAULT 0,
                        max_attempts INTEGER NOT NULL DEFAULT 3,
                        heartbeat_at TEXT,
                        lease_until TEXT,
                        worker_id TEXT,
                        cancel_requested INTEGER NOT NULL DEFAULT 0,
                        dedup_key TEXT,
                        error TEXT,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    )
                """)
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_jobs_status_priority_created ON jobs (status, priority, created_at)"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_jobs_dedup_status ON jobs (dedup_key, status)"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_jobs_match_render ON jobs (match_id, render_id)"
                )
            finally:
                self._close_if_needed(conn)

    def enqueue_job(
        self,
        job_type: str,
        match_id: str,
        priority: Optional[int] = None,
        render_id: Optional[str] = None,
        payload: Optional[dict] = None,
        max_attempts: int = 3,
        dedup_key: Optional[str] = None,
    ) -> dict:
        if job_type not in VALID_JOB_TYPES:
            raise ValueError(f"Unsupported job_type '{job_type}'. Expected one of {sorted(VALID_JOB_TYPES)}")

        resolved_priority = int(JOB_PRIORITY_MAP[job_type] if priority is None else priority)
        now_iso = _format_iso_utc(_utc_now())
        job_id = shortuuid.uuid()
        payload_json = json.dumps(payload or {})

        with self._get_lock():
            conn = self._open_connection()
            try:
                conn.execute("BEGIN IMMEDIATE")
                if dedup_key:
                    existing = conn.execute(
                        """
                        SELECT * FROM jobs
                        WHERE dedup_key = ? AND status IN ('queued', 'running')
                        ORDER BY created_at ASC
                        LIMIT 1
                        """,
                        (dedup_key,),
                    ).fetchone()
                    if existing is not None:
                        conn.execute("COMMIT")
                        return self._row_to_dict(existing)

                conn.execute(
                    """
                    INSERT INTO jobs (
                        job_id, type, priority, match_id, render_id, status, payload,
                        attempts, max_attempts, heartbeat_at, lease_until, worker_id,
                        cancel_requested, dedup_key, error, created_at, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, 'queued', ?, 0, ?, NULL, NULL, NULL, 0, ?, NULL, ?, ?)
                    """,
                    (
                        job_id,
                        job_type,
                        resolved_priority,
                        match_id,
                        render_id,
                        payload_json,
                        int(max_attempts),
                        dedup_key,
                        now_iso,
                        now_iso,
                    ),
                )
                row = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
                conn.execute("COMMIT")
                return self._row_to_dict(row)
            except Exception:
                _safe_rollback(conn)
                raise
            finally:
                self._close_if_needed(conn)

    def get_job(self, job_id: str) -> Optional[dict]:
        with self._get_lock():
            conn = self._open_connection()
            try:
                row = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
                return self._row_to_dict(row)
            finally:
                self._close_if_needed(conn)

    def list_jobs(
        self,
        status: Optional[str] = None,
        match_id: Optional[str] = None,
        job_type: Optional[str] = None,
    ) -> list[dict]:
        clauses = []
        params: List[Any] = []
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        if match_id is not None:
            clauses.append("match_id = ?")
            params.append(match_id)
        if job_type is not None:
            clauses.append("type = ?")
            params.append(job_type)

        sql = "SELECT * FROM jobs"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY priority ASC, created_at ASC"

        with self._get_lock():
            conn = self._open_connection()
            try:
                rows = conn.execute(sql, tuple(params)).fetchall()
                return [self._row_to_dict(r) for r in rows]
            finally:
                self._close_if_needed(conn)

    def claim_next_job(self, worker_id: str, lease_seconds: int = 90) -> Optional[dict]:
        now = _utc_now()
        now_iso = _format_iso_utc(now)
        lease_iso = _format_iso_utc(now + timedelta(seconds=lease_seconds))

        with self._get_lock():
            conn = self._open_connection()
            try:
                conn.execute("BEGIN IMMEDIATE")
                candidate = conn.execute(
                    """
                    SELECT * FROM jobs
                    WHERE status = 'queued' AND cancel_requested = 0
                    ORDER BY priority ASC, created_at ASC
                    LIMIT 1
                    """
                ).fetchone()
                if candidate is None:
                    conn.execute("COMMIT")
                    return None

                cursor = conn.execute(
                    """
                    UPDATE jobs
                    SET status = 'running',
                        worker_id = ?,
                        heartbeat_at = ?,
                        lease_until = ?,
                        updated_at = ?
                    WHERE job_id = ? AND status = 'queued' AND cancel_requested = 0
                    """,
                    (worker_id, now_iso, lease_iso, now_iso, candidate["job_id"]),
                )
                if cursor.rowcount != 1:
                    conn.execute("COMMIT")
                    return None

                claimed = conn.execute(
                    "SELECT * FROM jobs WHERE job_id = ?", (candidate["job_id"],)
                ).fetchone()
                conn.execute("COMMIT")
                return self._row_to_dict(claimed)
            except Exception:
                _safe_rollback(conn)
                raise
            finally:
                self._close_if_needed(conn)

    def heartbeat_job(self, job_id: str, worker_id: str, lease_seconds: int = 90) -> bool:
        now = _utc_now()
        now_iso = _format_iso_utc(now)
        lease_iso = _format_iso_utc(now + timedelta(seconds=lease_seconds))

        with self._get_lock():
            conn = self._open_connection()
            try:
                conn.execute("BEGIN IMMEDIATE")
                cursor = conn.execute(
                    """
                    UPDATE jobs
                    SET heartbeat_at = ?, lease_until = ?, updated_at = ?
                    WHERE job_id = ? AND status = 'running' AND worker_id = ?
                    """,
                    (now_iso, lease_iso, now_iso, job_id, worker_id),
                )
                conn.execute("COMMIT")
                return cursor.rowcount == 1
            except Exception:
                _safe_rollback(conn)
                raise
            finally:
                self._close_if_needed(conn)

    def release_job(
        self,
        job_id: str,
        worker_id: str,
        error: Optional[str] = None,
        increment_attempts: bool = False,
    ) -> bool:
        now_iso = _format_iso_utc(_utc_now())
        inc = 1 if increment_attempts else 0

        with self._get_lock():
            conn = self._open_connection()
            try:
                conn.execute("BEGIN IMMEDIATE")
                if error is not None:
                    cursor = conn.execute(
                        """
                        UPDATE jobs
                        SET status = CASE WHEN cancel_requested = 1 THEN 'cancelled' ELSE 'queued' END,
                            worker_id = NULL,
                            heartbeat_at = NULL,
                            lease_until = NULL,
                            attempts = attempts + ?,
                            error = ?,
                            updated_at = ?
                        WHERE job_id = ? AND status = 'running' AND worker_id = ?
                        """,
                        (inc, error, now_iso, job_id, worker_id),
                    )
                else:
                    cursor = conn.execute(
                        """
                        UPDATE jobs
                        SET status = CASE WHEN cancel_requested = 1 THEN 'cancelled' ELSE 'queued' END,
                            worker_id = NULL,
                            heartbeat_at = NULL,
                            lease_until = NULL,
                            attempts = attempts + ?,
                            updated_at = ?
                        WHERE job_id = ? AND status = 'running' AND worker_id = ?
                        """,
                        (inc, now_iso, job_id, worker_id),
                    )
                conn.execute("COMMIT")
                return cursor.rowcount == 1
            except Exception:
                _safe_rollback(conn)
                raise
            finally:
                self._close_if_needed(conn)

    def complete_job(self, job_id: str, worker_id: Optional[str] = None) -> bool:
        now_iso = _format_iso_utc(_utc_now())

        with self._get_lock():
            conn = self._open_connection()
            try:
                conn.execute("BEGIN IMMEDIATE")
                if worker_id is not None:
                    cursor = conn.execute(
                        """
                        UPDATE jobs
                        SET status = 'completed', lease_until = NULL, updated_at = ?
                        WHERE job_id = ? AND status = 'running' AND worker_id = ?
                        """,
                        (now_iso, job_id, worker_id),
                    )
                else:
                    cursor = conn.execute(
                        """
                        UPDATE jobs
                        SET status = 'completed', lease_until = NULL, updated_at = ?
                        WHERE job_id = ? AND status IN ('queued', 'running')
                        """,
                        (now_iso, job_id),
                    )
                conn.execute("COMMIT")
                return cursor.rowcount == 1
            except Exception:
                _safe_rollback(conn)
                raise
            finally:
                self._close_if_needed(conn)

    def fail_job(
        self,
        job_id: str,
        error: str,
        worker_id: Optional[str] = None,
        cancelled: bool = False,
    ) -> bool:
        now_iso = _format_iso_utc(_utc_now())
        target_status = "cancelled" if cancelled else "failed"

        with self._get_lock():
            conn = self._open_connection()
            try:
                conn.execute("BEGIN IMMEDIATE")
                if worker_id is not None:
                    cursor = conn.execute(
                        """
                        UPDATE jobs
                        SET status = ?, error = ?, lease_until = NULL, updated_at = ?
                        WHERE job_id = ? AND status = 'running' AND worker_id = ?
                        """,
                        (target_status, error, now_iso, job_id, worker_id),
                    )
                else:
                    cursor = conn.execute(
                        """
                        UPDATE jobs
                        SET status = ?, error = ?, lease_until = NULL, updated_at = ?
                        WHERE job_id = ? AND status IN ('queued', 'running')
                        """,
                        (target_status, error, now_iso, job_id),
                    )
                conn.execute("COMMIT")
                return cursor.rowcount == 1
            except Exception:
                _safe_rollback(conn)
                raise
            finally:
                self._close_if_needed(conn)

    def request_cancel(
        self,
        job_id: Optional[str] = None,
        match_id: Optional[str] = None,
        render_id: Optional[str] = None,
    ) -> int:
        if job_id is None and match_id is None and render_id is None:
            return 0

        clauses = ["status IN ('queued', 'running')"]
        params: List[Any] = []
        if job_id is not None:
            clauses.append("job_id = ?")
            params.append(job_id)
        if match_id is not None:
            clauses.append("match_id = ?")
            params.append(match_id)
        if render_id is not None:
            clauses.append("render_id = ?")
            params.append(render_id)

        now_iso = _format_iso_utc(_utc_now())
        where_sql = " AND ".join(clauses)

        with self._get_lock():
            conn = self._open_connection()
            try:
                conn.execute("BEGIN IMMEDIATE")
                cursor = conn.execute(
                    f"""
                    UPDATE jobs
                    SET cancel_requested = 1,
                        status = CASE WHEN status = 'queued' THEN 'cancelled' ELSE status END,
                        worker_id = CASE WHEN status = 'queued' THEN NULL ELSE worker_id END,
                        lease_until = CASE WHEN status = 'queued' THEN NULL ELSE lease_until END,
                        error = CASE WHEN status = 'queued' THEN COALESCE(error, 'Cancelled by user.') ELSE error END,
                        updated_at = ?
                    WHERE {where_sql}
                    """,
                    tuple([now_iso] + params),
                )
                affected = cursor.rowcount
                conn.execute("COMMIT")
                return affected
            except Exception:
                _safe_rollback(conn)
                raise
            finally:
                self._close_if_needed(conn)

    def is_cancel_requested(self, job_id: str) -> bool:
        job = self.get_job(job_id)
        if not job:
            return False
        return bool(job.get("cancel_requested")) or job.get("status") == "cancelled"

    def has_queued_higher_priority(self, current_priority: int) -> bool:
        with self._get_lock():
            conn = self._open_connection()
            try:
                row = conn.execute(
                    """
                    SELECT 1 FROM jobs
                    WHERE status = 'queued' AND cancel_requested = 0 AND priority < ?
                    LIMIT 1
                    """,
                    (int(current_priority),),
                ).fetchone()
                return row is not None
            finally:
                self._close_if_needed(conn)

    def reclaim_stale_jobs(self, stale_after_seconds: int = 90) -> list[dict]:
        now = _utc_now()
        now_iso = _format_iso_utc(now)
        reclaimed: List[dict] = []

        with self._get_lock():
            conn = self._open_connection()
            try:
                conn.execute("BEGIN IMMEDIATE")
                rows = conn.execute("SELECT * FROM jobs WHERE status = 'running'").fetchall()
                for row in rows:
                    job = self._row_to_dict(row)
                    if not job or not _is_job_lease_expired(job, now, stale_after_seconds):
                        continue

                    new_attempts = int(job["attempts"]) + 1
                    max_attempts = int(job["max_attempts"])
                    if new_attempts >= max_attempts:
                        err_msg = f"Worker lease expired after {new_attempts} attempt(s)"
                        conn.execute(
                            """
                            UPDATE jobs
                            SET status = 'failed',
                                attempts = ?,
                                worker_id = NULL,
                                lease_until = NULL,
                                error = ?,
                                updated_at = ?
                            WHERE job_id = ? AND status = 'running'
                            """,
                            (new_attempts, err_msg, now_iso, job["job_id"]),
                        )
                        updated = self._row_to_dict(
                            conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job["job_id"],)).fetchone()
                        )
                        updated["reclaimed_action"] = "failed"
                        reclaimed.append(updated)
                    elif job.get("cancel_requested"):
                        conn.execute(
                            """
                            UPDATE jobs
                            SET status = 'cancelled',
                                attempts = ?,
                                worker_id = NULL,
                                lease_until = NULL,
                                error = 'Cancelled by user.',
                                updated_at = ?
                            WHERE job_id = ? AND status = 'running'
                            """,
                            (new_attempts, now_iso, job["job_id"]),
                        )
                        updated = self._row_to_dict(
                            conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job["job_id"],)).fetchone()
                        )
                        updated["reclaimed_action"] = "cancelled"
                        reclaimed.append(updated)
                    else:
                        err_msg = f"Reclaimed after worker lease expired (attempt {new_attempts}/{max_attempts})"
                        conn.execute(
                            """
                            UPDATE jobs
                            SET status = 'queued',
                                attempts = ?,
                                worker_id = NULL,
                                heartbeat_at = NULL,
                                lease_until = NULL,
                                error = ?,
                                updated_at = ?
                            WHERE job_id = ? AND status = 'running'
                            """,
                            (new_attempts, err_msg, now_iso, job["job_id"]),
                        )
                        updated = self._row_to_dict(
                            conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job["job_id"],)).fetchone()
                        )
                        updated["reclaimed_action"] = "requeued"
                        reclaimed.append(updated)

                conn.execute("COMMIT")
                return reclaimed
            except Exception:
                _safe_rollback(conn)
                raise
            finally:
                self._close_if_needed(conn)

    def get_queue_stats(self) -> dict:
        with self._get_lock():
            conn = self._open_connection()
            try:
                rows = conn.execute(
                    """
                    SELECT * FROM jobs
                    WHERE status IN ('queued', 'running')
                    ORDER BY priority ASC, created_at ASC
                    """
                ).fetchall()
            finally:
                self._close_if_needed(conn)

        queued_count = 0
        active: List[dict] = []
        for row in rows:
            item = self._row_to_dict(row)
            if not item:
                continue
            if item.get("status") == "queued":
                queued_count += 1
            elif item.get("status") == "running":
                active.append(_sanitize_job_for_stats(item))

        return {
            "queued_jobs": queued_count,
            "active_jobs": len(active),
            "active": active,
        }


class DynamoDBJobRepository(JobRepository):
    """
    AWS DynamoDB-backed durable job queue with:
    - atomic dedup lock items (`dedup#<dedup_key>`) written via `transact_write_items`
    - `status-priority-index` GSI queries with graceful fallback to scan on unmigrated tables
    - optimistic concurrency conditions on `claim_next_job`, `release_job`, and `reclaim_stale_jobs`
    - `expires_at` TTL epoch (+14 days) on terminal job transitions
    """

    def __init__(self, table_name: Optional[str] = None, region_name: Optional[str] = None):
        try:
            import boto3
        except ImportError:
            raise ImportError(
                "boto3 is required for DynamoDB. Please install it using 'pip install boto3'"
            )
        resolved_table = table_name or os.getenv("DYNAMODB_JOBS_TABLE_NAME", "tt_video_editor_jobs")
        resolved_region = region_name or os.getenv("AWS_REGION", "us-east-2")
        self.table_name = resolved_table
        self.dynamodb = boto3.resource("dynamodb", region_name=resolved_region)
        self.table = self.dynamodb.Table(resolved_table)
        self._gsi_available: Optional[bool] = None

    def _get_client(self):
        meta = getattr(self.dynamodb, "meta", None)
        return getattr(meta, "client", None)

    def _scan_all(self, **scan_kwargs) -> list[dict]:
        items: List[dict] = []
        response = self.table.scan(**scan_kwargs)
        items.extend(response.get("Items", []))
        while "LastEvaluatedKey" in response:
            response = self.table.scan(ExclusiveStartKey=response["LastEvaluatedKey"], **scan_kwargs)
            items.extend(response.get("Items", []))
        return [_from_dynamo_item(i) for i in items if not _is_dedup_item(i)]

    def _is_error_code(self, exc: Exception, *codes: str) -> bool:
        resp = getattr(exc, "response", None)
        if isinstance(resp, dict):
            code = resp.get("Error", {}).get("Code")
            if code in codes:
                return True
        return exc.__class__.__name__ in codes

    def _is_conditional_check_failed(self, exc: Exception) -> bool:
        return self._is_error_code(exc, "ConditionalCheckFailedException")

    def _is_tx_conflict(self, exc: Exception) -> bool:
        return self._is_error_code(exc, "TransactionCanceledException", "ConditionalCheckFailedException")

    def _is_missing_index_error(self, exc: Exception) -> bool:
        if not self._is_error_code(exc, "ValidationException"):
            return False
        msg = str(exc).lower()
        return "index" in msg or "specified index" in msg or STATUS_PRIORITY_INDEX in msg or msg == "validationexception"

    def _normalize_item(self, item: Optional[dict]) -> Optional[dict]:
        if not item or _is_dedup_item(item):
            return None
        normalized = _from_dynamo_item(item)
        normalized["payload"] = normalized.get("payload") if isinstance(normalized.get("payload"), dict) else {}
        normalized["cancel_requested"] = bool(normalized.get("cancel_requested", False))
        normalized["attempts"] = int(normalized.get("attempts", 0))
        normalized["max_attempts"] = int(normalized.get("max_attempts", 3))
        normalized["priority"] = int(normalized.get("priority", 3))
        return normalized

    def _query_by_status(
        self,
        status: str,
        match_id: Optional[str] = None,
        job_type: Optional[str] = None,
    ) -> list[dict]:
        filter_parts: List[str] = []
        expr_names: Dict[str, str] = {"#st": "status"}
        expr_values: Dict[str, Any] = {":st": status}

        if match_id is not None:
            filter_parts.append("#mid = :mid")
            expr_names["#mid"] = "match_id"
            expr_values[":mid"] = match_id
        if job_type is not None:
            filter_parts.append("#tp = :tp")
            expr_names["#tp"] = "type"
            expr_values[":tp"] = job_type

        if self._gsi_available is not False:
            query_kwargs: Dict[str, Any] = {
                "IndexName": STATUS_PRIORITY_INDEX,
                "KeyConditionExpression": "#st = :st",
                "ExpressionAttributeNames": expr_names,
                "ExpressionAttributeValues": expr_values,
                "ScanIndexForward": True,
            }
            if filter_parts:
                query_kwargs["FilterExpression"] = " AND ".join(filter_parts)

            try:
                items: List[dict] = []
                resp = self.table.query(**query_kwargs)
                items.extend(resp.get("Items", []))
                while "LastEvaluatedKey" in resp:
                    resp = self.table.query(ExclusiveStartKey=resp["LastEvaluatedKey"], **query_kwargs)
                    items.extend(resp.get("Items", []))
                self._gsi_available = True
                normalized = [self._normalize_item(i) for i in items]
                result = [j for j in normalized if j is not None]
                result.sort(key=lambda x: (int(x.get("priority", 3)), x.get("created_at", "")))
                return result
            except Exception as exc:
                if self._is_missing_index_error(exc):
                    logger.warning(
                        f"DynamoDB GSI '{STATUS_PRIORITY_INDEX}' missing on '{self.table_name}'; falling back to scan."
                    )
                    self._gsi_available = False
                else:
                    raise

        scan_filter = ["#st = :st"] + filter_parts
        items = [
            self._normalize_item(i)
            for i in self._scan_all(
                FilterExpression=" AND ".join(scan_filter),
                ExpressionAttributeNames=expr_names,
                ExpressionAttributeValues=expr_values,
            )
        ]
        result = [j for j in items if j is not None]
        result.sort(key=lambda x: (int(x.get("priority", 3)), x.get("created_at", "")))
        return result

    def enqueue_job(
        self,
        job_type: str,
        match_id: str,
        priority: Optional[int] = None,
        render_id: Optional[str] = None,
        payload: Optional[dict] = None,
        max_attempts: int = 3,
        dedup_key: Optional[str] = None,
    ) -> dict:
        if job_type not in VALID_JOB_TYPES:
            raise ValueError(f"Unsupported job_type '{job_type}'. Expected one of {sorted(VALID_JOB_TYPES)}")

        resolved_priority = int(JOB_PRIORITY_MAP[job_type] if priority is None else priority)
        now_iso = _format_iso_utc(_utc_now())

        if not dedup_key:
            item: Dict[str, Any] = {
                "job_id": shortuuid.uuid(),
                "type": job_type,
                "priority": resolved_priority,
                "match_id": match_id,
                "render_id": render_id,
                "status": "queued",
                "payload": payload or {},
                "attempts": 0,
                "max_attempts": int(max_attempts),
                "heartbeat_at": None,
                "lease_until": None,
                "worker_id": None,
                "cancel_requested": False,
                "dedup_key": None,
                "error": None,
                "created_at": now_iso,
                "updated_at": now_iso,
            }
            self.table.put_item(
                Item=_to_dynamo_item(item),
                ConditionExpression="attribute_not_exists(job_id)",
            )
            return item

        lock_id = f"{DEDUP_PREFIX}{dedup_key}"
        client = self._get_client()
        if client is None:
            raise RuntimeError("DynamoDB client unavailable for transactional deduplicated enqueue.")

        for _ in range(5):
            lock_resp = self.table.get_item(Key={"job_id": lock_id})
            lock_item = lock_resp.get("Item")
            prev_active_id: Optional[str] = None
            has_lock = lock_item is not None

            if has_lock:
                prev_active_id = lock_item.get("active_job_id")
                if prev_active_id:
                    existing = self.get_job(prev_active_id)
                    if existing and existing.get("status") in ("queued", "running"):
                        return existing

            new_job_id = shortuuid.uuid()
            item = {
                "job_id": new_job_id,
                "type": job_type,
                "priority": resolved_priority,
                "match_id": match_id,
                "render_id": render_id,
                "status": "queued",
                "payload": payload or {},
                "attempts": 0,
                "max_attempts": int(max_attempts),
                "heartbeat_at": None,
                "lease_until": None,
                "worker_id": None,
                "cancel_requested": False,
                "dedup_key": dedup_key,
                "error": None,
                "created_at": now_iso,
                "updated_at": now_iso,
            }
            lock_put: Dict[str, Any] = {
                "TableName": self.table_name,
                "Item": _to_ddb_attr_map({
                    "job_id": lock_id,
                    "active_job_id": new_job_id,
                    "dedup_key": dedup_key,
                    "updated_at": now_iso,
                }),
            }
            if not has_lock:
                lock_put["ConditionExpression"] = "attribute_not_exists(job_id)"
            elif prev_active_id is None:
                lock_put["ConditionExpression"] = "attribute_not_exists(active_job_id)"
            else:
                lock_put["ConditionExpression"] = "active_job_id = :prev_id"
                lock_put["ExpressionAttributeValues"] = _to_ddb_attr_map({":prev_id": prev_active_id})

            tx_items = [
                {
                    "Put": {
                        "TableName": self.table_name,
                        "Item": _to_ddb_attr_map(_to_dynamo_item(item)),
                        "ConditionExpression": "attribute_not_exists(job_id)",
                    }
                },
                {"Put": lock_put},
            ]
            try:
                client.transact_write_items(TransactItems=tx_items)
                return item
            except Exception as exc:
                if self._is_tx_conflict(exc):
                    continue
                raise

        raise RuntimeError(f"Failed to enqueue deduplicated job for key '{dedup_key}' due to contention.")

    def get_job(self, job_id: str) -> Optional[dict]:
        if str(job_id).startswith(DEDUP_PREFIX):
            return None
        resp = self.table.get_item(Key={"job_id": job_id})
        return self._normalize_item(resp.get("Item"))

    def list_jobs(
        self,
        status: Optional[str] = None,
        match_id: Optional[str] = None,
        job_type: Optional[str] = None,
    ) -> list[dict]:
        if status is not None:
            return self._query_by_status(status, match_id=match_id, job_type=job_type)

        expr_parts: List[str] = []
        expr_names: Dict[str, str] = {}
        expr_values: Dict[str, Any] = {}

        if match_id is not None:
            expr_parts.append("#mid = :mid")
            expr_names["#mid"] = "match_id"
            expr_values[":mid"] = match_id
        if job_type is not None:
            expr_parts.append("#tp = :tp")
            expr_names["#tp"] = "type"
            expr_values[":tp"] = job_type

        scan_kwargs: Dict[str, Any] = {}
        if expr_parts:
            scan_kwargs["FilterExpression"] = " AND ".join(expr_parts)
            scan_kwargs["ExpressionAttributeNames"] = expr_names
            scan_kwargs["ExpressionAttributeValues"] = expr_values

        items = [self._normalize_item(i) for i in self._scan_all(**scan_kwargs)]
        result = [j for j in items if j is not None]
        result.sort(key=lambda x: (int(x.get("priority", 3)), x.get("created_at", "")))
        return result

    def claim_next_job(self, worker_id: str, lease_seconds: int = 90) -> Optional[dict]:
        candidates = [
            j for j in self._query_by_status("queued")
            if not j.get("cancel_requested")
        ]
        if not candidates:
            return None

        now = _utc_now()
        now_iso = _format_iso_utc(now)
        lease_iso = _format_iso_utc(now + timedelta(seconds=lease_seconds))

        for candidate in candidates:
            try:
                resp = self.table.update_item(
                    Key={"job_id": candidate["job_id"]},
                    UpdateExpression=(
                        "SET #st = :running, worker_id = :wid, heartbeat_at = :hb, "
                        "lease_until = :lease, updated_at = :now"
                    ),
                    ConditionExpression=(
                        "#st = :queued AND (attribute_not_exists(cancel_requested) OR cancel_requested = :false)"
                    ),
                    ExpressionAttributeNames={"#st": "status"},
                    ExpressionAttributeValues={
                        ":running": "running",
                        ":queued": "queued",
                        ":wid": worker_id,
                        ":hb": now_iso,
                        ":lease": lease_iso,
                        ":now": now_iso,
                        ":false": False,
                    },
                    ReturnValues="ALL_NEW",
                )
                return self._normalize_item(resp.get("Attributes"))
            except Exception as exc:
                if self._is_conditional_check_failed(exc):
                    continue
                raise
        return None

    def heartbeat_job(self, job_id: str, worker_id: str, lease_seconds: int = 90) -> bool:
        now = _utc_now()
        now_iso = _format_iso_utc(now)
        lease_iso = _format_iso_utc(now + timedelta(seconds=lease_seconds))
        try:
            self.table.update_item(
                Key={"job_id": job_id},
                UpdateExpression="SET heartbeat_at = :hb, lease_until = :lease, updated_at = :now",
                ConditionExpression="#st = :running AND worker_id = :wid",
                ExpressionAttributeNames={"#st": "status"},
                ExpressionAttributeValues={
                    ":hb": now_iso,
                    ":lease": lease_iso,
                    ":now": now_iso,
                    ":running": "running",
                    ":wid": worker_id,
                },
            )
            return True
        except Exception as exc:
            if self._is_conditional_check_failed(exc):
                return False
            raise

    def release_job(
        self,
        job_id: str,
        worker_id: str,
        error: Optional[str] = None,
        increment_attempts: bool = False,
    ) -> bool:
        for _ in range(5):
            now = _utc_now()
            now_iso = _format_iso_utc(now)
            current = self.get_job(job_id)
            if not current or current.get("status") != "running" or current.get("worker_id") != worker_id:
                return False

            observed_cancel = bool(current.get("cancel_requested", False))
            target_status = "cancelled" if observed_cancel else "queued"
            new_attempts = int(current.get("attempts", 0)) + (1 if increment_attempts else 0)
            set_parts = [
                "#st = :target_status",
                "worker_id = :none",
                "heartbeat_at = :none",
                "lease_until = :none",
                "attempts = :attempts",
                "updated_at = :now",
            ]
            expr_names: Dict[str, str] = {"#st": "status"}
            expr_values: Dict[str, Any] = {
                ":target_status": target_status,
                ":none": None,
                ":attempts": new_attempts,
                ":now": now_iso,
                ":running": "running",
                ":wid": worker_id,
            }
            if observed_cancel:
                condition = "#st = :running AND worker_id = :wid AND cancel_requested = :true"
                expr_values[":true"] = True
                set_parts.append("expires_at = :ttl")
                expr_values[":ttl"] = _terminal_ttl_epoch(now)
            else:
                condition = (
                    "#st = :running AND worker_id = :wid AND "
                    "(attribute_not_exists(cancel_requested) OR cancel_requested = :false)"
                )
                expr_values[":false"] = False

            if error is not None:
                set_parts.append("#err = :err")
                expr_names["#err"] = "error"
                expr_values[":err"] = error

            try:
                self.table.update_item(
                    Key={"job_id": job_id},
                    UpdateExpression="SET " + ", ".join(set_parts),
                    ConditionExpression=condition,
                    ExpressionAttributeNames=expr_names,
                    ExpressionAttributeValues=expr_values,
                )
                return True
            except Exception as exc:
                if self._is_conditional_check_failed(exc):
                    continue
                raise

        return False

    def complete_job(self, job_id: str, worker_id: Optional[str] = None) -> bool:
        now = _utc_now()
        now_iso = _format_iso_utc(now)
        expr_names = {"#st": "status"}
        expr_values: Dict[str, Any] = {
            ":completed": "completed",
            ":none": None,
            ":now": now_iso,
            ":ttl": _terminal_ttl_epoch(now),
        }
        if worker_id is not None:
            condition = "#st = :running AND worker_id = :wid"
            expr_values[":running"] = "running"
            expr_values[":wid"] = worker_id
        else:
            condition = "#st = :queued OR #st = :running"
            expr_values[":queued"] = "queued"
            expr_values[":running"] = "running"

        try:
            self.table.update_item(
                Key={"job_id": job_id},
                UpdateExpression="SET #st = :completed, lease_until = :none, updated_at = :now, expires_at = :ttl",
                ConditionExpression=condition,
                ExpressionAttributeNames=expr_names,
                ExpressionAttributeValues=expr_values,
            )
            return True
        except Exception as exc:
            if self._is_conditional_check_failed(exc):
                return False
            raise

    def fail_job(
        self,
        job_id: str,
        error: str,
        worker_id: Optional[str] = None,
        cancelled: bool = False,
    ) -> bool:
        now = _utc_now()
        now_iso = _format_iso_utc(now)
        target_status = "cancelled" if cancelled else "failed"
        expr_names = {"#st": "status", "#err": "error"}
        expr_values: Dict[str, Any] = {
            ":target": target_status,
            ":err": error,
            ":none": None,
            ":now": now_iso,
            ":ttl": _terminal_ttl_epoch(now),
        }
        if worker_id is not None:
            condition = "#st = :running AND worker_id = :wid"
            expr_values[":running"] = "running"
            expr_values[":wid"] = worker_id
        else:
            condition = "#st = :queued OR #st = :running"
            expr_values[":queued"] = "queued"
            expr_values[":running"] = "running"

        try:
            self.table.update_item(
                Key={"job_id": job_id},
                UpdateExpression="SET #st = :target, #err = :err, lease_until = :none, updated_at = :now, expires_at = :ttl",
                ConditionExpression=condition,
                ExpressionAttributeNames=expr_names,
                ExpressionAttributeValues=expr_values,
            )
            return True
        except Exception as exc:
            if self._is_conditional_check_failed(exc):
                return False
            raise

    def request_cancel(
        self,
        job_id: Optional[str] = None,
        match_id: Optional[str] = None,
        render_id: Optional[str] = None,
    ) -> int:
        if job_id is None and match_id is None and render_id is None:
            return 0

        if job_id is not None:
            candidate = self.get_job(job_id)
            jobs = [candidate] if candidate and candidate.get("status") in ("queued", "running") else []
        else:
            jobs = [
                j for j in (self._query_by_status("queued", match_id=match_id) + self._query_by_status("running", match_id=match_id))
                if (render_id is None or j.get("render_id") == render_id)
            ]

        now = _utc_now()
        now_iso = _format_iso_utc(now)
        ttl_epoch = _terminal_ttl_epoch(now)
        affected = 0
        for job in jobs:
            if job.get("status") == "queued":
                try:
                    self.table.update_item(
                        Key={"job_id": job["job_id"]},
                        UpdateExpression=(
                            "SET cancel_requested = :true, #st = :cancelled, worker_id = :none, "
                            "lease_until = :none, #err = :err, updated_at = :now, expires_at = :ttl"
                        ),
                        ConditionExpression="#st = :queued",
                        ExpressionAttributeNames={"#st": "status", "#err": "error"},
                        ExpressionAttributeValues={
                            ":true": True,
                            ":cancelled": "cancelled",
                            ":queued": "queued",
                            ":none": None,
                            ":err": job.get("error") or "Cancelled by user.",
                            ":now": now_iso,
                            ":ttl": ttl_epoch,
                        },
                    )
                    affected += 1
                    continue
                except Exception as exc:
                    if not self._is_conditional_check_failed(exc):
                        raise

            try:
                self.table.update_item(
                    Key={"job_id": job["job_id"]},
                    UpdateExpression="SET cancel_requested = :true, updated_at = :now",
                    ConditionExpression="#st = :running",
                    ExpressionAttributeNames={"#st": "status"},
                    ExpressionAttributeValues={
                        ":true": True,
                        ":running": "running",
                        ":now": now_iso,
                    },
                )
                affected += 1
            except Exception as exc:
                if not self._is_conditional_check_failed(exc):
                    raise
        return affected

    def is_cancel_requested(self, job_id: str) -> bool:
        job = self.get_job(job_id)
        if not job:
            return False
        return bool(job.get("cancel_requested")) or job.get("status") == "cancelled"

    def has_queued_higher_priority(self, current_priority: int) -> bool:
        queued = self._query_by_status("queued")
        return any(
            (not j.get("cancel_requested")) and int(j.get("priority", 3)) < int(current_priority)
            for j in queued
        )

    def reclaim_stale_jobs(self, stale_after_seconds: int = 90) -> list[dict]:
        now = _utc_now()
        now_iso = _format_iso_utc(now)
        ttl_epoch = _terminal_ttl_epoch(now)
        running_jobs = self._query_by_status("running")
        reclaimed: List[dict] = []

        for job in running_jobs:
            if not _is_job_lease_expired(job, now, stale_after_seconds):
                continue

            new_attempts = int(job.get("attempts", 0)) + 1
            max_attempts = int(job.get("max_attempts", 3))
            if new_attempts >= max_attempts:
                target_status = "failed"
                action = "failed"
                err_msg = f"Worker lease expired after {new_attempts} attempt(s)"
            elif job.get("cancel_requested"):
                target_status = "cancelled"
                action = "cancelled"
                err_msg = "Cancelled by user."
            else:
                target_status = "queued"
                action = "requeued"
                err_msg = f"Reclaimed after worker lease expired (attempt {new_attempts}/{max_attempts})"

            condition_parts = ["#st = :running", "worker_id = :wid"]
            expr_values: Dict[str, Any] = {
                ":target": target_status,
                ":attempts": new_attempts,
                ":none": None,
                ":err": err_msg,
                ":now": now_iso,
                ":running": "running",
                ":wid": job.get("worker_id"),
            }
            if job.get("lease_until") is not None:
                condition_parts.append("lease_until = :obs_lease")
                expr_values[":obs_lease"] = job["lease_until"]
            elif job.get("heartbeat_at") is not None:
                condition_parts.append("(attribute_not_exists(lease_until) OR lease_until = :none)")
                condition_parts.append("heartbeat_at = :obs_hb")
                expr_values[":obs_hb"] = job["heartbeat_at"]
            else:
                condition_parts.append("(attribute_not_exists(lease_until) OR lease_until = :none)")
                condition_parts.append("(attribute_not_exists(heartbeat_at) OR heartbeat_at = :none)")
                condition_parts.append("updated_at = :obs_updated")
                expr_values[":obs_updated"] = job.get("updated_at")

            update_expr = (
                "SET #st = :target, attempts = :attempts, worker_id = :none, "
                "heartbeat_at = :none, lease_until = :none, #err = :err, updated_at = :now"
            )
            if target_status in ("failed", "cancelled"):
                update_expr += ", expires_at = :ttl"
                expr_values[":ttl"] = ttl_epoch

            try:
                resp = self.table.update_item(
                    Key={"job_id": job["job_id"]},
                    UpdateExpression=update_expr,
                    ConditionExpression=" AND ".join(condition_parts),
                    ExpressionAttributeNames={"#st": "status", "#err": "error"},
                    ExpressionAttributeValues=expr_values,
                    ReturnValues="ALL_NEW",
                )
                updated = self._normalize_item(resp.get("Attributes"))
                if updated is not None:
                    updated["reclaimed_action"] = action
                    reclaimed.append(updated)
            except Exception as exc:
                if self._is_conditional_check_failed(exc):
                    continue
                raise

        return reclaimed

    def get_queue_stats(self) -> dict:
        if self._gsi_available is False:
            items = self._scan_all(
                FilterExpression="#st = :q OR #st = :r",
                ExpressionAttributeNames={"#st": "status"},
                ExpressionAttributeValues={":q": "queued", ":r": "running"},
            )
            queued_count = sum(1 for i in items if i.get("status") == "queued")
            active_items = [self._normalize_item(i) for i in items if i.get("status") == "running"]
            active_clean = [_sanitize_job_for_stats(j) for j in active_items if j is not None]
            return {
                "queued_jobs": queued_count,
                "active_jobs": len(active_clean),
                "active": active_clean,
            }

        queued = self._query_by_status("queued")
        active = self._query_by_status("running")
        return {
            "queued_jobs": len(queued),
            "active_jobs": len(active),
            "active": [_sanitize_job_for_stats(j) for j in active],
        }


def get_job_repository() -> JobRepository:
    """
    Factory matching app.database.get_db_repository().
    Uses SQLite when DB_TYPE is 'sqlite'/'local', or unset while STORAGE_TYPE='local'.
    Otherwise uses AWS DynamoDB.
    """
    db_type = os.getenv("DB_TYPE", "").lower()
    storage_type = os.getenv("STORAGE_TYPE", "local").lower()

    if db_type in ("sqlite", "local") or (not db_type and storage_type == "local"):
        db_path = os.getenv("SQLITE_DB_PATH", os.path.join("storage", "metadata.db"))
        return SQLiteJobRepository(db_path=db_path)

    table_name = os.getenv("DYNAMODB_JOBS_TABLE_NAME", "tt_video_editor_jobs")
    region = os.getenv("AWS_REGION", "us-east-2")
    return DynamoDBJobRepository(table_name=table_name, region_name=region)
