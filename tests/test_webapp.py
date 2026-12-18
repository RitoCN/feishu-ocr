from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import fitz
from fastapi import HTTPException
from fastapi.testclient import TestClient

from ocr_lab.webapp.app import create_app
from ocr_lab.webapp.auth import current_user, decode_token, issue_token
from ocr_lab.webapp.config import Settings
from ocr_lab.webapp.database import initialize
from ocr_lab.webapp.database import connect
from ocr_lab.webapp.development import (_record_fields, _save_page, confirm_development_groups,
                                        get_development_drafts, submit_development_drafts,
                                        update_development_draft)
from ocr_lab.webapp.feishu import FeishuApi
from ocr_lab.webapp.jobs import claim_next_job, create_job, get_job, list_jobs
from ocr_lab.webapp.matching import match_results
from ocr_lab.webapp.processor import JobProcessingError, _writeback


class _Response:
    status_code = 200
    headers: dict[str, str] = {}

    def __init__(self, payload: dict):
        self.payload = payload

    def json(self) -> dict:
        return self.payload


class _OAuthSession:
    def __init__(self):
        self.calls: list[tuple[str, str, dict]] = []

    def request(self, method: str, url: str, **kwargs) -> _Response:
        self.calls.append((method, url, kwargs))
        if url.endswith("/auth/v3/app_access_token/internal"):
            return _Response({"code": 0, "data": {"app_access_token": "app-token", "expire": 7200}})
        if url.endswith("/authen/v1/oidc/access_token"):
            return _Response({"code": 0, "data": {"access_token": "user-token"}})
        if url.endswith("/authen/v1/user_info"):
            return _Response({"code": 0, "data": {"open_id": "ou_pilot", "name": "Pilot"}})
        raise AssertionError(f"Unexpected request: {url}")


class _FlatOAuthSession(_OAuthSession):
    def request(self, method: str, url: str, **kwargs) -> _Response:
        self.calls.append((method, url, kwargs))
        if url.endswith("/auth/v3/app_access_token/internal"):
            return _Response({"code": 0, "msg": "ok", "app_access_token": "app-token", "expire": 7200})
        if url.endswith("/authen/v1/oidc/access_token"):
            return _Response({"code": 0, "msg": "ok", "access_token": "user-token", "open_id": "ou_pilot"})
        raise AssertionError(f"Unexpected request: {url}")


class _RecordsSession:
    def __init__(self):
        self.record_pages = 0
        self.calls: list[tuple[str, str, dict]] = []

    def request(self, method: str, url: str, **kwargs) -> _Response:
        self.calls.append((method, url, kwargs))
        if url.endswith("/auth/v3/tenant_access_token/internal"):
            return _Response({"code": 0, "data": {"tenant_access_token": "tenant-token", "expire": 7200}})
        if url.endswith("/tables/table/records"):
            self.record_pages += 1
            if self.record_pages == 1:
                return _Response({"code": 0, "data": {"items": [{"record_id": "rec1", "fields": {
                    "单号": [{"text": "2026-DM-3238", "type": "text"}],
                    "样品序号": [6],
                    "样品名称": [{"text": "1974-10-27", "type": "text"}],
                    "细菌总数": [{"text": "<10", "type": "text"}],
                }}],
                                                          "has_more": True, "page_token": "cursor-2"}})
            return _Response({"code": 0, "data": {"items": [{"record_id": "rec2"}], "has_more": False}})
        raise AssertionError(f"Unexpected request: {url}")


class _WriteApi:
    def __init__(self):
        self.records = {"rec1": {"record_id": "rec1", "fields": {
            "单号": "A-01", "样品序号": 1, "细菌总数-ocr": "", "真菌总数-ocr": "",
        }}}
        self.updates: list[list[dict]] = []

    def batch_update(self, records: list[dict]) -> None:
        self.updates.append(records)
        for update in records:
            self.records[update["record_id"]]["fields"].update(update["fields"])

    def get_record(self, record_id: str) -> dict:
        return self.records[record_id]


