"""Sync workbook preservation and failure boundaries without contacting Feishu."""

from __future__ import annotations

import os
import json
import subprocess
import tempfile
import unittest
import zipfile
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from openpyxl import Workbook, load_workbook
from openpyxl.styles import PatternFill
from openpyxl.worksheet.datavalidation import DataValidation

from ocr_lab.cli import main
from ocr_lab.master import MASTER_NAME, SHEET_NAME, apply_results
from ocr_lab.sync import SyncError, _read_rows, _replace_master, _with_retry
from ocr_lab.worklock import workspace_lock


HEADERS = ["单号", "样品序号", "样品名称", "细菌总数", "真菌总数", "复核状态", "送样日期"] + [f"字段{i}" for i in range(8, 38)]


def template(path: Path) -> None:
    book = Workbook()
    sheet = book.active
    sheet.title = SHEET_NAME
    sheet.append(HEADERS)
    sheet.append(["OLD", 1, "旧样品", 91, 92, "旧复核", datetime(2026, 1, 1)])
    sheet["G2"].number_format = "yyyy-mm-dd"
    sheet["D2"].fill = PatternFill("solid", fgColor="FFEEDD")
    sheet.column_dimensions["J"].hidden = True
    sheet.column_dimensions["O"].width = 56
    validation = DataValidation(type="list", formula1='"1,2"')
    validation.add("K2:K2")
    sheet.add_data_validation(validation)
    book.save(path)


def exported(path: Path, rows: list[dict], *, drop: str = "", duplicate: str = "", bad_dimension: bool = False) -> None:
    book = Workbook()
    sheet = book.active
    sheet.title = "别的表"
    sheet.append(["不能读取"])
    target = book.create_sheet(SHEET_NAME)
    fields = list(reversed([name for name in HEADERS if name != "复核状态" and name != drop]))
    if duplicate:
        fields.append(duplicate)
    target.append(fields)
    for record in rows:
        target.append([record.get(name) for name in fields])
    book.save(path)
    if bad_dimension:
        with zipfile.ZipFile(path) as source:
            members = [(info, source.read(info.filename)) for info in source.infolist()]
        with zipfile.ZipFile(path, "w") as output:
            for info, data in members:
                if info.filename == "xl/worksheets/sheet2.xml":
                    data = data.replace(b'ref="A1:AJ3"', b'ref="A1:A1"')
                output.writestr(info, data)


