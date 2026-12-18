from __future__ import annotations

import json
import re
import uuid
from datetime import date, datetime, time, timezone
from pathlib import Path
from typing import Any

from ..model import recognize_bytes
from ..pdf import read_pages
from .config import PROJECT_ROOT, Settings
from .database import connect, utcnow
from .feishu import FeishuApi
from .jobs import set_file_result, set_job_progress


PROMPT_PATH = PROJECT_ROOT / "开发原始记录提示词.md"
FIELD_KEYS = ("name", "date", "weather", "temperature", "air_circulation", "relative_humidity",
              "location", "purpose", "conditions", "process", "conclusion", "notes", "unassigned_text")
APPEND_FIELDS = ("purpose", "conditions", "process", "conclusion", "notes")
PERSON_FIELDS = ("operator_names", "participant_names")


def _parse_response(response: str) -> dict[str, Any]:
    text = response.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.IGNORECASE)
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError("OCR 未返回有效 JSON") from exc
    if not isinstance(parsed, dict):
        raise ValueError("OCR 结果格式异常")
    fields = parsed.get("fields")
    if not isinstance(fields, dict):
        raise ValueError("OCR 结果缺少字段对象")
    normalized = {key: str(fields.get(key) or "").strip() for key in FIELD_KEYS}
    for key in PERSON_FIELDS:
        value = fields.get(key) or []
        if isinstance(value, str):
            value = [part.strip() for part in re.split(r"[、,，;；\n]", value) if part.strip()]
        if not isinstance(value, list):
            value = []
        normalized[key] = [str(item).strip() for item in value if str(item).strip()]
    warnings = parsed.get("warnings") or []
    unreadable = parsed.get("unreadable_fields") or []
    return {
        "starts_new_record": parsed.get("starts_new_record"),
        "fields": normalized,
        "warnings": [str(item) for item in warnings if str(item).strip()] if isinstance(warnings, list) else [str(warnings)],
        "unreadable_fields": [str(item) for item in unreadable if str(item).strip()] if isinstance(unreadable, list) else [str(unreadable)],
        "raw_text": response,
    }


def _save_page(db_path: Path, job_id: str, file_id: int, page_number: int,
               source_name: str, status: str, payload: dict[str, Any]) -> int:
    with connect(db_path) as db:
        cursor = db.execute("""INSERT INTO job_pages(job_id,file_id,page_number,source_name,status,payload)
                              VALUES(?,?,?,?,?,?)""",
                            (job_id, file_id, page_number, source_name, status,
                             json.dumps(payload, ensure_ascii=False)))
        return int(cursor.lastrowid)


def process_development_job(db_path: Path, job: dict[str, Any], files: list[dict[str, Any]],
                            config: Settings, api: FeishuApi, progress) -> dict[str, Any]:
    if not PROMPT_PATH.is_file() or not PROMPT_PATH.read_text(encoding="utf-8").strip():
        raise RuntimeError("开发原始记录 OCR 提示词缺失或为空")
    api.validate_development_schema()
    prompt = PROMPT_PATH.read_text(encoding="utf-8")
    page_total = 0
    page_errors = 0
    done = 0
    for item in files:
        path = Path(item["path"])
        pages: list[tuple[int, bytes, str]] = []
        try:
            if path.suffix.lower() == ".pdf":
                pages = [(page.number, page.image, page.mime_type) for page in read_pages(path)]
            else:
                mime = "image/png" if path.suffix.lower() == ".png" else "image/jpeg"
                pages = [(1, path.read_bytes(), mime)]
        except Exception as exc:
            payload = {"fields": {}, "warnings": [], "unreadable_fields": [], "raw_text": ""}
            _save_page(db_path, job["id"], item["id"], 1, f"{item['filename']}#第1页", "failed",
                       {**payload, "error": str(exc)[:1000]})
            page_errors += 1
            set_file_result(db_path, item["id"], "failed", error=str(exc), pages=1, result_count=0)
            page_total += 1
            done += 1
            progress(done, len(files), f"已处理 {done}/{len(files)} 个文件")
            continue

        file_errors = 0
        for number, image, mime in pages:
            source_name = f"{item['filename']}#第{number}页"
            try:
                payload = _parse_response(recognize_bytes(image, mime, prompt))
                _save_page(db_path, job["id"], item["id"], number, source_name, "completed", payload)
            except Exception as exc:
                _save_page(db_path, job["id"], item["id"], number, source_name, "failed",
                           {"fields": {}, "warnings": [], "unreadable_fields": [], "raw_text": "",
                            "error": str(exc)[:1000]})
                page_errors += 1
                file_errors += 1
            page_total += 1
        set_file_result(db_path, item["id"], "failed" if file_errors else "completed",
                        error=f"{file_errors} 页 OCR 失败" if file_errors else "",
                        pages=len(pages), result_count=len(pages) - file_errors)
        done += 1
        progress(done, len(files), f"已处理 {done}/{len(files)} 个文件")

    status = "review" if page_total else "failed"
    message = (f"OCR 完成，共 {page_total} 页，其中 {page_errors} 页识别失败；请确认分页并核对草稿"
               if page_total else "没有可核对的扫描页")
    return {"audit": [], "status": status, "message": message,
            "error": "" if page_total else "没有可读取的扫描页", "normal": 0, "review": 0,
            "exceptions": page_errors, "written": 0}


