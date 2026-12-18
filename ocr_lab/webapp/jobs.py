from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .database import connect, utcnow


def create_job(db_path: Path, uploader: str, files: list[dict[str, Any]], *,
               workflow: str = "colony", base_token: str = "", table_id: str = "") -> dict[str, Any]:
    job_id = uuid.uuid4().hex
    now = utcnow()
    with connect(db_path) as db:
        db.execute("BEGIN IMMEDIATE")
        inserted = db.execute("""INSERT INTO jobs(id,uploader_open_id,workflow,base_token,table_id,status,
                                created_at,updated_at,progress_total,message)
                                VALUES(?,?,?,?,?,?,?,?,?,?)""",
                              (job_id, uploader, workflow, base_token, table_id, "queued", now, now,
                               len(files), "等待处理"))
        queue_order = inserted.lastrowid
        for item in files:
            db.execute("""INSERT INTO job_files(job_id,filename,path,size_bytes,sha256)
                          VALUES(?,?,?,?,?)""",
                       (job_id, item["filename"], item["path"], item["size_bytes"], item["sha256"]))
        db.commit()
        position = db.execute("""SELECT COUNT(*) FROM jobs WHERE status='queued'
                                 AND (created_at<? OR (created_at=? AND rowid<=?))""",
                              (now, now, queue_order)).fetchone()[0]
    return {"job_id": job_id, "status": "queued", "queue_position": position}


def claim_next_job(db_path: Path) -> tuple[dict[str, Any], list[dict[str, Any]]] | None:
    with connect(db_path) as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT rowid AS queue_order,* FROM jobs WHERE status='queued' ORDER BY created_at,rowid LIMIT 1").fetchone()
        if row is None:
            db.commit()
            return None
        now = utcnow()
        db.execute("UPDATE jobs SET status='processing',started_at=?,updated_at=?,message=? WHERE id=?",
                   (now, now, "正在读取多维表格", row["id"]))
        db.execute("UPDATE job_files SET status='processing' WHERE job_id=?", (row["id"],))
        files = [dict(item) for item in db.execute("SELECT * FROM job_files WHERE job_id=? ORDER BY id", (row["id"],))]
        db.commit()
        return dict(row), files


def set_job_progress(db_path: Path, job_id: str, done: int, total: int, message: str) -> None:
    with connect(db_path) as db:
        db.execute("UPDATE jobs SET progress_done=?,progress_total=?,message=?,updated_at=? WHERE id=?",
                   (done, total, message[:500], utcnow(), job_id))


def set_file_result(db_path: Path, file_id: int, status: str, *, error: str = "",
                    pages: int = 0, result_count: int = 0) -> None:
    with connect(db_path) as db:
        db.execute("UPDATE job_files SET status=?,error=?,page_count=?,result_count=? WHERE id=?",
                   (status, error[:1500], pages, result_count, file_id))


def save_job_results(db_path: Path, job_id: str, audit: list[dict[str, Any]]) -> None:
    with connect(db_path) as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("DELETE FROM job_results WHERE job_id=?", (job_id,))
        for item in audit:
            payload = dict(item)
            record_id = str(payload.pop("_record_id", ""))
            payload.pop("_upload_fields", None)
            payload.pop("_severity", None)
            payload.pop("_exception", None)
            db.execute("""INSERT INTO job_results(job_id,source_name,severity,record_id,payload)
                          VALUES(?,?,?,?,?)""",
                       (job_id, str(item.get("来源图片") or ""), str(item.get("_severity") or "exception"),
                        record_id, json.dumps(payload, ensure_ascii=False, default=str)))
        db.commit()


def finish_job(db_path: Path, job_id: str, status: str, message: str, *, error: str = "",
               normal: int = 0, review: int = 0, exceptions: int = 0, written: int = 0) -> None:
    now = utcnow()
    with connect(db_path) as db:
        db.execute("""UPDATE jobs SET status=?,updated_at=?,finished_at=?,message=?,error=?,
                      normal_count=?,review_count=?,exception_count=?,written_count=? WHERE id=?""",
                   (status, now, now, message[:500], error[:2000], normal, review, exceptions, written, job_id))