class _DevelopmentApi:
    def __init__(self, *, fail_once: bool = False):
        self.fail_once = fail_once
        self.client_tokens: list[str] = []
        self.created = 0
        self.config = _settings()
        self.base_token = "dev-base"
        self.table_id = "dev-table"

    def validate_development_schema(self) -> dict:
        return {"places": ["一号实验室"]}

    def list_users(self) -> list[dict[str, str]]:
        return [{"open_id": "ou_operator", "name": "操作员"}]

    def create_record(self, fields: dict, client_token: str) -> dict:
        self.client_tokens.append(client_token)
        if self.fail_once:
            self.fail_once = False
            raise RuntimeError("网络超时")
        self.created += 1
        return {"record_id": "rec_dev_1", "record": {}}


class _WorkflowSession:
    def __init__(self):
        self.record = {"record_id": "rec1", "fields": {"单号": "A-01", "样品序号": 1, "样品名称": "Sample"}}
        self.writes: list[tuple[str, dict]] = []
        self.client_tokens: list[str] = []
        self.created: dict[str, str] = {}

    def request(self, method: str, url: str, **kwargs) -> _Response:
        path = url.split("/open-apis/", 1)[1]
        colony = "bitable/v1/apps/base/tables/table"
        development = "bitable/v1/apps/dev-base/tables/dev-table"
        data = {}
        if path == "auth/v3/tenant_access_token/internal":
            data = {"tenant_access_token": "tenant-token"}
        elif method == "GET" and path == f"{colony}/fields":
            names = ("单号", "样品序号", "样品名称", "细菌总数", "真菌总数", "细菌总数-ocr", "真菌总数-ocr")
            data = {"items": [{"field_name": name, "type": 1} for name in names]}
        elif method == "GET" and path == f"{development}/fields":
            types = {"名称": 1, "日期": 5, "天气": 1, "温度（℃）": 1, "空气流通状况": 1,
                     "相对湿度（%）": 2, "地点": 3, "操作员": 11, "参加人员": 11, "试验目的": 1,
                     "实验条件": 1, "实验过程": 1, "实验结论": 1, "备注": 1}
            data = {"items": [{"field_name": name, "type": kind,
                               "property": {"options": [{"name": "一号实验室"}]}}
                              for name, kind in types.items()]}
        elif method == "GET" and path == "contact/v3/users":
            self.assert_root_department(kwargs["params"])
            return _Response({"code": 40004, "msg": "no dept authority error"})
        elif method == "GET" and path == "contact/v3/scopes":
            data = {"user_ids": ["ou_operator"]}
        elif method == "GET" and path == "contact/v3/users/ou_operator":
            data = {"user": {"open_id": "ou_operator", "name": "操作员"}}
        elif method == "GET" and path == f"{colony}/records":
            data = {"items": [self.record]}
        elif method == "GET" and path == f"{colony}/records/rec1":
            data = {"record": self.record}
        elif method == "POST" and path == f"{colony}/records/batch_update":
            self.writes.append((path, kwargs["json"]))
            self.record["fields"].update(kwargs["json"]["records"][0]["fields"])
        elif method == "POST" and path == f"{development}/records":
            self.writes.append((path, kwargs["json"]))
            token = kwargs["params"]["client_token"]
            self.client_tokens.append(token)
            if token not in self.created:
                self.created[token] = "rec_dev"
                return _Response({"code": 42, "msg": "模拟新增后响应丢失"})
            data = {"record": {"record_id": self.created[token]}}
        else:
            raise AssertionError(f"Unexpected Feishu request: {method} {path}")
        return _Response({"code": 0, "data": data})

    @staticmethod
    def assert_root_department(params: dict) -> None:
        if params["department_id"] != "0":
            raise AssertionError("Only the mocked root department can be queried")


def _settings() -> Settings:
    return Settings(
        app_id="cli_test", app_secret="secret",
        public_base_url="https://example.test", base_token="base", table_id="table",
        api_host="https://open.feishu.cn", signing_secret="s" * 40,
        data_dir=Path(".data"), prompt_path=Path("模型提示词.md"),
    )


