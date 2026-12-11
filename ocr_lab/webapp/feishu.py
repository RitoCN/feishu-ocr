from __future__ import annotations

import threading
import time
from typing import Any
from urllib.parse import quote, urlencode

import requests

from .config import Settings


class FeishuApiError(RuntimeError):
    pass


class FeishuApi:
    """Small server-side Bitable client authenticated with the configured app."""

    MATCH_FIELDS = ("单号", "样品序号", "样品名称", "细菌总数", "真菌总数")

    def __init__(self, config: Settings, session: requests.Session | None = None):
        self.config = config
        self.session = session or requests.Session()
        self._token = ""
        self._token_expires = 0.0
        self._token_lock = threading.Lock()
        self._app_token = ""
        self._app_token_expires = 0.0
        self._app_token_lock = threading.Lock()

    def _decode(self, response: requests.Response) -> dict[str, Any]:
        try:
            payload = response.json()
        except ValueError as exc:
            raise FeishuApiError("飞书 API 返回无效 JSON") from exc
        if not isinstance(payload, dict):
            raise FeishuApiError("飞书 API 返回格式异常")
        if response.status_code >= 400:
            code = payload.get("code", response.status_code)
            raise FeishuApiError(f"飞书 API 请求失败（代码 {code}）")
        if payload.get("code", 0) != 0:
            raise FeishuApiError(f"飞书 API 请求失败（代码 {payload.get('code')}）")
        data = payload.get("data")
        if isinstance(data, dict) and data:
            return data
        # Authentication endpoints return their fields at the top level,
        # while most Bitable endpoints wrap them in ``data``.
        return {key: value for key, value in payload.items() if key not in {"code", "msg"}}

    def _raw_request(self, method: str, url: str, **kwargs: Any) -> dict[str, Any]:
        error: Exception | None = None
        for attempt in range(4):
            try:
                response = self.session.request(method, url, timeout=30, **kwargs)
                if response.status_code == 429 or response.status_code >= 500:
                    if attempt == 3:
                        return self._decode(response)
                    delay = response.headers.get("Retry-After", "")
                    try:
                        pause = min(30, max(1, float(delay))) if delay else 2 ** attempt
                    except ValueError:
                        pause = 2 ** attempt
                    time.sleep(pause)
                    continue
                return self._decode(response)
            except requests.RequestException as exc:
                error = exc
                if attempt < 3:
                    time.sleep(2 ** attempt)
        raise FeishuApiError("飞书 API 网络请求失败") from error

    def _tenant_token(self) -> str:
        with self._token_lock:
            if self._token and time.monotonic() < self._token_expires:
                return self._token
            url = self.config.api_host + "/open-apis/auth/v3/tenant_access_token/internal"
            data = self._raw_request("POST", url, json={"app_id": self.config.app_id,
                                                        "app_secret": self.config.app_secret})
            token = str(data.get("tenant_access_token") or "")
            if not token:
                raise FeishuApiError("飞书应用未返回 tenant_access_token")
            self._token = token
            self._token_expires = time.monotonic() + max(60, int(data.get("expire", 7200)) - 60)
            return token

    def _app_access_token(self) -> str:
        with self._app_token_lock:
            if self._app_token and time.monotonic() < self._app_token_expires:
                return self._app_token
            url = self.config.api_host + "/open-apis/auth/v3/app_access_token/internal"
            data = self._raw_request("POST", url, json={"app_id": self.config.app_id,
                                                        "app_secret": self.config.app_secret})
            token = str(data.get("app_access_token") or "")
            if not token:
                raise FeishuApiError("飞书应用未返回 app_access_token")
            self._app_token = token
            self._app_token_expires = time.monotonic() + max(60, int(data.get("expire", 7200)) - 60)
            return token

    def _api(self, method: str, path: str, *, params: dict | None = None,
             body: dict | None = None) -> dict[str, Any]:
        url = self.config.api_host + "/open-apis/bitable/v1/apps/" + self.config.base_token + "/tables/" + self.config.table_id + path
        for attempt in range(2):
            token = self._tenant_token()
            try:
                return self._raw_request(method, url, params=params, json=body,
                                         headers={"Authorization": f"Bearer {token}"})
            except FeishuApiError as exc:
                if attempt == 0 and "99991663" in str(exc):
                    with self._token_lock:
                        self._token = ""
                        self._token_expires = 0
                    continue
                raise
        raise FeishuApiError("飞书授权失败")

    def list_fields(self) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        page_token = ""
        while True:
            params: dict[str, Any] = {"page_size": 100}
            if page_token:
                params["page_token"] = page_token
            data = self._api("GET", "/fields", params=params)
            fields = data.get("items") or []
            if not isinstance(fields, list):
                raise FeishuApiError("飞书字段列表格式异常")
            result.extend(fields)
            if not data.get("has_more"):
                return result
            page_token = str(data.get("page_token") or "")
            if not page_token:
                raise FeishuApiError("飞书字段分页缺少 page_token")

    def validate_schema(self) -> None:
        fields = self.list_fields()
        by_name: dict[str, list[dict[str, Any]]] = {}
        for field in fields:
            by_name.setdefault(str(field.get("field_name") or ""), []).append(field)
        required = ("单号", "样品序号", "样品名称", "细菌总数", "真菌总数", "细菌总数-ocr", "真菌总数-ocr")
        missing = [name for name in required if len(by_name.get(name, [])) != 1]
        if missing:
            raise FeishuApiError("目标表字段缺失或重名：" + "、".join(missing))
        for name in ("细菌总数-ocr", "真菌总数-ocr"):
            field_type = by_name[name][0].get("type")
            if field_type not in (1, "1", "text", "TEXT"):
                raise FeishuApiError(f"字段“{name}”不是文本字段")

    def list_records(self) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        page_token = ""
        while True:
            params: dict[str, Any] = {"page_size": 500}
            if page_token:
                params["page_token"] = page_token
            data = self._api("GET", "/records", params=params)
            items = data.get("items") or []
            if not isinstance(items, list):
                raise FeishuApiError("飞书记录分页格式异常")
            result.extend(self._normalize_match_fields(item) for item in items)
            if not data.get("has_more"):
                return result
            page_token = str(data.get("page_token") or "")
            if not page_token:
                raise FeishuApiError("飞书记录分页缺少 page_token")

    def get_record(self, record_id: str) -> dict[str, Any]:
        data = self._api("GET", "/records/" + quote(record_id, safe=""))
        record = data.get("record") or {}
        if not isinstance(record, dict):
            raise FeishuApiError("飞书记录详情格式异常")
        return self._normalize_match_fields(record)

    @classmethod
    def _normalize_match_fields(cls, record: dict[str, Any]) -> dict[str, Any]:
        """Unwrap Bitable cell values for the fields used by OCR matching."""
        normalized = dict(record)
        fields = record.get("fields")
        if not isinstance(fields, dict):
            return normalized
        normalized_fields = dict(fields)
        for name in cls.MATCH_FIELDS:
            value = normalized_fields.get(name)
            if isinstance(value, list):
                if value and all(isinstance(item, dict) and "text" in item for item in value):
                    normalized_fields[name] = "".join(str(item.get("text") or "") for item in value)
                elif len(value) == 1:
                    normalized_fields[name] = value[0]
                elif not value:
                    normalized_fields[name] = ""
        normalized["fields"] = normalized_fields
        return normalized

    def batch_update(self, records: list[dict[str, Any]]) -> None:
        self._api("POST", "/records/batch_update", body={"records": records})

    def oauth_url(self, redirect_uri: str, state: str) -> str:
        query = urlencode({"app_id": self.config.app_id, "redirect_uri": redirect_uri,
                           "response_type": "code", "state": state})
        return self.config.api_host + "/open-apis/authen/v1/authorize?" + query

    def exchange_oauth_code(self, code: str) -> dict[str, Any]:
        url = self.config.api_host + "/open-apis/authen/v1/oidc/access_token"
        payload = self._raw_request("POST", url,
                                    headers={"Authorization": f"Bearer {self._app_access_token()}"},
                                    json={"grant_type": "authorization_code", "code": code})
        open_id = payload.get("open_id")
        if not open_id:
            user_url = self.config.api_host + "/open-apis/authen/v1/user_info"
            user = self._raw_request("GET", user_url,
                                     headers={"Authorization": f"Bearer {payload.get('access_token', '')}"})
            open_id = user.get("open_id")
            payload["name"] = user.get("name") or user.get("en_name") or ""
        payload["open_id"] = open_id
        return payload
