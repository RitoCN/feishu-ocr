from __future__ import annotations

from collections import Counter, defaultdict
from typing import Any

from ..master import _same_result, normalized_form, normalized_name, normalized_sequence


def match_results(source_rows: list[dict[str, Any]], base_records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Build the existing operator audit semantics against live Bitable records."""
    index: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for record in base_records:
        fields = record.get("fields") or {}
        key = (normalized_form(fields.get("单号")), normalized_sequence(fields.get("样品序号")))
        if all(key):
            index[key].append(record)

    source_counts: Counter[tuple[str, str]] = Counter()
    counted: set[tuple[tuple[str, str], str]] = set()
    for position, source in enumerate(source_rows):
        if source.get("skip_write"):
            continue
        key = (normalized_form(source.get("form_number")), normalized_sequence(source.get("sequence")))
        identity = str(source.get("_source_identity") or f"row:{position}")
        marker = (key, identity)
        if marker not in counted:
            source_counts[key] += 1
            counted.add(marker)

    audit: list[dict[str, Any]] = []
    for source in source_rows:
        key = (normalized_form(source.get("form_number")), normalized_sequence(source.get("sequence")))
        candidates = index.get(key, []) if all(key) else []
        record = candidates[0] if len(candidates) == 1 else None
        current = record.get("fields") or {} if record else {}
        entry: dict[str, Any] = {
            "来源图片": source.get("source_name", ""),
            "单号(OCR)": source.get("form_number", ""),
            "样品序号(OCR)": source.get("sequence", ""),
            "样品名称(OCR)": source.get("sample_name", ""),
            "样品名称(总表)": current.get("样品名称", "") or "",
            "单号(总表)": current.get("单号", "") or "",
            "样品序号(总表)": current.get("样品序号", "") or "",
            "原细菌总数": current.get("细菌总数", "") if record else "",
            "原真菌总数": current.get("真菌总数", "") if record else "",
            "新细菌总数": source.get("bacterial_value", ""),
            "新真菌总数": source.get("fungal_value", ""),
            "细菌整页原文": source.get("bacterial_page_raw", ""),
            "细菌局部复查原文": source.get("bacterial_review_raw", ""),
            "真菌整页原文": source.get("fungal_page_raw", ""),
            "真菌局部复查原文": source.get("fungal_review_raw", ""),
            "复查结论": source.get("review_issue", ""),
            "_record_id": str(record.get("record_id") or record.get("id") or "") if record else "",
            "_severity": "exception",
            "_upload_fields": {},
            "_exception": True,
        }
        if record is None:
            entry["处理状态"] = source.get("match_issue") or (
                "无匹配" if not candidates else f"匹配到 {len(candidates)} 行，未写入")
            audit.append(entry)
            continue
        if source.get("skip_write"):
            reason = str(source.get("match_issue") or "该结果标记为异常")
            entry.update({"处理状态": reason if "未写入" in reason else reason + "，未写入"})
            audit.append(entry)
            continue
        if source_counts[key] > 1:
            entry["处理状态"] = "多个 OCR 结果对应同一行，未写入"
            audit.append(entry)
            continue

        reasons: list[str] = []
        if normalized_name(current.get("样品名称")) != normalized_name(source.get("sample_name")):
            reasons.append("名称不一致，以总表为准")
        if source.get("name_uncertain"):
            reasons.append("OCR 样品名称不清")
        if source.get("match_issue"):
            reasons.append(str(source["match_issue"]))
        if source.get("review_issue"):
            reasons.append(str(source["review_issue"]))

        uploads: dict[str, str] = {}
        for kind, label, original in (
            ("bacterial", "细菌", current.get("细菌总数")),
            ("fungal", "真菌", current.get("真菌总数")),
        ):
            value = str(source.get(f"{kind}_value") or "")
            issue = str(source.get(f"{kind}_issue") or "")
            if issue:
                reasons.append(f"{label}{issue}，保留原值")
            elif value:
                if _same_result(original, value):
                    reasons.append(f"{label}结果一致")
                else:
                    reasons.append(f"{label}已更新(原值:{original if original is not None else '空'}→{value})")
                uploads[f"{label}总数-ocr"] = value

        is_exception = bool(
            source.get("name_uncertain") or source.get("match_issue") or source.get("review_issue")
            or source.get("bacterial_issue") or source.get("fungal_issue")
            or normalized_name(current.get("样品名称")) != normalized_name(source.get("sample_name"))
        )
        entry.update({
            "处理状态": "；".join(reasons) or "识别完成",
            "_severity": "review" if is_exception else "normal",
            "_exception": is_exception,
            "_upload_fields": uploads,
        })
        audit.append(entry)
    return audit
