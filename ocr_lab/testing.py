"""Disposable OCR test workspace with a permanent initial recovery copy."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import tempfile
import uuid
from pathlib import Path

from .master import MASTER_NAME, clear_result_columns

STATE_NAME = ".test-state"
DATA_DIRS = ("输出数据", "待识别图片", "已识别图片")
PROMPT_NAME = "模型提示词.md"


def _hash(path: Path) -> str:
    value = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            value.update(chunk)
    return value.hexdigest()


def _remove_tree(path: Path, parent: Path) -> None:
    """Only remove a real directory strictly below its expected parent."""
    if path.is_symlink() or not path.resolve().is_relative_to(parent.resolve()) or path.resolve() == parent.resolve():
        raise ValueError(f"拒绝删除测试目录之外的路径：{path}")

    def retry_readonly(func, name, error):
        if not isinstance(error, PermissionError) or Path(name).is_symlink():
            raise error
        os.chmod(name, stat.S_IWRITE)
        func(name)

    shutil.rmtree(path, onexc=retry_readonly)


def _make_current(destination: Path, baseline: Path, prompt: Path) -> None:
    destination.mkdir()
    output = destination / "输出数据"
    output.mkdir()
    shutil.copy2(baseline, output / MASTER_NAME)
    shutil.copy2(prompt, destination / PROMPT_NAME)
    (destination / "待识别图片").mkdir()
    (destination / "已识别图片").mkdir()


def test_current(root: Path) -> Path:
    state = root.resolve() / STATE_NAME
    if state.is_symlink() or not (state / "READY.json").is_file():
        raise ValueError("测试目录尚未初始化，请先运行 test-init")
    current = state / "current"
    if current.is_symlink() or not (current / "输出数据" / MASTER_NAME).is_file():
        raise ValueError("测试工作目录不完整，请先运行 test-reset")
    return current


def initialize_test(root: Path) -> dict[str, int]:
    """Save the original state, clear the main workbook, and create a test baseline."""
    root = root.resolve()
    state = root / STATE_NAME
    if state.exists() or state.is_symlink():
        raise FileExistsError(f"测试目录已存在，不会覆盖初始快照：{state}")
    master = root / "输出数据" / MASTER_NAME
    prompt = root / PROMPT_NAME
    if not master.is_file():
        raise FileNotFoundError(f"找不到业务总表：{master}")
    if not prompt.is_file() or not prompt.read_text(encoding="utf-8").strip():
        raise ValueError(f"模型提示词不存在或为空：{prompt}")

    original_hash = _hash(master)
    stage = Path(tempfile.mkdtemp(prefix=".test-state-stage-", dir=root))
    published = False
    try:
        initial = stage / "initial"
        initial.mkdir()
        for name in DATA_DIRS:
            source = root / name
            if source.is_dir():
                shutil.copytree(source, initial / name)
            else:
                (initial / name).mkdir()
        original_copy = initial / "输出数据" / MASTER_NAME
        if _hash(original_copy) != original_hash or _hash(master) != original_hash:
            raise RuntimeError("总表在备份期间发生变化，已停止初始化")

        baseline_dir = stage / "baseline"
        baseline_dir.mkdir()
        baseline = baseline_dir / MASTER_NAME
        shutil.copy2(original_copy, baseline)
        counts = clear_result_columns(baseline)
        _make_current(stage / "current", baseline, prompt)
        (stage / "READY.json").write_text(
            json.dumps({"original_sha256": original_hash, "cleared_cells": counts}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        if _hash(master) != original_hash:
            raise RuntimeError("总表在初始化期间发生变化，已停止覆盖")

        os.replace(stage, state)
        published = True
        temporary_master = master.parent / f".ocr_clean_{uuid.uuid4().hex}.xlsx"
        try:
            shutil.copy2(state / "baseline" / MASTER_NAME, temporary_master)
            os.replace(temporary_master, master)
        except Exception:
            _remove_tree(state, root)
            raise
        finally:
            temporary_master.unlink(missing_ok=True)
        return counts
    finally:
        if not published and stage.exists():
            _remove_tree(stage, root)


def reset_test(root: Path) -> Path:
    """Replace the test run with a fresh copy and keep one prior run."""
    root = root.resolve()
    state = root / STATE_NAME
    if state.is_symlink() or not (state / "READY.json").is_file():
        raise ValueError("测试目录尚未初始化，请先运行 test-init")
    baseline = state / "baseline" / MASTER_NAME
    prompt = root / PROMPT_NAME
    if not baseline.is_file():
        raise FileNotFoundError(f"找不到测试基线：{baseline}")
    if not prompt.is_file() or not prompt.read_text(encoding="utf-8").strip():
        raise ValueError(f"模型提示词不存在或为空：{prompt}")

    stage = Path(tempfile.mkdtemp(prefix=".current-stage-", dir=state))
    old = state / f".previous-stage-{uuid.uuid4().hex}"
    current = state / "current"
    previous = state / "previous"
    try:
        staged_current = stage / "current"
        _make_current(staged_current, baseline, prompt)
        if current.is_symlink() or previous.is_symlink():
            raise ValueError("测试目录不能是符号链接")
        if previous.exists():
            _remove_tree(previous, state)
        had_current = current.exists()
        if had_current:
            os.replace(current, old)
        try:
            os.replace(staged_current, current)
        except Exception:
            if had_current:
                os.replace(old, current)
            raise
        if had_current:
            os.replace(old, previous)
        return current
    finally:
        if stage.exists():
            _remove_tree(stage, state)
