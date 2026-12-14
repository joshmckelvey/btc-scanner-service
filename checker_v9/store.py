"""SQLite + disk storage.

Keeps, per submission: the saved application, the ORIGINAL submission date (so the month window
never moves on re-upload), every file in the current pack, cached page readings (so unchanged
files are never paid for twice), and every job with its result.
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
import uuid

from .config import settings

_lock = threading.RLock()


def _conn() -> sqlite3.Connection:
    os.makedirs(os.path.join(settings.data_dir, "files"), exist_ok=True)
    c = sqlite3.connect(os.path.join(settings.data_dir, "checker.db"), timeout=30)
    c.row_factory = sqlite3.Row
    c.executescript(
        """
        CREATE TABLE IF NOT EXISTS submissions(
            id TEXT PRIMARY KEY, application TEXT, original_submission_date TEXT, date_source TEXT,
            metadata TEXT, created_at REAL, updated_at REAL);
        CREATE TABLE IF NOT EXISTS files(
            submission_id TEXT, sha256 TEXT, filename TEXT, size INTEGER, added_at REAL, active INTEGER DEFAULT 1,
            PRIMARY KEY(submission_id, sha256));
        CREATE TABLE IF NOT EXISTS readings(
            sha256 TEXT, cache_key TEXT, data TEXT, created_at REAL, PRIMARY KEY(sha256, cache_key));
        CREATE TABLE IF NOT EXISTS jobs(
            id TEXT PRIMARY KEY, submission_id TEXT, pack_hash TEXT, status TEXT, callback_url TEXT,
            callback_status TEXT, result TEXT, error TEXT, created_at REAL, updated_at REAL,
            decision TEXT, decision_note TEXT, decided_at REAL);
        CREATE INDEX IF NOT EXISTS jobs_pack ON jobs(submission_id, pack_hash);
        """
    )
    have = {r["name"] for r in c.execute("PRAGMA table_info(jobs)")}
    for col, typ in (("decision", "TEXT"), ("decision_note", "TEXT"), ("decided_at", "REAL")):
        if col not in have:
            c.execute(f"ALTER TABLE jobs ADD COLUMN {col} {typ}")
    return c


def file_path(sha: str) -> str:
    return os.path.join(settings.data_dir, "files", sha)


def get_submission(sid: str) -> dict | None:
    with _lock, _conn() as c:
        r = c.execute("SELECT * FROM submissions WHERE id=?", (sid,)).fetchone()
    if not r:
        return None
    d = dict(r)
    d["application"] = json.loads(d["application"] or "{}")
    d["metadata"] = json.loads(d["metadata"] or "{}")
    return d


def upsert_submission(sid: str, application: dict, original_date: str | None, date_source: str, metadata: dict) -> dict:
    now = time.time()
    with _lock, _conn() as c:
        cur = c.execute("SELECT * FROM submissions WHERE id=?", (sid,)).fetchone()
        if cur is None:
            c.execute("INSERT INTO submissions VALUES(?,?,?,?,?,?,?)",
                      (sid, json.dumps(application), original_date, date_source, json.dumps(metadata), now, now))
        else:
            # The saved application and the original date are preserved; only blanks get filled in.
            saved = json.loads(cur["application"] or "{}")
            for k, v in application.items():
                if v and not saved.get(k):
                    saved[k] = v
            meta = json.loads(cur["metadata"] or "{}")
            meta.update(metadata or {})
            c.execute("UPDATE submissions SET application=?, metadata=?, updated_at=? WHERE id=?",
                      (json.dumps(saved), json.dumps(meta), now, sid))
    return get_submission(sid)


def add_file(sid: str, sha: str, filename: str, data: bytes) -> None:
    p = file_path(sha)
    if not os.path.exists(p):
        tmp = p + f".{uuid.uuid4().hex}.tmp"
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, p)
    with _lock, _conn() as c:
        c.execute(
            "INSERT INTO files VALUES(?,?,?,?,?,1) ON CONFLICT(submission_id, sha256) DO UPDATE SET active=1",
            (sid, sha, filename, len(data), time.time()),
        )


def deactivate_files(sid: str, shas: list[str] | None = None) -> None:
    with _lock, _conn() as c:
        if shas is None:
            c.execute("UPDATE files SET active=0 WHERE submission_id=?", (sid,))
        else:
            c.executemany("UPDATE files SET active=0 WHERE submission_id=? AND sha256=?", [(sid, s) for s in shas])


def active_files(sid: str) -> list[dict]:
    with _lock, _conn() as c:
        rows = c.execute("SELECT * FROM files WHERE submission_id=? AND active=1 ORDER BY added_at, filename", (sid,)).fetchall()
    return [dict(r) for r in rows]


def get_reading(sha: str, key: str) -> dict | None:
    with _lock, _conn() as c:
        r = c.execute("SELECT data FROM readings WHERE sha256=? AND cache_key=?", (sha, key)).fetchone()
    return json.loads(r["data"]) if r else None


def save_reading(sha: str, key: str, data: dict) -> None:
    with _lock, _conn() as c:
        c.execute("INSERT OR REPLACE INTO readings VALUES(?,?,?,?)", (sha, key, json.dumps(data), time.time()))


def find_job(sid: str, pack_hash: str) -> dict | None:
    with _lock, _conn() as c:
        r = c.execute(
            "SELECT * FROM jobs WHERE submission_id=? AND pack_hash=? AND status IN ('queued','running','done') "
            "ORDER BY created_at DESC LIMIT 1", (sid, pack_hash)).fetchone()
    return _job(r)


def create_job(sid: str, pack_hash: str, callback_url: str) -> dict:
    jid = uuid.uuid4().hex
    now = time.time()
    with _lock, _conn() as c:
        c.execute("INSERT INTO jobs(id, submission_id, pack_hash, status, callback_url, created_at, updated_at) "
                  "VALUES(?,?,?,?,?,?,?)", (jid, sid, pack_hash, "queued", callback_url, now, now))
    return get_job(jid)


def update_job(jid: str, **fields) -> None:
    if "result" in fields and not isinstance(fields["result"], (str, type(None))):
        fields["result"] = json.dumps(fields["result"])
    fields["updated_at"] = time.time()
    cols = ", ".join(f"{k}=?" for k in fields)
    with _lock, _conn() as c:
        c.execute(f"UPDATE jobs SET {cols} WHERE id=?", (*fields.values(), jid))


def get_job(jid: str) -> dict | None:
    with _lock, _conn() as c:
        r = c.execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone()
    return _job(r)


def unfinished_jobs() -> list[dict]:
    with _lock, _conn() as c:
        rows = c.execute("SELECT * FROM jobs WHERE status IN ('queued','running') ORDER BY created_at").fetchall()
    return [_job(r) for r in rows]


def _job(r) -> dict | None:
    if not r:
        return None
    d = dict(r)
    d["result"] = json.loads(d["result"]) if d["result"] else None
    return d


def latest_jobs() -> list[dict]:
    """The newest job of every submission (a re-upload supersedes the earlier result)."""
    with _lock, _conn() as c:
        rows = c.execute(
            "SELECT j.* FROM jobs j JOIN (SELECT submission_id, MAX(created_at) m FROM jobs GROUP BY submission_id) x "
            "ON x.submission_id=j.submission_id AND x.m=j.created_at ORDER BY j.created_at DESC").fetchall()
    return [_job(r) for r in rows]


def latest_job(sid: str) -> dict | None:
    with _lock, _conn() as c:
        r = c.execute("SELECT * FROM jobs WHERE submission_id=? ORDER BY created_at DESC LIMIT 1", (sid,)).fetchone()
    return _job(r)


def file_in_submission(sid: str, sha: str) -> dict | None:
    with _lock, _conn() as c:
        r = c.execute("SELECT * FROM files WHERE submission_id=? AND sha256=?", (sid, sha)).fetchone()
    return dict(r) if r else None
