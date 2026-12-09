"""Multi-page form matching stays within a PDF and a form's sequence range."""

import csv
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from openpyxl import Workbook, load_workbook

from ocr_lab.cli import process
from ocr_lab.master import MASTER_NAME, SHEET_NAME
from ocr_lab.pdf import PdfPage


def response(form, count, sequences):
    return json.dumps({"header": {"form_number": form, "sample_count": count},
                       "samples": [{"sequence": seq, "sample_name": f"样品{seq}",
                                    "name_uncertain": False, "bacterial_count_raw": "<10",
                                    "bacterial_uncertain": False, "fungal_count_raw": "<10",
                                    "fungal_uncertain": False} for seq in sequences]}, ensure_ascii=False)


class PdfContinuationTests(unittest.TestCase):
    def test_continuations_new_form_and_blank_pages(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            output = root / "输出数据"
            output.mkdir()
            master = output / MASTER_NAME
            book = Workbook()
            sheet = book.active
            sheet.title = SHEET_NAME
            sheet.append(["单号", "样品序号", "样品名称", "细菌总数", "真菌总数", "复核状态"] +
                         [f"保留{i}" for i in range(31)])
            for form, count in (("2026-DM-0001", 3), ("2026-DM-0002", 2)):
                for seq in range(1, count + 1):
                    sheet.append([form, seq, f"样品{seq}"])
            book.save(master)
            book.close()
            (root / "模型提示词.md").write_text("JSON", encoding="utf-8")
            incoming = root / "待识别图片"
            incoming.mkdir()
            (incoming / "scan.pdf").write_bytes(b"synthetic")
            pages = [PdfPage(i, f"page{i}".encode(), "image/png", "test") for i in range(1, 6)]
            answers = [response("2026-DM-0001", "3", [1]), response("", "", [2, 3]),
                       response("2026-DM-0002", "2", [1]), response("", "", [2])]
            with patch.dict(os.environ, {"DASHSCOPE_API_KEY": "test"}), \
                 patch("ocr_lab.cli.read_pages", return_value=pages), \
                 patch("ocr_lab.cli.is_blank_scan", side_effect=[False, False, True, False, False]), \
                 patch("ocr_lab.cli.needs_review", return_value=False), \
                 patch("ocr_lab.cli.recognize_bytes", side_effect=answers) as model:
                self.assertEqual(process(root), 0)
                self.assertEqual(model.call_count, 4)
            with next((output / "日志").glob("核对详情_*.csv")).open(encoding="utf-8-sig") as stream:
                audit = list(csv.DictReader(stream))
            self.assertEqual(len(audit), 5)
            self.assertTrue(all(row["总表行号"] for row in audit))
            self.assertFalse(any("遗漏" in row["处理状态"] for row in audit))
            report = load_workbook(output / "本次OCR核对清单.xlsx")
            self.assertEqual(report["本次核对"].max_row, 8)
            self.assertEqual(report["本次核对"]["A4"].value, "2026-DM-0001")
            report.close()
            book = load_workbook(master, read_only=True)
            self.assertTrue(all(book[SHEET_NAME].cell(i, 4).value == "<10" for i in range(2, 7)))
            book.close()

    def test_bad_continuation_does_not_write(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            output = root / "输出数据"
            output.mkdir()
            master = output / MASTER_NAME
            book = Workbook()
            sheet = book.active
            sheet.title = SHEET_NAME
            sheet.append(["单号", "样品序号", "样品名称", "细菌总数", "真菌总数", "复核状态"] +
                         [f"保留{i}" for i in range(31)])
            for seq in range(1, 3):
                sheet.append(["2026-DM-0001", seq, f"样品{seq}"])
            book.save(master)
            book.close()
            (root / "模型提示词.md").write_text("JSON", encoding="utf-8")
            incoming = root / "待识别图片"
            incoming.mkdir()
            (incoming / "scan.pdf").write_bytes(b"synthetic")
            pages = [PdfPage(i, f"page{i}".encode(), "image/png", "test") for i in (1, 2)]
            with patch.dict(os.environ, {"DASHSCOPE_API_KEY": "test"}), \
                 patch("ocr_lab.cli.read_pages", return_value=pages), \
                 patch("ocr_lab.cli.is_blank_scan", return_value=False), \
                 patch("ocr_lab.cli.needs_review", return_value=False), \
                 patch("ocr_lab.cli.recognize_bytes", side_effect=[response("2026-DM-0001", "2", [1]),
                                                                  response("", "", [1])]):
                self.assertEqual(process(root), 0)
            with next((output / "日志").glob("异常详情_*.csv")).open(encoding="utf-8-sig") as stream:
                audit = list(csv.DictReader(stream))
            self.assertTrue(any("序号不连续" in row["处理状态"] for row in audit))


if __name__ == "__main__":
    unittest.main()
