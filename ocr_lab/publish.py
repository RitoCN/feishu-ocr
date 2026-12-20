"""Write this run's accepted OCR values into the two writable Base fields."""

from __future__ import annotations

import json
import os
import time
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any

from .master import normalized_form, normalized_sequence
from .sync import SyncError, _Retryable, _cli, _source_token, _source_url

BASE_TOKEN = "XzlJb9nhNaPiPksBDVkcXKa7nSh"
TABLE_ID = "tbl8SmrWcQadcF9k"
OCR_FIELDS = ("细菌总数-ocr", "真菌总数-ocr")
KEY_FIELDS = ("单号", "样品序号")
BATCH_SIZE = 50


class PublishError(RuntimeError):
    pass


def _targets() -> tuple[str, str]:
    base_token = os.environ.get("LARK_BASE_TOKEN", BASE_TOKEN).strip()
    table_id = os.environ.get("LARK_TABLE_ID", TABLE_ID).strip()
    if not base_token or not table_id:
        raise PublishError("请配置 LARK_BASE_TOKEN 和 LARK_TABLE_ID")
    return base_token, table_id


def _log(root: Path | None, message: str) -> None:
    line = "飞书回传：" + message
    print(line, flush=True)
    if root is not None:
        try:
            directory = root / "输出数据" / "日志"
            directory.mkdir(parents=True, exist_ok=True)
            with (directory / "飞书回传.log").open("a", encoding="utf-8") as stream:
                stream.write(datetime.now().astimezone().isoformat(timespec="seconds") + " " + line + "\n")
        except OSError:
            pass


def _call(argv: list[str]) -> dict:
    for attempt in range(4):
        try:
            return _cli(argv)
        except _Retryable as exc:
            if attempt == 3:
                raise PublishError("飞书网络或限流错误，回传重试失败") from exc
            time.sleep(exc.wait)
        except SyncError as exc:
            raise PublishError(str(exc)) from exc
    raise AssertionError("unreachable")


def _matrix(data: dict, fields: tuple[str, ...]) -> list[tuple[str, dict[str, Any]]]:
    names = data.get("fields")
    ids = data.get("record_id_list")
    rows = data.get("data")
    if not isinstance(names, list) or not isinstance(ids, list) or not isinstance(rows, list):
        raise PublishError("飞书记录查询返回格式异常")
    if len(ids) != len(rows) or len(set(ids)) != len(ids) or not set(fields).issubset(names):
        raise PublishError("飞书记录查询字段或 ID 异常")
    result = []
    for record_id, row in zip(ids, rows, strict=True):
        if not isinstance(record_id, str) or not record_id or not isinstance(row, list) or len(row) != len(names):
            raise PublishError("飞书记录查询内容异常")
        result.append((record_id, {name: row[names.index(name)] for name in fields}))
    return result


def _check_fields(base_token: str, table_id: str) -> None:
    data = _call(["base", "+field-list", "--base-token", base_token,
                  "--table-id", table_id, "--as", "user"])
    fields = data.get("fields")
    if not isinstance(fields, list):
        raise PublishError("无法读取飞书字段定义")
    for name in OCR_FIELDS:
        matches = [field for field in fields if field.get("name") == name]
        if len(matches) != 1 or matches[0].get("type") != "text":
            raise PublishError(f"飞书字段“{name}”缺失、重复或不是可写文本字段")


def _find_records(form: str, base_token: str, table_id: str) -> dict[tuple[str, str], list[str]]:
    found: dict[tuple[str, str], list[str]] = defaultdict(list)
    offset = 0
    while True:
        response = _call(["base", "+record-search", "--base-token", base_token,
                          "--table-id", table_id, "--keyword", form,
                          "--search-field", KEY_FIELDS[0],
                          "--field-id", KEY_FIELDS[0], "--field-id", KEY_FIELDS[1],
                          "--limit", "200", "--offset", str(offset),
                          "--format", "json", "--as", "user"])
        rows = _matrix(response, KEY_FIELDS)
        for record_id, row in rows:
            key = (normalized_form(row[KEY_FIELDS[0]]), normalized_sequence(row[KEY_FIELDS[1]]))
            found[key].append(record_id)
        if response.get("has_more") is False:
            return found
        if response.get("has_more") is not True or not rows:
            raise PublishError("飞书记录查询未完整分页")
        offset += len(rows)


