from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import load_dotenv

from ..master import MASTER_NAME, SHEET_NAME


PROJECT_ROOT = Path(__file__).resolve().parents[2]
load_dotenv(PROJECT_ROOT / ".env")


def _path_from_env(name: str, default: Path) -> Path:
    value = os.environ.get(name, "").strip()
    path = Path(value) if value else default
    return (PROJECT_ROOT / path).resolve() if not path.is_absolute() else path.resolve()


def _int_from_env(name: str, default: int, minimum: int) -> int:
    value = os.environ.get(name, "").strip()
    if not value:
        return default
    try:
        parsed = int(value)
    except ValueError as exc:
        raise RuntimeError(f"{name} 必须是整数") from exc
    if parsed < minimum:
        raise RuntimeError(f"{name} 必须不小于 {minimum}")
    return parsed


@dataclass(frozen=True)
class Settings:
    app_id: str
    app_secret: str
    public_base_url: str
    base_token: str
    table_id: str
    api_host: str
    signing_secret: str
    data_dir: Path
    prompt_path: Path
    development_base_token: str = ""
    development_table_id: str = ""
    development_base_url: str = ""
    max_file_bytes: int = 50 * 1024 * 1024
    max_files_per_job: int = 20
    max_pdf_pages: int = 100

    def target_for(self, workflow: str) -> tuple[str, str]:
        if workflow == "colony":
            target = self.base_token, self.table_id
        elif workflow == "development":
            target = self.development_base_token, self.development_table_id
        else:
            raise ValueError("不支持的 OCR 流程")
        if not all(target):
            raise RuntimeError("尚未配置该 OCR 流程的目标 Base 和表格")
        return target


def settings() -> Settings:
    return Settings(
        app_id=os.environ.get("FEISHU_APP_ID", "").strip(),
        app_secret=os.environ.get("FEISHU_APP_SECRET", "").strip(),
        public_base_url=os.environ.get("PUBLIC_BASE_URL", "http://127.0.0.1:8000").strip().rstrip("/"),
        base_token=os.environ.get("LARK_BASE_TOKEN", "").strip(),
        table_id=os.environ.get("LARK_TABLE_ID", "").strip(),
        api_host=os.environ.get("FEISHU_API_HOST", "https://open.feishu.cn").strip().rstrip("/"),
        signing_secret=os.environ.get("SESSION_SIGNING_SECRET", "").strip(),
        data_dir=_path_from_env("OCR_DATA_DIR", PROJECT_ROOT / ".data"),
        prompt_path=_path_from_env("OCR_PROMPT_PATH", PROJECT_ROOT / "模型提示词.md"),
        development_base_token=os.environ.get("LARK_DEVELOPMENT_BASE_TOKEN", "").strip(),
        development_table_id=os.environ.get("LARK_DEVELOPMENT_TABLE_ID", "").strip(),
        development_base_url=os.environ.get("LARK_DEVELOPMENT_BASE_URL", "").strip().rstrip("/"),
        max_file_bytes=_int_from_env("OCR_MAX_FILE_BYTES", 50 * 1024 * 1024, 1),
        max_files_per_job=_int_from_env("OCR_MAX_FILES_PER_JOB", 20, 1),
        max_pdf_pages=_int_from_env("OCR_MAX_PDF_PAGES", 100, 1),
    )


def validate_runtime_config(config: Settings, workflow: str = "colony") -> None:
    required = {
        "FEISHU_APP_ID": config.app_id,
        "FEISHU_APP_SECRET": config.app_secret,
        "DASHSCOPE_API_KEY": os.environ.get("DASHSCOPE_API_KEY", "").strip(),
        "SESSION_SIGNING_SECRET": config.signing_secret,
    }
    missing = [name for name, value in required.items() if not value]
    if workflow == "colony":
        target_names = ("LARK_BASE_TOKEN", "LARK_TABLE_ID")
        target = config.base_token, config.table_id
    elif workflow == "development":
        target_names = ("LARK_DEVELOPMENT_BASE_TOKEN", "LARK_DEVELOPMENT_TABLE_ID")
        target = config.development_base_token, config.development_table_id
        if not config.development_base_url:
            missing.append("LARK_DEVELOPMENT_BASE_URL")
    else:
        raise ValueError("不支持的 OCR 流程")
    missing.extend(name for name, value in zip(target_names, target, strict=True) if not value)
    if missing:
        raise RuntimeError("缺少服务配置：" + ", ".join(missing))
    if len(config.signing_secret) < 32:
        raise RuntimeError("SESSION_SIGNING_SECRET 至少需要 32 个字符")
    public_url = urlsplit(config.public_base_url)
    local_http = public_url.scheme == "http" and public_url.hostname in {"localhost", "127.0.0.1"}
    if public_url.scheme != "https" and not local_http:
        raise RuntimeError("PUBLIC_BASE_URL 必须使用 HTTPS")
    prompt_path = PROJECT_ROOT / "开发原始记录提示词.md" if workflow == "development" else config.prompt_path
    if not prompt_path.is_file():
        raise RuntimeError(f"找不到 OCR 提示词：{prompt_path}")


def paths(config: Settings) -> tuple[Path, Path, Path]:
    files = config.data_dir / "files"
    files.mkdir(parents=True, exist_ok=True)
    return config.data_dir / "jobs.sqlite3", files, config.data_dir / MASTER_NAME


__all__ = ["PROJECT_ROOT", "SHEET_NAME", "Settings", "paths", "settings", "validate_runtime_config"]
