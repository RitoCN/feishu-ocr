"""Offline contract tests for the new dual-result workflow."""

import csv
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

from openpyxl import Workbook, load_workbook
from openpyxl.worksheet.datavalidation import DataValidation

from ocr_lab.cli import process
from ocr_lab.master import MASTER_NAME, SHEET_NAME, apply_results, write_audit
from ocr_lab.records import ExtractionError, build_rows, missing_rows, normalize_result
from ocr_lab.review import is_blank_scan, needs_review, review_page
from ocr_lab.store import connect


HEADERS = ["单号", "样品序号", "样品名称", "细菌总数", "真菌总数", "复核状态"] + [f"保留字段{i}" for i in range(31)]


def make_master(root, duplicate=False):
    out = root / "输出数据"
    out.mkdir(exist_ok=True)
    path = out / MASTER_NAME
    book = Workbook()
    sheet = book.active
    sheet.title = SHEET_NAME
    sheet.append(HEADERS)
    sheet.append(["2026-DM-0001", "1", "总表样品", 9, "<10", None, "=1+1"])
    sheet.append(["2026-DM-0001", "2", "第二样品", 5, 6, None, "=2+2"])
    if duplicate:
        sheet.append(["2026-DM-0001", "1", "重复样品", 7, 8])
    rule = DataValidation(type="list", formula1='"是,否"')
    sheet.add_data_validation(rule)
    rule.add("F2:F10")
    book.save(path)
    book.close()
    return path


def sample(sequence=1, name="总表样品", bacteria="20", fungi="30", **changes):
    value = {"sequence": sequence, "sample_name": name, "name_uncertain": False,
             "bacterial_count_raw": bacteria, "bacterial_uncertain": False,
             "fungal_count_raw": fungi, "fungal_uncertain": False}
    value.update(changes)
    return value


def rows(*items, form="2026-DM-0001", count=None, source="photo.jpg"):
    result = build_rows({"header": {"form_number": form, "sample_count": str(count or len(items))},
                         "samples": list(items)})
    for item in result:
        item["source_name"] = source
    return result


