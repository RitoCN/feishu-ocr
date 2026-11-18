"""Small SQLite ledger for successful source pages and processing failures."""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@contextmanager
def connect(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    db.executescript("""
    CREATE TABLE IF NOT EXISTS processed_pages (
        page_hash TEXT PRIMARY KEY, source_name TEXT NOT NULL, applied_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS failures (
        id INTEGER PRIMARY KEY AUTOINCREMENT, source_name TEXT NOT NULL, page_hash TEXT NOT NULL,
        error TEXT NOT NULL, failed_at TEXT NOT NULL, resolved_at TEXT NOT NULL DEFAULT ''
    );
    """)
    try:
        yield db
    finally:
        db.close()


def processed(db: sqlite3.Connection, page_hash: str) -> bool:
    return db.execute("SELECT 1 FROM processed_pages WHERE page_hash=?", (page_hash,)).fetchone() is not None


def mark_processed(db: sqlite3.Connection, page_hash: str, source_name: str) -> None:
    with db:
        db.execute("INSERT OR IGNORE INTO processed_pages(page_hash,source_name,applied_at) VALUES (?,?,?)",
                   (page_hash, source_name, now()))
        db.execute("UPDATE failures SET resolved_at=? WHERE page_hash=? AND resolved_at=''",
                   (now(), page_hash))


def save_failure(db: sqlite3.Connection, source_name: str, page_hash: str, error: str) -> None:
    with db:
        db.execute("INSERT INTO failures(source_name,page_hash,error,failed_at) VALUES (?,?,?,?)",
                   (source_name, page_hash, error, now()))