class SyncWorkbookTests(unittest.TestCase):
    def test_rows_fields_types_styles_and_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            master, source = root / MASTER_NAME, root / "export.xlsx"
            template(master)
            records = [
                {"单号": "NEW", "样品序号": 1, "样品名称": " 新增 ", "细菌总数": 3,
                 "真菌总数": "<10", "送样日期": datetime(2026, 2, 3)},
                {"单号": "NEW", "样品序号": 1, "样品名称": "重复键"},
                {"样品名称": "缺键记录", "细菌总数": 5},
            ]
            exported(source, records, bad_dimension=True)
            expected = [name for name in HEADERS if name != "复核状态"]
            parsed = _read_rows(source, expected)
            self.assertEqual(len(parsed), 3)
            with zipfile.ZipFile(master) as old:
                other = {name: old.read(name) for name in old.namelist() if name != "xl/worksheets/sheet1.xml"}
            _replace_master(master, parsed)
            with zipfile.ZipFile(master) as new:
                self.assertEqual(other, {name: new.read(name) for name in other})
            book = load_workbook(master)
            sheet = book.active
            self.assertEqual((sheet.max_row, sheet.max_column), (4, 37))
            self.assertEqual(sheet["A2"].value, "NEW")
            self.assertEqual(sheet["C2"].value, " 新增 ")
            self.assertEqual(sheet["D2"].value, 3)
            self.assertEqual(sheet["E2"].value, "<10")
            self.assertIsNone(sheet["F2"].value)
            self.assertEqual(sheet["G2"].value, datetime(2026, 2, 3))
            self.assertEqual(sheet["C4"].value, "缺键记录")
            self.assertTrue(sheet.column_dimensions["J"].hidden)
            self.assertEqual(sheet.column_dimensions["O"].width, 56)
            self.assertEqual(sheet["D4"].fill.fgColor.rgb, "00FFEEDD")
            self.assertEqual(str(next(iter(sheet.data_validations.dataValidation)).sqref), "K2:K4")
            book.close()
            audit = apply_results(master, [{"form_number": "NEW", "sequence": 1, "sample_name": "新增",
                                           "source_name": "scan.jpg", "bacterial_value": "7", "fungal_value": "8",
                                           "bacterial_issue": "", "fungal_issue": "", "review_issue": ""}])
            self.assertIn("匹配到 2 行", audit[0]["处理状态"])

    def test_missing_duplicate_and_corrupt_export_leave_master_untouched(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            master, source = root / MASTER_NAME, root / "export.xlsx"
            template(master)
            before = master.read_bytes()
            for option in ({"drop": "单号"}, {"duplicate": "单号"}):
                exported(source, [{"单号": "NEW"}], **option)
                with self.assertRaises(SyncError):
                    _read_rows(source, [name for name in HEADERS if name != "复核状态"])
                self.assertEqual(master.read_bytes(), before)
            source.write_bytes(b"invalid xlsx")
            with self.assertRaises(SyncError):
                _read_rows(source, [name for name in HEADERS if name != "复核状态"])
            self.assertEqual(master.read_bytes(), before)

    def test_empty_export_does_not_erase_master(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            master, source = root / MASTER_NAME, root / "export.xlsx"
            template(master)
            before = master.read_bytes()
            exported(source, [])
            with self.assertRaisesRegex(SyncError, "没有非空记录"):
                _read_rows(source, [name for name in HEADERS if name != "复核状态"])
            self.assertEqual(master.read_bytes(), before)

    def test_run_stops_before_ocr_when_sync_fails_and_test_run_stays_offline(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "输出数据").mkdir()
            template(root / "输出数据" / MASTER_NAME)
            with patch("ocr_lab.cli.sync_master", side_effect=SyncError("授权失效")), patch("ocr_lab.cli.process") as ocr:
                self.assertEqual(main(["--root", str(root), "run"]), 2)
                ocr.assert_not_called()
            with patch("ocr_lab.cli.sync_master") as sync, patch("ocr_lab.cli.test_current", return_value=root), patch("ocr_lab.cli.process", return_value=0):
                self.assertEqual(main(["--root", str(root), "test-run"]), 0)
                sync.assert_not_called()

    def test_retry_reuses_same_command_and_respects_limit(self):
        from ocr_lab.sync import _Retryable
        clock = [0.0]
        with patch("ocr_lab.sync._cli", side_effect=[_Retryable("network", 2), {"ready": True}]) as cli, \
             patch("ocr_lab.sync.time.monotonic", side_effect=lambda: clock[0]), \
             patch("ocr_lab.sync.time.sleep", side_effect=lambda seconds: clock.__setitem__(0, clock[0] + seconds)):
            self.assertEqual(_with_retry(["same", "task"], 10), {"ready": True})
            self.assertEqual(cli.call_args_list[0].args, cli.call_args_list[1].args)

    def test_export_timeout_keeps_querying_one_ticket(self):
        from ocr_lab.sync import _export
        with tempfile.TemporaryDirectory() as tmp:
            clock = [0.0]
            calls = []

            def query(argv, deadline):
                calls.append(argv)
                return {"ticket": "same-ticket"} if len(calls) == 1 else {"ready": False}

            with patch("ocr_lab.sync._with_retry", side_effect=query), \
                 patch("ocr_lab.sync.time.monotonic", side_effect=lambda: clock[0]), \
                 patch("ocr_lab.sync.time.sleep", side_effect=lambda seconds: clock.__setitem__(0, clock[0] + seconds)):
                with self.assertRaisesRegex(SyncError, "五分钟"):
                    _export("https://example.feishu.cn/base/source", Path(tmp), 300)
            self.assertEqual(len(calls), 61)
            self.assertTrue(all("same-ticket" in command for command in calls[1:]))

    def test_export_rate_limit_after_task_creation_reuses_ticket(self):
        from ocr_lab.sync import _Retryable, _export

        with tempfile.TemporaryDirectory() as tmp:
            clock = [0.0]
            calls = []

            def query(argv, deadline):
                calls.append(argv)
                if len(calls) == 1:
                    raise _Retryable("limited", 60, "existing-ticket")
                return {"ready": True, "file_token": "download-token"} if len(calls) == 2 else {}

            with patch("ocr_lab.sync._with_retry", side_effect=query), \
                 patch("ocr_lab.sync.time.monotonic", side_effect=lambda: clock[0]), \
                 patch("ocr_lab.sync.time.sleep", side_effect=lambda seconds: clock.__setitem__(0, clock[0] + seconds)):
                with self.assertRaisesRegex(SyncError, "找不到 XLSX"):
                    _export("https://example.feishu.cn/base/source", Path(tmp), 300)
            self.assertEqual(clock[0], 60)
            self.assertEqual(sum(command[:2] == ["drive", "+export"] for command in calls), 1)
            self.assertIn("existing-ticket", calls[1])

    def test_file_occupied_leaves_master_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            master = Path(tmp) / MASTER_NAME
            template(master)
            before = master.read_bytes()
            with patch("ocr_lab.sync.os.replace", side_effect=PermissionError("occupied")):
                with self.assertRaisesRegex(SyncError, "Excel 占用"):
                    _replace_master(master, [{"单号": "NEW", "样品序号": 2}])
            self.assertEqual(master.read_bytes(), before)
            self.assertFalse(list(Path(tmp).glob(".ocr_sync_*")))

    def test_formula_uses_exported_cached_value(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "export.xlsx"
            exported(source, [{"单号": "NEW", "字段8": "=2+3"}])
            with zipfile.ZipFile(source) as old:
                parts = [(info, old.read(info.filename)) for info in old.infolist()]
            with zipfile.ZipFile(source, "w") as new:
                for info, payload in parts:
                    if info.filename == "xl/worksheets/sheet2.xml":
                        payload = payload.replace(b"<f>2+3</f><v></v>", b"<f>2+3</f><v>5</v>")
                    new.writestr(info, payload)
            rows = _read_rows(source, [name for name in HEADERS if name != "复核状态"])
            self.assertEqual(rows[0]["字段8"], 5)

    def test_auth_error_and_retry_cap(self):
        from ocr_lab.sync import _Retryable, _cli
        denied = {"ok": False, "error": {"type": "authorization", "code": 99991679,
                                           "message": "access_token=secret"}}
        response = subprocess.CompletedProcess([], 1, "", json.dumps(denied))
        with patch("ocr_lab.sync.subprocess.run", return_value=response):
            with self.assertRaises(SyncError) as caught:
                _cli(["drive", "+export"])
            self.assertNotIn("secret", str(caught.exception))
        limited = {"ok": False, "error": {"type": "rate_limit", "code": 99991400,
                                           "retry_after_seconds": 65,
                                           "hint": "drive +task_result --ticket existing-ticket --scenario export"}}
        response = subprocess.CompletedProcess([], 1, "", json.dumps(limited))
        with patch("ocr_lab.sync.subprocess.run", return_value=response):
            with self.assertRaises(_Retryable) as caught:
                _cli(["drive", "+export"])
            self.assertEqual((caught.exception.wait, caught.exception.ticket), (65, "existing-ticket"))
        clock = [0.0]
        with patch("ocr_lab.sync._cli", side_effect=_Retryable("network", 1)) as cli, \
             patch("ocr_lab.sync.time.monotonic", side_effect=lambda: clock[0]), \
             patch("ocr_lab.sync.time.sleep", side_effect=lambda seconds: clock.__setitem__(0, clock[0] + seconds)):
            with self.assertRaises(SyncError):
                _with_retry(["same", "task"], 20)
            self.assertEqual(cli.call_count, 4)

    def test_successful_sync_commits_before_later_ocr_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            output = root / "输出数据"
            output.mkdir()
            master = output / MASTER_NAME
            source = root / "export.xlsx"
            template(master)
            exported(source, [{"单号": "NEW", "样品序号": 2, "样品名称": "新样品",
                               "细菌总数": 4, "真菌总数": 6}])
            with patch.dict(os.environ, {"LARK_BASE_URL": "https://example.feishu.cn/base/source"}), \
                 patch("ocr_lab.sync._export", return_value=source), \
                 patch("ocr_lab.cli.process", side_effect=RuntimeError("OCR failed")):
                self.assertEqual(main(["--root", str(root), "run"]), 2)
            book = load_workbook(master, read_only=True, data_only=True)
            self.assertEqual(book.active["A2"].value, "NEW")
            self.assertEqual(book.active["D2"].value, 4)
            self.assertIsNone(book.active["F2"].value)
            book.close()
            self.assertTrue((output / ".last-master-sync.json").exists())

    def test_field_error_in_real_sync_stops_run_before_ocr(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            output = root / "输出数据"
            output.mkdir()
            master = output / MASTER_NAME
            source = root / "export.xlsx"
            template(master)
            before = master.read_bytes()
            exported(source, [{"样品名称": "新样品"}], drop="单号")
            with patch.dict(os.environ, {"LARK_BASE_URL": "https://example.feishu.cn/base/source"}), \
                 patch("ocr_lab.sync._export", return_value=source), \
                 patch("ocr_lab.cli.process") as ocr:
                self.assertEqual(main(["--root", str(root), "run"]), 2)
                ocr.assert_not_called()
            self.assertEqual(master.read_bytes(), before)

    def test_workspace_lock_rejects_concurrent_work(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with workspace_lock(root):
                with self.assertRaisesRegex(RuntimeError, "工作目录"):
                    with workspace_lock(root):
                        pass
            with workspace_lock(root):
                pass


if __name__ == "__main__":
    unittest.main()
