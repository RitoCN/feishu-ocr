from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import load_dotenv

from ..master import MASTER_NAME, SHEET_NAME
from ..publish import BASE_TOKEN, TABLE_ID


PROJECT_ROOT = Path(__file__).resolve().parents[2]
load_dotenv(PROJECT_ROOT / ".env")


@dataclass(frozen=True)
class Settings:
    app_id: str
    app_secret: str
    pilot_open_id: str
    public_base_url: str
    base_token: str
    table_id: str
    api_host: str
    signing_secret: str
    data_dir: Path
    prompt_path: Path


def settings() -> Settings:
    return Settings(
        app_id=os.environ.get("FEISHU_APP_ID", "").strip(),
        app_secret=os.environ.get("FEISHU_APP_SECRET", "").strip(),
        pilot_open_id=os.environ.get("PILOT_OPEN_ID", "").strip(),
        public_base_url=os.environ.get("PUBLIC_BASE_URL", "http://127.0.0.1:8000").strip().rstrip("/"),
        base_token=os.environ.get("LARK_BASE_TOKEN", BASE_TOKEN).strip(),
        table_id=os.environ.get("LARK_TABLE_ID", TABLE_ID).strip(),
        api_host=os.environ.get("FEISHU_API_HOST", "https://open.feishu.cn").strip().rstrip("/"),
        signing_secret=os.environ.get("SESSION_SIGNING_SECRET", "").strip(),
        data_dir=Path(os.environ.get("OCR_DATA_DIR", str(PROJECT_ROOT / ".data"))).resolve(),
        prompt_path=Path(os.environ.get("OCR_PROMPT_PATH", str(PROJECT_ROOT / "模型提示词.md"))).resolve(),
    )


def validate_runtime_config(config: Settings) -> None:
    required = {
        "FEISHU_APP_ID": config.app_id,
        "FEISHU_APP_SECRET": config.app_secret,
        "PILOT_OPEN_ID": config.pilot_open_id,
        "DASHSCOPE_API_KEY": os.environ.get("DASHSCOPE_API_KEY", "").strip(),
        "SESSION_SIGNING_SECRET": config.signing_secret,
    }
    missing = [name for name, value in required.items() if not value]
    if missing:
        raise RuntimeError("缺少服务配置：" + ", ".join(missing))
    if len(config.signing_secret) < 32:
        raise RuntimeError("SESSION_SIGNING_SECRET 至少需要 32 个字符")
    public_url = urlsplit(config.public_base_url)
    local_http = public_url.scheme == "http" and public_url.hostname in {"localhost", "127.0.0.1"}
    if public_url.scheme != "https" and not local_http:
        raise RuntimeError("PUBLIC_BASE_URL 必须使用 HTTPS")
    if not config.prompt_path.is_file():
        raise RuntimeError(f"找不到 OCR 提示词：{config.prompt_path}")


def paths(config: Settings) -> tuple[Path, Path, Path]:
    files = config.data_dir / "files"
    files.mkdir(parents=True, exist_ok=True)
    return config.data_dir / "jobs.sqlite3", files, config.data_dir / MASTER_NAME


__all__ = ["PROJECT_ROOT", "SHEET_NAME", "Settings", "paths", "settings", "validate_runtime_config"]
