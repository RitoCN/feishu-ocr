from __future__ import annotations

import argparse
import csv
import hashlib
import os
import shutil
import sys
from pathlib import Path

from .export import export_all
from .extract import ExtractionError, build_rows, normalize_result, parse_model_json
from .model import ModelError, recognize, recognize_bytes
from .pdf import read_pages
from .store import connect, correct_row, has_image, resolve_failures, save_failure, save_image, set_archive


ROOT = Path(__file__).resolve().parent.parent
IMAGE_TYPES = {".jpg", ".jpeg", ".png"}
INPUT_TYPES = IMAGE_TYPES | {".pdf"}
CORRECTION_FIELDS = {"样品名称": "sample_name", "菌落总数原文": "colony_count_raw",
                     "表单编号": "form_number", "送样日期": "sample_date",
                     "客户": "customer", "创建人": "created_by", "样品来源": "sample_source"}


def digest(path: Path) -> str:
    hash_value = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            hash_value.update(block)
    return hash_value.hexdigest()


def page_digest(pdf_hash: str, page_number: int) -> str:
    return hashlib.sha256(f"{pdf_hash}:page:{page_number}".encode("ascii")).hexdigest()


def archive_image(path: Path, archive_dir: Path, image_hash: str) -> Path:
    archive_dir.mkdir(parents=True, exist_ok=True)
    target = archive_dir / f"{image_hash}{path.suffix.lower()}"
    if target.exists():
        if digest(target) == image_hash:
            path.unlink()
            return target
        raise FileExistsError(f"归档文件名冲突: {target}")
    shutil.move(str(path), str(target))
    return target


def process(root: Path, reprocess: bool = False) -> int:
    input_dir = root / "待识别图片"
    archive_dir = root / "已识别图片"
    output_dir = root / "输出数据"
    input_dir.mkdir(exist_ok=True)
    files = sorted(path for path in input_dir.iterdir()
                   if path.is_file() and path.suffix.lower() in INPUT_TYPES)
    if files and not os.environ.get("DASHSCOPE_API_KEY", "").strip():
        print("未设置 DASHSCOPE_API_KEY 环境变量；未处理任何图片", file=sys.stderr)
        return 2
    with connect(output_dir / "ocr_data.sqlite3") as db:
        prompt = (root / "模型提示词.md").read_text(encoding="utf-8")
        if not prompt.strip():
            print("模型提示词.md 为空", file=sys.stderr)
            return 2
        count_ok = count_skip = count_fail = 0
        for path in files:
            try:
                image_hash = digest(path)
            except OSError as exc:
                save_failure(db, path.name, "", f"读取图片失败: {exc}")
                print(f"读取图片失败: {path.name}: {exc}", file=sys.stderr)
                count_fail += 1
                continue
            if path.suffix.lower() == ".pdf":
                try:
                    pages = read_pages(path)
                except (OSError, ValueError, RuntimeError) as exc:
                    save_failure(db, path.name, image_hash, f"读取 PDF 失败: {exc}")
                    print(f"读取 PDF 失败: {path.name}: {exc}", file=sys.stderr)
                    count_fail += 1
                    continue
                failed = False
                for page in pages:
                    identity = page_digest(image_hash, page.number)
                    source_name = f"{path.name}#第{page.number}页"
                    already = has_image(db, identity)
                    if already and not reprocess:
                        print(f"跳过重复页面: {source_name}")
                        count_skip += 1
                        continue
                    response = ""
                    try:
                        response = recognize_bytes(page.image, page.mime_type, prompt)
                        rows = build_rows(parse_model_json(response))
                        save_image(db, identity, source_name, response, rows, replace=already)
                        resolve_failures(db, identity)
                        print(f"已识别: {source_name}，{len(rows)} 条样品（{page.source}）")
                        count_ok += 1
                    except (ModelError, ExtractionError, OSError, ValueError, KeyError) as exc:
                        save_failure(db, source_name, identity, str(exc), response)
                        print(f"处理失败: {source_name}: {exc}", file=sys.stderr)
                        count_fail += 1
                        failed = True
                if not failed:
                    try:
                        target = archive_image(path, archive_dir, image_hash)
                        for page in pages:
                            identity = page_digest(image_hash, page.number)
                            set_archive(db, identity, target)
                            resolve_failures(db, identity)
                    except OSError as exc:
                        save_failure(db, path.name, image_hash, f"归档失败: {exc}")
                        print(f"归档失败: {path.name}: {exc}", file=sys.stderr)
                        count_fail += 1
                continue
            already = has_image(db, image_hash)
            if already and not reprocess:
                try:
                    target = archive_image(path, archive_dir, image_hash)
                    set_archive(db, image_hash, target)
                    resolve_failures(db, image_hash)
                except OSError as exc:
                    save_failure(db, path.name, image_hash, f"归档失败: {exc}")
                    print(f"归档失败: {path.name}: {exc}", file=sys.stderr)
                    count_fail += 1
                    continue
                print(f"跳过重复图片: {path.name}")
                count_skip += 1
                continue
            response = ""
            try:
                response = recognize(path, prompt)
                rows = build_rows(parse_model_json(response))
                save_image(db, image_hash, path.name, response, rows, replace=already)
                target = archive_image(path, archive_dir, image_hash)
                set_archive(db, image_hash, target)
                resolve_failures(db, image_hash)
                print(f"已识别: {path.name}，{len(rows)} 条样品")
                count_ok += 1
            except (ModelError, ExtractionError, OSError, ValueError, KeyError) as exc:
                save_failure(db, path.name, image_hash, str(exc), response)
                print(f"处理失败: {path.name}: {exc}", file=sys.stderr)
                count_fail += 1
        try:
            total, review = export_all(db, output_dir)
        except (OSError, PermissionError) as exc:
            print(f"导出失败，请关闭打开的 Excel 文件后重试: {exc}", file=sys.stderr)
            return 1
        print(f"完成：新处理 {count_ok} 张，跳过 {count_skip} 张，失败 {count_fail} 张；总表 {total} 行，待复核 {review} 行")
        return 1 if count_fail else 0


