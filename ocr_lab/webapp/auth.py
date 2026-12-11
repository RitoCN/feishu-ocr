from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from datetime import datetime, timedelta, timezone
from html import escape
from pathlib import Path

from fastapi import APIRouter, Depends, Header, HTTPException
from fastapi.responses import HTMLResponse

from .config import Settings
from .database import connect, utcnow
from .feishu import FeishuApi, FeishuApiError


def _b64(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).decode("ascii").rstrip("=")


def issue_token(open_id: str, name: str, secret: str) -> str:
    header = _b64(b'{"alg":"HS256","typ":"JWT"}')
    payload = _b64(json.dumps({"sub": open_id, "name": name, "exp": int(time.time()) + 8 * 60 * 60},
                              ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    signature = _b64(hmac.new(secret.encode(), f"{header}.{payload}".encode(), hashlib.sha256).digest())
    return f"{header}.{payload}.{signature}"


def decode_token(token: str, secret: str) -> dict:
    try:
        header, payload, signature = token.split(".")
        expected = _b64(hmac.new(secret.encode(), f"{header}.{payload}".encode(), hashlib.sha256).digest())
        if not hmac.compare_digest(expected, signature):
            raise ValueError("signature")
        data = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        if int(data["exp"]) <= int(time.time()) or not data.get("sub"):
            raise ValueError("expired")
        return data
    except (ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=401, detail="登录已失效，请重新登录飞书") from exc


def current_user(authorization: str | None = Header(default=None), *, config: Settings) -> dict:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="请先登录飞书")
    user = decode_token(authorization[7:], config.signing_secret)
    if not hmac.compare_digest(user["sub"], config.pilot_open_id):
        raise HTTPException(status_code=403, detail="当前飞书用户没有试用权限")
    return user


def create_auth_router(config: Settings, db_path: Path) -> APIRouter:
    router = APIRouter(prefix="/api/auth", tags=["auth"])

    def require_user(authorization: str | None = Header(default=None)) -> dict:
        return current_user(authorization, config=config)

    @router.get("/login")
    def login() -> dict[str, str]:
        if not config.app_id or not config.app_secret:
            raise HTTPException(status_code=503, detail="飞书应用凭据尚未配置")
        state = secrets.token_urlsafe(32)
        with connect(db_path) as db:
            db.execute("INSERT INTO oauth_states(state, created_at) VALUES (?, ?)", (state, utcnow()))
        redirect_uri = config.public_base_url + "/api/auth/callback"
        try:
            url = FeishuApi(config).oauth_url(redirect_uri, state)
        except FeishuApiError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        return {"url": url}

    @router.get("/callback", response_class=HTMLResponse)
    def callback(code: str = "", state: str = "", error: str = "") -> HTMLResponse:
        if error:
            return HTMLResponse("<p>飞书授权未完成，请关闭此窗口并重试。</p>", status_code=400)
        if not code or not state:
            return HTMLResponse("<p>飞书未返回授权码，请关闭此窗口并重试。</p>", status_code=400)
        with connect(db_path) as db:
            row = db.execute("SELECT created_at FROM oauth_states WHERE state=?", (state,)).fetchone()
            db.execute("DELETE FROM oauth_states WHERE state=?", (state,))
        if row is None:
            return HTMLResponse("<p>授权状态无效或已使用，请关闭此窗口并重试。</p>", status_code=400)
        created = datetime.fromisoformat(row["created_at"])
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        age = datetime.now(timezone.utc) - created
        if age < timedelta(0) or age > timedelta(minutes=10):
            return HTMLResponse("<p>授权请求已过期，请关闭此窗口并重试。</p>", status_code=400)
        try:
            identity = FeishuApi(config).exchange_oauth_code(code)
        except FeishuApiError:
            return HTMLResponse("<p>无法验证飞书授权，请检查应用配置后重试。</p>", status_code=502)
        open_id = str(identity.get("open_id") or "")
        if open_id and not config.pilot_open_id:
            return _pilot_setup_page(open_id)
        if not open_id or not hmac.compare_digest(open_id, config.pilot_open_id):
            return HTMLResponse("<p>当前飞书账号未获试用授权，请联系项目管理员。</p>", status_code=403)
        if len(config.signing_secret) < 32:
            return HTMLResponse("<p>服务端会话密钥尚未配置，请联系项目管理员。</p>", status_code=503)
        token = issue_token(open_id, str(identity.get("name") or ""), config.signing_secret)
        origin = json.dumps(config.public_base_url, ensure_ascii=True)
        safe_token = escape(token, quote=True)
        html = ("<!doctype html><meta charset=utf-8><title>飞书登录完成</title>"
                "<p>登录完成，此窗口即将关闭。</p><script>if(window.opener){"
                f"window.opener.postMessage({{type:'ocr-auth',token:'{safe_token}'}},{origin});"
                "window.close();}</script>")
        return HTMLResponse(html)

    @router.get("/me")
    def me(user: dict = Depends(require_user)) -> dict[str, str]:
        return {"open_id": user["sub"], "name": str(user.get("name") or "")}

    return router


def auth_dependency(config: Settings):
    def dependency(authorization: str | None = Header(default=None)) -> dict:
        return current_user(authorization, config=config)
    return dependency


def _pilot_setup_page(open_id: str) -> HTMLResponse:
    safe_open_id = escape(open_id)
    html = ("<!doctype html><meta charset=utf-8><title>完成 OCR 试用配置</title>"
            "<main style='font:16px system-ui;max-width:640px;margin:48px auto;padding:0 20px'>"
            "<h2>飞书身份已确认</h2><p>将下面的 Open ID 复制到项目根目录 `.env` 的 "
            "<code>PILOT_OPEN_ID</code>，保存后重启服务，再重新登录即可开始使用。</p>"
            f"<p><code id='open-id' style='font-size:20px'>{safe_open_id}</code> "
            "<button onclick=\"navigator.clipboard.writeText(document.getElementById('open-id').innerText)\">复制</button></p>"
            "<p>本次只用于显示账号 ID，没有创建登录会话或访问多维表格。</p></main>")
    return HTMLResponse(html)
