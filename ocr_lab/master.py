"""Match OCR rows against the lab master workbook and update three existing fields."""

from __future__ import annotations

import csv
import os
import re
import tempfile
import unicodedata
from decimal import Decimal, InvalidOperation
from collections import defaultdict
from collections import Counter
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape
from zipfile import ZipFile

from openpyxl import load_workbook

SHEET_NAME = "√ 菌落总数"
MASTER_NAME = "迪美实验室 管理系统-2026_√ 菌落总数.xlsx"
REQUIRED = ("单号", "样品序号", "样品名称", "细菌总数", "真菌总数", "复核状态")
RESULT_COLUMNS = ("细菌总数", "真菌总数", "复核状态")
AUDIT_HEADERS = ("来源图片", "单号(OCR)", "样品序号(OCR)", "样品名称(OCR)", "总表行号",
                 "样品名称(总表)", "原细菌总数", "新细菌总数", "原真菌总数", "新真菌总数", "处理状态")
AUDIT_HEADERS += ("细菌整页原文", "细菌局部复查原文", "真菌整页原文", "真菌局部复查原文", "复查结论")
SHEET_XML = "xl/worksheets/sheet1.xml"
CELL_RE = re.compile(r'<c\b[^>]*\br="(?P<coord>[A-Z]+[1-9]\d*)"[^>]*(?:/>|>.*?</c>)', re.DOTALL)
ROW_RE = re.compile(r'(?P<open><row\b[^>]*\br="(?P<row>[1-9]\d*)"[^>]*>)(?P<body>.*?)(?P<close></row>)', re.DOTALL)


def normalized_form(value: object) -> str:
    text = unicodedata.normalize("NFKC", str(value or "")).strip().upper()
    text = re.sub(r"[\s‐‑‒–—－]+", "-", text).strip("-")
    match = re.fullmatch(r"(?:(20\d{2})-)?DM-0*(\d+)", text)
    if match:
        return f"{match.group(1) or ''}-DM:{int(match.group(2))}"
    return text


def normalized_sequence(value: object) -> str:
    if value is None or str(value).strip() == "":
        return ""
    text = unicodedata.normalize("NFKC", str(value)).strip()
    if re.fullmatch(r"\d+(?:\.0+)?", text):
        return str(int(float(text)))
    return text


def normalized_name(value: object) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", str(value or ""))).casefold()


def _result_value(value: str) -> str | int | float:
    """Keep comparison results as text and ordinary results numeric in Excel."""
    if re.fullmatch(r"\d+(?:\.\d+)?", value):
        decimal = Decimal(value)
        return int(decimal) if decimal == int(decimal) else float(decimal)
    return value


def _same_result(original: object, result: str) -> bool:
    if original is None:
        return False
    if re.fullmatch(r"\d+(?:\.\d+)?", result):
        try:
            return Decimal(str(original)) == Decimal(result)
        except (InvalidOperation, ValueError):
            return False
    return original == result


def _column_number(coord: str) -> int:
    column = 0
    for char in re.match(r"[A-Z]+", coord).group():
        column = column * 26 + ord(char) - 64
    return column


def _cell_xml(coord: str, value: object, previous: str = "") -> str:
    if isinstance(value, str) and any(ord(char) < 32 and char not in "\t\n\r" for char in value):
        raise ValueError(f"单元格含无效控制字符：{coord}")
    start = re.match(r"<c\b[^>]*", previous).group().rstrip("/") if previous else f'<c r="{coord}"'
    start = re.sub(r'\s+t="[^"]*"', "", start)
    if value is None:
        return f"{start}/>"
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return f"{start}><v>{value}</v></c>"
    return f'{start} t="inlineStr"><is><t>{escape(str(value))}</t></is></c>'


def _patch_sheet_xml(original: bytes, changes: dict[int, dict[int, object]]) -> bytes:
    text = original.decode("utf-8")
    changed_rows: set[int] = set()

    def patch_row(row_match: re.Match[str]) -> str:
        rowno = int(row_match.group("row"))
        if rowno not in changes:
            return row_match.group(0)
        changed_rows.add(rowno)
        body = row_match.group("body")
        updates = sorted(changes[rowno].items())
        position = cursor = 0
        result: list[str] = []
        for cell_match in CELL_RE.finditer(body):
            column = _column_number(cell_match.group("coord"))
            result.append(body[cursor:cell_match.start()])
            while position < len(updates) and updates[position][0] < column:
                col, value = updates[position]
                result.append(_cell_xml(f"{_column_letter(col)}{rowno}", value))
                position += 1
            if position < len(updates) and updates[position][0] == column:
                result.append(_cell_xml(cell_match.group("coord"), updates[position][1], cell_match.group(0)))
                position += 1
            else:
                result.append(cell_match.group(0))
            cursor = cell_match.end()
        while position < len(updates):
            col, value = updates[position]
            result.append(_cell_xml(f"{_column_letter(col)}{rowno}", value))
            position += 1
        result.append(body[cursor:])
        return row_match.group("open") + "".join(result) + row_match.group("close")

    patched = ROW_RE.sub(patch_row, text)
    if changed_rows != set(changes):
        raise ValueError(f"无法定位总表行：{sorted(set(changes) - changed_rows)}")
    return patched.encode("utf-8")


