from __future__ import annotations

import csv
import os
import sqlite3
import tempfile
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter


COLUMNS = [
    ("image_hash", "图片哈希"), ("source_name", "来源图片"), ("sequence", "序号"),
    ("form_number", "表单编号"), ("sample_date", "送样日期"), ("customer", "客户"),
    ("created_by", "创建人"), ("sample_source", "样品来源"),
    ("sample_name", "样品名称"), ("colony_count_raw", "菌落总数原文"),
    ("operator", "比较符"), ("numeric_value", "数值或界限"), ("unit", "单位"),
    ("review_status", "复核状态"), ("review_reason", "复核原因"),
    ("corrected_at", "修正时间"), ("archive_path", "归档图片"),
]
FAILURE_COLUMNS = [("source_name", "来源图片"), ("image_hash", "图片哈希"),
                   ("error", "错误"), ("failed_at", "失败时间")]


def _atomic_csv(path: Path, headers: list[str], rows: list[list[object]]) -> None:
    fd, name = tempfile.mkstemp(prefix=".ocr_", suffix=".csv", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8-sig", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(headers)
            writer.writerows([["'" + value if isinstance(value, str) and value[:1] in ("=", "+", "-", "@") else value
                              for value in row] for row in rows])
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def _sheet(wb: Workbook, title: str, headers: list[str], data: list[list[object]]) -> None:
    ws = wb.create_sheet(title)
    ws.append(headers)
    for row in data:
        # 所有模型文本作为字符串保存，避免公式注入和长编号丢精度。
        ws.append(["'" + value if isinstance(value, str) and value[:1] in ("=", "+", "-", "@") else value
                   for value in row])
    for cell in ws[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="1F4E78")
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = ws.dimensions
    for index, header in enumerate(headers, start=1):
        ws.column_dimensions[get_column_letter(index)].width = min(max(len(header) * 2 + 4, 13), 40)


def export_all(db: sqlite3.Connection, output_dir: Path) -> tuple[int, int]:
    output_dir.mkdir(parents=True, exist_ok=True)
    records = [dict(row) for row in db.execute("""
        SELECT s.*, i.source_name, i.archive_path FROM samples s
        JOIN images i ON i.image_hash=s.image_hash
        ORDER BY i.processed_at, i.source_name, s.sequence, s.image_hash
    """)]
    rows = [[record[key] for key, _ in COLUMNS] for record in records]
    review = [[record[key] for key, _ in COLUMNS] for record in records if record["review_status"] == "待复核"]
    failures = [dict(row) for row in db.execute(
        "SELECT source_name,image_hash,error,failed_at FROM failures WHERE resolved_at='' ORDER BY id DESC")]
    failure_rows = [[record[key] for key, _ in FAILURE_COLUMNS] for record in failures]
    _atomic_csv(output_dir / "实验结果总表.csv", [label for _, label in COLUMNS], rows)
    _atomic_csv(output_dir / "待复核.csv", [label for _, label in COLUMNS], review)
    _atomic_csv(output_dir / "处理失败.csv", [label for _, label in FAILURE_COLUMNS], failure_rows)
    wb = Workbook()
    wb.remove(wb.active)
    _sheet(wb, "实验结果", [label for _, label in COLUMNS], rows)
    _sheet(wb, "待复核", [label for _, label in COLUMNS], review)
    _sheet(wb, "处理失败", [label for _, label in FAILURE_COLUMNS], failure_rows)
    fd, name = tempfile.mkstemp(prefix=".ocr_", suffix=".xlsx", dir=output_dir)
    os.close(fd)
    try:
        wb.save(name)
        os.replace(name, output_dir / "实验结果总表.xlsx")
    finally:
        if os.path.exists(name):
            os.unlink(name)
    return len(records), len(review)
