"""Bearer 鉴权与 /api/ingest/* 外部源同步接口测试。"""
import unittest
from contextlib import ExitStack
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID, uuid4

from psycopg import OperationalError as PsycopgOperationalError
from starlette.testclient import TestClient

from documents import (
    DocumentContentUnavailableError,
    FolderNotFoundError,
    SourceDocumentDeletedError,
    SourceUpsertResult,
)
from processing import VersionNotFoundError
from web_app import MAX_FILE_SIZE, create_app


class IngestApiTests(unittest.TestCase):
    def setUp(self):
        self.stack = self.enterContext(ExitStack())
        self.origin = "https://rag.example.test"
        self.user_id = UUID("22222222-2222-4222-8222-222222222222")
        self.token = "prk_valid_ingest_token"
        self.can_write = True
        self.env = {
            "PERSONALRAG_WEB_SESSION_SECRET": "test-session-secret",
            "PERSONALRAG_WEB_ORIGIN": self.origin,
        }
        self.stack.enter_context(patch("web_app.required_env", side_effect=self.env.__getitem__))
        self.stack.enter_context(patch("web_app.env_bool", side_effect=lambda k, default=False: default))
        self.stack.enter_context(patch("web_app.load_settings", return_value=SimpleNamespace()))
        self.stack.enter_context(patch("web_app.authenticate_token", side_effect=self._fake_auth_token))
        self.stack.enter_context(patch("web_app.user_can_write_mcp", side_effect=lambda _s, _u: self.can_write))
        self.app = create_app()
        self.client = self.stack.enter_context(TestClient(self.app, base_url=self.origin))

    def _fake_auth_token(self, _settings, raw_token):
        if raw_token == self.token:
            return self.user_id
        raise PermissionError("无效的访问令牌")

    def _headers(self, token: str | None = None):
        return {"Authorization": f"Bearer {token or self.token}"}

    def test_route_max_body_sizes_configured(self):
        by_path = {
            (route.path, tuple(sorted(route.methods or []))): route
            for route in self.app.routes
            if getattr(route, "path", "").startswith("/api/ingest/")
        }
        self.assertIn(("/api/ingest/documents", ("PUT",)), by_path)
        self.assertEqual(by_path[("/api/ingest/documents", ("PUT",))].app.max_body_size, MAX_FILE_SIZE + 1024 * 1024)
        self.assertIn(("/api/ingest/documents/status", ("POST",)), by_path)
        self.assertEqual(by_path[("/api/ingest/documents/status", ("POST",))].app.max_body_size, 64 * 1024)
        self.assertIn(("/api/ingest/versions/{version_id}/process", ("POST",)), by_path)
        self.assertEqual(by_path[("/api/ingest/versions/{version_id}/process", ("POST",))].app.max_body_size, 1024)

        oversize = self.client.post(
            "/api/ingest/documents/status",
            headers={**self._headers(), "Content-Type": "application/json"},
            content=b'{"source_type":"conversation","source_keys":["' + (b"a" * (65 * 1024)) + b'"]}',
        )
        self.assertEqual(oversize.status_code, 413)

        with patch("web_app.process_version") as mock_process:
            oversize_proc = self.client.post(
                f"/api/ingest/versions/{uuid4()}/process",
                headers={**self._headers(), "Content-Type": "application/json"},
                content=b"{" + b"a" * 2048 + b"}",
            )
        self.assertEqual(oversize_proc.status_code, 413)
        mock_process.assert_not_called()

    def test_ingest_bearer_missing_invalid_disabled_and_write_permission(self):
        # 缺少 Authorization 返回 401 + WWW-Authenticate + no-store
        missing = self.client.put("/api/ingest/documents", json={"source_type": "conversation"})
        self.assertEqual(missing.status_code, 401)
        self.assertEqual(missing.headers.get("www-authenticate"), "Bearer")
        self.assertIn("no-store", missing.headers.get("cache-control", ""))

        # 非 Bearer scheme 或空令牌返回 401
        for bad_header in ("Basic abc", "Bearer   ", "Bearer"):
            bad = self.client.post(
                "/api/ingest/documents/status",
                headers={"Authorization": bad_header},
                json={"source_type": "conversation", "source_keys": ["dsh:a/1"]},
            )
            self.assertEqual(bad.status_code, 401)
            self.assertEqual(bad.headers.get("www-authenticate"), "Bearer")
            self.assertIn("no-store", bad.headers.get("cache-control", ""))

        # 无效或已停用令牌返回 401
        invalid = self.client.post(
            "/api/ingest/documents/status",
            headers=self._headers("prk_revoked_or_disabled"),
            json={"source_type": "conversation", "source_keys": ["dsh:a/1"]},
        )
        self.assertEqual(invalid.status_code, 401)
        self.assertEqual(invalid.headers.get("www-authenticate"), "Bearer")
        self.assertIn("no-store", invalid.headers.get("cache-control", ""))

        # 只读账号写接口返回 403，但 status 只读查询返回 200
        self.can_write = False
        denied_upsert = self.client.put(
            "/api/ingest/documents",
            headers=self._headers(),
            json={
                "source_type": "conversation",
                "source_key": "dsh:a/1",
                "title": "T",
                "content": "hello",
            },
        )
        self.assertEqual(denied_upsert.status_code, 403)
        self.assertIn("no-store", denied_upsert.headers.get("cache-control", ""))

        denied_process = self.client.post(
            f"/api/ingest/versions/{uuid4()}/process",
            headers=self._headers(),
        )
        self.assertEqual(denied_process.status_code, 403)
        self.assertIn("no-store", denied_process.headers.get("cache-control", ""))

        with patch("web_app.get_source_documents_status", return_value=[]):
            ok = self.client.post(
                "/api/ingest/documents/status",
                headers=self._headers(),
                json={"source_type": "conversation", "source_keys": ["dsh:a/1"]},
            )
        self.assertEqual(ok.status_code, 200)
        self.assertIn("no-store", ok.headers.get("cache-control", ""))

    def test_ingest_db_unavailable_returns_503(self):
        with patch("web_app.authenticate_token", side_effect=PsycopgOperationalError("db down")):
            resp = self.client.post(
                "/api/ingest/documents/status",
                headers=self._headers(),
                json={"source_type": "conversation", "source_keys": ["dsh:a/1"]},
            )
        self.assertEqual(resp.status_code, 503)
        self.assertIn("no-store", resp.headers.get("cache-control", ""))

        with patch("web_app.user_can_write_mcp", side_effect=PsycopgOperationalError("db down")):
            resp_write = self.client.put(
                "/api/ingest/documents",
                headers=self._headers(),
                json={"source_type": "conversation", "source_key": "k", "title": "t", "content": "c"},
            )
        self.assertEqual(resp_write.status_code, 503)
        self.assertIn("no-store", resp_write.headers.get("cache-control", ""))

        with patch("web_app.upsert_source_document", side_effect=PsycopgOperationalError("db down")):
            resp_upsert = self.client.put(
                "/api/ingest/documents",
                headers=self._headers(),
                json={"source_type": "conversation", "source_key": "k", "title": "t", "content": "c"},
            )
        self.assertEqual(resp_upsert.status_code, 503)
        self.assertIn("no-store", resp_upsert.headers.get("cache-control", ""))

        with patch("web_app.get_source_documents_status", side_effect=PsycopgOperationalError("db down")):
            resp_status = self.client.post(
                "/api/ingest/documents/status",
                headers=self._headers(),
                json={"source_type": "conversation", "source_keys": ["k"]},
            )
        self.assertEqual(resp_status.status_code, 503)
        self.assertIn("no-store", resp_status.headers.get("cache-control", ""))

        with patch("web_app.process_version", side_effect=PsycopgOperationalError("db down")):
            resp_proc = self.client.post(
                f"/api/ingest/versions/{uuid4()}/process",
                headers=self._headers(),
            )
        self.assertEqual(resp_proc.status_code, 503)
        self.assertIn("no-store", resp_proc.headers.get("cache-control", ""))

    def test_upsert_document_returns_201_on_create_200_on_reuse_and_409_on_deleted(self):
        doc_id, ver_id = uuid4(), uuid4()
        folder_id = uuid4()
        created = SourceUpsertResult(
            document_id=doc_id,
            version_id=ver_id,
            version_no=1,
            raw_sha256="a" * 64,
            storage_key="u/d/v.md",
            source_type="conversation",
            source_key="dsh:ws/1",
            created_document=True,
            created_version=True,
            is_published=False,
        )
        # 不带浏览器 Origin（如第三方/插件客户端）也应放行
        headers = {**self._headers(), "Origin": "https://other-plugin.invalid"}
        with patch("web_app.upsert_source_document", return_value=created) as mock_upsert:
            resp = self.client.put(
                "/api/ingest/documents",
                headers=headers,
                json={
                    "source_type": "conversation",
                    "source_key": "dsh:ws/1",
                    "title": "会话 1",
                    "content": "# 会话 1",
                    "folder_id": str(folder_id),
                    "tags": ["dsh"],
                    "metadata": {"provider": "dsh"},
                    "source_modified_at": "2026-12-11T07:30:00Z",
                },
            )
        self.assertEqual(resp.status_code, 201, resp.text)
        self.assertIn("no-store", resp.headers.get("cache-control", ""))
        body = resp.json()
        self.assertEqual(body["document_id"], str(doc_id))
        self.assertEqual(body["version_id"], str(ver_id))
        self.assertEqual(body["version_no"], 1)
        self.assertTrue(body["created_document"])
        self.assertNotIn("storage_key", body)
        self.assertEqual(mock_upsert.call_args.kwargs["folder_id"], folder_id)
        self.assertEqual(
            mock_upsert.call_args.kwargs["source_modified_at"],
            datetime(2026, 12, 11, 7, 30, tzinfo=timezone.utc),
        )

        reused = SourceUpsertResult(**{**created.__dict__, "created_document": False, "created_version": False})
        with patch("web_app.upsert_source_document", return_value=reused) as mock_reuse:
            resp2 = self.client.put(
                "/api/ingest/documents",
                headers=self._headers(),
                json={
                    "source_type": "conversation",
                    "source_key": "dsh:ws/1",
                    "title": "会话 1",
                    "content": "# 会话 1",
                    "media_type": None,
                },
            )
        self.assertEqual(resp2.status_code, 200)
        self.assertIn("no-store", resp2.headers.get("cache-control", ""))
        self.assertEqual(mock_reuse.call_args.kwargs["media_type"], "text/markdown")

        with patch("web_app.upsert_source_document", side_effect=SourceDocumentDeletedError(doc_id)):
            conflict = self.client.put(
                "/api/ingest/documents",
                headers=self._headers(),
                json={
                    "source_type": "conversation",
                    "source_key": "dsh:ws/1",
                    "title": "会话 1",
                    "content": "# 会话 1 v2",
                },
            )
        self.assertEqual(conflict.status_code, 409)
        self.assertIn("no-store", conflict.headers.get("cache-control", ""))
        self.assertEqual(conflict.json()["code"], "document_deleted")
        self.assertEqual(conflict.json()["document_id"], str(doc_id))

    def test_upsert_document_validation_and_domain_errors(self):
        # 非法 JSON 与非对象 JSON -> 400
        bad_json = self.client.put(
            "/api/ingest/documents",
            headers={**self._headers(), "Content-Type": "application/json"},
            content=b"{not-json",
        )
        self.assertEqual(bad_json.status_code, 400)
        self.assertIn("no-store", bad_json.headers.get("cache-control", ""))

        non_dict = self.client.put("/api/ingest/documents", headers=self._headers(), json=["x"])
        self.assertEqual(non_dict.status_code, 400)

        # 非法 source_modified_at（无时区、非 ISO 格式、非字符串）-> 400
        for bad_ts in ("2026-12-11T07:30:00", "not-a-date", "", 12345):
            resp = self.client.put(
                "/api/ingest/documents",
                headers=self._headers(),
                json={
                    "source_type": "conversation",
                    "source_key": "dsh:ws/1",
                    "title": "T",
                    "content": "hello",
                    "source_modified_at": bad_ts,
                },
            )
            self.assertEqual(resp.status_code, 400, f"expected 400 for {bad_ts!r}, got {resp.status_code}")

        # 非法 folder_id -> 400
        for bad_folder in ("not-a-uuid", 123):
            resp = self.client.put(
                "/api/ingest/documents",
                headers=self._headers(),
                json={
                    "source_type": "conversation",
                    "source_key": "dsh:ws/1",
                    "title": "T",
                    "content": "hello",
                    "folder_id": bad_folder,
                },
            )
            self.assertEqual(resp.status_code, 400)

        # 服务层 ValueError/TypeError -> 400
        with patch("web_app.upsert_source_document", side_effect=ValueError("不支持的source_type")):
            resp_val = self.client.put(
                "/api/ingest/documents",
                headers=self._headers(),
                json={"source_type": "bad", "source_key": "k", "title": "T", "content": "c"},
            )
        self.assertEqual(resp_val.status_code, 400)

        # FolderNotFoundError -> 404
        with patch("web_app.upsert_source_document", side_effect=FolderNotFoundError("目录不存在")):
            resp_404 = self.client.put(
                "/api/ingest/documents",
                headers=self._headers(),
                json={
                    "source_type": "conversation",
                    "source_key": "dsh:ws/1",
                    "title": "T",
                    "content": "c",
                    "folder_id": str(uuid4()),
                },
            )
        self.assertEqual(resp_404.status_code, 404)
        self.assertIn("no-store", resp_404.headers.get("cache-control", ""))

        # DocumentContentUnavailableError -> 503
        with patch("web_app.upsert_source_document", side_effect=DocumentContentUnavailableError("corrupt")):
            resp_503 = self.client.put(
                "/api/ingest/documents",
                headers=self._headers(),
                json={"source_type": "conversation", "source_key": "dsh:ws/1", "title": "T", "content": "c"},
            )
        self.assertEqual(resp_503.status_code, 503)
        self.assertIn("no-store", resp_503.headers.get("cache-control", ""))

        # OSError -> 503 脱敏响应，RuntimeError -> 500 脱敏响应，均带 no-store
        with self.assertLogs("web_app", level="ERROR"):
            with patch("web_app.upsert_source_document", side_effect=PermissionError("secret /var/rag/raw/file.md")):
                resp_os = self.client.put(
                    "/api/ingest/documents",
                    headers=self._headers(),
                    json={"source_type": "conversation", "source_key": "dsh:ws/1", "title": "T", "content": "c"},
                )
        self.assertEqual(resp_os.status_code, 503)
        self.assertIn("no-store", resp_os.headers.get("cache-control", ""))
        self.assertNotIn("secret", resp_os.text)
        self.assertNotIn("/var/rag", resp_os.text)

        with self.assertLogs("web_app", level="ERROR"):
            with patch("web_app.upsert_source_document", side_effect=RuntimeError("unexpected internal secret")):
                resp_err = self.client.put(
                    "/api/ingest/documents",
                    headers=self._headers(),
                    json={"source_type": "conversation", "source_key": "dsh:ws/1", "title": "T", "content": "c"},
                )
        self.assertEqual(resp_err.status_code, 500)
        self.assertIn("no-store", resp_err.headers.get("cache-control", ""))
        self.assertNotIn("secret", resp_err.text)
        self.assertNotIn("internal", resp_err.text)

    def test_ingest_documents_status_serializes_items_and_validates(self):
        doc_id, ver_id = uuid4(), uuid4()
        ts = datetime(2026, 12, 11, 7, 30, tzinfo=timezone.utc)
        rows = [
            {
                "source_key": "dsh:ws/1",
                "exists": True,
                "deleted": False,
                "deleted_at": None,
                "document_id": doc_id,
                "latest_version_id": ver_id,
                "latest_version_no": 2,
                "raw_sha256": "b" * 64,
                "source_modified_at": ts,
                "is_published": True,
            },
            {
                "source_key": "dsh:ws/missing",
                "exists": False,
                "deleted": False,
                "deleted_at": None,
                "document_id": None,
                "latest_version_id": None,
                "latest_version_no": None,
                "raw_sha256": None,
                "source_modified_at": None,
                "is_published": False,
            },
        ]
        with patch("web_app.get_source_documents_status", return_value=rows):
            resp = self.client.post(
                "/api/ingest/documents/status",
                headers=self._headers(),
                json={"source_type": "conversation", "source_keys": ["dsh:ws/1", "dsh:ws/missing"]},
            )
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertIn("no-store", resp.headers.get("cache-control", ""))
        items = resp.json()["items"]
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0]["document_id"], str(doc_id))
        self.assertEqual(items[0]["latest_version_id"], str(ver_id))
        self.assertEqual(items[0]["source_modified_at"], ts.isoformat())
        self.assertFalse(items[1]["exists"])

        bad_json = self.client.post(
            "/api/ingest/documents/status",
            headers={**self._headers(), "Content-Type": "application/json"},
            content=b"{bad",
        )
        self.assertEqual(bad_json.status_code, 400)

        with patch("web_app.get_source_documents_status", side_effect=ValueError("source_keys数量必须在1~100之间")):
            bad_keys = self.client.post(
                "/api/ingest/documents/status",
                headers=self._headers(),
                json={"source_type": "conversation", "source_keys": []},
            )
        self.assertEqual(bad_keys.status_code, 400)

        with self.assertLogs("web_app", level="ERROR"):
            with patch("web_app.get_source_documents_status", side_effect=RuntimeError("secret status crash")):
                err_status = self.client.post(
                    "/api/ingest/documents/status",
                    headers=self._headers(),
                    json={"source_type": "conversation", "source_keys": ["dsh:ws/1"]},
                )
        self.assertEqual(err_status.status_code, 500)
        self.assertIn("no-store", err_status.headers.get("cache-control", ""))
        self.assertNotIn("secret", err_status.text)

    def test_ingest_process_version_returns_run_summary_or_errors(self):
        bad_uuid = self.client.post("/api/ingest/versions/not-a-uuid/process", headers=self._headers())
        self.assertEqual(bad_uuid.status_code, 400)
        self.assertIn("no-store", bad_uuid.headers.get("cache-control", ""))

        ver_id, run_id = uuid4(), uuid4()
        finished = datetime(2026, 12, 11, 8, 0, tzinfo=timezone.utc)
        summary = {
            "id": run_id,
            "version_id": ver_id,
            "status": "succeeded",
            "chunk_count": 3,
            "is_published": True,
            "is_latest_version": True,
            "finished_at": finished,
            "error_summary": None,
        }
        with patch("web_app.process_version", return_value=summary):
            resp = self.client.post(f"/api/ingest/versions/{ver_id}/process", headers=self._headers())
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertIn("no-store", resp.headers.get("cache-control", ""))
        body = resp.json()
        self.assertEqual(body["run_id"], str(run_id))
        self.assertEqual(body["version_id"], str(ver_id))
        self.assertEqual(body["status"], "succeeded")
        self.assertEqual(body["chunk_count"], 3)
        self.assertTrue(body["is_published"])
        self.assertTrue(body["is_latest_version"])
        self.assertEqual(body["finished_at"], finished.isoformat())
        self.assertIsNone(body["error_summary"])

        with patch("web_app.process_version", side_effect=VersionNotFoundError("not found")):
            missing = self.client.post(f"/api/ingest/versions/{ver_id}/process", headers=self._headers())
        self.assertEqual(missing.status_code, 404)
        self.assertIn("no-store", missing.headers.get("cache-control", ""))