def import_corrections(root: Path, file: Path) -> int:
    if not file.exists():
        print(f"修正文件不存在: {file}", file=sys.stderr)
        return 2
    output_dir = root / "输出数据"
    with file.open("r", encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        required = {"图片哈希", "序号", *CORRECTION_FIELDS}
        if not reader.fieldnames or not required.issubset(reader.fieldnames):
            print("修正文件表头须包含总表的图片哈希、序号和可修正字段", file=sys.stderr)
            return 2
        corrections = list(reader)
    with connect(output_dir / "ocr_data.sqlite3") as db:
        prepared = []
        seen_keys = set()
        for line, item in enumerate(corrections, start=2):
            image_hash = (item.get("图片哈希") or "").strip()
            try:
                sequence = int(item.get("序号") or "")
            except ValueError:
                print(f"第 {line} 行序号无效", file=sys.stderr)
                return 2
            key = (image_hash, sequence)
            if key in seen_keys:
                print(f"第 {line} 行图片哈希和序号重复", file=sys.stderr)
                return 2
            seen_keys.add(key)
            original = db.execute("SELECT * FROM samples WHERE image_hash=? AND sequence=?", key).fetchone()
            if original is None:
                print(f"第 {line} 行找不到对应样品", file=sys.stderr)
                return 2
            prepared.append((item, image_hash, sequence, original))
        updated = 0
        for item, image_hash, sequence, original in prepared:
            changes = {field: (item.get(label) or "").strip()
                       for label, field in CORRECTION_FIELDS.items()}
            if not any(value != original[field] for field, value in changes.items()):
                continue
            raw = changes["colony_count_raw"]
            operator, value, problem = normalize_result(raw)
            changes.update(operator=operator, numeric_value=value, unit="CFU/g",
                           review_status="待复核" if problem or not changes["sample_name"] else "已人工确认",
                           review_reason="；".join(x for x in ("样品名称空白" if not changes["sample_name"] else "", problem) if x))
            if correct_row(db, image_hash, sequence, changes):
                updated += 1
        total, review = export_all(db, output_dir)
        print(f"已修正 {updated} 行；总表 {total} 行，待复核 {review} 行")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="实验记录 OCR 批处理")
    parser.add_argument("--root", type=Path, default=ROOT, help="项目根目录")
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="识别待识别图片并导出总表")
    run.add_argument("--reprocess", action="store_true", help="重新识别待识别目录中已入库的图片，覆盖旧识别结果")
    correction = sub.add_parser("import-corrections", help="导入人工修正 CSV")
    correction.add_argument("file", type=Path)
    sub.add_parser("export", help="仅从数据库重新生成 CSV/Excel")
    args = parser.parse_args(argv)
    root = args.root.resolve()
    if args.command == "run":
        return process(root, reprocess=args.reprocess)
    if args.command == "import-corrections":
        return import_corrections(root, args.file.resolve())
    with connect(root / "输出数据" / "ocr_data.sqlite3") as db:
        total, review = export_all(db, root / "输出数据")
    print(f"已导出总表 {total} 行，待复核 {review} 行")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
