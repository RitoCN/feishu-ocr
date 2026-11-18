import csv
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image
from openpyxl import load_workbook
import fitz

from ocr_lab.cli import import_corrections, process
from ocr_lab.extract import build_rows, normalize_result
from ocr_lab.model import recognize
from ocr_lab.pdf import read_pages
from ocr_lab.store import connect


class PipelineTests(unittest.TestCase):
    def test_scanned_pdf_uses_original_page_images(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            incoming = root / "待识别图片"
            incoming.mkdir()
            (root / "模型提示词.md").write_text("提取 JSON", encoding="utf-8")
            image_path = root / "source.jpg"
            Image.new("RGB", (80, 100), "white").save(image_path)
            image_bytes = image_path.read_bytes()
            pdf_path = incoming / "scan.pdf"
            document = fitz.open()
            for _ in range(2):
                page = document.new_page(width=80, height=100)
                page.insert_image(page.rect, stream=image_bytes)
            document.save(pdf_path)
            document.close()
            pages = read_pages(pdf_path)
            self.assertEqual(len(pages), 2)
            self.assertTrue(all(page.image == image_bytes for page in pages))
            self.assertTrue(all(page.source == "原始扫描图" for page in pages))
            result = json.dumps({"header": {"sample_count": "1"}, "samples": [
                {"sequence": 1, "sample_name": "测试品", "colony_count_raw": "<10"}
            ]}, ensure_ascii=False)
            with patch.dict(os.environ, {"DASHSCOPE_API_KEY": "test-key"}), \
                 patch("ocr_lab.cli.recognize_bytes", return_value=result) as model:
                self.assertEqual(process(root), 0)
                self.assertEqual(model.call_count, 2)
            with (root / "输出数据" / "实验结果总表.csv").open(encoding="utf-8-sig", newline="") as stream:
                rows = list(csv.DictReader(stream))
            self.assertEqual(len(rows), 2)
            self.assertEqual([row["来源图片"] for row in rows],
                             ["scan.pdf#第1页", "scan.pdf#第2页"])
            self.assertTrue(next((root / "已识别图片").glob("*.pdf")).exists())

    def test_invalid_model_output_keeps_image_and_reports_failure(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            incoming = root / "待识别图片"
            incoming.mkdir()
            (root / "模型提示词.md").write_text("提取 JSON", encoding="utf-8")
            image = incoming / "bad.jpg"
            Image.new("RGB", (20, 20), "white").save(image)
            with patch.dict(os.environ, {"DASHSCOPE_API_KEY": "test-key"}), \
                 patch("ocr_lab.cli.recognize", return_value="普通文字，非 JSON"):
                self.assertEqual(process(root), 1)
            self.assertTrue(image.exists())
            with (root / "输出数据" / "处理失败.csv").open(encoding="utf-8-sig", newline="") as stream:
                failures = list(csv.DictReader(stream))
            self.assertEqual(len(failures), 1)
            with connect(root / "输出数据" / "ocr_data.sqlite3") as db:
                self.assertEqual(db.execute("SELECT model_response FROM failures").fetchone()[0], "普通文字，非 JSON")

    def test_missing_sample_row_kept_for_review(self):
        rows = build_rows({"header": {"sample_count": "3"}, "samples": [
            {"sequence": 1, "sample_name": "甲", "colony_count_raw": "<10"},
            {"sequence": 3, "sample_name": "丙", "colony_count_raw": "20"},
        ]})
        self.assertEqual([row["sequence"] for row in rows], [1, 2, 3])
        self.assertEqual(rows[1]["review_status"], "待复核")

    def test_local_image_request_shape(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "photo.png"
            Image.new("RGB", (20, 20), "white").save(path)

            class Response:
                def __enter__(self):
                    return self

                def __exit__(self, *_):
                    return False

                def read(self, *_):
                    return b'{"choices":[{"message":{"content":"{\\"samples\\":[]}"}}]}'

            def fake_urlopen(request, timeout):
                self.assertEqual(request.full_url,
                                 "https://cn-beijing.maas.qianwenaiapi.com/compatible-mode/v1/chat/completions")
                self.assertEqual(request.headers["Authorization"], "Bearer test-key")
                payload = json.loads(request.data)
                image_url = payload["messages"][0]["content"][0]["image_url"]["url"]
                self.assertTrue(image_url.startswith("data:image/png;base64,"))
                self.assertEqual(payload["model"], "qwen3.5-ocr")
                return Response()

            with patch.dict(os.environ, {"DASHSCOPE_API_KEY": "test-key"}), \
                 patch("urllib.request.urlopen", side_effect=fake_urlopen):
                self.assertEqual(recognize(path, "test prompt"), '{"samples":[]}')

    def test_normalize_values(self):
        self.assertEqual(normalize_result("＜10"), ("<", "10", ""))
        self.assertEqual(normalize_result("35"), ("=", "35", ""))
        self.assertEqual(normalize_result("1.2×10²"), ("=", "120", ""))
        self.assertEqual(normalize_result("1.2e3"), ("=", "1200", ""))
        self.assertEqual(normalize_result(""), ("", "", "结果空白"))

    def test_batch_dedup_and_correction(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "待识别图片").mkdir()
            (root / "模型提示词.md").write_text("提取 JSON", encoding="utf-8")
            image = root / "待识别图片" / "sample.jpg"
            Image.new("RGB", (100, 100), "white").save(image)
            result = json.dumps({
                "header": {"form_number": "A-001", "sample_date": "2026-11-12",
                           "customer": "测试客户", "sample_count": "2"},
                "samples": [
                    {"sequence": 1, "sample_name": "样品甲", "colony_count_raw": "<10", "uncertain": False},
                    {"sequence": 2, "sample_name": "样品乙", "colony_count_raw": "看不清", "uncertain": True},
                ],
            }, ensure_ascii=False)
            with patch.dict(os.environ, {"DASHSCOPE_API_KEY": "test-key"}), \
                 patch("ocr_lab.cli.recognize", return_value=result) as model:
                self.assertEqual(process(root), 0)
                self.assertEqual(model.call_count, 1)
                archived = next((root / "已识别图片").glob("*.jpg"))
                image.write_bytes(archived.read_bytes())
                self.assertEqual(process(root), 0)
                self.assertEqual(model.call_count, 1)
            output = root / "输出数据"
            with (output / "实验结果总表.csv").open(encoding="utf-8-sig", newline="") as stream:
                rows = list(csv.DictReader(stream))
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[0]["比较符"], "<")
            self.assertEqual(rows[1]["复核状态"], "待复核")
            correction_file = root / "修正.csv"
            with correction_file.open("w", encoding="utf-8-sig", newline="") as stream:
                writer = csv.DictWriter(stream, fieldnames=list(rows[1]))
                writer.writeheader()
                rows[1]["菌落总数原文"] = "1.5×10²"
                writer.writerow(rows[1])
            self.assertEqual(import_corrections(root, correction_file), 0)
            with connect(output / "ocr_data.sqlite3") as db:
                record = db.execute("SELECT * FROM samples WHERE sequence=2").fetchone()
                self.assertEqual(record["numeric_value"], "150")
                self.assertEqual(record["review_status"], "已人工确认")
                self.assertEqual(db.execute("SELECT COUNT(*) FROM corrections").fetchone()[0], 1)
            workbook = load_workbook(output / "实验结果总表.xlsx", read_only=True)
            self.assertEqual(workbook["实验结果"].max_row, 3)
            self.assertEqual(workbook["待复核"].max_row, 1)
            workbook.close()


if __name__ == "__main__":
    unittest.main()
