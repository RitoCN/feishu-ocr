"""Command line entry point for matching two OCR results to the lab master."""

from __future__ import annotations

import argparse
import hashlib
import os
import shutil
import sys
from datetime import datetime
from pathlib import Path

from .records import ExtractionError, build_rows, missing_rows, parse_model_json
from .master import MASTER_NAME, apply_results, normalized_form, write_audit, write_operator_report
from .model import ModelError, recognize, recognize_bytes
from .pdf import read_pages
from .review import is_blank_scan, needs_review, review_page
from .store import connect, mark_processed, processed, save_failure
from .testing import initialize_test, reset_test, test_current
from .sync import SyncError, sync_master
from .publish import PublishError, publish_results
from .worklock import workspace_lock

ROOT = Path(__file__).resolve().parent.parent
INPUT_TYPES = {".jpg", ".jpeg", ".png", ".pdf"}


def digest(path: Path) -> str:
    result = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            result.update(block)
    return result.hexdigest()


def page_digest(pdf_hash: str, page_number: int) -> str:
    return hashlib.sha256(f"{pdf_hash}:page:{page_number}".encode("ascii")).hexdigest()


def archive_image(path: Path, archive_dir: Path, image_hash: str) -> Path:
    archive_dir.mkdir(parents=True, exist_ok=True)
    target = archive_dir / f"{image_hash}{path.suffix.lower()}"
    if target.exists():
        if digest(target) == image_hash:
            if path.resolve() != target.resolve():
                path.unlink()
            return target
        raise FileExistsError(f"归档文件名冲突：{target}")
    shutil.move(str(path), str(target))
    return target


def failure_audit(source_name: str, reason: str) -> dict:
    return {"来源图片": source_name, "单号(OCR)": "", "样品序号(OCR)": "",
            "样品名称(OCR)": "", "总表行号": "", "样品名称(总表)": "",
            "原细菌总数": "", "新细菌总数": "", "原真菌总数": "",
            "新真菌总数": "", "处理状态": f"识别失败，未写入：{reason}", "_exception": True}


def detailed_log_paths(output: Path) -> tuple[Path, Path]:
    log_dir = output / "日志"
    log_dir.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    return (log_dir / f"核对详情_{timestamp}.csv",
            log_dir / f"异常详情_{timestamp}.csv")


def archive_legacy_reports(output: Path) -> None:
    """Move the previous separate operator CSVs aside so only the workbook is current."""
    legacy = [output / "本次OCR核对清单.csv", output / "本次OCR异常清单.csv"]
    existing = [path for path in legacy if path.is_file()]
    if not existing:
        return
    log_dir = output / "日志"
    log_dir.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    for path in existing:
        archived = log_dir / f"旧版_{path.stem}_{timestamp}.csv"
        try:
            shutil.move(str(path), str(archived))
        except OSError as exc:
            print(f"无法归档旧版清单 {path.name}: {exc}", file=sys.stderr)