class WebAuthTests(unittest.TestCase):
    def test_signed_session_rejects_tampering(self) -> None:
        token = issue_token("ou_pilot", "Pilot", "s" * 40)
        self.assertEqual(decode_token(token, "s" * 40)["sub"], "ou_pilot")
        self.assertEqual(current_user(f"Bearer {token}", config=_settings())["sub"], "ou_pilot")
        other_user = issue_token("ou_other", "Other", "s" * 40)
        self.assertEqual(current_user(f"Bearer {other_user}", config=_settings())["sub"], "ou_other")
        with self.assertRaises(HTTPException):
            decode_token(token + "x", "s" * 40)

    def test_oauth_uses_app_access_token_and_fetches_identity(self) -> None:
        session = _OAuthSession()
        identity = FeishuApi(_settings(), session=session).exchange_oauth_code("one-time-code")

        self.assertEqual(identity["open_id"], "ou_pilot")
        self.assertEqual(identity["name"], "Pilot")
        self.assertEqual(session.calls[0][1], "https://open.feishu.cn/open-apis/auth/v3/app_access_token/internal")
        method, url, kwargs = session.calls[1]
        self.assertEqual(method, "POST")
        self.assertTrue(url.endswith("/authen/v1/oidc/access_token"))
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer app-token")
        self.assertEqual(kwargs["json"], {"grant_type": "authorization_code", "code": "one-time-code"})
        self.assertEqual(session.calls[2][2]["headers"]["Authorization"], "Bearer user-token")

    def test_oauth_accepts_flat_authentication_responses(self) -> None:
        identity = FeishuApi(_settings(), session=_FlatOAuthSession()).exchange_oauth_code("one-time-code")

        self.assertEqual(identity["open_id"], "ou_pilot")
        self.assertNotIn("data", identity)


class WebFeishuApiTests(unittest.TestCase):
    def test_record_pagination_uses_api_cursor(self) -> None:
        session = _RecordsSession()
        records = FeishuApi(_settings(), session=session).list_records()

        self.assertEqual([item["record_id"] for item in records], ["rec1", "rec2"])
        params = session.calls[1][2]["params"]
        self.assertEqual(params["page_size"], 500)
        self.assertEqual(json.loads(params["field_names"]), list(FeishuApi.MATCH_FIELDS))
        self.assertEqual(session.calls[2][2]["params"], {**params, "page_token": "cursor-2"})
        self.assertEqual(session.calls[1][2]["headers"]["Authorization"], "Bearer tenant-token")
        self.assertEqual(records[0]["fields"]["单号"], "2026-DM-3238")
        self.assertEqual(records[0]["fields"]["样品序号"], 6)
        self.assertEqual(records[0]["fields"]["样品名称"], "1974-10-27")
        self.assertEqual(records[0]["fields"]["细菌总数"], "<10")

    def test_record_query_retries_feishu_timeout_on_the_same_page(self) -> None:
        session = _RecordsSession()
        request = session.request
        timed_out = False

        def timeout_once(method, url, **kwargs):
            nonlocal timed_out
            if kwargs.get("params", {}).get("page_token") == "cursor-2" and not timed_out:
                timed_out = True
                session.calls.append((method, url, kwargs))
                return _Response({"code": 1254607, "msg": "RequestTimeout"})
            return request(method, url, **kwargs)

        with patch.object(session, "request", side_effect=timeout_once), patch("ocr_lab.webapp.feishu.time.sleep"):
            records = FeishuApi(_settings(), session=session).list_records()

        self.assertEqual([item["record_id"] for item in records], ["rec1", "rec2"])
        self.assertEqual(session.calls[-2][2]["params"], session.calls[-1][2]["params"])

    def test_normalized_feishu_cells_match_ocr_rows(self) -> None:
        session = _RecordsSession()
        records = FeishuApi(_settings(), session=session).list_records()
        source = [{
            "source_name": "scan.pdf#第1页", "form_number": "2026-DM-3238", "sequence": 6,
            "sample_name": "1974-10-27", "bacterial_value": "12", "fungal_value": "3",
        }]

        result = match_results(source, records)[0]

        self.assertEqual(result["_record_id"], "rec1")
        self.assertEqual(result["单号(总表)"], "2026-DM-3238")
        self.assertEqual(result["样品序号(总表)"], 6)
        self.assertEqual(result["_severity"], "normal")
        self.assertEqual(result["_upload_fields"], {"细菌总数-ocr": "12", "真菌总数-ocr": "3"})

    def test_create_record_sends_fixed_client_token(self) -> None:
        class CreateApi(FeishuApi):
            def _api(self, method, path, *, params=None, body=None):
                self.request = (method, path, params, body)
                return {"record": {"record_id": "rec_new"}}

        api = CreateApi(_settings())
        result = api.create_record({"名称": "实验"}, "stable-token")

        self.assertEqual(result["record_id"], "rec_new")
        self.assertEqual(api.request, ("POST", "/records", {"client_token": "stable-token", "user_id_type": "open_id"},
                                       {"fields": {"名称": "实验"}}))