def list_development_pages(db_path: Path, job_id: str) -> list[dict[str, Any]]:
    with connect(db_path) as db:
        rows = db.execute("SELECT * FROM job_pages WHERE job_id=? ORDER BY id", (job_id,)).fetchall()
    result = []
    suggested_group = 0
    for row in rows:
        payload = json.loads(row["payload"])
        if row["status"] == "completed" and (not result or payload.get("starts_new_record") is True):
            suggested_group += 1
        result.append({"id": row["id"], "file_id": row["file_id"], "page_number": row["page_number"],
                       "source_name": row["source_name"], "status": row["status"],
                       "starts_new_record": payload.get("starts_new_record"),
                       "suggested_group": suggested_group or 1, "fields": payload.get("fields") or {},
                       "warnings": payload.get("warnings") or [],
                       "unreadable_fields": payload.get("unreadable_fields") or [],
                       "error": payload.get("error") or "", "raw_text": payload.get("raw_text") or ""})
    return result


def _join_values(values: list[str]) -> str:
    return "\n".join(value for value in values if value)


def _aggregate_pages(pages: list[dict[str, Any]]) -> dict[str, Any]:
    fields = [page.get("fields") or {} for page in pages]
    warnings: list[str] = []
    for page in pages:
        if page["status"] == "failed":
            warnings.append(f"{page['source_name']}：OCR 失败，需手动核对")
        warnings.extend(f"{page['source_name']}：{warning}" for warning in page.get("warnings") or [])
        if page.get("unreadable_fields"):
            warnings.append(f"{page['source_name']}：看不清 {', '.join(page['unreadable_fields'])}")

    merged: dict[str, Any] = {}
    for key in ("name", "date", "weather", "temperature", "air_circulation", "relative_humidity", "location"):
        values = [str(item.get(key) or "").strip() for item in fields]
        present = list(dict.fromkeys(value for value in values if value))
        merged[key] = present[0] if present else ""
        if len(present) > 1 and key in {"date", "location"}:
            label = "日期" if key == "date" else "地点"
            warnings.append(f"多页识别到不同{label}，请核对")
    for key in APPEND_FIELDS + ("unassigned_text",):
        merged[key] = _join_values([str(item.get(key) or "").strip() for item in fields])
    for key in PERSON_FIELDS:
        names: list[str] = []
        for item in fields:
            for name in item.get(key) or []:
                if name not in names:
                    names.append(name)
        merged[key] = names
    operator_names = merged.pop("operator_names")
    participant_names = merged.pop("participant_names")
    return {"fields": merged, "warnings": list(dict.fromkeys(warnings)),
            "operator_names": operator_names, "participant_names": participant_names,
            "operator_id": "", "participant_ids": []}


