from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@contextmanager
def connect(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    db.executescript("""
    CREATE TABLE IF NOT EXISTS images (
        image_hash TEXT PRIMARY KEY,
        source_name TEXT NOT NULL,
        archive_path TEXT NOT NULL DEFAULT '',
        model_response TEXT NOT NULL,
        processed_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS samples (
        image_hash TEXT NOT NULL REFERENCES images(image_hash),
        sequence INTEGER NOT NULL,
        sample_name TEXT NOT NULL,
        colony_count_raw TEXT NOT NULL,
        operator TEXT NOT NULL,
        numeric_value TEXT NOT NULL,
        unit TEXT NOT NULL,
        review_status TEXT NOT NULL,
        review_reason TEXT NOT NULL,
        form_number TEXT NOT NULL,
        sample_date TEXT NOT NULL,
        customer TEXT NOT NULL,
        created_by TEXT NOT NULL,
        sample_source TEXT NOT NULL,
        corrected_at TEXT NOT NULL DEFAULT '',
        PRIMARY KEY (image_hash, sequence)
    );
    CREATE TABLE IF NOT EXISTS corrections (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        image_hash TEXT NOT NULL,
        sequence INTEGER NOT NULL,
        old_values TEXT NOT NULL,
        new_values TEXT NOT NULL,
        corrected_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS failures (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        source_name TEXT NOT NULL,
        image_hash TEXT NOT NULL,
        error TEXT NOT NULL,
        model_response TEXT NOT NULL DEFAULT '',
        failed_at TEXT NOT NULL,
        resolved_at TEXT NOT NULL DEFAULT ''
    );
    """)
    try:
        yield db
    finally:
        db.close()


def has_image(db: sqlite3.Connection, image_hash: str) -> bool:
    return db.execute("SELECT 1 FROM images WHERE image_hash=?", (image_hash,)).fetchone() is not None


def save_image(db: sqlite3.Connection, image_hash: str, source_name: str, response: str,
               rows: list[dict[str, Any]], replace: bool = False) -> None:
    with db:
        if replace:
            db.execute("DELETE FROM samples WHERE image_hash=?", (image_hash,))
            db.execute("DELETE FROM images WHERE image_hash=?", (image_hash,))
        db.execute(
            "INSERT INTO images(image_hash, source_name, model_response, processed_at) VALUES (?, ?, ?, ?)",
            (image_hash, source_name, response, now()),
        )
        columns = list(rows[0])
        statement = f"INSERT INTO samples(image_hash,{','.join(columns)}) VALUES ({','.join('?' for _ in range(len(columns)+1))})"
        db.executemany(statement, [(image_hash, *[row[col] for col in columns]) for row in rows])


def set_archive(db: sqlite3.Connection, image_hash: str, path: Path) -> None:
    with db:
        db.execute("UPDATE images SET archive_path=? WHERE image_hash=?", (str(path), image_hash))


def save_failure(db: sqlite3.Connection, source_name: str, image_hash: str, error: str,
                 model_response: str = "") -> None:
    with db:
        db.execute("INSERT INTO failures(source_name,image_hash,error,model_response,failed_at) VALUES (?,?,?,?,?)",
                   (source_name, image_hash, error, model_response, now()))


def resolve_failures(db: sqlite3.Connection, image_hash: str) -> None:
    with db:
        db.execute("UPDATE failures SET resolved_at=? WHERE image_hash=? AND resolved_at=''",
                   (now(), image_hash))


def correct_row(db: sqlite3.Connection, image_hash: str, sequence: int,
                changes: dict[str, str]) -> bool:
    original = db.execute("SELECT * FROM samples WHERE image_hash=? AND sequence=?",
                          (image_hash, sequence)).fetchone()
    if original is None:
        return False
    changed = {key: value for key, value in changes.items() if value != original[key]}
    if not changed:
        return False
    timestamp = now()
    changed["corrected_at"] = timestamp
    with db:
        db.execute("INSERT INTO corrections(image_hash,sequence,old_values,new_values,corrected_at) VALUES (?,?,?,?,?)",
                   (image_hash, sequence, json.dumps(dict(original), ensure_ascii=False),
                    json.dumps(changed, ensure_ascii=False), timestamp))
        assignments = ",".join(f"{key}=?" for key in changed)
        db.execute(f"UPDATE samples SET {assignments} WHERE image_hash=? AND sequence=?",
                   (*changed.values(), image_hash, sequence))
    return True