def process(root: Path, publish: bool = False) -> int:
    print("OCR：开始识别待处理文件", flush=True)
    incoming = root / "待识别图片"
    archive = root / "已识别图片"
    output = root / "输出数据"
    master = output / MASTER_NAME
    incoming.mkdir(exist_ok=True)
    files = sorted(p for p in incoming.iterdir() if p.is_file() and p.suffix.lower() in INPUT_TYPES)
    if not master.is_file():
        print(f"找不到业务总表：{master}", file=sys.stderr)
        return 2
    if files and not os.environ.get("DASHSCOPE_API_KEY", "").strip():
        print("未设置 DASHSCOPE_API_KEY，未调用模型", file=sys.stderr)
        return 2
    prompt = (root / "模型提示词.md").read_text(encoding="utf-8")
    if not prompt.strip():
        print("模型提示词.md 为空", file=sys.stderr)
        return 2
    audit: list[dict] = []
    failures: list[dict] = []
    pending: list[tuple[str, str, list[dict]]] = []
    ok = failed = 0
    with connect(output / "ocr_runs.sqlite3") as db:
        file_work: list[tuple[Path, str, list[str]]] = []
        for path in files:
            try:
                image_hash = digest(path)
                if path.suffix.lower() == ".pdf":
                    pages = read_pages(path)
                    work = [(page_digest(image_hash, page.number), f"{path.name}#第{page.number}页",
                             page.image, page.mime_type) for page in pages]
                else:
                    work = [(image_hash, path.name, None, None)]
            except (OSError, ValueError, RuntimeError) as exc:
                save_failure(db, path.name, "", f"读取输入失败：{exc}")
                failures.append(failure_audit(path.name, f"读取输入失败：{exc}"))
                print(f"读取输入失败：{path.name}: {exc}", file=sys.stderr)
                failed += 1
                continue
            file_failed = False
            file_identities: list[str] = []
            form = ""
            form_key = ""
            expected_count = None
            last_sequence = 0
            form_rows: dict[str, list[dict]] = {}
            form_counts: dict[str, int] = {}
            form_sources: dict[str, str] = {}
            form_names: dict[str, str] = {}
            file_pending: list[tuple[str, str, list[dict]]] = []
            for identity, source_name, image, mime in work:
                try:
                    if image is not None and is_blank_scan(image):
                        file_identities.append(identity)
                        file_pending.append((identity, source_name, []))
                        print(f"空白页跳过：{source_name}")
                        continue
                    response = recognize_bytes(image, mime, prompt) if image is not None else recognize(path, prompt)
                    data = parse_model_json(response)
                    rows = build_rows(data)
                    header = data.get("header") if isinstance(data.get("header"), dict) else {}
                    page_form = str(header.get("form_number") or "").strip()
                    page_key = normalized_form(page_form)
                    count_text = str(header.get("sample_count") or "").strip()
                    page_count = int(count_text) if count_text.isdecimal() and 0 < int(count_text) <= 200 else None
                    if image is not None:
                        if page_form:
                            if page_key != form_key:
                                form = page_form
                                form_key = page_key
                                expected_count = page_count
                                last_sequence = 0
                            elif page_count is not None and expected_count is None:
                                expected_count = page_count
                            if rows and (min(row["sequence"] for row in rows) != last_sequence + 1 or
                                         (expected_count is not None and max(row["sequence"] for row in rows) > expected_count)):
                                for row in rows:
                                    row["match_issue"] = "单据序号不连续或超出样品总数，未写入"
                                    row["skip_write"] = True
                        elif form and rows:
                            first = min(row["sequence"] for row in rows)
                            if first == last_sequence + 1 and (expected_count is None or max(row["sequence"] for row in rows) <= expected_count):
                                for row in rows:
                                    row["form_number"] = form
                            else:
                                for row in rows:
                                    row["match_issue"] = "续页序号不连续或超出单据总数，未写入"
                                    row["skip_write"] = True
                        elif rows:
                            for row in rows:
                                row["match_issue"] = "续页缺少可继承单号，未写入"
                                row["skip_write"] = True
                        if form and rows and all(normalized_form(row["form_number"]) == form_key and not row["skip_write"] for row in rows):
                            last_sequence = max(row["sequence"] for row in rows)
                            form_rows.setdefault(form_key, []).extend(rows)
                            form_sources[form_key] = source_name
                            form_names[form_key] = form
                            if expected_count is not None:
                                form_counts[form_key] = expected_count
                        if rows and any(needs_review(row) for row in rows):
                            review_page(image, rows)
                    for row in rows:
                        row["source_name"] = source_name
                    file_pending.append((identity, source_name, rows))
                    file_identities.append(identity)
                    print(f"已识别：{source_name}，{len(rows)} 条样品")
                except (ModelError, ExtractionError, OSError, ValueError, KeyError, PermissionError) as exc:
                    save_failure(db, source_name, identity, str(exc))
                    failures.append(failure_audit(source_name, str(exc)))
                    print(f"处理失败：{source_name}: {exc}", file=sys.stderr)
                    failed += 1
                    file_failed = True
            if not file_failed and path.suffix.lower() == ".pdf":
                for key, expected in form_counts.items():
                    seen = {row["sequence"] for row in form_rows.get(key, [])}
                    missing = missing_rows(form_names[key], expected, seen, form_sources[key])
                    if missing:
                        for _, source_name, rows in file_pending:
                            if source_name == form_sources[key]:
                                rows.extend(missing)
                                break
            for identity, _, rows in file_pending:
                for row in rows:
                    row["_source_identity"] = identity
            if not file_failed or path.suffix.lower() != ".pdf":
                pending.extend(file_pending)
            if not file_failed:
                file_work.append((path, image_hash, file_identities))
        if pending:
            try:
                detailed_review, detailed_exceptions = detailed_log_paths(output)
                archive_legacy_reports(output)
                audit = apply_results(master, [row for _, _, rows in pending for row in rows],
                                      detailed_review)
                exception_rows = [row for row in audit if row["_exception"]] + failures
                write_audit(detailed_exceptions, exception_rows)
                write_operator_report(output / "本次OCR核对清单.xlsx", audit + failures)
            except (OSError, ValueError, KeyError, PermissionError) as exc:
                print(f"总表或清单写入失败：{exc}", file=sys.stderr)
                failed += len(pending)
                file_work.clear()
            else:
                try:
                    if publish:
                        publish_results(audit, root)
                except (PublishError, SyncError, OSError, ValueError) as exc:
                    print(f"飞书回传失败：{exc}；待处理图片已保留，可重试", file=sys.stderr)
                    failed += len(pending)
                    file_work.clear()
                else:
                    for identity, source_name, _ in pending:
                        mark_processed(db, identity, source_name)
                    ok = len(pending)
        elif failures:
            detailed_review, detailed_exceptions = detailed_log_paths(output)
            archive_legacy_reports(output)
            write_audit(detailed_review, [])
            write_audit(detailed_exceptions, failures)
            write_operator_report(output / "本次OCR核对清单.xlsx", failures)
        for path, image_hash, identities in file_work:
            if all(processed(db, identity) for identity in identities):
                try:
                    archive_image(path, archive, image_hash)
                except OSError as exc:
                    save_failure(db, path.name, image_hash, f"归档失败：{exc}")
                    print(f"归档失败：{path.name}: {exc}", file=sys.stderr)
                    failed += 1
    print(f"完成：本轮处理 {ok} 页/图，失败 {failed} 页/图；核对 {len(audit)} 行")
    return 1 if failed else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="实验室细菌和真菌结果 OCR 回填")
    parser.add_argument("--root", type=Path, default=ROOT, help="项目根目录")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("run", help="识别新图片并更新业务总表")
    commands.add_parser("sync-master", help="从飞书更新本地业务总表")
    commands.add_parser("gui", help="打开桌面 OCR 工具")
    commands.add_parser("web", help="启动多维表格扩展脚本后端 API")
    commands.add_parser("test-init", help="备份现有数据、清空总表结果并建立测试基线")
    commands.add_parser("test-reset", help="保存上一轮测试并重建干净测试目录")
    commands.add_parser("test-run", help="仅在独立测试目录识别图片")
    args = parser.parse_args(argv)
    root = args.root.resolve()
    try:
        if args.command == "gui":
            from .gui import launch

            return launch(root)
        if args.command == "web":
            import uvicorn

            uvicorn.run("ocr_lab.webapp.app:app", host=os.environ.get("OCR_WEB_HOST", "127.0.0.1"),
                        port=int(os.environ.get("OCR_WEB_PORT", "8000")), reload=False)
            return 0
        if args.command == "test-init":
            counts = initialize_test(root)
            print("测试基线已建立；总表清空：" + "，".join(f"{name} {count} 格" for name, count in counts.items()))
            print(f"原始快照：{root / '.test-state' / 'initial'}")
            print(f"测试图片请放入：{root / '.test-state' / 'current' / '待识别图片'}")
            return 0
        if args.command == "test-reset":
            current = reset_test(root)
            print(f"已重置测试目录：{current}")
            print(f"上一轮快照：{root / '.test-state' / 'previous'}")
            return 0
        if args.command == "test-run":
            with workspace_lock(test_current(root)):
                return process(test_current(root))
        with workspace_lock(root):
            sync_master(root)
            return 0 if args.command == "sync-master" else process(root, publish=True)
    except (OSError, ValueError, RuntimeError, SyncError) as exc:
        print(f"操作失败：{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
