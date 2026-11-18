"""Command line entry point for matching two OCR results to the lab master."""

from __future__ import annotations

import argparse
import hashlib
import os
import shutil
import sys
from pathlib import Path

from .records import ExtractionError, build_rows, parse_model_json
from .master import MASTER_NAME, apply_results, write_audit
from .model import ModelError, recognize, recognize_bytes
from .pdf import read_pages
from .store import connect, mark_processed, processed, save_failure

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


def process(root: Path) -> int:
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
    ok = skipped = failed = 0
    with connect(output / "ocr_runs.sqlite3") as db:
        file_work: list[tuple[Path, str, list[str]]] = []
        seen_hashes: set[str] = set()
        for path in files:
            try:
                image_hash = digest(path)
                if image_hash in seen_hashes:
                    skipped += 1
                    continue
                seen_hashes.add(image_hash)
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
            for identity, source_name, image, mime in work:
                if processed(db, identity):
                    skipped += 1
                    continue
                try:
                    response = recognize_bytes(image, mime, prompt) if image is not None else recognize(path, prompt)
                    rows = build_rows(parse_model_json(response))
                    for row in rows:
                        row["source_name"] = source_name
                    pending.append((identity, source_name, rows))
                    file_identities.append(identity)
                    print(f"已识别：{source_name}，{len(rows)} 条样品")
                except (ModelError, ExtractionError, OSError, ValueError, KeyError, PermissionError) as exc:
                    save_failure(db, source_name, identity, str(exc))
                    failures.append(failure_audit(source_name, str(exc)))
                    print(f"处理失败：{source_name}: {exc}", file=sys.stderr)
                    failed += 1
                    file_failed = True
            if not file_failed:
                file_work.append((path, image_hash, file_identities))
        if pending:
            try:
                audit = apply_results(master, [row for _, _, rows in pending for row in rows],
                                      output / "本次OCR核对清单.csv")
                write_audit(output / "本次OCR异常清单.csv",
                            [row for row in audit if row["_exception"]] + failures)
            except (OSError, ValueError, KeyError, PermissionError) as exc:
                print(f"总表或清单写入失败：{exc}", file=sys.stderr)
                failed += len(pending)
                file_work.clear()
            else:
                for identity, source_name, _ in pending:
                    mark_processed(db, identity, source_name)
                ok = len(pending)
        elif failures:
            write_audit(output / "本次OCR核对清单.csv", [])
            write_audit(output / "本次OCR异常清单.csv", failures)
        for path, image_hash, identities in file_work:
            if all(processed(db, identity) for identity in identities):
                try:
                    archive_image(path, archive, image_hash)
                except OSError as exc:
                    save_failure(db, path.name, image_hash, f"归档失败：{exc}")
                    print(f"归档失败：{path.name}: {exc}", file=sys.stderr)
                    failed += 1
    print(f"完成：成功 {ok} 页/图，跳过 {skipped} 页/图，失败 {failed} 页/图；核对 {len(audit)} 行")
    return 1 if failed else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="实验室细菌和真菌结果 OCR 回填")
    parser.add_argument("--root", type=Path, default=ROOT, help="项目根目录")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("run", help="识别新图片并更新业务总表")
    args = parser.parse_args(argv)
    return process(args.root.resolve())


if __name__ == "__main__":
    raise SystemExit(main())
