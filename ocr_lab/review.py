"""Second OCR pass over enlarged sequence and result columns."""

from __future__ import annotations

import io
import re

from PIL import Image, ImageEnhance

from .model import recognize_bytes
from .records import clean_text, normalize_result, parse_model_json


def is_blank_scan(image: bytes) -> bool:
    with Image.open(io.BytesIO(image)) as source:
        gray = source.convert("L")
        gray.thumbnail((480, 480))
        histogram = gray.histogram()
        return sum(histogram[:220]) / (gray.width * gray.height) < 0.001


def needs_review(row: dict) -> bool:
    for kind in ("bacterial", "fungal"):
        raw = row[f"{kind}_raw"]
        if row[f"{kind}_issue"] or re.search(r"(?:[×x*]\s*10|[eE][+-]?\d+|\.)", raw):
            return True
        if re.fullmatch(r"\d{2,}", raw):
            return True
    return False


def result_strip(image: bytes) -> bytes:
    """Keep sequence numbers and both handwritten result columns aligned by row."""
    with Image.open(io.BytesIO(image)) as source:
        rgb = source.convert("RGB")
    width, height = rgb.size
    left = rgb.crop((0, 0, int(width * 0.18), height))
    right = rgb.crop((int(width * 0.64), 0, width, height))
    combined = Image.new("RGB", (left.width + right.width, height), "white")
    combined.paste(left, (0, 0))
    combined.paste(right, (left.width, 0))
    combined = combined.resize((combined.width * 2, combined.height * 2), Image.Resampling.LANCZOS)
    combined = ImageEnhance.Contrast(combined).enhance(1.35)
    output = io.BytesIO()
    combined.save(output, format="JPEG", quality=88)
    return output.getvalue()


def review_page(image: bytes, rows: list[dict]) -> None:
    """Update suspect cells only; record model disagreements for human review."""
    targets = {row["sequence"]: row for row in rows if needs_review(row)}
    if not targets:
        return
    prompt = (
        "这是同一张扫描页的放大局部图：左侧为样品序号，右侧为细菌和真菌手写结果，"
        "各行纵向对齐。只复核序号 " + ", ".join(map(str, sorted(targets))) + "。"
        "逐项辨认小数点、乘号、10 的上标；例如 3.5×10³ 不能写成 35×10³。"
        "不要推测看不清的笔迹。只输出 JSON："
        '{"samples":[{"sequence":1,"bacterial_count_raw":"",'
        '"bacterial_uncertain":false,"fungal_count_raw":"",'
        '"fungal_uncertain":false}]}。每个序号最多一行，不要补造。'
    )
    try:
        response = parse_model_json(recognize_bytes(result_strip(image), "image/jpeg", prompt))
        seen = set()
        for item in response["samples"]:
            if not isinstance(item, dict):
                continue
            sequence = clean_text(item.get("sequence"))
            if not sequence.isdecimal() or int(sequence) not in targets or int(sequence) in seen:
                continue
            seen.add(int(sequence))
            row = targets[int(sequence)]
            for kind in ("bacterial", "fungal"):
                label = "细菌" if kind == "bacterial" else "真菌"
                original = row[f"{kind}_page_raw"]
                raw = clean_text(item.get(f"{kind}_count_raw"))
                row[f"{kind}_review_raw"] = raw
                value, issue = normalize_result(raw)
                if item.get(f"{kind}_uncertain") is not False:
                    issue = "局部复查字迹不清"
                if issue:
                    row["review_issue"] = (row.get("review_issue", "") + f"；{label}局部复查不确定，需人工确认").strip("；")
                    continue
                original_value, original_issue = normalize_result(original)
                if original_issue or value != original_value:
                    row["review_issue"] = (row.get("review_issue", "") +
                                           f"；{label}整页“{original}”与局部“{raw}”不同，采用局部结果，需人工确认").strip("；")
                row[f"{kind}_raw"] = raw
                row[f"{kind}_value"] = value
                row[f"{kind}_issue"] = ""
        for sequence, row in targets.items():
            if sequence not in seen:
                row["review_issue"] = (row.get("review_issue", "") + "；局部复查未返回该序号，需人工确认").strip("；")
    except (OSError, ValueError, KeyError, RuntimeError) as exc:
        for row in targets.values():
            row["review_issue"] = (row.get("review_issue", "") + f"；局部复查失败：{exc}，需人工确认").strip("；")