def get_job(db_path: Path, job_id: str) -> dict[str, Any] | None:
    with connect(db_path) as db:
        row = db.execute("SELECT rowid AS queue_order,* FROM jobs WHERE id=?", (job_id,)).fetchone()
        if row is None:
            return None
        result = dict(row)
        result["files"] = [dict(file) for file in db.execute(
            "SELECT id,filename,size_bytes,status,error,page_count,result_count FROM job_files WHERE job_id=? ORDER BY id",
            (job_id,))]
        waiting = db.execute("""SELECT COUNT(*) FROM jobs WHERE status='queued'
                               AND (created_at<? OR (created_at=? AND rowid<?))""",
                             (result["created_at"], result["created_at"], result["queue_order"])).fetchone()[0]
        result["queue_position"] = waiting + 1 if result["status"] == "queued" else 0
        result.pop("queue_order", None)
        return result


def list_jobs(db_path: Path, uploader: str, limit: int = 20, *, workflow: str | None = None) -> list[dict[str, Any]]:
    where = "uploader_open_id=?"
    params: tuple = (uploader,)
    if workflow is not None:
        where += " AND workflow=?"
        params += (workflow,)
    with connect(db_path) as db:
        rows = db.execute(f"SELECT * FROM jobs WHERE {where} ORDER BY created_at DESC,rowid DESC LIMIT ?",
                          (*params, limit)).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item.pop("uploader_open_id", None)
            item.pop("base_token", None)
            result.append(item)
        return result


def list_results(db_path: Path, job_id: str, cursor: int, limit: int) -> tuple[list[dict[str, Any]], int]:
    with connect(db_path) as db:
        total = db.execute("SELECT COUNT(*) FROM job_results WHERE job_id=?", (job_id,)).fetchone()[0]
        rows = db.execute("SELECT * FROM job_results WHERE job_id=? ORDER BY id LIMIT ? OFFSET ?",
                          (job_id, limit, cursor)).fetchall()
        items = []
        for row in rows:
            item = dict(row)
            item["payload"] = json.loads(item["payload"])
            item["payload"]["severity"] = item["severity"]
            item["payload"]["record_id"] = item["record_id"]
            items.append(item["payload"])
        return items, total


def cleanup(db_path: Path, files_dir: Path, *, files_days: int = 14, records_days: int = 90) -> None:
    cutoff_files = datetime.now(timezone.utc) - timedelta(days=files_days)
    cutoff_records = datetime.now(timezone.utc) - timedelta(days=records_days)
    with connect(db_path) as db:
        stale_files = db.execute("""SELECT f.id,f.path FROM job_files f JOIN jobs j ON j.id=f.job_id
                                     WHERE j.status IN ('review','completed','partial','failed') AND j.finished_at<>''
                                     AND j.finished_at<?""", (cutoff_files.isoformat(timespec="seconds"),)).fetchall()
        for file in stale_files:
            try:
                Path(file["path"]).unlink(missing_ok=True)
            except OSError:
                continue
            db.execute("UPDATE job_files SET path='',size_bytes=0 WHERE id=?", (file["id"],))
        old_jobs = db.execute("SELECT id FROM jobs WHERE finished_at<>'' AND finished_at<?",
                              (cutoff_records.isoformat(timespec="seconds"),)).fetchall()
        for row in old_jobs:
            db.execute("DELETE FROM jobs WHERE id=?", (row["id"],))
    for path in files_dir.rglob("*"):
        if path.is_file():
            try:
                if datetime.fromtimestamp(path.stat().st_mtime, timezone.utc) < cutoff_files:
                    path.unlink()
            except OSError:
                pass
    for path in files_dir.iterdir():
        if path.is_dir():
            try:
                path.rmdir()
            except OSError:
                pass
