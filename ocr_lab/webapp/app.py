from __future__ import annotations

import asyncio
import hashlib
import os
import shutil
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, File, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from .auth import auth_dependency, create_auth_router
from .config import PROJECT_ROOT, Settings, paths, settings, validate_runtime_config
from .database import connect, initialize, utcnow
from .feishu import FeishuApi
from .jobs import (claim_next_job, cleanup, create_job, finish_job, get_job, list_jobs,
                   list_results, save_job_results, set_job_progress)
from .processor import JobProcessingError, process_job


ALLOWED_EXTENSIONS = {".jpg", ".jpeg", ".png", ".pdf"}


def _upload_name(filename: str | None) -> str:
    name = (filename or "").replace("\\", "/").split("/")[-1].strip()
    if not name or name in {".", ".."}:
        raise HTTPException(status_code=400, detail="上传文件名无效")
    if len(name) > 240:
        stem, suffix = os.path.splitext(name)
        name = stem[:max(1, 240 - len(suffix))] + suffix
    return name


async def _save_upload(upload: UploadFile, destination: Path, filename: str) -> dict[str, Any]:
    extension = Path(filename).suffix.lower()
    if extension not in ALLOWED_EXTENSIONS:
        raise HTTPException(status_code=415, detail=f"不支持的文件类型：{extension or '无扩展名'}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256()
    size = 0
    prefix = bytearray()
    try:
        with destination.open("xb") as output:
            while chunk := await upload.read(1024 * 1024):
                if len(prefix) < 16:
                    prefix.extend(chunk[:16 - len(prefix)])
                digest.update(chunk)
                size += len(chunk)
                output.write(chunk)
    finally:
        await upload.close()
    signature = bytes(prefix)
    valid = ((extension in {".jpg", ".jpeg"} and signature.startswith(b"\xff\xd8\xff")) or
             (extension == ".png" and signature.startswith(b"\x89PNG\r\n\x1a\n")) or
             (extension == ".pdf" and signature.lstrip().startswith(b"%PDF-")))
    if not size:
        destination.unlink(missing_ok=True)
        raise HTTPException(status_code=400, detail=f"文件为空：{filename}")
    if not valid:
        destination.unlink(missing_ok=True)
        raise HTTPException(status_code=415, detail=f"文件内容与扩展名不匹配：{filename}")
    return {"filename": filename, "path": str(destination), "size_bytes": size, "sha256": digest.hexdigest()}


async def _worker_loop(config: Settings, db_path: Path, files_dir: Path) -> None:
    last_cleanup = 0.0
    while True:
        if asyncio.get_running_loop().time() - last_cleanup > 3600:
            try:
                await asyncio.to_thread(cleanup, db_path, files_dir)
            except Exception:
                pass
            last_cleanup = asyncio.get_running_loop().time()
        claimed = await asyncio.to_thread(claim_next_job, db_path)
        if claimed is None:
            await asyncio.sleep(1)
            continue
        job, job_files = claimed
        job_id = job["id"]

        def progress(done: int, total: int, message: str) -> None:
            set_job_progress(db_path, job_id, done, total, message)

        try:
            validate_runtime_config(config)
            result = await asyncio.to_thread(process_job, db_path, job, job_files, config,
                                             FeishuApi(config), progress)
            await asyncio.to_thread(save_job_results, db_path, job_id, result["audit"])
            await asyncio.to_thread(
                finish_job, db_path, job_id, result["status"], result["message"], error=result["error"],
                normal=result["normal"], review=result["review"], exceptions=result["exceptions"],
                written=result["written"])
        except Exception as exc:
            audit = exc.audit if isinstance(exc, JobProcessingError) else []
            if audit:
                await asyncio.to_thread(save_job_results, db_path, job_id, audit)
            written = exc.written if isinstance(exc, JobProcessingError) else 0
            status = "partial" if written else "failed"
            await asyncio.to_thread(finish_job, db_path, job_id, status,
                                    "任务失败，请查看错误信息并重新上传", error=str(exc), written=written)


def create_app(config: Settings | None = None, *, start_worker: bool = True) -> FastAPI:
    active = config or settings()
    db_path, files_dir, _ = paths(active)
    auth = auth_dependency(active)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        initialize(db_path)
        task = asyncio.create_task(_worker_loop(active, db_path, files_dir)) if start_worker else None
        try:
            yield
        finally:
            if task:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass

    app = FastAPI(title="Lab OCR Feishu Base Extension API", version="1.0.0", lifespan=lifespan)
    app.include_router(create_auth_router(active, db_path))

    @app.get("/api/health")
    def health() -> dict[str, Any]:
        try:
            validate_runtime_config(active)
            configured = True
            missing: list[str] = []
        except RuntimeError as exc:
            configured = False
            missing = str(exc).removeprefix("缺少服务配置：").split(", ")
        with connect(db_path) as db:
            queue_size = db.execute("SELECT COUNT(*) FROM jobs WHERE status='queued'").fetchone()[0]
            active_job = db.execute("SELECT id FROM jobs WHERE status='processing' LIMIT 1").fetchone()
        return {"ok": True, "configured": configured, "missing_config": missing,
                "queue_size": queue_size, "active_job_id": active_job["id"] if active_job else None}

    @app.get("/api/jobs")
    def recent_jobs(limit: int = Query(default=20, ge=1, le=20), user: dict = Depends(auth)) -> dict[str, Any]:
        return {"items": list_jobs(db_path, user["sub"], limit), "limit": limit}

    @app.post("/api/jobs", status_code=202)
    async def submit_job(files: list[UploadFile] = File(...), user: dict = Depends(auth)) -> dict[str, Any]:
        try:
            validate_runtime_config(active)
        except RuntimeError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        if not files:
            raise HTTPException(status_code=400, detail="至少选择一个扫描文件")
        job_id = uuid.uuid4().hex
        job_dir = files_dir / job_id
        staged: list[dict[str, Any]] = []
        try:
            for position, upload in enumerate(files, 1):
                name = _upload_name(upload.filename)
                destination = job_dir / f"{position:04d}_{uuid.uuid4().hex}{Path(name).suffix.lower()}"
                staged.append(await _save_upload(upload, destination, name))
            result = create_job(db_path, user["sub"], staged)
            result["files"] = [{"filename": item["filename"], "size_bytes": item["size_bytes"]} for item in staged]
            return result
        except Exception:
            shutil.rmtree(job_dir, ignore_errors=True)
            for upload in files:
                try:
                    await upload.close()
                except Exception:
                    pass
            raise

    def owned_job(job_id: str, user: dict) -> dict[str, Any]:
        item = get_job(db_path, job_id)
        if item is None or item["uploader_open_id"] != user["sub"]:
            raise HTTPException(status_code=404, detail="没有找到该批次")
        return item

    @app.get("/api/jobs/{job_id}")
    def job_status(job_id: str, user: dict = Depends(auth)) -> dict[str, Any]:
        item = owned_job(job_id, user)
        item.pop("uploader_open_id", None)
        item.pop("error", None) if not item.get("error") else None
        return item

    @app.get("/api/jobs/{job_id}/results")
    def job_results(job_id: str, cursor: int = Query(default=0, ge=0), limit: int = Query(default=100, ge=1, le=500),
                    user: dict = Depends(auth)) -> dict[str, Any]:
        owned_job(job_id, user)
        items, total = list_results(db_path, job_id, cursor, limit)
        next_cursor = cursor + len(items) if cursor + len(items) < total else None
        return {"items": items, "total": total, "next_cursor": next_cursor}

    dist = PROJECT_ROOT / "web" / "dist"
    if dist.is_dir():
        app.mount("/assets", StaticFiles(directory=dist / "assets"), name="assets")

        @app.get("/{path:path}")
        def frontend(path: str):
            if path.startswith("api/"):
                raise HTTPException(status_code=404, detail="Not found")
            candidate = (dist / path).resolve() if path else dist / "index.html"
            if not candidate.is_file() or dist.resolve() not in candidate.resolve().parents:
                candidate = dist / "index.html"
            return FileResponse(candidate)

    return app


app = create_app()