class NewPipelineTests(unittest.TestCase):
    def test_dual_parse_and_single_uncertain_item(self):
        row = rows(sample(bacteria="1.2×10²", fungi="模糊", fungal_uncertain=True))[0]
        self.assertEqual(row["bacterial_value"], "1.2×10²")
        self.assertEqual(row["fungal_value"], "")
        self.assertIn("字迹不清", row["fungal_issue"])
        self.assertEqual(normalize_result("＜10"), ("<10", ""))
        self.assertEqual(normalize_result("1.2e3"), ("1.2×10³", ""))
        self.assertTrue(normalize_result("not a result")[1])
        uncertain = rows({"sequence": 1, "sample_name": "总表样品",
                          "bacterial_count_raw": "12", "fungal_count_raw": "20"})[0]
        self.assertEqual(uncertain["bacterial_value"], "")
        with self.assertRaises(ExtractionError):
            rows({"sequence": 1, "colony_count_raw": "20"})

    def test_review_prefers_enlarged_decimal_and_audits_disagreement(self):
        original = rows(sample(bacteria="35×10^3", fungi="<10"))[0]
        original["review_issue"] = ""
        response = json.dumps({"samples": [{"sequence": 1, "bacterial_count_raw": "3.5×10^3",
                                           "bacterial_uncertain": False, "fungal_count_raw": "<10",
                                           "fungal_uncertain": False}]})
        with patch("ocr_lab.review.result_strip", return_value=b"crop"), \
             patch("ocr_lab.review.recognize_bytes", return_value=response):
            review_page(b"image", [original])
        self.assertEqual(original["bacterial_value"], "3.5×10³")
        self.assertEqual(original["bacterial_page_raw"], "35×10^3")
        self.assertEqual(original["bacterial_review_raw"], "3.5×10^3")
        self.assertIn("需人工确认", original["review_issue"])

    def test_review_failure_retains_page_value(self):
        original = rows(sample(bacteria="32", fungi="<10"))[0]
        with patch("ocr_lab.review.result_strip", return_value=b"crop"), \
             patch("ocr_lab.review.recognize_bytes", side_effect=RuntimeError("offline")):
            review_page(b"image", [original])
        self.assertEqual(original["bacterial_value"], "32")
        self.assertIn("局部复查失败", original["review_issue"])

    def test_blank_scan_detection(self):
        from io import BytesIO
        from PIL import Image, ImageDraw
        blank = BytesIO()
        Image.new("RGB", (600, 900), "white").save(blank, format="PNG")
        self.assertTrue(is_blank_scan(blank.getvalue()))
        marked = Image.new("RGB", (600, 900), "white")
        ImageDraw.Draw(marked).rectangle((20, 20, 250, 600), fill="black")
        content = BytesIO()
        marked.save(content, format="PNG")
        self.assertFalse(is_blank_scan(content.getvalue()))

    def test_only_target_cells_and_original_package_remain(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = make_master(Path(temporary))
            with ZipFile(path) as archive:
                before = {name: archive.read(name) for name in archive.namelist()}
            audit = apply_results(path, rows(sample(name="OCR错名", bacteria="35", fungi="模糊",
                                                    fungal_uncertain=True)))
            self.assertEqual((audit[0]["原细菌总数"], audit[0]["新细菌总数"],
                              audit[0]["新真菌总数"]), (9, 35, "<10"))
            self.assertIn("名称不一致", audit[0]["处理状态"])
            self.assertTrue(audit[0]["_exception"])
            self.assertEqual(audit[0]["_severity"], "review")
            self.assertEqual(audit[0]["_upload_fields"], {"细菌总数-ocr": "35"})
            with ZipFile(path) as archive:
                after = {name: archive.read(name) for name in archive.namelist()}
            self.assertEqual(before.keys(), after.keys())
            self.assertTrue(all(before[name] == after[name] for name in before
                                if name != "xl/worksheets/sheet1.xml"))
            book = load_workbook(path)
            sheet = book[SHEET_NAME]
            self.assertEqual([cell.value for cell in sheet[1]], HEADERS)
            self.assertEqual(sheet.max_row, 3)
            self.assertEqual((sheet["C2"].value, sheet["D2"].value,
                              sheet["E2"].value, sheet["G2"].value),
                             ("总表样品", 35, "<10", "=1+1"))
            self.assertEqual((sheet["D3"].value, sheet["G3"].value), (5, "=2+2"))
            self.assertEqual(len(sheet.data_validations.dataValidation), 1)
            book.close()

    def test_no_match_duplicate_keys_and_missing_sequence(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = make_master(Path(temporary), duplicate=True)
            original = path.read_bytes()
            self.assertEqual(apply_results(path, rows(sample(), form="2026-DM-9999"))[0]["处理状态"],
                             "无匹配")
            self.assertIn("匹配到 2 行", apply_results(path, rows(sample()))[0]["处理状态"])
            duplicates = rows(sample(sequence=2, name="第二样品")) + rows(
                sample(sequence=2, name="第二样品"), source="second.jpg")
            duplicate_audit = apply_results(path, duplicates)
            self.assertTrue(all("多个 OCR" in item["处理状态"]
                                for item in duplicate_audit if item["样品序号(OCR)"] == 2))
            missing = missing_rows("2026-DM-0001", 2, {1}, "photo.jpg")[0]
            self.assertTrue(missing["skip_write"])
            self.assertTrue(apply_results(path, [missing])[0]["_exception"])
            self.assertEqual(path.read_bytes(), original)

    def test_repeated_source_reprocesses_and_updates_master(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            path = make_master(root)
            (root / "模型提示词.md").write_text("JSON", encoding="utf-8")
            incoming = root / "待识别图片"
            incoming.mkdir()
            source = incoming / "source.jpg"
            source.write_bytes(b"fake image")
            response = json.dumps({"header": {"form_number": "2026-DM-0001", "sample_count": "1"},
                                   "samples": [sample()]}, ensure_ascii=False)
            with patch.dict(os.environ, {"DASHSCOPE_API_KEY": "test"}), \
                 patch("ocr_lab.cli.recognize", return_value=response) as model, \
                 patch("ocr_lab.cli.publish_results") as remote:
                self.assertEqual(process(root), 0)
                archived = next((root / "已识别图片").glob("*.jpg"))
                book = load_workbook(path)
                book[SHEET_NAME]["D2"] = 777
                book.save(path)
                book.close()
                shutil.copy2(archived, source)
                self.assertEqual(process(root), 0)
                self.assertEqual(model.call_count, 2)
                remote.assert_not_called()
            book = load_workbook(path)
            self.assertEqual((book[SHEET_NAME]["D2"].value, book[SHEET_NAME]["E2"].value),
                             (20, 30))
            book.close()
            with connect(root / "输出数据" / "ocr_runs.sqlite3") as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM processed_pages").fetchone()[0], 1)

    def test_bad_response_keeps_file_and_csv_escapes_formulas(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            path = make_master(root)
            original = path.read_bytes()
            (root / "模型提示词.md").write_text("JSON", encoding="utf-8")
            incoming = root / "待识别图片"
            incoming.mkdir()
            source = incoming / "bad.jpg"
            source.write_bytes(b"fake image")
            with patch.dict(os.environ, {"DASHSCOPE_API_KEY": "test"}), \
                 patch("ocr_lab.cli.recognize", return_value="not JSON"):
                self.assertEqual(process(root), 1)
            self.assertTrue(source.exists())
            self.assertEqual(path.read_bytes(), original)
            with connect(root / "输出数据" / "ocr_runs.sqlite3") as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM failures").fetchone()[0], 1)
            audit = root / "audit.csv"
            write_audit(audit, [{"来源图片": "=formula", "处理状态": "无匹配"}])
            with audit.open(encoding="utf-8-sig", newline="") as stream:
                self.assertEqual(next(csv.DictReader(stream))["来源图片"], "'=formula")

    def test_publish_failure_keeps_image_for_retry(self):
        from ocr_lab.publish import PublishError

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            path = make_master(root)
            (root / "模型提示词.md").write_text("JSON", encoding="utf-8")
            incoming = root / "待识别图片"
            incoming.mkdir()
            source = incoming / "source.jpg"
            source.write_bytes(b"fake image")
            response = json.dumps({"header": {"form_number": "2026-DM-0001", "sample_count": "1"},
                                   "samples": [sample()]}, ensure_ascii=False)
            with patch.dict(os.environ, {"DASHSCOPE_API_KEY": "test"}), \
                 patch("ocr_lab.cli.recognize", return_value=response), \
                 patch("ocr_lab.cli.publish_results", side_effect=PublishError("offline")):
                self.assertEqual(process(root, publish=True), 1)
            self.assertTrue(source.exists())
            workbook = load_workbook(path, read_only=True)
            self.assertEqual(workbook.active["D2"].value, 20)
            workbook.close()
            with connect(root / "输出数据" / "ocr_runs.sqlite3") as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM processed_pages").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
