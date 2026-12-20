from __future__ import annotations

import asyncio
import hashlib
import os
import shutil
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal

import fitz
from fastapi import Depends, FastAPI, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field
from fastapi.staticfiles import StaticFiles

from .auth import auth_dependency, create_auth_router
from .config import PROJECT_ROOT, Settings, paths, settings, validate_runtime_config
from .database import connect, initialize, utcnow
from .development import (confirm_development_groups, get_development_drafts, list_development_pages,
                          process_development_job, submit_development_drafts, update_development_draft)
from .feishu import FeishuApi
from .jobs import (claim_next_job, cleanup, create_job, finish_job, get_job, list_jobs,
                   list_results, save_job_results, set_job_progress)
from .processor import JobProcessingError, process_job
from ..pdf import read_page


ALLOWED_EXTENSIONS = {".jpg", ".jpeg", ".png", ".pdf"}


class ConfirmGroups(BaseModel):
    groups: list[list[int]]


class DraftUpdate(BaseModel):
    fields: dict[str, Any] = Field(default_factory=dict)
    operator_id: str | None = None
    participant_ids: list[str] | None = None
    unassigned_text: str | None = None


class DraftSubmission(BaseModel):
    draft_ids: list[str]


def _job_api(config: Settings, job: dict[str, Any]) -> FeishuApi:
    base_token, table_id = job["base_token"], job["table_id"]
    if not base_token or not table_id:
        base_token, table_id = config.target_for(job["workflow"])
    return FeishuApi(config, base_token=base_token, table_id=table_id)


def _upload_name(filename: str | None) -> str:
    name = (filename or "").replace("\\", "/").split("/")[-1].strip()
    if not name or name in {".", ".."}:
        raise HTTPException(status_code=400, detail="上传文件名无效")
    if len(name) > 240:
        stem, suffix = os.path.splitext(name)
        name = stem[:max(1, 240 - len(suffix))] + suffix
    return name


