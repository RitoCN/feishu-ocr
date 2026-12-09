"""Parse separate bacterial and fungal results returned by the OCR model."""

from __future__ import annotations

import json
import re
from decimal import Decimal, InvalidOperation
from typing import Any


SUPERSCRIPT_TO_ASCII = str.maketrans("⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻", "0123456789+-")
ASCII_TO_SUPERSCRIPT = str.maketrans("0123456789+-", "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻")


class ExtractionError(ValueError):
    pass


def parse_model_json(content: str) -> dict[str, Any]:
    text = content.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s*```$", "", text)
    if not text.startswith("{"):
        start, end = text.find("{"), text.rfind("}")
        if start >= 0 and end > start:
            text = text[start:end + 1]
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ExtractionError(f"模型输出不是有效 JSON：{exc.msg}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("samples"), list):
        raise ExtractionError("模型输出缺少 samples 数组")
    return data


def clean_text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def normalize_result(raw: str) -> tuple[str, str]:
    """Return safe display text and a reason if the result cannot be used."""
    if not raw.strip():
        return "", "结果空白"
    text = raw.strip().replace("，", "").replace(",", "")
    text = text.replace("．", ".").replace("＜", "<").replace("≤", "<=")
    text = text.replace("＞", ">").replace("≥", ">=").replace("＝", "=")
    text = text.replace("×", "x").replace("＊", "x").replace("（", "(").replace("）", ")")
    text = re.sub(r"\s+", "", text)
    text = re.sub(r"CFU/(?:g|ml)$", "", text, flags=re.IGNORECASE)
    text = text.replace("X", "x")
    text = re.sub(r"([x*]10)([⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻]+)$",
                  lambda m: m.group(1) + "^" + m.group(2).translate(SUPERSCRIPT_TO_ASCII), text)
    text = re.sub(r"([x*]10)\(([+-]?\d+)\)$", r"\1^\2", text)
    match = re.fullmatch(
        r"(?P<op><=|>=|<|>|=)?(?P<num>\d+(?:\.\d+)?)(?:[x*]10\^(?P<power>[+-]?\d+)|[eE](?P<epower>[+-]?\d+))?",
        text,
    )
    if not match:
        return "", "结果无法解析"
    power = match.group("power") or match.group("epower")
    try:
        if power is not None and abs(int(power)) > 12:
            return "", "科学计数法指数超出范围"
        number = Decimal(match.group("num"))
        if power is not None:
            number *= Decimal(10) ** int(power)
    except (InvalidOperation, ValueError, OverflowError):
        return "", "结果无法解析"
    operator = match.group("op") or ""
    if operator == "=":
        operator = ""
    if len(number.normalize().as_tuple().digits) > 15 or number > Decimal("1e15"):
        return "", "数字超出 Excel 精度范围"
    if power is not None:
        exponent = str(int(power)).translate(ASCII_TO_SUPERSCRIPT)
        return f"{operator}{match.group('num')}×10{exponent}", ""
    return f"{operator}{format(number.normalize(), 'f')}", ""


def build_rows(data: dict[str, Any]) -> list[dict[str, Any]]:
    header = data.get("header")
    if not isinstance(header, dict):
        header = {}
    source_rows = data["samples"]
    rows: list[dict[str, Any]] = []
    seen: set[int] = set()
    for position, item in enumerate(source_rows, 1):
        if not isinstance(item, dict):
            raise ExtractionError(f"第 {position} 行不是对象")
        if not {"bacterial_count_raw", "fungal_count_raw"}.issubset(item):
            raise ExtractionError(f"第 {position} 行缺少细菌或真菌结果字段")
        sequence_text = clean_text(item.get("sequence"))
        if not sequence_text.isdecimal():
            raise ExtractionError(f"第 {position} 行序号无效")
        sequence = int(sequence_text)
        if sequence <= 0 or sequence in seen:
            raise ExtractionError(f"样品序号重复或无效：{sequence}")
        seen.add(sequence)
        row: dict[str, Any] = {
            "form_number": clean_text(header.get("form_number")),
            "sequence": sequence,
            "sample_name": clean_text(item.get("sample_name")),
            "name_uncertain": item.get("name_uncertain") is not False,
            "match_issue": "",
            "skip_write": False,
        }
        for kind in ("bacterial", "fungal"):
            raw = clean_text(item.get(f"{kind}_count_raw"))
            value, issue = normalize_result(raw)
            if item.get(f"{kind}_uncertain") is not False:
                issue = "模型标记字迹不清"
            row[f"{kind}_raw"] = raw
            row[f"{kind}_page_raw"] = raw
            row[f"{kind}_review_raw"] = ""
            row[f"{kind}_value"] = value if not issue else ""
            row[f"{kind}_issue"] = issue
        rows.append(row)
    return rows


def missing_rows(form_number: str, expected_count: int, seen: set[int], source_name: str) -> list[dict[str, Any]]:
    """Report missing samples only after all pages of one form were processed."""
    return [{
        "form_number": form_number, "sequence": sequence, "sample_name": "",
        "name_uncertain": True, "match_issue": "整张单据遗漏该序号", "skip_write": True,
        "source_name": source_name, "review_issue": "",
        **{f"{kind}_{field}": "" for kind in ("bacterial", "fungal")
           for field in ("raw", "page_raw", "review_raw", "value", "issue")},
    } for sequence in sorted(set(range(1, expected_count + 1)) - seen)]
