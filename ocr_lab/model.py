from __future__ import annotations

import base64
import json
import os
import time
import urllib.error
import urllib.request
from pathlib import Path

DEFAULT_BASE_URL = "https://cn-beijing.maas.qianwenaiapi.com/compatible-mode/v1"
DEFAULT_MODEL = "qwen3.5-ocr"


class ModelError(RuntimeError):
    pass


def image_data_url(image: bytes, mime_type: str) -> str:
    return f"data:{mime_type};base64," + base64.b64encode(image).decode("ascii")


def recognize(path: Path, prompt: str) -> str:
    mime_type = "image/png" if path.suffix.lower() == ".png" else "image/jpeg"
    return recognize_bytes(path.read_bytes(), mime_type, prompt)


def recognize_bytes(image: bytes, mime_type: str, prompt: str) -> str:
    key = os.environ.get("DASHSCOPE_API_KEY", "").strip()
    if not key:
        raise ModelError("未设置 DASHSCOPE_API_KEY 环境变量")
    base_url = os.environ.get("DASHSCOPE_BASE_URL", DEFAULT_BASE_URL).rstrip("/")
    model = os.environ.get("DASHSCOPE_MODEL", DEFAULT_MODEL)
    payload = {
        "model": model,
        "messages": [{
            "role": "user",
            "content": [
                {"type": "image_url", "image_url": {"url": image_data_url(image, mime_type)}},
                {"type": "text", "text": prompt},
            ],
        }],
    }
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        base_url + "/chat/completions",
        data=body,
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        method="POST",
    )
    for attempt in range(3):
        try:
            with urllib.request.urlopen(request, timeout=120) as response:
                result = json.load(response)
            content = result["choices"][0]["message"]["content"]
            if isinstance(content, list):
                content = "\n".join(part.get("text", "") for part in content if isinstance(part, dict))
            if not isinstance(content, str) or not content.strip():
                raise ModelError("模型返回空内容")
            return content
        except urllib.error.HTTPError as exc:
            details = exc.read(800).decode("utf-8", "replace")
            if exc.code in (429, 500, 502, 503, 504) and attempt < 2:
                time.sleep(2 ** attempt)
                continue
            raise ModelError(f"模型接口 HTTP {exc.code}: {details}") from exc
        except (urllib.error.URLError, TimeoutError) as exc:
            if attempt < 2:
                time.sleep(2 ** attempt)
                continue
            raise ModelError(f"模型接口连接失败: {exc}") from exc
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            raise ModelError(f"模型响应格式异常: {exc}") from exc
    raise ModelError("模型调用失败")