async def _save_upload(upload: UploadFile, destination: Path, filename: str, *, max_bytes: int,
                       max_pdf_pages: int) -> dict[str, Any]:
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
                if size > max_bytes:
                    raise HTTPException(status_code=413, detail=f"文件超过大小限制（{max_bytes} 字节）：{filename}")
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
    if extension == ".pdf":
        try:
            with fitz.open(destination) as document:
                if document.page_count > max_pdf_pages:
                    destination.unlink(missing_ok=True)
                    raise HTTPException(status_code=413,
                                        detail=f"PDF 页数超过限制（{max_pdf_pages} 页）：{filename}")
        except HTTPException:
            raise
        except (OSError, RuntimeError, ValueError) as exc:
            destination.unlink(missing_ok=True)
            raise HTTPException(status_code=415, detail=f"PDF 文件无法读取：{filename}") from exc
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
            validate_runtime_config(config, job.get("workflow") or "colony")
            api = _job_api(config, job)
            processor = process_development_job if job.get("workflow") == "development" else process_job
            result = await asyncio.to_thread(processor, db_path, job, job_files, config, api, progress)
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
        workflow_status: dict[str, dict[str, Any]] = {}
        missing: list[str] = []
        for workflow in ("colony", "development"):
            try:
                validate_runtime_config(active, workflow)
            except RuntimeError as exc:
                workflow_missing = [item for item in str(exc).removeprefix("缺少服务配置：").split(", ") if item]
                workflow_status[workflow] = {"configured": False, "missing_config": workflow_missing}
                missing.extend(workflow_missing)
            else:
                workflow_status[workflow] = {"configured": True, "missing_config": []}
        configured = all(item["configured"] for item in workflow_status.values())
        missing = list(dict.fromkeys(missing))
        with connect(db_path) as db:
            queue_size = db.execute("SELECT COUNT(*) FROM jobs WHERE status='queued'").fetchone()[0]
            active_job = db.execute("SELECT id FROM jobs WHERE status='processing' LIMIT 1").fetchone()
        return {"ok": True, "configured": configured, "missing_config": missing,
                "queue_size": queue_size, "active_job_id": active_job["id"] if active_job else None,
                "workflows": workflow_status}

    @app.get("/api/jobs")
    def recent_jobs(limit: int = Query(default=20, ge=1, le=20),
                    workflow: Literal["colony", "development"] | None = None,
                    user: dict = Depends(auth)) -> dict[str, Any]:
        return {"items": list_jobs(db_path, user["sub"], limit, workflow=workflow), "limit": limit}

    @app.get("/api/workflows/default")
    def default_workflow(table_id: str, user: dict = Depends(auth)) -> dict[str, str | None]:
        table_workflows = (("colony", active.table_id), ("development", active.development_table_id))
        matches = [workflow for workflow, configured_id in table_workflows if table_id and table_id == configured_id]
        return {"workflow": matches[0] if len(matches) == 1 else None}

    @app.post("/api/jobs", status_code=202)
    async def submit_job(files: list[UploadFile] = File(...), workflow: str = Form(default="colony"),
                         user: dict = Depends(auth)) -> dict[str, Any]:
        if not files:
            raise HTTPException(status_code=400, detail="至少选择一个扫描文件")
        if len(files) > active.max_files_per_job:
            raise HTTPException(status_code=413,
                                detail=f"一次最多上传 {active.max_files_per_job} 个文件")
        try:
            validate_runtime_config(active, workflow)
            base_token, table_id = active.target_for(workflow)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        job_id = uuid.uuid4().hex
        job_dir = files_dir / job_id
        staged: list[dict[str, Any]] = []
        try:
            for position, upload in enumerate(files, 1):
                name = _upload_name(upload.filename)
                destination = job_dir / f"{position:04d}_{uuid.uuid4().hex}{Path(name).suffix.lower()}"
                staged.append(await _save_upload(upload, destination, name,
                                                 max_bytes=active.max_file_bytes,
                                                 max_pdf_pages=active.max_pdf_pages))
            result = create_job(db_path, user["sub"], staged, workflow=workflow,
                                base_token=base_token, table_id=table_id)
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
        item.pop("base_token", None)
        item.pop("error", None) if not item.get("error") else None
        return item

    @app.get("/api/jobs/{job_id}/results")
    def job_results(job_id: str, cursor: int = Query(default=0, ge=0), limit: int = Query(default=100, ge=1, le=500),
                    user: dict = Depends(auth)) -> dict[str, Any]:
        owned_job(job_id, user)
        items, total = list_results(db_path, job_id, cursor, limit)
        next_cursor = cursor + len(items) if cursor + len(items) < total else None
        return {"items": items, "total": total, "next_cursor": next_cursor}

    def development_job(job_id: str, user: dict) -> dict[str, Any]:
        item = owned_job(job_id, user)
        if item.get("workflow") != "development":
            raise HTTPException(status_code=400, detail="该批次不属于开发原始记录 OCR")
        return item

    @app.get("/api/development/schema")
    def development_schema(user: dict = Depends(auth)) -> dict[str, Any]:
        try:
            base_token, table_id = active.target_for("development")
            schema = FeishuApi(active, base_token=base_token, table_id=table_id).validate_development_schema()
            return schema
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.get("/api/development/users")
    def development_users(user: dict = Depends(auth)) -> dict[str, Any]:
        try:
            base_token, table_id = active.target_for("development")
            users = FeishuApi(active, base_token=base_token, table_id=table_id).list_users()
            return {"items": users}
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.get("/api/jobs/{job_id}/development/pages")
    def development_pages(job_id: str, user: dict = Depends(auth)) -> dict[str, Any]:
        development_job(job_id, user)
        return {"items": list_development_pages(db_path, job_id)}

    @app.get("/api/jobs/{job_id}/development/pages/{page_id}/image")
    async def development_page_image(job_id: str, page_id: int, user: dict = Depends(auth)) -> Response:
        development_job(job_id, user)
        with connect(db_path) as db:
            page = db.execute("SELECT file_id,page_number FROM job_pages WHERE id=? AND job_id=?",
                              (page_id, job_id)).fetchone()
            file = db.execute("SELECT path,filename FROM job_files WHERE id=? AND job_id=?",
                              (page["file_id"], job_id)).fetchone() if page else None
        if page is None or file is None or not file["path"]:
            raise HTTPException(status_code=404, detail="扫描页已不可用")
        path = Path(file["path"])
        try:
            if path.suffix.lower() == ".pdf":
                selected = await asyncio.to_thread(read_page, path, page["page_number"])
                return Response(selected.image, media_type=selected.mime_type,
                                headers={"Cache-Control": "private, no-store"})
            extension = path.suffix.lower()
            mime = "image/png" if extension == ".png" else "image/jpeg"
            return Response(await asyncio.to_thread(path.read_bytes), media_type=mime,
                            headers={"Cache-Control": "private, no-store"})
        except (OSError, ValueError, RuntimeError) as exc:
            raise HTTPException(status_code=404, detail="无法读取扫描页") from exc

    @app.post("/api/jobs/{job_id}/development/groups")
    def development_groups(job_id: str, body: ConfirmGroups, user: dict = Depends(auth)) -> dict[str, Any]:
        item = development_job(job_id, user)
        if item["status"] not in {"review", "completed", "partial", "failed"}:
            raise HTTPException(status_code=409, detail="OCR 处理完成后才能确认分页")
        try:
            return {"items": confirm_development_groups(db_path, job_id, body.groups)}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/jobs/{job_id}/development/drafts")
    def development_drafts(job_id: str, user: dict = Depends(auth)) -> dict[str, Any]:
        development_job(job_id, user)
        return {"items": get_development_drafts(db_path, job_id)}

    @app.put("/api/jobs/{job_id}/development/drafts/{draft_id}")
    def edit_development_draft(job_id: str, draft_id: str, body: DraftUpdate,
                               user: dict = Depends(auth)) -> dict[str, Any]:
        development_job(job_id, user)
        values = body.model_dump(exclude_unset=True)
        try:
            item = update_development_draft(db_path, job_id, draft_id, values)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if item is None:
            raise HTTPException(status_code=404, detail="找不到该草稿")
        return item

    @app.post("/api/jobs/{job_id}/development/submit")
    def submit_development(job_id: str, body: DraftSubmission,
                           user: dict = Depends(auth)) -> dict[str, Any]:
        item = development_job(job_id, user)
        try:
            return {"items": submit_development_drafts(db_path, item, body.draft_ids, _job_api(active, item))}
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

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
            headers = {"Cache-Control": "no-cache"} if candidate == dist / "index.html" else None
            return FileResponse(candidate, headers=headers)

    return app


app = create_app()