class WebWritebackTests(unittest.TestCase):
    def test_writeback_rechecks_key_and_never_sends_exception_rows(self) -> None:
        api = _WriteApi()
        initial = [{"record_id": "rec1", "fields": {"单号": "A-01", "样品序号": "1"}}]
        audit = [
            {"_severity": "normal", "_record_id": "rec1", "_upload_fields": {"细菌总数-ocr": "12"}},
            {"_severity": "exception", "_record_id": "rec1", "_upload_fields": {"真菌总数-ocr": "99"}},
        ]

        written = _writeback(api, initial, audit)

        self.assertEqual(written, 1)
        self.assertEqual(api.updates, [[{"record_id": "rec1", "fields": {"细菌总数-ocr": "12"}}]])

    def test_writeback_skips_write_when_record_key_changes(self) -> None:
        api = _WriteApi()
        initial = [{"record_id": "rec1", "fields": {"单号": "A-01", "样品序号": 1}}]
        api.records["rec1"]["fields"]["样品序号"] = 2
        audit = [{"_severity": "normal", "_record_id": "rec1", "_upload_fields": {"细菌总数-ocr": "12"}}]

        with self.assertRaisesRegex(JobProcessingError, "单号或样品序号已变更"):
            _writeback(api, initial, audit)
        self.assertEqual(api.updates, [])

