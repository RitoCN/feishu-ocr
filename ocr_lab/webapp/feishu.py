from __future__ import annotations

import json
import threading
import time
from typing import Any, Iterator
from urllib.parse import quote, urlencode

import requests

from .config import Settings


class FeishuApiError(RuntimeError):
    def __init__(self, message: str, *, code: int | str | None = None):
        super().__init__(message)
        self.code = code


class FeishuApi:
    """Small server-side Bitable client authenticated with the configured app."""

    MATCH_FIELDS = ("单号", "样品序号", "样品名称", "细菌总数", "真菌总数")

    def __init__(self, config: Settings, session: requests.Session | None = None, *,
                 base_token: str | None = None, table_id: str | None = None):
        self.config = config
        self.session = session or requests.Session()
        self.base_token = base_token or config.base_token
        self.table_id = table_id or config.table_id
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
        code = payload.get("code", 0)
        if response.status_code >= 400 or code != 0:
            code = code or response.status_code
            raise FeishuApiError(f"飞书 API 请求失败（代码 {code}）", code=code)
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
            except FeishuApiError as exc:
                if method != "GET" or str(exc.code) != "1254607" or attempt == 3:
                    raise
                time.sleep(2 ** attempt)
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
        url = self.config.api_host + "/open-apis/bitable/v1/apps/" + self.base_token + "/tables/" + self.table_id + path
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

    def validate_development_schema(self) -> dict[str, Any]:
        try:
            fields = self.list_fields()
        except FeishuApiError as exc:
            if str(exc.code) == "1254302":
                raise FeishuApiError(
                    "OCR 应用无权读取「开发原始记录」表。请由 Base 管理员授予该应用读取字段及新增记录的权限（代码 1254302）。",
                    code=exc.code,
                ) from exc
            raise
        by_name: dict[str, list[dict[str, Any]]] = {}
        for field in fields:
            by_name.setdefault(str(field.get("field_name") or ""), []).append(field)

        expected = {
            "名称": 1, "日期": 5, "天气": 1, "温度": 1, "空气流通状况": 1,
            "相对湿度": 2, "地点": 3, "操作员": 11, "参加人员": 11,
            "试验目的": 1, "实验条件": 1, "实验过程": 1, "实验结论": 1, "备注": 1,
        }
        aliases = {"温度": "温度（℃）", "相对湿度": "相对湿度（%）"}
        field_names = {name: name if name in by_name else aliases.get(name, name) for name in expected}
        missing = [actual for actual in field_names.values() if len(by_name.get(actual, [])) != 1]
        if missing:
            raise FeishuApiError("开发原始记录目标表字段缺失或重名：" + "、".join(missing))
        for name, field_type in expected.items():
            actual_name = field_names[name]
            actual_type = by_name[actual_name][0].get("type")
            if str(actual_type) != str(field_type):
                raise FeishuApiError(f"字段“{actual_name}”类型不正确，无法安全写入")
        location_field = by_name["地点"][0]
        options = ((location_field.get("property") or {}).get("options") or [])
        places = [str(option.get("name") or "") for option in options if isinstance(option, dict)]
        if not places:
            raise FeishuApiError("字段“地点”没有可选择的现有选项")
        return {"places": places, "field_names": field_names}

    def create_record(self, fields: dict[str, Any], client_token: str) -> dict[str, Any]:
        data = self._api("POST", "/records", params={"client_token": client_token, "user_id_type": "open_id"},
                         body={"fields": fields})
        record = data.get("record")
        if not isinstance(record, dict):
            raise FeishuApiError("飞书新增记录未返回记录 ID")
        record_id = str(record.get("record_id") or record.get("id") or "")
        if not record_id:
            raise FeishuApiError("飞书新增记录未返回记录 ID")
        return {"record_id": record_id, "record": record}

    def _contact_pages(self, path: str, params: dict[str, Any]) -> Iterator[dict[str, Any]]:
        page_token = ""
        while True:
            page_params = {**params, "page_size": 100, "user_id_type": "open_id"}
            if page_token:
                page_params["page_token"] = page_token
            data = self._contact_get(path, page_params)
            yield data
            if not data.get("has_more"):
                return
            page_token = str(data.get("page_token") or "")
            if not page_token:
                raise FeishuApiError("飞书通讯录分页缺少 page_token")

    def _contact_get(self, path: str, params: dict[str, Any]) -> dict[str, Any]:
        return self._raw_request("GET", self.config.api_host + "/open-apis/contact/v3" + path,
                                 params=params, headers={"Authorization": f"Bearer {self._tenant_token()}"})

    def _department_users(self, department_id: str) -> list[dict[str, Any]]:
        params = {"department_id": department_id, "department_id_type": "open_department_id"}
        result = []
        for page in self._contact_pages("/users", params):
            items = page.get("items", [])
            if not isinstance(items, list):
                raise FeishuApiError("飞书通讯录格式异常")
            result.extend(items)
        return result

    def list_users(self) -> list[dict[str, str]]:
        try:
            people = self._department_users("0")
        except FeishuApiError as exc:
            if str(exc.code) != "40004":
                raise
            people = []
            user_ids: set[str] = set()
            department_ids: set[str] = set()
            for scope in self._contact_pages("/scopes", {"department_id_type": "open_department_id"}):
                user_ids.update(scope.get("user_ids") or [])
                department_ids.update(scope.get("department_ids") or [])
            for department_id in sorted(department_ids - {"0"}):
                people.extend(self._department_users(department_id))
            listed_ids = {person.get("open_id") for person in people if isinstance(person, dict)}
            for user_id in sorted(user_ids - listed_ids):
                profile = self._contact_get("/users/" + quote(user_id, safe=""), {"user_id_type": "open_id"})
                people.append(profile.get("user"))

        result: dict[str, dict[str, str]] = {}
        for person in people:
            if not isinstance(person, dict):
                continue
            open_id = str(person.get("open_id") or "")
            name = str(person.get("name") or person.get("en_name") or "")
            if open_id and name:
                result[open_id] = {"open_id": open_id, "name": name,
                                   "email": str(person.get("email") or ""),
                                   "employee_no": str(person.get("employee_no") or "")}
        return list(result.values())

    def list_records(self) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        params = {"page_size": 500, "field_names": json.dumps(self.MATCH_FIELDS, ensure_ascii=False)}
        seen_tokens: set[str] = set()
        page_token = ""
        while True:
            page_params = dict(params)
            if page_token:
                page_params["page_token"] = page_token
            try:
                data = self._api("GET", "/records", params=page_params)
            except FeishuApiError as exc:
                raise FeishuApiError(f"读取飞书菌落总数表记录失败（第 {len(seen_tokens) + 1} 页）：{exc}",
                                     code=exc.code) from exc
            items = data.get("items") or []
            if not isinstance(items, list):
                raise FeishuApiError("飞书记录分页格式异常")
            result.extend(self._normalize_match_fields(item) for item in items)
            if not data.get("has_more"):
                return result
            page_token = str(data.get("page_token") or "")
            if not page_token or page_token in seen_tokens:
                raise FeishuApiError("飞书返回的分页标识缺失或重复，无法完整读取记录")
            seen_tokens.add(page_token)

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
