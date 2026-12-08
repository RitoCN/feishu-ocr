"""Integration tests for repeatable OCR test runs."""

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

from ocr_lab.cli import main
from ocr_lab.master import MASTER_NAME, SHEET_NAME
from ocr_lab.store import connect, mark_processed
from ocr_lab.testing import initialize_test, reset_test, test_current


def make_project(root: Path) -> Path:
    output = root / "输出数据"
    output.mkdir()
    master = output / MASTER_NAME
    book = Workbook()
    sheet = book.active
    sheet.title = SHEET_NAME
    sheet.append(["单号", "样品序号", "样品名称", "细菌总数", "真菌总数", "复核状态"]
                 + [f"保留字段{i}" for i in range(31)])
    sheet.append(["2026-DM-0001", 1, "总表样品", 9, "<10", "旧状态", "=1+1"])
    sheet.append(["2026-DM-0001", 2, "第二样品", 5, 6, None, "=2+2"])
    sheet["D2"].number_format = "0.00"
    rule = DataValidation(type="list", formula1='"是,否"')
    sheet.add_data_validation(rule)
    rule.add("F2:F10")
    book.save(master)
    book.close()
    (root / "模型提示词.md").write_text("JSON", encoding="utf-8")
    incoming = root / "待识别图片"
    incoming.mkdir()
    (incoming / "old.jpg").write_bytes(b"old image")
    archive = root / "已识别图片"
    archive.mkdir()
    (archive / "archived.jpg").write_bytes(b"archived image")
    (output / "本次OCR核对清单.csv").write_text("old report", encoding="utf-8")
    with connect(output / "ocr_runs.sqlite3") as db:
        mark_processed(db, "old-hash", "old.jpg")
    return master