def _verify(updates: dict[str, dict[str, str]], base_token: str, table_id: str) -> None:
    ids = list(updates)
    for attempt in range(6):
        response = _call(["base", "+record-get", "--base-token", base_token,
                          "--table-id", table_id,
                          *[arg for record_id in ids for arg in ("--record-id", record_id)],
                          *[arg for field in OCR_FIELDS for arg in ("--field-id", field)],
                          "--format", "json", "--as", "user"])
        actual = dict(_matrix(response, OCR_FIELDS))
        if all(record_id in actual and all(actual[record_id][field] == value
                                           for field, value in values.items())
               for record_id, values in updates.items()):
            return
        if attempt < 5:
            time.sleep(2)
    raise PublishError("飞书回传后读回校验失败；请检查页面后重试")


def publish_results(audit: list[dict[str, Any]], root: Path | None = None) -> int:
    """Upload only green/yellow OCR values; red rows never reach the write call."""
    started = time.monotonic()
    try:
        return _publish_results(audit, root, started)
    except (PublishError, SyncError, OSError, ValueError) as exc:
        _log(root, f"失败；耗时 {time.monotonic() - started:.1f} 秒；错误 {exc}")
        raise


def _publish_results(audit: list[dict[str, Any]], root: Path | None, started: float) -> int:
    accepted = [row for row in audit if row.get("_severity") in {"normal", "review"}
                and row.get("_upload_fields")]
    if not accepted:
        _log(root, "本轮没有可上传的绿色或黄色结果")
        return 0
    base_token, table_id = _targets()
    if _source_token(_source_url()) != base_token:
        raise PublishError("同步源与飞书回传目标不是同一多维表格")
    _log(root, f"开始定位 {len(accepted)} 条绿色或黄色结果")
    _check_fields(base_token, table_id)
    by_form: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in accepted:
        if row.get("_master_row") is None or not all(row.get(name) for name in ("单号(总表)", "样品序号(总表)")):
            raise PublishError("可上传结果缺少唯一匹配键")
        if not set(row["_upload_fields"]).issubset(OCR_FIELDS):
            raise PublishError("可上传结果包含未知字段")
        by_form[str(row["单号(总表)"])].append(row)
    updates: dict[str, dict[str, str]] = {}
    for form, rows in by_form.items():
        candidates = _find_records(form, base_token, table_id)
        for row in rows:
            key = (normalized_form(row["单号(总表)"]), normalized_sequence(row["样品序号(总表)"]))
            ids = candidates.get(key, [])
            if len(ids) != 1:
                raise PublishError(f"飞书记录匹配到 {len(ids)} 行：{form} / {row['样品序号(总表)']}；未回传")
            if ids[0] in updates:
                raise PublishError("本轮多个 OCR 结果对应同一飞书记录；未回传")
            updates[ids[0]] = {name: str(value) for name, value in row["_upload_fields"].items()}
    entries = list(updates.items())
    for start in range(0, len(entries), BATCH_SIZE):
        batch = dict(entries[start:start + BATCH_SIZE])
        response = _call(["base", "+record-batch-update", "--base-token", base_token,
                          "--table-id", table_id,
                          "--json", json.dumps({"update_records": batch}, ensure_ascii=False),
                          "--as", "user"])
        if response.get("ignored_fields"):
            raise PublishError("飞书忽略了 OCR 结果字段，回传未完成")
        _verify(batch, base_token, table_id)
        _log(root, f"已校验 {min(start + BATCH_SIZE, len(entries))}/{len(entries)} 条")
    _log(root, f"已更新 {len(entries)} 条；耗时 {time.monotonic() - started:.1f} 秒")
    return len(entries)
