from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from pathlib import Path
from typing import Any, Callable

from ..model import ModelError, recognize_bytes
from ..pdf import read_pages
from ..records import ExtractionError, build_rows, missing_rows, parse_model_json
from ..review import is_blank_scan, needs_review, review_page
from ..master import normalized_form, normalized_sequence
from .config import Settings
from .feishu import FeishuApi
from .jobs import set_file_result, set_job_progress
from .matching import match_results


Progress = Callable[[int, int, str], None]


class JobProcessingError(RuntimeError):
    def __init__(self, message: str, audit: list[dict[str, Any]] | None = None,
                 *, written: int = 0):
        super().__init__(message)
        self.audit = audit or []
        self.written = written


def _page_hash(file_hash: str, number: int) -> str:
    return hashlib.sha256(f"{file_hash}:page:{number}".encode("ascii")).hexdigest()


def _failure(source_name: str, message: str) -> dict[str, Any]:
    return {"来源图片": source_name, "单号(OCR)": "", "样品序号(OCR)": "", "样品名称(OCR)": "",
            "样品名称(总表)": "", "单号(总表)": "", "样品序号(总表)": "", "原细菌总数": "",
            "原真菌总数": "", "新细菌总数": "", "新真菌总数": "", "处理状态": f"识别失败，未写入：{message}",
            "_severity": "exception", "_exception": True, "_record_id": "", "_upload_fields": {}}


def _recognize_file(path: Path, name: str, file_hash: str, prompt: str) -> tuple[list[dict[str, Any]], int]:
    if path.suffix.lower() == ".pdf":
        pages = read_pages(path)
        work = [(_page_hash(file_hash, page.number), f"{name}#第{page.number}页", page.image, page.mime_type)
                for page in pages]
    else:
        mime = "image/png" if path.suffix.lower() == ".png" else "image/jpeg"
        work = [(file_hash, name, path.read_bytes(), mime)]
    rows_out: list[dict[str, Any]] = []
    form = ""
    form_key = ""
    expected_count: int | None = None
    last_sequence = 0
    all_forms: dict[str, list[dict[str, Any]]] = defaultdict(list)
    form_counts: dict[str, int] = {}
    form_names: dict[str, str] = {}
    form_sources: dict[str, str] = {}
    seen_pages = 0
    for identity, source_name, image, mime in work:
        if image is not None and is_blank_scan(image):
            seen_pages += 1
            continue
        response = recognize_bytes(image, mime, prompt)
        data = parse_model_json(response)
        rows = build_rows(data)
        header = data.get("header") if isinstance(data.get("header"), dict) else {}
        page_form = str(header.get("form_number") or "").strip()
        page_key = normalized_form(page_form)
        count_text = str(header.get("sample_count") or "").strip()
        page_count = int(count_text) if count_text.isdecimal() and 0 < int(count_text) <= 200 else None
        if page_form:
            if page_key != form_key:
                form, form_key, expected_count, last_sequence = page_form, page_key, page_count, 0
            elif page_count is not None and expected_count is None:
                expected_count = page_count
            if rows and (min(row["sequence"] for row in rows) != last_sequence + 1 or
                         (expected_count is not None and max(row["sequence"] for row in rows) > expected_count)):
                for row in rows:
                    row["match_issue"] = "单据序号不连续或超出样品总数，未写入"
                    row["skip_write"] = True
        elif form and rows:
            first = min(row["sequence"] for row in rows)
            if first == last_sequence + 1 and (expected_count is None or max(row["sequence"] for row in rows) <= expected_count):
                for row in rows:
                    row["form_number"] = form
            else:
                for row in rows:
                    row["match_issue"] = "续页序号不连续或超出单据总数，未写入"
                    row["skip_write"] = True
        elif rows:
            for row in rows:
                row["match_issue"] = "续页缺少可继承单号，未写入"
                row["skip_write"] = True
        if form and rows and all(normalized_form(row["form_number"]) == form_key and not row["skip_write"] for row in rows):
            last_sequence = max(row["sequence"] for row in rows)
            all_forms[form_key].extend(rows)
            form_names[form_key] = form
            form_sources[form_key] = source_name
            if expected_count is not None:
                form_counts[form_key] = expected_count
        if rows and any(needs_review(row) for row in rows):
            review_page(image, rows)
        for row in rows:
            row["source_name"] = source_name
            row["_source_identity"] = identity
        rows_out.extend(rows)
        seen_pages += 1
    for key, expected in form_counts.items():
        seen = {row["sequence"] for row in all_forms.get(key, [])}
        missing = missing_rows(form_names[key], expected, seen, form_sources[key])
        for row in missing:
            row["_source_identity"] = hashlib.sha256(f"{file_hash}:missing:{key}:{row['sequence']}".encode()).hexdigest()
        rows_out.extend(missing)
    return rows_out, seen_pages