class TestWorkspaceTests(unittest.TestCase):
    def test_initialize_preserves_snapshot_and_only_clears_three_columns(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            master = make_project(root)
            original = master.read_bytes()
            with ZipFile(master) as package:
                parts = {name: package.read(name) for name in package.namelist()}

            counts = initialize_test(root)
            self.assertEqual(counts, {"细菌总数": 2, "真菌总数": 2, "复核状态": 1})
            state = root / ".test-state"
            self.assertEqual((state / "initial" / "输出数据" / MASTER_NAME).read_bytes(), original)
            self.assertTrue((state / "initial" / "输出数据" / "ocr_runs.sqlite3").exists())
            self.assertTrue((state / "initial" / "待识别图片" / "old.jpg").exists())
            self.assertTrue((state / "initial" / "已识别图片" / "archived.jpg").exists())
            self.assertEqual(master.read_bytes(), (state / "baseline" / MASTER_NAME).read_bytes())
            with ZipFile(master) as package:
                self.assertEqual(parts.keys(), set(package.namelist()))
                self.assertTrue(all(payload == package.read(name) for name, payload in parts.items()
                                    if name != "xl/worksheets/sheet1.xml"))
            book = load_workbook(master)
            sheet = book[SHEET_NAME]
            self.assertEqual(sheet.max_row, 3)
            self.assertEqual([sheet.cell(2, col).value for col in (1, 2, 3, 4, 5, 6, 7)],
                             ["2026-DM-0001", 1, "总表样品", None, None, None, "=1+1"])
            self.assertEqual([sheet.cell(3, col).value for col in (4, 5, 6, 7)],
                             [None, None, None, "=2+2"])
            self.assertEqual(sheet["D2"].number_format, "0.00")
            self.assertEqual(len(sheet.data_validations.dataValidation), 1)
            book.close()
            self.assertFalse((test_current(root) / "输出数据" / "ocr_runs.sqlite3").exists())
            with self.assertRaises(FileExistsError):
                initialize_test(root)

    def test_reset_keeps_previous_run_and_reprocesses_same_image(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            make_project(root)
            initialize_test(root)
            state = root / ".test-state"
            current = test_current(root)
            source = current / "待识别图片" / "source.jpg"
            source.write_bytes(b"fake image")
            response = json.dumps({"header": {"form_number": "2026-DM-0001", "sample_count": "1"},
                                   "samples": [{"sequence": 1, "sample_name": "总表样品",
                                                "name_uncertain": False, "bacterial_count_raw": "20",
                                                "bacterial_uncertain": False, "fungal_count_raw": "30",
                                                "fungal_uncertain": False}]}, ensure_ascii=False)
            with patch.dict(os.environ, {"DASHSCOPE_API_KEY": "test"}), \
                 patch("ocr_lab.cli.recognize", return_value=response) as model:
                self.assertEqual(main(["--root", str(root), "test-run"]), 0)
                self.assertEqual(model.call_count, 1)
                previous_master_bytes = (current / "输出数据" / MASTER_NAME).read_bytes()
                reset_test(root)
                previous = state / "previous"
                self.assertEqual((previous / "输出数据" / MASTER_NAME).read_bytes(), previous_master_bytes)
                self.assertTrue((previous / "输出数据" / "ocr_runs.sqlite3").exists())
                archived = next((previous / "已识别图片").glob("*.jpg"))
                self.assertFalse((current / "输出数据" / "ocr_runs.sqlite3").exists())
                shutil.copy2(archived, source)
                self.assertEqual(main(["--root", str(root), "test-run"]), 0)
                self.assertEqual(model.call_count, 2)
            reset_test(root)
            self.assertEqual((state / "previous" / "输出数据" / MASTER_NAME).read_bytes(),
                             previous_master_bytes)
            self.assertEqual(sorted(p.name for p in state.iterdir() if p.name.startswith(".previous-stage-")), [])

    def test_failed_preparation_does_not_change_active_data(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            master = make_project(root)
            original = master.read_bytes()
            with patch("ocr_lab.testing.clear_result_columns", side_effect=OSError("cannot prepare baseline")):
                with self.assertRaises(OSError):
                    initialize_test(root)
            self.assertEqual(master.read_bytes(), original)
            self.assertFalse((root / ".test-state").exists())

            initialize_test(root)
            current = test_current(root)
            (current / "待识别图片" / "keep.jpg").write_bytes(b"keep")
            with patch("ocr_lab.testing._make_current", side_effect=OSError("cannot prepare run")):
                with self.assertRaises(OSError):
                    reset_test(root)
            self.assertTrue((current / "待识别图片" / "keep.jpg").exists())
            self.assertFalse((root / ".test-state" / "previous").exists())

    def test_reset_removes_readonly_previous_snapshot(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            make_project(root)
            initialize_test(root)
            reset_test(root)
            state = root / ".test-state"
            previous = state / "previous"
            (previous / "已识别图片" / "old.jpg").write_bytes(b"old")
            os.chmod(previous / "已识别图片" / "old.jpg", 0o444)
            os.chmod(previous / "已识别图片", 0o555)
            os.chmod(previous, 0o555)
            (state / "current" / "待识别图片" / "keep.jpg").write_bytes(b"keep")

            reset_test(root)

            self.assertFalse((previous / "已识别图片" / "old.jpg").exists())
            self.assertEqual((previous / "待识别图片" / "keep.jpg").read_bytes(), b"keep")
            self.assertFalse((state / "current" / "待识别图片" / "keep.jpg").exists())
            self.assertEqual(sorted(p.name for p in state.iterdir() if p.name.startswith(".previous-stage-")), [])

    def test_failed_previous_removal_keeps_current_run(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            make_project(root)
            initialize_test(root)
            reset_test(root)
            state = root / ".test-state"
            current = state / "current"
            (current / "待识别图片" / "keep.jpg").write_bytes(b"keep")
            with patch("ocr_lab.testing._remove_tree", side_effect=PermissionError("locked")):
                with self.assertRaises(PermissionError):
                    reset_test(root)
            self.assertEqual((current / "待识别图片" / "keep.jpg").read_bytes(), b"keep")
            self.assertTrue((state / "previous").exists())
            self.assertEqual(sorted(p.name for p in state.iterdir() if p.name.startswith(".previous-stage-")), [])


if __name__ == "__main__":
    unittest.main()
