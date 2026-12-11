from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException

from ocr_lab.webapp.auth import current_user, decode_token, issue_token
from ocr_lab.webapp.config import Settings
from ocr_lab.webapp.database import initialize
from ocr_lab.webapp.feishu import FeishuApi
from ocr_lab.webapp.jobs import claim_next_job, create_job, get_job, list_jobs
from ocr_lab.webapp.matching import match_results
from ocr_lab.webapp.processor import _writeback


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

    def list_records(self) -> list[dict]:
        return list(self.records.values())

    def batch_update(self, records: list[dict]) -> None:
        self.updates.append(records)
        for update in records:
            self.records[update["record_id"]]["fields"].update(update["fields"])

    def get_record(self, record_id: str) -> dict:
        return self.records[record_id]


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
        self.assertEqual(session.calls[1][2]["params"], {"page_size": 500})
        self.assertEqual(session.calls[2][2]["params"], {"page_size": 500, "page_token": "cursor-2"})
        self.assertEqual(session.calls[1][2]["headers"]["Authorization"], "Bearer tenant-token")
        self.assertEqual(records[0]["fields"]["单号"], "2026-DM-3238")
        self.assertEqual(records[0]["fields"]["样品序号"], 6)
        self.assertEqual(records[0]["fields"]["样品名称"], "1974-10-27")
        self.assertEqual(records[0]["fields"]["细菌总数"], "<10")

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