def _accepted(audit: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [item for item in audit if item.get("_severity") in {"normal", "review"}
            and item.get("_record_id") and item.get("_upload_fields")]


def _verify_key_unchanged(api: FeishuApi, initial: list[dict[str, Any]], updates: list[dict[str, Any]]) -> None:
    current = {str(record.get("record_id") or record.get("id") or ""): record for record in api.list_records()}
    before = {str(record.get("record_id") or record.get("id") or ""): record for record in initial}
    for item in updates:
        record_id = item["_record_id"]
        old_fields = before[record_id].get("fields") or {}
        new_record = current.get(record_id)
        if new_record is None:
            raise JobProcessingError("飞书记录在 OCR 期间被删除；已停止回写")
        new_fields = new_record.get("fields") or {}
        old_key = (normalized_form(old_fields.get("单号")), normalized_sequence(old_fields.get("样品序号")))
        new_key = (normalized_form(new_fields.get("单号")), normalized_sequence(new_fields.get("样品序号")))
        if old_key != new_key:
            raise JobProcessingError("飞书记录匹配键在 OCR 期间发生变化；已停止回写")


def _writeback(api: FeishuApi, initial: list[dict[str, Any]], audit: list[dict[str, Any]]) -> int:
    accepted = _accepted(audit)
    if not accepted:
        return 0
    _verify_key_unchanged(api, initial, accepted)
    written = 0
    for start in range(0, len(accepted), 50):
        batch = accepted[start:start + 50]
        payload = [{"record_id": item["_record_id"], "fields": item["_upload_fields"]} for item in batch]
        api.batch_update(payload)
        for item in batch:
            actual = api.get_record(item["_record_id"]).get("fields") or {}
            if any(actual.get(field) != value for field, value in item["_upload_fields"].items()):
                raise JobProcessingError("飞书回传后读回校验失败；请检查 OCR 字段后重试", audit, written=written)
            written += 1
    return written


def process_job(db_path: Path, job: dict[str, Any], files: list[dict[str, Any]], config: Settings,
                api: FeishuApi, progress: Progress) -> dict[str, Any]:
    prompt = config.prompt_path.read_text(encoding="utf-8")
    if not prompt.strip():
        raise JobProcessingError("OCR 提示词为空")
    progress(0, len(files), "检查飞书表结构")
    api.validate_schema()
    base_records = api.list_records()
    all_rows: list[dict[str, Any]] = []
    file_failures: list[dict[str, Any]] = []
    done = 0
    for item in files:
        path = Path(item["path"])
        try:
            rows, pages = _recognize_file(path, item["filename"], item["sha256"], prompt)
            all_rows.extend(rows)
            set_file_result(db_path, item["id"], "completed", pages=pages, result_count=len(rows))
        except (OSError, ValueError, RuntimeError, ModelError, ExtractionError, PermissionError) as exc:
            message = str(exc)[:1500]
            file_failures.append(_failure(item["filename"], message))
            set_file_result(db_path, item["id"], "failed", error=message)
        done += 1
        progress(done, len(files), f"已处理 {done}/{len(files)} 个文件")
    audit = match_results(all_rows, base_records) + file_failures
    normal = sum(row.get("_severity") == "normal" for row in audit)
    review = sum(row.get("_severity") == "review" for row in audit)
    exceptions = sum(row.get("_severity") == "exception" for row in audit)
    progress(done, len(files), "回写绿色和黄色结果")
    written = 0
    write_error = ""
    try:
        written = _writeback(api, base_records, audit)
    except (JobProcessingError, RuntimeError, OSError, ValueError) as exc:
        written = getattr(exc, "written", written)
        write_error = str(exc)[:2000]
        for item in _accepted(audit):
            item["写入状态"] = "回写未完成或待确认"
            if write_error:
                item["写入错误"] = write_error
    if write_error:
        status = "partial" if written or exceptions else "failed"
        message = "部分结果已回写，请查看写入状态和异常项" if status == "partial" else "回写失败，请检查后重新上传"
    elif file_failures:
        status = "partial" if audit and (normal or review) else "failed"
        message = "部分文件处理失败，请查看明细"
    else:
        status = "completed"
        message = "处理完成"
    return {"audit": audit, "status": status, "message": message, "error": write_error,
            "normal": normal, "review": review, "exceptions": exceptions, "written": written}