def _column_letter(column: int) -> str:
    result = ""
    while column:
        column, digit = divmod(column - 1, 26)
        result = chr(65 + digit) + result
    return result


def _write_master(master_path: Path, changes: dict[int, dict[int, object]]) -> None:
    """Patch only the target cells inside the original workbook package."""
    fd, temp_name = tempfile.mkstemp(prefix=".ocr_master_", suffix=".xlsx", dir=master_path.parent)
    os.close(fd)
    try:
        with ZipFile(master_path) as source, ZipFile(temp_name, "w") as target:
            if SHEET_XML not in source.namelist():
                raise ValueError("找不到总表工作表 XML")
            for info in source.infolist():
                payload = source.read(info.filename)
                if info.filename == SHEET_XML:
                    payload = _patch_sheet_xml(payload, changes)
                target.writestr(info, payload)
        with ZipFile(master_path) as before, ZipFile(temp_name) as after:
            if before.namelist() != after.namelist():
                raise ValueError("XLSX 文件结构发生变化，未覆盖总表")
            for name in before.namelist():
                if name != SHEET_XML and before.read(name) != after.read(name):
                    raise ValueError(f"非目标工作表内容发生变化：{name}")
        check = load_workbook(temp_name, read_only=True)
        try:
            sheet = check[SHEET_NAME]
            first_row, last_row = min(changes), max(changes)
            last_column = max(column for columns in changes.values() for column in columns)
            checked_rows: set[int] = set()
            for rowno, cells in enumerate(sheet.iter_rows(min_row=first_row, max_row=last_row,
                                                          max_col=last_column, values_only=True), first_row):
                if rowno not in changes:
                    continue
                checked_rows.add(rowno)
                for column, value in changes[rowno].items():
                    if cells[column - 1] != value:
                        raise ValueError(f"写入单元格核对失败：{_column_letter(column)}{rowno}")
            if checked_rows != set(changes):
                raise ValueError("写入后总表行数与预期不符")
        finally:
            check.close()
        os.replace(temp_name, master_path)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)


def clear_result_columns(master_path: Path) -> dict[str, int]:
    """Clear OCR-owned values while preserving sample rows and workbook structure."""
    workbook = load_workbook(master_path, read_only=True)
    try:
        if workbook.sheetnames != [SHEET_NAME]:
            raise ValueError(f"总表工作表应为唯一工作表：{SHEET_NAME}")
        sheet = workbook[SHEET_NAME]
        headers = [cell.value for cell in sheet[1]]
        if len(headers) != 37 or len(set(headers)) != 37 or not set(REQUIRED).issubset(headers):
            raise ValueError("总表的 37 个字段与预期不符，停止清空")
        columns = {name: headers.index(name) + 1 for name in RESULT_COLUMNS}
        changes: dict[int, dict[int, object]] = defaultdict(dict)
        counts = {name: 0 for name in RESULT_COLUMNS}
        for rowno, row in enumerate(sheet.iter_rows(min_row=2, max_col=len(headers), values_only=True), 2):
            for name, column in columns.items():
                if row[column - 1] is not None:
                    changes[rowno][column] = None
                    counts[name] += 1
    finally:
        workbook.close()
    if changes:
        _write_master(master_path, changes)
    return counts


def _safe_csv(value: object) -> object:
    if isinstance(value, str) and value[:1] in ("=", "+", "-", "@"):
        return "'" + value
    return value


def write_audit(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=".ocr_audit_", suffix=".csv", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8-sig", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=AUDIT_HEADERS)
            writer.writeheader()
            writer.writerows([{key: _safe_csv(row.get(key, "")) for key in AUDIT_HEADERS} for row in rows])
        os.replace(temp_name, path)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)