def confirm_development_groups(db_path: Path, job_id: str, groups: list[list[int]]) -> list[dict[str, Any]]:
    pages = list_development_pages(db_path, job_id)
    if not pages:
        raise ValueError("该批次还没有可分组的扫描页")
    flattened = [page_id for group in groups for page_id in group]
    expected = [page["id"] for page in pages]
    if any(not group for group in groups) or sorted(flattened) != sorted(expected) or len(flattened) != len(set(flattened)):
        raise ValueError("分页分组必须恰好包含每一页一次")
    page_by_id = {page["id"]: page for page in pages}
    with connect(db_path) as db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute("""SELECT 1 FROM job_drafts WHERE job_id=?
                         AND status IN ('submitted','submitting','retry') LIMIT 1""", (job_id,)).fetchone():
            raise ValueError("已有记录开始提交，不能再调整分页")
        db.execute("DELETE FROM job_drafts WHERE job_id=?", (job_id,))
        for position, group in enumerate(groups, 1):
            ordered = sorted(group, key=expected.index)
            payload = _aggregate_pages([page_by_id[page_id] for page_id in ordered])
            draft_id = uuid.uuid4().hex
            db.execute("""INSERT INTO job_drafts(id,job_id,position,page_ids,payload,client_token,updated_at)
                          VALUES(?,?,?,?,?,?,?)""",
                       (draft_id, job_id, position, json.dumps(ordered), json.dumps(payload, ensure_ascii=False),
                        uuid.uuid4().hex, utcnow()))
        db.commit()
    return get_development_drafts(db_path, job_id)


def get_development_drafts(db_path: Path, job_id: str) -> list[dict[str, Any]]:
    with connect(db_path) as db:
        rows = db.execute("SELECT * FROM job_drafts WHERE job_id=? ORDER BY position", (job_id,)).fetchall()
    return [{"id": row["id"], "position": row["position"], "page_ids": json.loads(row["page_ids"]),
             "payload": json.loads(row["payload"]), "status": row["status"], "record_id": row["record_id"],
             "record_url": row["record_url"], "error": row["error"]} for row in rows]


def update_development_draft(db_path: Path, job_id: str, draft_id: str,
                             values: dict[str, Any]) -> dict[str, Any] | None:
    with connect(db_path) as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT * FROM job_drafts WHERE id=? AND job_id=?", (draft_id, job_id)).fetchone()
        if row is None:
            db.rollback()
            return None
        if row["status"] in {"submitted", "submitting", "retry"}:
            db.rollback()
            raise ValueError("该草稿已开始提交，不能再编辑")
        payload = json.loads(row["payload"])
        fields = values.get("fields")
        if isinstance(fields, dict):
            for key in FIELD_KEYS:
                if key in fields:
                    payload["fields"][key] = str(fields[key] or "")
        if "operator_id" in values:
            payload["operator_id"] = str(values["operator_id"] or "")
        if "participant_ids" in values and isinstance(values["participant_ids"], list):
            payload["participant_ids"] = list(dict.fromkeys(str(item) for item in values["participant_ids"] if item))
        if "unassigned_text" in values:
            payload["fields"]["unassigned_text"] = str(values["unassigned_text"] or "")
        db.execute("UPDATE job_drafts SET payload=?,status='draft',error='',updated_at=? WHERE id=?",
                   (json.dumps(payload, ensure_ascii=False), utcnow(), draft_id))
        db.commit()
    return next((item for item in get_development_drafts(db_path, job_id) if item["id"] == draft_id), None)


def _date_milliseconds(value: str) -> int:
    parsed = date.fromisoformat(value)
    return int(datetime.combine(parsed, time.min, tzinfo=timezone.utc).timestamp() * 1000)


def _record_fields(payload: dict[str, Any], places: list[str], user_ids: set[str]) -> dict[str, Any]:
    values = payload.get("fields") or {}
    if str(values.get("unassigned_text") or "").strip():
        raise ValueError("请先将无法归类的手写内容归入字段，或确认清空")
    fields: dict[str, Any] = {}
    text_mapping = {
        "name": "名称", "weather": "天气", "temperature": "温度",
        "air_circulation": "空气流通状况", "purpose": "试验目的", "conditions": "实验条件",
        "process": "实验过程", "conclusion": "实验结论", "notes": "备注",
    }
    for source, target in text_mapping.items():
        value = str(values.get(source) or "")
        if value:
            fields[target] = value
    date_value = str(values.get("date") or "").strip()
    if date_value:
        try:
            fields["日期"] = _date_milliseconds(date_value)
        except ValueError as exc:
            raise ValueError("日期需核对为 YYYY-MM-DD") from exc
    humidity = str(values.get("relative_humidity") or "").strip().replace("%", "")
    if humidity:
        try:
            number = float(humidity)
        except ValueError as exc:
            raise ValueError("相对湿度需填写数字") from exc
        if not 0 <= number <= 100:
            raise ValueError("相对湿度需在 0 到 100 之间")
        fields["相对湿度"] = int(number) if number.is_integer() else number
    location = str(values.get("location") or "").strip()
    if location:
        if location not in places:
            raise ValueError("地点必须从目标表已有选项中选择")
        fields["地点"] = location
    operator_id = str(payload.get("operator_id") or "")
    if operator_id:
        if operator_id not in user_ids:
            raise ValueError("操作员飞书账号无效，请重新选择")
        fields["操作员"] = [{"id": operator_id}]
    participant_ids = list(dict.fromkeys(str(item) for item in payload.get("participant_ids") or [] if item))
    if any(item not in user_ids for item in participant_ids):
        raise ValueError("参加人员飞书账号无效，请重新选择")
    if participant_ids:
        fields["参加人员"] = [{"id": item} for item in participant_ids]
    return fields