class WebSourceTypeApiTests(unittest.TestCase):
    def setUp(self):
        self.stack = self.enterContext(ExitStack())
        self.origin = "https://rag.example.test"
        self.user_id = UUID("33333333-3333-4333-8333-333333333333")
        self.env = {
            "PERSONALRAG_WEB_SESSION_SECRET": "test-session-secret",
            "PERSONALRAG_WEB_ORIGIN": self.origin,
        }
        self.stack.enter_context(patch("web_app.required_env", side_effect=self.env.__getitem__))
        self.stack.enter_context(patch("web_app.env_bool", side_effect=lambda k, default=False: default))
        self.stack.enter_context(patch("web_app.load_settings", return_value=SimpleNamespace()))
        self.stack.enter_context(
            patch(
                "web_app.get_active_user_profile",
                return_value={
                    "id": self.user_id,
                    "login_name": "bob",
                    "display_name": None,
                    "avatar_storage_key": None,
                    "mcp_write_enabled": True,
                    "has_mcp_token": True,
                },
            )
        )
        self.stack.enter_context(patch("web_app.authenticate_password", return_value=self.user_id))
        self.client = self.stack.enter_context(TestClient(create_app(), base_url=self.origin))
        login_resp = self.client.post(
            "/api/auth/login",
            headers={"Origin": self.origin},
            json={"login_name": "bob", "password": "secret-password"},
        )
        self.assertEqual(login_resp.status_code, 200, login_resp.text)

    def test_list_documents_filters_and_exposes_source_type(self):
        now = datetime(2026, 12, 11, 8, 0, tzinfo=timezone.utc)
        doc_id = uuid4()
        fake_rows = [{
            "id": doc_id,
            "title": "DSH 排障",
            "folder_id": None,
            "tags": ["dsh"],
            "source_type": "conversation",
            "metadata": {"provider": "dsh"},
            "latest_version_id": None,
            "active_run_id": None,
            "updated_at": now,
        }]
        with patch("web_app.list_documents", return_value=fake_rows) as mock_list:
            resp = self.client.get("/api/documents?scope=all&source_type=conversation")
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(mock_list.call_args.kwargs["source_type"], "conversation")
        self.assertEqual(resp.json()["documents"][0]["source_type"], "conversation")
        self.assertEqual(resp.json()["documents"][0]["metadata"], {"provider": "dsh"})

        # 大小写与前后空白规范化
        with patch("web_app.list_documents", return_value=fake_rows) as mock_norm:
            norm_resp = self.client.get("/api/documents?scope=all&source_type=%20Conversation%20")
        self.assertEqual(norm_resp.status_code, 200, norm_resp.text)
        self.assertEqual(mock_norm.call_args.kwargs["source_type"], "conversation")

        # 空 source_type 查询参数回落为 None，且缺失 metadata 的旧式字典回落为 {}
        legacy_row = [{
            "id": uuid4(),
            "title": "旧资料",
            "folder_id": None,
            "tags": [],
            "latest_version_id": None,
            "updated_at": now,
        }]
        with patch("web_app.list_documents", return_value=legacy_row) as mock_empty:
            empty_resp = self.client.get("/api/documents?scope=all&source_type=")
        self.assertEqual(empty_resp.status_code, 200, empty_resp.text)
        self.assertIsNone(mock_empty.call_args.kwargs["source_type"])
        self.assertEqual(empty_resp.json()["documents"][0]["source_type"], "file")
        self.assertEqual(empty_resp.json()["documents"][0]["metadata"], {})

        bad = self.client.get("/api/documents?scope=all&source_type=invalid")
        self.assertEqual(bad.status_code, 400)

    def test_get_document_and_account_expose_source_metadata_and_ingest_endpoint(self):
        now = datetime(2026, 12, 11, 8, 0, tzinfo=timezone.utc)
        doc_id = uuid4()
        with patch(
            "web_app.get_document",
            return_value={
                "id": doc_id,
                "title": "DSH 排障",
                "folder_id": None,
                "tags": [],
                "source_type": "conversation",
                "source_key": "dsh:ws/1",
                "metadata": {"provider": "dsh", "model": "deepseek"},
                "latest_version_id": None,
                "active_run_id": None,
                "created_at": now,
                "updated_at": now,
            },
        ):
            detail = self.client.get(f"/api/documents/{doc_id}")
        self.assertEqual(detail.status_code, 200, detail.text)
        self.assertEqual(detail.json()["source_type"], "conversation")
        self.assertEqual(detail.json()["source_key"], "dsh:ws/1")
        self.assertEqual(detail.json()["metadata"]["provider"], "dsh")

        # 缺失 metadata / source_key 的旧式字典回落兼容
        with patch(
            "web_app.get_document",
            return_value={
                "id": doc_id,
                "title": "普通文档",
                "folder_id": None,
                "tags": [],
                "latest_version_id": None,
                "created_at": now,
                "updated_at": now,
            },
        ):
            legacy_detail = self.client.get(f"/api/documents/{doc_id}")
        self.assertEqual(legacy_detail.status_code, 200, legacy_detail.text)
        self.assertEqual(legacy_detail.json()["source_type"], "file")
        self.assertIsNone(legacy_detail.json()["source_key"])
        self.assertEqual(legacy_detail.json()["metadata"], {})

        with patch.dict("os.environ", {"PERSONALRAG_INGEST_PUBLIC_URL": ""}, clear=False):
            account = self.client.get("/api/auth/account")
        self.assertEqual(account.status_code, 200)
        self.assertEqual(account.json()["ingest_endpoint"], f"{self.origin}/api/ingest")

        with patch.dict(
            "os.environ",
            {"PERSONALRAG_INGEST_PUBLIC_URL": "https://ingest.custom.test/api/ingest"},
            clear=False,
        ):
            override_account = self.client.get("/api/auth/account")
        self.assertEqual(override_account.status_code, 200)
        self.assertEqual(
            override_account.json()["ingest_endpoint"],
            "https://ingest.custom.test/api/ingest",
        )
