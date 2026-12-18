"""Web 端 DSH 会话解析与确认上传 API 测试（/api/dsh/parse 与 /api/dsh/confirm）。"""

import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID

import zstandard as zstd
from starlette.testclient import TestClient

from documents import SourceDocumentDeletedError
from dsh_parser import DshPayloadTooLargeError
from web_app import create_app


def _make_dsh_zstd(title: str = "排查连接超时") -> bytes:
    records = [
        {"type": "session", "seq": 1, "sessionId": "11111111-2222-4333-8444-555555555555"},
        {"type": "session/title", "seq": 2, "data": {"title": title}},
        {"type": "turn/start", "seq": 3, "data": {"turn": 1}},
        {
            "type": "user/message",
            "seq": 4,
            "data": {"role": "user", "source": {"kind": "user"}, "content": [{"type": "text", "text": "你好"}]},
        },
        {
            "type": "assistant/message",
            "seq": 5,
            "data": {"message": {"role": "assistant", "content": [{"type": "text", "text": "你好，请问有什么问题？"}]}},
        },
    ]
    payload = ("\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n").encode("utf-8")
    return zstd.ZstdCompressor().compress(payload)


class WebDshApiTests(unittest.TestCase):
    ORIGIN = "https://rag.example.test"
    USER_ID = UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")

    def test_long_workspace_preserves_distinct_sessions(self):
        from dsh_parser import _build_source_key
        def key(sid):
            return _build_source_key(sid, "x" * 260, [])

        self.assertNotEqual(key("A"), key("B"))
        self.assertLessEqual(len(key("A")), 255)

    def test_confirm_v2_with_published_v1_retries_until_published(self):
        from tempfile import TemporaryDirectory
        from pathlib import Path
        from uuid import uuid4
        from tests.test_ingest_service import FakeIngestStore

        for p in self._logged_in_client():
            self.enterContext(p)
        app = create_app()
        store = FakeIngestStore(self.USER_ID)
        self.enterContext(patch("documents.user_transaction", store.transaction))
        client = self.enterContext(TestClient(app, base_url=self.ORIGIN))
        app.state.settings = SimpleNamespace(raw_storage_dir=Path(self.enterContext(TemporaryDirectory())))
        headers = {"Origin": self.ORIGIN}
        client.post("/api/auth/login", headers=headers, json={"login_name":"alice","password":"secret-password"})

        def submit(text, auto=True):
            r = client.post("/api/dsh/confirm", headers=headers, json={
                "source_key":"dsh:session-a", "title":"demo", "content":text, "auto_process":auto})
            self.assertIn(r.status_code, (200, 201), r.text)
            return r.json()

        with patch("web_app.process_version") as process:
            v1 = submit("first", False)
            doc = store.documents[UUID(v1["document_id"])]
            doc["active_run_id"] = uuid4()
            doc["published_version_id"] = UUID(v1["version_id"])
            process.return_value = {"status":"failed"}
            v2 = submit("next")
            self.assertFalse(v2["is_published"])
            self.assertTrue(v2["process_error"])
            process.assert_called_once()
            process.return_value = {"status":"succeeded", "is_published":True}
            retry = submit("next")
            self.assertEqual(v2["version_id"], retry["version_id"])
            self.assertTrue(retry["is_published"])
            doc["published_version_id"] = UUID(retry["version_id"])
            self.assertTrue(submit("next")["is_published"])
            self.assertEqual(process.call_count, 2)

    def _logged_in_client(self):
        env = {
            "PERSONALRAG_WEB_SESSION_SECRET": "test-session-secret",
            "PERSONALRAG_WEB_ORIGIN": self.ORIGIN,
        }
        profile = {
            "id": self.USER_ID,
            "login_name": "alice",
            "display_name": "Alice",
            "avatar_storage_key": None,
            "mcp_write_enabled": False,
            "has_mcp_token": False,
        }
        stack = [
            patch("web_app.required_env", side_effect=env.__getitem__),
            patch("web_app.env_bool", side_effect=lambda k, default=False: k != "PERSONALRAG_WEB_DEBUG" and k != "PERSONALRAG_WEB_SERVE_FRONTEND"),
            patch("web_app.load_settings", return_value=object()),
            patch("web_app.authenticate_password", return_value=self.USER_ID),
            patch("web_app.get_active_user_profile", return_value=profile),
        ]
        return stack

    def test_parse_endpoint_auth_origin_validation_and_success(self):
        patches = self._logged_in_client()
        for p in patches:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in reversed(patches)])

        app = create_app()
        with TestClient(app, base_url=self.ORIGIN) as client:
            # 1. 未登录返回 401
            r = client.post(
                "/api/dsh/parse",
                headers={"Origin": self.ORIGIN},
                files={"file": ("session.v3.jsonl.zstd", _make_dsh_zstd(), "application/zstd")},
            )
            self.assertEqual(r.status_code, 401)

            # 登录
            login_resp = client.post(
                "/api/auth/login",
                headers={"Origin": self.ORIGIN},
                json={"login_name": "alice", "password": "secret-password"},
            )
            self.assertEqual(login_resp.status_code, 200)

            # 2. 非法 Origin 返回 403
            r = client.post(
                "/api/dsh/parse",
                headers={"Origin": "https://evil.test"},
                files={"file": ("session.v3.jsonl.zstd", _make_dsh_zstd(), "application/zstd")},
            )
            self.assertEqual(r.status_code, 403)

            # 3. 非 .zstd 后缀返回 400
            r = client.post(
                "/api/dsh/parse",
                headers={"Origin": self.ORIGIN},
                files={"file": ("notes.txt", b"hello", "text/plain")},
            )
            self.assertEqual(r.status_code, 400)

            # 4. 超大/解压超限返回 413
            with patch("web_app.parse_dsh_zstd", side_effect=DshPayloadTooLargeError("超过上限")):
                r = client.post(
                    "/api/dsh/parse",
                    headers={"Origin": self.ORIGIN},
                    files={"file": ("huge.zstd", _make_dsh_zstd(), "application/zstd")},
                )
                self.assertEqual(r.status_code, 413)

            # 5. 正常解析返回 200 与结构化数据
            r = client.post(
                "/api/dsh/parse",
                headers={"Origin": self.ORIGIN},
                files={"file": ("session.v3.jsonl.zstd", _make_dsh_zstd("排查连接超时"), "application/zstd")},
            )
            self.assertEqual(r.status_code, 200, r.text)
            data = r.json()
            self.assertEqual(data["title"], "排查连接超时")
            self.assertEqual(data["source_key"], "dsh:session-11111111-2222-4333-8444-555555555555")
            self.assertEqual(len(data["turns"]), 1)
            self.assertIn("你好，请问有什么问题？", data["default_markdown"])

    def test_confirm_endpoint_upsert_auto_process_and_error_handling(self):
        patches = self._logged_in_client()
        for p in patches:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in reversed(patches)])

        doc_id = UUID("bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb")
        ver_id = UUID("cccccccc-cccc-4ccc-8ccc-cccccccccccc")
        created_result = SimpleNamespace(
            document_id=doc_id,
            version_id=ver_id,
            version_no=1,
            raw_sha256="a" * 64,
            source_type="conversation",
            source_key="dsh:session-11111111-2222-4333-8444-555555555555",
            created_document=True,
            created_version=True,
            is_published=False,
        )

        app = create_app()
        with TestClient(app, base_url=self.ORIGIN) as client:
            client.post(
                "/api/auth/login",
                headers={"Origin": self.ORIGIN},
                json={"login_name": "alice", "password": "secret-password"},
            )

            # 1. 新建文档 + 默认 auto_process=True
            with (
                patch("web_app.upsert_source_document", return_value=created_result) as mock_upsert,
                patch(
                    "web_app.process_version",
                    return_value={"status": "succeeded", "chunk_count": 7, "is_published": True},
                ) as mock_process,
            ):
                r = client.post(
                    "/api/dsh/confirm",
                    headers={"Origin": self.ORIGIN},
                    json={
                        "source_key": created_result.source_key,
                        "title": "排查连接超时",
                        "content": "# 排查连接超时\n\n## Turn 1\n\n你好",
                        "tags": ["dsh", "postgres"],
                        "metadata": {"model": "deepseek-chat"},
                        "auto_process": True,
                    },
                )
                self.assertEqual(r.status_code, 201, r.text)
                body = r.json()
                self.assertEqual(body["document_id"], str(doc_id))
                self.assertTrue(body["processed"])
                self.assertEqual(body["chunk_count"], 7)
                self.assertIsNone(body["process_error"])
                # 确认强制注入 source_type="conversation" 与 metadata.provider="dsh"
                kwargs = mock_upsert.call_args.kwargs
                self.assertEqual(kwargs["source_type"], "conversation")
                self.assertEqual(kwargs["metadata"]["provider"], "dsh")
                mock_process.assert_called_once()

            # 2. auto_process=False 跳过切块
            with (
                patch("web_app.upsert_source_document", return_value=created_result),
                patch("web_app.process_version") as mock_process,
            ):
                r = client.post(
                    "/api/dsh/confirm",
                    headers={"Origin": self.ORIGIN},
                    json={
                        "source_key": created_result.source_key,
                        "title": "排查连接超时",
                        "content": "# 排查连接超时\n",
                        "auto_process": False,
                    },
                )
                self.assertEqual(r.status_code, 201)
                self.assertFalse(r.json()["processed"])
                mock_process.assert_not_called()

            # 3. 切块失败时优雅降级（文档仍已保存成功）
            with (
                patch("web_app.upsert_source_document", return_value=created_result),
                patch("web_app.process_version", side_effect=RuntimeError("embedding timeout")),
            ):
                r = client.post(
                    "/api/dsh/confirm",
                    headers={"Origin": self.ORIGIN},
                    json={
                        "source_key": created_result.source_key,
                        "title": "排查连接超时",
                        "content": "# 排查连接超时\n",
                        "auto_process": True,
                    },
                )
                self.assertEqual(r.status_code, 201)
                body = r.json()
                self.assertFalse(body["processed"])
                self.assertTrue(body["process_error"])

            # 4. 回收站冲突返回 409
            with patch(
                "web_app.upsert_source_document",
                side_effect=SourceDocumentDeletedError(doc_id),
            ):
                r = client.post(
                    "/api/dsh/confirm",
                    headers={"Origin": self.ORIGIN},
                    json={
                        "source_key": created_result.source_key,
                        "title": "排查连接超时",
                        "content": "# 排查连接超时\n",
                    },
                )
                self.assertEqual(r.status_code, 409)
                self.assertEqual(r.json()["code"], "document_deleted")


if __name__ == "__main__":
    unittest.main()
