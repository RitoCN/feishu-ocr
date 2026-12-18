from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@contextmanager
def connect(path: Path) -> Iterator[sqlite3.Connection]:
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=30, isolation_level=None)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("PRAGMA busy_timeout=30000")
    try:
        yield db
    finally:
        db.close()


def initialize(path: Path) -> None:
    with connect(path) as db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS jobs (
            id TEXT PRIMARY KEY,
            uploader_open_id TEXT NOT NULL,
            workflow TEXT NOT NULL DEFAULT 'colony',
            base_token TEXT NOT NULL DEFAULT '',
            table_id TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            started_at TEXT NOT NULL DEFAULT '',
            finished_at TEXT NOT NULL DEFAULT '',
            progress_done INTEGER NOT NULL DEFAULT 0,
            progress_total INTEGER NOT NULL DEFAULT 0,
            message TEXT NOT NULL DEFAULT '',
            error TEXT NOT NULL DEFAULT '',
            normal_count INTEGER NOT NULL DEFAULT 0,
            review_count INTEGER NOT NULL DEFAULT 0,
            exception_count INTEGER NOT NULL DEFAULT 0,
            written_count INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS jobs_queue ON jobs(status, created_at);
        CREATE INDEX IF NOT EXISTS jobs_history ON jobs(created_at DESC);
        CREATE TABLE IF NOT EXISTS job_files (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
            filename TEXT NOT NULL,
            path TEXT NOT NULL,
            size_bytes INTEGER NOT NULL,
            sha256 TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'queued',
            error TEXT NOT NULL DEFAULT '',
            page_count INTEGER NOT NULL DEFAULT 0,
            result_count INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS job_files_by_job ON job_files(job_id, id);
        CREATE TABLE IF NOT EXISTS job_results (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
            source_name TEXT NOT NULL,
            severity TEXT NOT NULL,
            record_id TEXT NOT NULL DEFAULT '',
            payload TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS job_results_by_job ON job_results(job_id, id);
        CREATE TABLE IF NOT EXISTS oauth_states (
            state TEXT PRIMARY KEY,
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS job_pages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
            file_id INTEGER NOT NULL REFERENCES job_files(id) ON DELETE CASCADE,
            page_number INTEGER NOT NULL,
            source_name TEXT NOT NULL,
            status TEXT NOT NULL,
            payload TEXT NOT NULL,
            UNIQUE(file_id, page_number)
        );
        CREATE INDEX IF NOT EXISTS job_pages_by_job ON job_pages(job_id, id);
        CREATE TABLE IF NOT EXISTS job_drafts (
            id TEXT PRIMARY KEY,
            job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
            position INTEGER NOT NULL,
            page_ids TEXT NOT NULL,
            payload TEXT NOT NULL,
            client_token TEXT NOT NULL UNIQUE,
            status TEXT NOT NULL DEFAULT 'draft',
            record_id TEXT NOT NULL DEFAULT '',
            record_url TEXT NOT NULL DEFAULT '',
            error TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL,
            UNIQUE(job_id, position)
        );
        CREATE INDEX IF NOT EXISTS job_drafts_by_job ON job_drafts(job_id, position);
        """)
        columns = {row["name"] for row in db.execute("PRAGMA table_info(jobs)")}
        for name, definition in (("workflow", "TEXT NOT NULL DEFAULT 'colony'"),
                                 ("base_token", "TEXT NOT NULL DEFAULT ''"),
                                 ("table_id", "TEXT NOT NULL DEFAULT ''")):
            if name not in columns:
                db.execute(f"ALTER TABLE jobs ADD COLUMN {name} {definition}")
        db.execute("CREATE INDEX IF NOT EXISTS jobs_workflow_history ON jobs(uploader_open_id,workflow,created_at DESC)")
        now = utcnow()
        db.execute("UPDATE jobs SET status='failed', finished_at=?, updated_at=?, error=? WHERE status='processing'",
                   (now, now, "服务重启时任务处理中断；请重新上传文件重跑"))
        db.execute("UPDATE job_files SET status='failed', error=? WHERE status='processing'",
                   ("服务重启时任务处理中断",))
        db.execute("UPDATE job_drafts SET status='retry', error=?, updated_at=? WHERE status='submitting'",
                   ("服务重启时提交中断，请重试", now))
        db.execute("DELETE FROM oauth_states WHERE created_at < ?",
                   ((datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat(timespec="seconds"),))


def row_dict(row: sqlite3.Row) -> dict[str, Any]:
    return dict(row)


def decode_result(row: sqlite3.Row) -> dict[str, Any]:
    item = dict(row)
    item["payload"] = json.loads(item["payload"])
    return item