class WebJobTests(unittest.TestCase):
    def test_fifo_positions_survive_restart_and_history_is_scoped(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            db_path = Path(folder) / "jobs.sqlite3"
            initialize(db_path)
            fixed = "2026-12-11T12:00:00+00:00"
            with patch("ocr_lab.webapp.jobs.utcnow", return_value=fixed):
                first = create_job(db_path, "ou_pilot", [])["job_id"]
                second = create_job(db_path, "ou_other", [])["job_id"]

            self.assertEqual(get_job(db_path, first)["queue_position"], 1)
            self.assertEqual(get_job(db_path, second)["queue_position"], 2)
            initialize(db_path)
            claimed, _ = claim_next_job(db_path)
            self.assertEqual(claimed["id"], first)
            self.assertEqual(get_job(db_path, second)["queue_position"], 1)
            self.assertEqual([item["id"] for item in list_jobs(db_path, "ou_pilot")], [first])
            self.assertNotIn("uploader_open_id", list_jobs(db_path, "ou_pilot")[0])


class WorkbenchApiTests(unittest.TestCase):
    def test_default_workflow_requires_login_and_matches_configured_table_ids(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            config = replace(_settings(), data_dir=Path(folder), table_id="configured-colony",
                             development_table_id="configured-development")
            headers = {"Authorization": f"Bearer {issue_token('ou_pilot', 'Pilot', config.signing_secret)}"}
            endpoint = "/api/workflows/default"
            with TestClient(create_app(config, start_worker=False)) as client:
                denied = client.get(endpoint, params={"table_id": "configured-colony"})
                self.assertEqual(denied.status_code, 401)
                for table_id, workflow in (("configured-colony", "colony"),
                                           ("configured-development", "development"),
                                           ("table", None), ("unrelated", None), ("", None)):
                    with self.subTest(table_id=table_id):
                        result = client.get(endpoint, params={"table_id": table_id}, headers=headers)
                        self.assertEqual(result.status_code, 200)
                        self.assertEqual(result.json(), {"workflow": workflow})

            config = replace(config, development_table_id=config.table_id)
            with TestClient(create_app(config, start_worker=False), headers=headers) as client:
                result = client.get(endpoint, params={"table_id": config.table_id})
                self.assertEqual(result.json(), {"workflow": None})

    def test_history_filters_before_limit_and_keeps_legacy_batches(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            config = replace(_settings(), data_dir=Path(folder))
            headers = {"Authorization": f"Bearer {issue_token('ou_pilot', 'Pilot', config.signing_secret)}"}
            with TestClient(create_app(config, start_worker=False), headers=headers) as client:
                db_path = config.data_dir / "jobs.sqlite3"
                colony = create_job(db_path, "ou_pilot", [])["job_id"]
                development = create_job(db_path, "ou_pilot", [], workflow="development")["job_id"]
                other = create_job(db_path, "ou_other", [])["job_id"]
                response = client.get("/api/jobs", params={"workflow": "colony", "limit": 1})
                self.assertEqual([item["id"] for item in response.json()["items"]], [colony])
                self.assertEqual(response.json()["items"][0]["workflow"], "colony")
                response = client.get("/api/jobs", params={"workflow": "development", "limit": 1})
                self.assertEqual([item["id"] for item in response.json()["items"]], [development])
                self.assertEqual([item["id"] for item in client.get("/api/jobs").json()["items"]],
                                 [development, colony])
                self.assertEqual(client.get(f"/api/jobs/{other}").status_code, 404)
                self.assertEqual(client.get("/api/jobs?workflow=unknown").status_code, 422)

    def test_shared_worker_and_submission_route_to_configured_tables(self) -> None:
        session = _WorkflowSession()
        colony_rows = [{"source_name": "colony.png", "form_number": "A-01", "sequence": 1,
                        "sample_name": "Sample", "bacterial_value": "12", "fungal_value": "3"}]
        page_results = [
            json.dumps({"starts_new_record": True, "fields": {"name": "实验甲", "process": "首页"}}),
            json.dumps({"starts_new_record": False, "fields": {"process": "续页"}}),
        ]
        with fitz.open() as pdf:
            pdf.new_page(width=72, height=72)
            pdf.new_page(width=72, height=72)
            scan = pdf.tobytes()

        with (
            tempfile.TemporaryDirectory() as folder,
            patch.dict(os.environ, {"DASHSCOPE_API_KEY": "fake-key"}),
            patch("ocr_lab.webapp.feishu.requests.Session", return_value=session),
            patch("ocr_lab.webapp.processor._recognize_file", return_value=(colony_rows, 1)),
            patch("ocr_lab.webapp.development.recognize_bytes", side_effect=page_results),
        ):
            config = replace(_settings(), data_dir=Path(folder), development_base_token="dev-base",
                             development_table_id="dev-table")
            headers = {"Authorization": f"Bearer {issue_token('ou_pilot', 'Pilot', config.signing_secret)}"}
            with TestClient(create_app(config), headers=headers) as client:
                colony = client.post("/api/jobs", files={"files": ("colony.png", b"\x89PNG\r\n\x1a\n")})
                development = client.post("/api/jobs", data={"workflow": "development", "table_id": "unrelated"},
                                          files={"files": ("development.pdf", scan)})
                self.assertEqual(colony.status_code, 202, colony.text)
                self.assertEqual(development.status_code, 202, development.text)
                colony_id, dev_id = colony.json()["job_id"], development.json()["job_id"]
                db_path = config.data_dir / "jobs.sqlite3"
                for job_id, target in ((colony_id, ("base", "table")), (dev_id, ("dev-base", "dev-table"))):
                    saved = get_job(db_path, job_id)
                    self.assertEqual((saved["base_token"], saved["table_id"]), target)
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline:
                    finished = [client.get(f"/api/jobs/{job_id}").json() for job_id in (colony_id, dev_id)]
                    if all(job["status"] not in {"queued", "processing"} for job in finished):
                        break
                    time.sleep(0.05)
                self.assertEqual([job["status"] for job in finished], ["completed", "review"], finished)
                self.assertEqual(session.writes, [
                    ("bitable/v1/apps/base/tables/table/records/batch_update",
                     {"records": [{"record_id": "rec1", "fields": {"细菌总数-ocr": "12", "真菌总数-ocr": "3"}}]})
                ])
                self.assertEqual(client.get("/api/development/schema").json()["places"], ["一号实验室"])
                self.assertEqual(client.get("/api/development/users").json()["items"][0]["open_id"], "ou_operator")
                review = f"/api/jobs/{dev_id}/development"
                pages = client.get(f"{review}/pages").json()["items"]
                self.assertEqual([page["suggested_group"] for page in pages], [1, 1])
                self.assertEqual(client.get(f"{review}/pages/{pages[1]['id']}/image").status_code, 200)
                grouped = client.post(f"{review}/groups", json={"groups": [[page["id"] for page in pages]]})
                self.assertEqual(grouped.status_code, 200, grouped.text)
                draft = grouped.json()["items"][0]
                saved = client.put(f"{review}/drafts/{draft['id']}", json={"fields": {"location": "一号实验室",
                                                                                   "temperature": "22℃",
                                                                                   "relative_humidity": "65%"},
                                                                         "operator_id": "ou_operator"})
                self.assertEqual(saved.status_code, 200, saved.text)
                for expected_status in ("retry", "submitted", "submitted"):
                    response = client.post(f"{review}/submit", json={"draft_ids": [draft["id"]]})
                    self.assertEqual(response.status_code, 200, response.text)
                    self.assertEqual(response.json()["items"][0]["status"], expected_status)
                self.assertEqual(len(session.client_tokens), 2)
                self.assertEqual(len(set(session.client_tokens)), 1)
                self.assertEqual(len(session.created), 1)
                self.assertEqual(session.writes[1], session.writes[2])
                self.assertEqual(session.writes[1],
                                 ("bitable/v1/apps/dev-base/tables/dev-table/records",
                                  {"fields": {"名称": "实验甲", "实验过程": "首页\n续页", "地点": "一号实验室",
                                              "温度（℃）": "22℃", "相对湿度（%）": 65,
                                              "操作员": [{"id": "ou_operator"}]}}))


class DevelopmentWorkflowTests(unittest.TestCase):
    def _job_with_pages(self, db_path: Path) -> tuple[dict, list[int]]:
        initialize(db_path)
        job = create_job(db_path, "ou_pilot", [{"filename": "notes.pdf", "path": "scan.pdf",
                                                  "size_bytes": 100, "sha256": "a"}],
                         workflow="development", base_token="dev-base", table_id="dev-table")
        with connect(db_path) as db:
            file_id = db.execute("SELECT id FROM job_files WHERE job_id=?", (job["job_id"],)).fetchone()["id"]
        pages = [
            {"starts_new_record": True, "fields": {"name": "实验甲", "date": "2026-12-15",
              "process": "步骤一", "unassigned_text": "", "operator_names": ["小王"], "participant_names": []},
             "warnings": [], "unreadable_fields": [], "raw_text": "首页原文"},
            {"starts_new_record": False, "fields": {"date": "2026-12-16", "process": "观察记录",
              "unassigned_text": "待归类", "operator_names": [], "participant_names": []},
             "warnings": [], "unreadable_fields": ["温度"], "raw_text": "续页原文"},
            {"starts_new_record": True, "fields": {"name": "实验乙", "process": "第二实验过程",
              "operator_names": [], "participant_names": []},
             "warnings": [], "unreadable_fields": [], "raw_text": "另一首页"},
        ]
        ids = [_save_page(db_path, job["job_id"], file_id, index, f"notes.pdf#第{index}页", "completed", payload)
               for index, payload in enumerate(pages, 1)]
        return {"id": job["job_id"]}, ids

    def test_group_confirmation_combines_pages_and_keeps_draft_token(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            db_path = Path(folder) / "jobs.sqlite3"
            job, page_ids = self._job_with_pages(db_path)

            drafts = confirm_development_groups(db_path, job["id"], [page_ids[:2], page_ids[2:]])

            self.assertEqual(len(drafts), 2)
            first = drafts[0]
            self.assertEqual(first["payload"]["fields"]["process"], "步骤一\n观察记录")
            self.assertEqual(first["payload"]["fields"]["unassigned_text"], "待归类")
            self.assertTrue(any("不同日期" in warning for warning in first["payload"]["warnings"]))
            self.assertTrue(any("看不清 温度" in warning for warning in first["payload"]["warnings"]))
            with connect(db_path) as db:
                token_before = db.execute("SELECT client_token FROM job_drafts WHERE id=?", (first["id"],)).fetchone()[0]
            update_development_draft(db_path, job["id"], first["id"], {"fields": {"name": "已核对"}})
            with connect(db_path) as db:
                token_after = db.execute("SELECT client_token FROM job_drafts WHERE id=?", (first["id"],)).fetchone()[0]
            self.assertEqual(token_before, token_after)

    def test_field_conversion_leaves_number_blank_and_converts_date_and_humidity(self) -> None:
        payload = {"fields": {"name": "开发试验", "date": "2026-12-16", "weather": "晴",
                              "temperature": "22℃", "air_circulation": "自然通风",
                              "relative_humidity": "65%", "location": "一号实验室",
                              "purpose": "验证", "conditions": "室温", "process": "步骤",
                              "conclusion": "完成", "notes": ""},
                   "operator_id": "ou_operator", "participant_ids": []}

        fields = _record_fields(payload, ["一号实验室"], {"ou_operator"})

        self.assertEqual(fields["相对湿度"], 65)
        self.assertEqual(fields["地点"], "一号实验室")
        self.assertEqual(fields["操作员"], [{"id": "ou_operator"}])
        self.assertEqual(fields["实验过程"], "步骤")
        self.assertNotIn("编号", fields)
        self.assertEqual(fields["日期"], 1797379200000)

    def test_failed_submission_reuses_client_token_and_success_is_not_repeated(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            db_path = Path(folder) / "jobs.sqlite3"
            job, page_ids = self._job_with_pages(db_path)
            draft = confirm_development_groups(db_path, job["id"], [page_ids])[0]
            update_development_draft(db_path, job["id"], draft["id"], {
                "fields": {"name": "实验", "date": "2026-12-16", "location": "一号实验室", "unassigned_text": ""},
                "operator_id": "ou_operator",
            })
            api = _DevelopmentApi(fail_once=True)
            job_row = {"id": job["id"]}

            first = submit_development_drafts(db_path, job_row, [draft["id"]], api)
            second = submit_development_drafts(db_path, job_row, [draft["id"]], api)
            third = submit_development_drafts(db_path, job_row, [draft["id"]], api)

            self.assertEqual(first[0]["status"], "retry")
            with self.assertRaises(ValueError):
                update_development_draft(db_path, job["id"], draft["id"], {"fields": {"name": "changed"}})
            self.assertEqual(second[0]["status"], "submitted", second)
            self.assertEqual(third[0]["status"], "submitted")
            self.assertEqual(api.client_tokens[0], api.client_tokens[1])
            self.assertEqual(api.created, 1)
            self.assertTrue(second[0]["record_url"].endswith("record=rec_dev_1"))


class WebMatchingTests(unittest.TestCase):
    def test_matching_prepares_only_ocr_fields_for_writeback(self) -> None:
        source = {
            "source_name": "scan.jpg", "form_number": "A-01", "sequence": 1,
            "sample_name": "Sample", "bacterial_value": "12", "fungal_value": "3",
            "_source_identity": "page-1-row-1",
        }
        base = [{"record_id": "rec1", "fields": {
            "单号": "A-01", "样品序号": 1, "样品名称": "Sample",
            "细菌总数": "10", "真菌总数": "2",
        }}]

        result = match_results([source], base)[0]

        self.assertEqual(result["_severity"], "normal")
        self.assertEqual(result["_upload_fields"], {"细菌总数-ocr": "12", "真菌总数-ocr": "3"})
        self.assertNotIn("细菌总数", result["_upload_fields"])
        self.assertNotIn("真菌总数", result["_upload_fields"])


if __name__ == "__main__":
    unittest.main()
