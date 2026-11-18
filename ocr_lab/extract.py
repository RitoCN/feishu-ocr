from __future__ import annotations

import json
import re
from decimal import Decimal, InvalidOperation
from typing import Any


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
        raise ExtractionError(f"模型输出不是有效 JSON: {exc.msg}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("samples"), list):
        raise ExtractionError("模型输出缺少 samples 数组")
    if not data["samples"]:
        raise ExtractionError("模型未找到样品行")
    return data


def clean_text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def normalize_result(raw: str) -> tuple[str, str, str]:
    """返回比较符、数值字符串、解析提示。数值不是小于号结果的实测值。"""
    superscript = str.maketrans("⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻", "0123456789+-")
    text = raw.strip().translate(superscript).replace("，", ",").replace("．", ".").replace("×", "x")
    text = re.sub(r"\s+", "", text).replace("＜", "<").replace("≤", "<=")
    text = text.replace("＞", ">").replace("≥", ">=").replace("＝", "=")
    text = text.replace("（", "(").replace("）", ")")
    text = re.sub(r"(?:CFU\s*/\s*(?:g|ml))$", "", text, flags=re.IGNORECASE)
    text = text.replace(",", "").replace("x10(", "x10^").rstrip(")")
    text = re.sub(r"([x*]10)([+-]?\d+)$", r"\1^\2", text) if "^" not in text else text
    match = re.fullmatch(
        r"(?P<op><=|>=|<|>|=)?(?P<num>\d+(?:\.\d+)?)(?:[x*]10\^?(?P<power>[+-]?\d+)|[eE](?P<epower>[+-]?\d+))?",
        text,
    )
    if not match:
        return "", "", "结果无法解析" if raw else "结果空白"
    try:
        number = Decimal(match.group("num"))
        power = match.group("power") or match.group("epower")
        if power is not None:
            if abs(int(power)) > 12:
                return "", "", "科学计数法指数超出范围"
            number *= Decimal(10) ** int(power)
        if number < 0:
            return "", "", "结果不能为负数"
        value = format(number.normalize(), "f")
    except (InvalidOperation, ValueError, OverflowError):
        return "", "", "结果无法解析"
    return match.group("op") or "=", value, ""


def build_rows(data: dict[str, Any]) -> list[dict[str, Any]]:
    header = data.get("header") or {}
    if not isinstance(header, dict):
        header = {}
    rows = []
    seen: set[int] = set()
    expected_count = clean_text(header.get("sample_count"))
    expected_number = int(expected_count) if expected_count.isdigit() else None
    for position, item in enumerate(data["samples"], start=1):
        if not isinstance(item, dict):
            raise ExtractionError(f"第 {position} 行不是对象")
        try:
            seq = int(item.get("sequence") or position)
        except (ValueError, TypeError) as exc:
            raise ExtractionError(f"第 {position} 行序号无效") from exc
        if seq <= 0 or seq in seen:
            raise ExtractionError(f"样品序号重复或无效: {seq}")
        seen.add(seq)
        sample_name = clean_text(item.get("sample_name"))
        raw_result = clean_text(item.get("colony_count_raw"))
        operator, value, problem = normalize_result(raw_result)
        reasons = []
        if not sample_name:
            reasons.append("样品名称空白")
        if problem:
            reasons.append(problem)
        if item.get("uncertain") is True:
            reasons.append("模型标记字迹不清")
        if expected_number is not None and expected_number != len(data["samples"]):
            reasons.append(f"表头数量 {expected_number} 与识别行数 {len(data['samples'])} 不一致")
        rows.append({
            "sequence": seq,
            "sample_name": sample_name,
            "colony_count_raw": raw_result,
            "operator": operator,
            "numeric_value": value,
            "unit": "CFU/g",
            "review_status": "待复核" if reasons else "待人工确认",
            "review_reason": "；".join(reasons),
            "form_number": clean_text(header.get("form_number")),
            "sample_date": clean_text(header.get("sample_date")),
            "customer": clean_text(header.get("customer")),
            "created_by": clean_text(header.get("created_by")),
            "sample_source": clean_text(header.get("sample_source")),
        })
    if expected_number is not None and 0 < expected_number <= 200:
        missing = sorted(set(range(1, expected_number + 1)) - seen)
        for seq in missing:
            rows.append({
                "sequence": seq,
                "sample_name": "",
                "colony_count_raw": "",
                "operator": "",
                "numeric_value": "",
                "unit": "CFU/g",
                "review_status": "待复核",
                "review_reason": "模型遗漏该序号；样品名称空白；结果空白",
                "form_number": clean_text(header.get("form_number")),
                "sample_date": clean_text(header.get("sample_date")),
                "customer": clean_text(header.get("customer")),
                "created_by": clean_text(header.get("created_by")),
                "sample_source": clean_text(header.get("sample_source")),
            })
        rows.sort(key=lambda row: row["sequence"])
    return rows