def apply_results(master_path: Path, source_rows: list[dict[str, Any]],
                  audit_path: Path | None = None, exception_path: Path | None = None) -> list[dict[str, Any]]:
    """Update only three master columns, returning a per-source audit."""
    workbook = load_workbook(master_path)
    if SHEET_NAME not in workbook.sheetnames or len(workbook.sheetnames) != 1:
        workbook.close()
        raise ValueError(f"总表工作表应为唯一工作表：{SHEET_NAME}")
    sheet = workbook[SHEET_NAME]
    headers = [cell.value for cell in sheet[1]]
    if len(headers) != 37 or len(set(headers)) != 37 or not set(REQUIRED).issubset(headers):
        workbook.close()
        raise ValueError("总表的 37 个字段与预期不符，停止写入")
    cols = {name: headers.index(name) + 1 for name in REQUIRED}
    index: dict[tuple[str, str], list[int]] = defaultdict(list)
    for rowno in range(2, sheet.max_row + 1):
        key = (normalized_form(sheet.cell(rowno, cols["单号"]).value),
               normalized_sequence(sheet.cell(rowno, cols["样品序号"]).value))
        if all(key):
            index[key].append(rowno)
    audit: list[dict[str, Any]] = []
    source_keys = Counter(
        (normalized_form(row["form_number"]), normalized_sequence(row["sequence"]))
        for row in source_rows if not row.get("skip_write")
    )
    changes: dict[int, dict[int, object]] = defaultdict(dict)
    for source in source_rows:
        key = (normalized_form(source["form_number"]), normalized_sequence(source["sequence"]))
        candidates = index.get(key, []) if all(key) else []
        rowno = candidates[0] if len(candidates) == 1 else None
        entry: dict[str, Any] = {"来源图片": source["source_name"], "单号(OCR)": source["form_number"],
             "样品序号(OCR)": source["sequence"], "样品名称(OCR)": source["sample_name"],
             "总表行号": rowno or "", "样品名称(总表)": "", "原细菌总数": "",
             "新细菌总数": "", "原真菌总数": "", "新真菌总数": "",
             "细菌整页原文": source.get("bacterial_page_raw", ""),
             "细菌局部复查原文": source.get("bacterial_review_raw", ""),
             "真菌整页原文": source.get("fungal_page_raw", ""),
             "真菌局部复查原文": source.get("fungal_review_raw", ""),
             "复查结论": source.get("review_issue", "")}
        if rowno is None:
            entry["处理状态"] = source.get("match_issue") or ("无匹配" if not candidates else f"匹配到 {len(candidates)} 行，未写入")
            entry["_exception"] = True
            audit.append(entry)
            continue
        current_name = sheet.cell(rowno, cols["样品名称"]).value
        bacteria = sheet.cell(rowno, cols["细菌总数"])
        fungi = sheet.cell(rowno, cols["真菌总数"])
        entry.update({"样品名称(总表)": current_name or "", "原细菌总数": bacteria.value,
                      "原真菌总数": fungi.value})
        if source.get("skip_write"):
            entry.update({"新细菌总数": bacteria.value, "新真菌总数": fungi.value,
                          "处理状态": source["match_issue"] if "未写入" in source["match_issue"] else source["match_issue"] + "，未写入",
                          "_exception": True})
            audit.append(entry)
            continue
        if source_keys[key] > 1:
            entry["处理状态"] = "多个 OCR 结果对应同一行，未写入"
            entry["_exception"] = True
            entry["新细菌总数"] = bacteria.value
            entry["新真菌总数"] = fungi.value
            audit.append(entry)
            continue
        reasons: list[str] = []
        if normalized_name(current_name) != normalized_name(source["sample_name"]):
            reasons.append("名称不一致，以总表为准")
        if source["name_uncertain"]:
            reasons.append("OCR 样品名称不清")
        if source["match_issue"]:
            reasons.append(source["match_issue"])
        if source.get("review_issue"):
            reasons.append(source["review_issue"])
        for kind, label, cell in (("bacterial", "细菌", bacteria), ("fungal", "真菌", fungi)):
            value = source[f"{kind}_value"]
            issue = source[f"{kind}_issue"]
            if issue:
                reasons.append(f"{label}{issue}，保留原值")
            elif _same_result(cell.value, value):
                reasons.append(f"{label}结果一致")
            else:
                reasons.append(f"{label}已更新(原值:{cell.value if cell.value is not None else '空'}→{value})")
                changes[rowno][cell.column] = _result_value(value)
        status = "；".join(reasons)
        status_cell = sheet.cell(rowno, cols["复核状态"])
        if status_cell.value != status:
            changes[rowno][status_cell.column] = status
        entry.update({"新细菌总数": changes.get(rowno, {}).get(bacteria.column, bacteria.value),
                      "新真菌总数": changes.get(rowno, {}).get(fungi.column, fungi.value),
                      "处理状态": status,
                      "_exception": bool(source["name_uncertain"] or source["match_issue"] or source.get("review_issue")
                                         or source["bacterial_issue"] or source["fungal_issue"]
                                         or normalized_name(current_name) != normalized_name(source["sample_name"]))})
        audit.append(entry)
    workbook.close()
    if audit_path is not None:
        write_audit(audit_path, audit)
    if exception_path is not None:
        write_audit(exception_path, [item for item in audit if item["_exception"]])
    if changes:
        _write_master(master_path, changes)
    return audit