def submit_development_drafts(db_path: Path, job: dict[str, Any], draft_ids: list[str],
                              api: FeishuApi) -> list[dict[str, Any]]:
    all_drafts = {item["id"]: item for item in get_development_drafts(db_path, job["id"])}
    results = []
    requested_ids = list(dict.fromkeys(draft_ids))
    pending = any(draft_id in all_drafts and all_drafts[draft_id]["status"] != "submitted"
                  for draft_id in requested_ids)
    schema = api.validate_development_schema() if pending else {"places": []}
    needs_user_validation = any(
        draft_id in all_drafts and all_drafts[draft_id]["status"] != "submitted"
        and (all_drafts[draft_id]["payload"].get("operator_id")
             or all_drafts[draft_id]["payload"].get("participant_ids"))
        for draft_id in requested_ids
    )
    users = {item["open_id"] for item in api.list_users()} if needs_user_validation else set()
    for draft_id in requested_ids:
        with connect(db_path) as db:
            db.execute("BEGIN IMMEDIATE")
            draft = db.execute("SELECT * FROM job_drafts WHERE job_id=? AND id=?", (job["id"], draft_id)).fetchone()
            if draft is None:
                results.append({"draft_id": draft_id, "status": "failed", "error": "找不到该草稿"})
                continue
            if draft["status"] in {"submitted", "submitting"}:
                results.append({"draft_id": draft_id, "status": draft["status"], "record_id": draft["record_id"],
                                "record_url": draft["record_url"]})
                continue
            try:
                record_fields = _record_fields(json.loads(draft["payload"]), schema["places"], users)
            except ValueError as exc:
                status = "retry" if draft["status"] == "retry" else "failed"
                message = str(exc)[:1500]
                db.execute("UPDATE job_drafts SET status=?,error=?,updated_at=? WHERE id=?",
                           (status, message, utcnow(), draft_id))
                db.commit()
                results.append({"draft_id": draft_id, "status": status, "error": message})
                continue
            db.execute("UPDATE job_drafts SET status='submitting',error='',updated_at=? WHERE id=?",
                       (utcnow(), draft_id))
            db.commit()
        try:
            field_names = schema.get("field_names", {})
            response = api.create_record({field_names.get(name, name): value for name, value in record_fields.items()},
                                         draft["client_token"])
            record_id = response["record_id"]
            record_url = (f"{api.config.development_base_url}/base/{api.base_token}"
                          f"?table={api.table_id}&record={record_id}")
            with connect(db_path) as db:
                db.execute("UPDATE job_drafts SET status='submitted',record_id=?,record_url=?,error='',updated_at=? WHERE id=?",
                           (record_id, record_url, utcnow(), draft_id))
            results.append({"draft_id": draft_id, "status": "submitted", "record_id": record_id,
                            "record_url": record_url})
        except Exception as exc:
            message = str(exc)[:1500]
            with connect(db_path) as db:
                db.execute("UPDATE job_drafts SET status='retry',error=?,updated_at=? WHERE id=?",
                           (message, utcnow(), draft_id))
            results.append({"draft_id": draft_id, "status": "retry", "error": message})
    with connect(db_path) as db:
        db.execute("BEGIN IMMEDIATE")
        total, submitted = db.execute("""SELECT COUNT(*), COUNT(CASE WHEN status='submitted' THEN 1 END)
                                         FROM job_drafts WHERE job_id=?""", (job["id"],)).fetchone()
        db.execute("UPDATE jobs SET status=?,written_count=?,message=?,updated_at=? WHERE id=?",
                   ("completed" if total and submitted == total else ("partial" if submitted else "review"),
                    submitted, f"已提交 {submitted}/{total} 条开发记录", utcnow(), job["id"]))
        db.commit()
    return results
