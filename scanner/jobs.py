"""Scan-job verdicts on disk.

Statement PDFs are never written here. Only the job id and the JSON result are kept,
so a restart can still answer GET /scan/{job_id} instead of returning 404.
"""
from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import threading
import time

_lock = threading.Lock()
_conn: sqlite3.Connection | None = None
_path: str | None = None


def db_path() -> str:
    env = os.environ.get("SCAN_JOBS_DB", "").strip()
    if env:
        return env
    mount = "/var/scanner"
    if os.path.isdir(mount) and os.access(mount, os.W_OK):
        return os.path.join(mount, "jobs.sqlite")
    base = os.environ.get("SCAN_JOBS_DIR") or os.path.join(tempfile.gettempdir(), "btc-scanner")
    os.makedirs(base, exist_ok=True)
    return os.path.join(base, "jobs.sqlite")


def on_persistent_disk() -> bool:
    return os.path.abspath(db_path()).startswith("/var/scanner/")


def reopen(path: str | None = None) -> None:
    """Open (or reopen) the jobs database. Safe to call again after a restart."""
    global _conn, _path
    with _lock:
        if _conn is not None:
            _conn.close()
            _conn = None
        _path = path or db_path()
        parent = os.path.dirname(os.path.abspath(_path)) or "."
        os.makedirs(parent, exist_ok=True)
        conn = sqlite3.connect(_path, check_same_thread=False, timeout=30)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute(
            """CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY,
                state TEXT NOT NULL,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                application_id TEXT,
                is_test INTEGER NOT NULL DEFAULT 0,
                result_json TEXT
            )"""
        )
        conn.commit()
        _conn = conn


def _c() -> sqlite3.Connection:
    if _conn is None:
        reopen()
    return _conn


def create(job_id: str, application_id: str, is_test: bool) -> None:
    now = time.time()
    with _lock:
        c = _c()
        c.execute(
            "INSERT OR REPLACE INTO jobs (id, state, created_at, updated_at, application_id, is_test, result_json) "
            "VALUES (?,?,?,?,?,?,NULL)",
            (job_id, "running", now, now, application_id or "", 1 if is_test else 0),
        )
        c.commit()


def complete(job_id: str, result: dict) -> None:
    now = time.time()
    with _lock:
        c = _c()
        cur = c.execute(
            "UPDATE jobs SET state='done', updated_at=?, result_json=? WHERE id=?",
            (now, json.dumps(result), job_id),
        )
        if cur.rowcount == 0:
            c.execute(
                "INSERT INTO jobs (id, state, created_at, updated_at, application_id, is_test, result_json) "
                "VALUES (?,?,?,?,?,?,?)",
                (job_id, "done", now, now, result.get("application_id") or "", 1 if result.get("is_test") else 0, json.dumps(result)),
            )
        c.commit()


def get(job_id: str) -> dict | None:
    with _lock:
        row = _c().execute(
            "SELECT state, created_at, updated_at, application_id, is_test, result_json FROM jobs WHERE id=?",
            (job_id,),
        ).fetchone()
    if not row:
        return None
    state, created, updated, app_id, is_test, result_json = row
    return {
        "state": state,
        "t": updated,
        "created": created,
        "application_id": app_id or "",
        "is_test": bool(is_test),
        "result": json.loads(result_json) if result_json else None,
    }


def gc(ttl_s: float) -> None:
    """Delete finished jobs after the TTL. A job that is still running is never deleted."""
    cutoff = time.time() - ttl_s
    with _lock:
        c = _c()
        c.execute("DELETE FROM jobs WHERE state='done' AND updated_at < ?", (cutoff,))
        c.commit()


def recover_interrupted(version: str) -> int:
    """Turn jobs that were still running when the process died into a saved REVIEW result.

    The uploaded PDFs are not kept, so the scan cannot be replayed. Returning a result
    (instead of forgetting the id) is what keeps GET /scan/{id} from answering 404.
    """
    with _lock:
        c = _c()
        rows = c.execute("SELECT id, application_id, is_test FROM jobs WHERE state='running'").fetchall()
        now = time.time()
        for job_id, app_id, is_test in rows:
            result = {
                "application_id": app_id or "",
                "status": "REVIEW",
                "outcome": "REVIEW",
                "message": "Scan was interrupted before a result was saved (service restart). Saved for manual review.",
                "version": version,
                "is_test": bool(is_test),
                "job_id": job_id,
            }
            c.execute(
                "UPDATE jobs SET state='done', updated_at=?, result_json=? WHERE id=? AND state='running'",
                (now, json.dumps(result), job_id),
            )
        c.commit()
        return len(rows)
