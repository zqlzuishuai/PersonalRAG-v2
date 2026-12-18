"""Web /api/profile/* 用户画像配置、记忆编辑、增量提取与审校接口测试。"""
import unittest
from contextlib import ExitStack
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID, uuid4

from psycopg import OperationalError as PsycopgOperationalError
from starlette.testclient import TestClient

from profile_service import (
    ProfileExtractionExecutionError,
    ProfileExtractionInProgressError,
    ProfileRevisionConflictError,
    ProfileRunNotFoundError,
    ProfileRunStateError,
)
from web_app import create_app


class WebProfileApiTests(unittest.TestCase):
    def setUp(self):
        self.stack = self.enterContext(ExitStack())
        self.origin = "https://rag.example.test"
        self.user_id = UUID("11111111-1111-4111-8111-111111111111")
        self.active = True
        self.env = {
            "PERSONALRAG_WEB_SESSION_SECRET": "test-session-secret",
            "PERSONALRAG_WEB_ORIGIN": self.origin,
        }
        self.stack.enter_context(patch("web_app.required_env", side_effect=self.env.__getitem__))
        self.stack.enter_context(patch("web_app.env_bool", side_effect=lambda _k, default=False: default))
        self.stack.enter_context(patch("web_app.load_settings", return_value=SimpleNamespace()))
        self.stack.enter_context(patch("web_app.get_active_user_profile", side_effect=self._fake_profile))
        self.stack.enter_context(patch("web_app.authenticate_password", side_effect=self._fake_login))
        self.app = create_app()
        self.client = self.stack.enter_context(TestClient(self.app, base_url=self.origin))

    def _fake_profile(self, _settings, user_id):
        if not self.active or str(user_id) != str(self.user_id):
            return None
        return {
            "id": self.user_id,
            "login_name": "alice",
            "display_name": "Alice",
            "avatar_storage_key": None,
            "mcp_write_enabled": False,
            "has_mcp_token": False,
        }

    def _fake_login(self, _settings, login_name, password):
        if login_name == "alice" and password == "correct-password":
            return self.user_id
        raise PermissionError("用户名或密码错误")

    def _login(self):
        resp = self.client.post(
            "/api/auth/login",
            headers={"Origin": self.origin},
            json={"login_name": "alice", "password": "correct-password"},
        )
        self.assertEqual(resp.status_code, 200, resp.text)

    def _assert_no_store(self, response):
        self.assertEqual(response.headers.get("cache-control"), "private, no-store")

    def _sample_config(self):
        now = datetime(2026, 12, 11, 9, 0, tzinfo=timezone.utc)
        folder_id = UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
        return {
            "user_id": self.user_id,
            "enabled": True,
            "source_types": ["conversation"],
            "provider_filters": ["chatgpt"],
            "folder_ids": [folder_id],
            "tag_filters": ["work"],
            "dimensions": [
                {
                    "key": "general",
                    "label": "总体概览",
                    "value_type": "text",
                    "enabled": True,
                    "builtin": True,
                    "description": "描述",
                }
            ],
            "extra_instructions": "仅提取技术栈",
            "max_input_tokens": 16000,
            "collapse_long_blocks": True,
            "config_hash": "hash123",
            "created_at": now,
            "updated_at": now,
        }

    def _sample_run(self, run_id: UUID | None = None, status: str = "pending_review"):
        now = datetime(2026, 12, 11, 9, 30, tzinfo=timezone.utc)
        rid = run_id or UUID("bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb")
        vid = UUID("cccccccc-cccc-4ccc-8ccc-cccccccccccc")
        did = UUID("dddddddd-dddd-4ddd-8ddd-dddddddddddd")
        return {
            "id": rid,
            "user_id": self.user_id,
            "status": status,
            "config_hash": "hash123",
            "config_snapshot": {"source_types": ["conversation"]},
            "model_config": {"model": "test-model", "batches": 1, "total_tokens": 500, "merge_called": False},
            "source_version_ids": [vid],
            "source_summaries": [
                {
                    "document_id": str(did),
                    "version_id": str(vid),
                    "version_no": 1,
                    "title": "Chat 1",
                    "source_type": "conversation",
                    "provider": "chatgpt",
                    "updated_at": now.isoformat(),
                }
            ],
            "extracted_delta": {"general": "Python 开发者"},
            "proposed_profile": {"general": "Python 开发者"},
            "error_code": None,
            "error_summary": None,
            "started_at": now,
            "finished_at": now,
            "reviewed_at": None,
            "created_at": now,
            "updated_at": now,
        }

    def _sample_memory(self, *, revision: int = 1, pending_run: dict | None = None):
        now = datetime(2026, 12, 11, 9, 15, tzinfo=timezone.utc)
        return {
            "user_id": self.user_id,
            "profile_data": {"general": "Python 开发者", "skill": ["Python"]},
            "locked_keys": ["general"],
            "rejected_items": {"skill": ["PHP"]},
            "revision": revision,
            "last_extracted_at": now,
            "created_at": now,
            "updated_at": now,
            "pending_source_count": 3,
            "pending_review_run": pending_run,
        }

    def test_auth_origin_and_no_store_headers_on_all_profile_endpoints(self):
        run_id = uuid4()
        read_paths = [
            "/api/profile/config",
            "/api/profile/memory",
            "/api/profile/extractions",
            f"/api/profile/extractions/{run_id}",
        ]
        write_calls = [
            ("PUT", "/api/profile/config", {"enabled": True}),
            ("PUT", "/api/profile/memory", {"expected_revision": 1, "profile_data": {}}),
            ("POST", "/api/profile/extractions", {}),
            ("POST", f"/api/profile/extractions/{run_id}/apply", {"expected_revision": 1}),
            ("POST", f"/api/profile/extractions/{run_id}/discard", None),
        ]

        # 未登录全部返回 401 + no-store（带合法 Origin 时写接口也应先通过 Origin 后被 401 拦截）
        for path in read_paths:
            resp = self.client.get(path)
            self.assertEqual(resp.status_code, 401, path)
            self._assert_no_store(resp)

        for method, path, payload in write_calls:
            resp = self.client.request(method, path, headers={"Origin": self.origin}, json=payload)
            self.assertEqual(resp.status_code, 401, f"{method} {path}")
            self._assert_no_store(resp)

        # 登录后：所有写接口缺少或错误 Origin 必须返回 403 + no-store
        self._login()
        for method, path, payload in write_calls:
            for headers in ({}, {"Origin": "https://evil.example.test"}):
                resp = self.client.request(method, path, headers=headers, json=payload)
                self.assertEqual(resp.status_code, 403, f"{method} {path} {headers}")
                self._assert_no_store(resp)

        # 账号被停用后，立即 401
        self.active = False
        resp = self.client.get("/api/profile/config")
        self.assertEqual(resp.status_code, 401)
        self._assert_no_store(resp)

    def test_route_max_body_sizes_configured_and_enforced(self):
        by_path = {
            (route.path, tuple(sorted(route.methods or []))): route
            for route in self.app.routes
            if getattr(route, "path", "").startswith("/api/profile/")
        }
        self.assertEqual(by_path[("/api/profile/config", ("PUT",))].app.max_body_size, 64 * 1024)
        self.assertEqual(by_path[("/api/profile/memory", ("PUT",))].app.max_body_size, 64 * 1024)
        self.assertEqual(by_path[("/api/profile/extractions", ("POST",))].app.max_body_size, 16 * 1024)
        self.assertEqual(by_path[("/api/profile/extractions/{run_id}/apply", ("POST",))].app.max_body_size, 64 * 1024)
        self.assertEqual(by_path[("/api/profile/extractions/{run_id}/discard", ("POST",))].app.max_body_size, 1024)

        self._login()
        with patch("web_app.discard_profile_extraction") as mock_discard:
            oversize = self.client.post(
                f"/api/profile/extractions/{uuid4()}/discard",
                headers={"Origin": self.origin, "Content-Type": "application/json"},
                content=b"{" + b"a" * 2048 + b"}",
            )
        self.assertEqual(oversize.status_code, 413)
        mock_discard.assert_not_called()

    def test_get_and_put_profile_config(self):
        self._login()
        cfg = self._sample_config()
        with patch("web_app.get_profile_config", return_value=cfg) as mock_get:
            resp = self.client.get("/api/profile/config")
        self.assertEqual(resp.status_code, 200, resp.text)
        self._assert_no_store(resp)
        mock_get.assert_called_once()
        data = resp.json()
        self.assertEqual(data["user_id"], str(self.user_id))
        self.assertEqual(data["folder_ids"], [str(cfg["folder_ids"][0])])
        self.assertEqual(data["created_at"], cfg["created_at"].isoformat())

        with patch("web_app.save_profile_config", return_value=cfg) as mock_save:
            put_resp = self.client.put(
                "/api/profile/config",
                headers={"Origin": self.origin},
                json={"enabled": True, "max_input_tokens": 16000},
            )
        self.assertEqual(put_resp.status_code, 200, put_resp.text)
        self._assert_no_store(put_resp)
        self.assertEqual(mock_save.call_args.args[1:], (self.user_id, {"enabled": True, "max_input_tokens": 16000}))

        # 非法 JSON 与服务层校验失败返回 400
        bad_json = self.client.put(
            "/api/profile/config",
            headers={"Origin": self.origin, "Content-Type": "application/json"},
            content=b"{bad",
        )
        self.assertEqual(bad_json.status_code, 400)
        self._assert_no_store(bad_json)

        with patch("web_app.save_profile_config", side_effect=ValueError("max_input_tokens 必须在 4000 到 128000 之间")):
            bad_val = self.client.put(
                "/api/profile/config",
                headers={"Origin": self.origin},
                json={"max_input_tokens": 100},
            )
        self.assertEqual(bad_val.status_code, 400)
        self._assert_no_store(bad_val)
        self.assertIn("max_input_tokens", bad_val.json()["error"])

    def test_get_and_put_profile_memory_and_revision_conflict(self):
        self._login()
        pending_run = self._sample_run()
        mem = self._sample_memory(revision=2, pending_run=pending_run)

        with patch("web_app.get_user_memory_profile", return_value=mem):
            resp = self.client.get("/api/profile/memory")
        self.assertEqual(resp.status_code, 200, resp.text)
        self._assert_no_store(resp)
        body = resp.json()
        self.assertEqual(body["revision"], 2)
        self.assertEqual(body["pending_source_count"], 3)
        self.assertEqual(body["pending_review_run"]["id"], str(pending_run["id"]))
        self.assertEqual(body["pending_review_run"]["source_version_ids"], [str(pending_run["source_version_ids"][0])])

        updated_mem = self._sample_memory(revision=3)
        with patch("web_app.update_user_memory_profile", return_value=updated_mem) as mock_update:
            put_ok = self.client.put(
                "/api/profile/memory",
                headers={"Origin": self.origin},
                json={
                    "expected_revision": 2,
                    "profile_data": {"general": "Python 开发者"},
                    "locked_keys": ["general"],
                    "rejected_items": {"skill": ["PHP"]},
                },
            )
        self.assertEqual(put_ok.status_code, 200, put_ok.text)
        self._assert_no_store(put_ok)
        self.assertEqual(put_ok.json()["revision"], 3)
        self.assertEqual(mock_update.call_args.kwargs["expected_revision"], 2)

        with patch("web_app.update_user_memory_profile", side_effect=ProfileRevisionConflictError("正式画像版本已更新，请刷新后重试")):
            conflict = self.client.put(
                "/api/profile/memory",
                headers={"Origin": self.origin},
                json={"expected_revision": 1, "profile_data": {}},
            )
        self.assertEqual(conflict.status_code, 409)
        self._assert_no_store(conflict)
        self.assertEqual(conflict.json()["code"], "revision_conflict")

    def test_run_profile_extraction_noop_pending_conflict_and_validation(self):
        self._login()
        noop_res = {"status": "noop", "scanned_count": 0, "remaining_count": 0, "run": None}
        with patch("web_app.run_profile_extraction", return_value=noop_res) as mock_run:
            resp_noop = self.client.post("/api/profile/extractions", headers={"Origin": self.origin})
        self.assertEqual(resp_noop.status_code, 200, resp_noop.text)
        self._assert_no_store(resp_noop)
        self.assertEqual(resp_noop.json(), noop_res)
        self.assertEqual(
            mock_run.call_args.kwargs,
            {"limit": 20, "document_ids": None, "force_reextract": False},
        )

        doc_id = uuid4()
        run_obj = self._sample_run()
        pending_res = {"status": "pending_review", "scanned_count": 1, "remaining_count": 4, "run": run_obj}
        with patch("web_app.run_profile_extraction", return_value=pending_res) as mock_run:
            resp_pending = self.client.post(
                "/api/profile/extractions",
                headers={"Origin": self.origin},
                json={"limit": 5, "document_ids": [str(doc_id)], "force_reextract": True},
            )
        self.assertEqual(resp_pending.status_code, 200, resp_pending.text)
        self._assert_no_store(resp_pending)
        self.assertEqual(resp_pending.json()["status"], "pending_review")
        self.assertEqual(resp_pending.json()["run"]["id"], str(run_obj["id"]))
        self.assertEqual(
            mock_run.call_args.kwargs,
            {"limit": 5, "document_ids": [str(doc_id)], "force_reextract": True},
        )

        with patch("web_app.run_profile_extraction", side_effect=ProfileExtractionInProgressError("当前已有正在进行的画像提取任务")):
            conflict = self.client.post(
                "/api/profile/extractions",
                headers={"Origin": self.origin},
                json={},
            )
        self.assertEqual(conflict.status_code, 409)
        self._assert_no_store(conflict)
        self.assertEqual(conflict.json()["code"], "extraction_in_progress")

        with patch("web_app.run_profile_extraction", side_effect=ValueError("document_ids[] 必须是有效的 UUID")):
            bad_uuid = self.client.post(
                "/api/profile/extractions",
                headers={"Origin": self.origin},
                json={"document_ids": ["not-a-uuid"]},
            )
        self.assertEqual(bad_uuid.status_code, 400)
        self._assert_no_store(bad_uuid)

        with patch(
            "web_app.run_profile_extraction",
            side_effect=ProfileExtractionExecutionError("模型输出格式解析失败或输入无效，请稍后重试或调整提取规则"),
        ):
            exec_err = self.client.post(
                "/api/profile/extractions",
                headers={"Origin": self.origin},
                json={},
            )
        self.assertEqual(exec_err.status_code, 502)
        self._assert_no_store(exec_err)
        self.assertEqual(exec_err.json()["error"], "模型输出格式解析失败或输入无效，请稍后重试或调整提取规则")

        with patch("web_app.run_profile_extraction", side_effect=ProfileExtractionExecutionError("")):
            exec_empty = self.client.post(
                "/api/profile/extractions",
                headers={"Origin": self.origin},
                json={},
            )
        self.assertEqual(exec_empty.status_code, 502)
        self._assert_no_store(exec_empty)
        self.assertEqual(exec_empty.json()["error"], "画像提取执行失败，请查看提取历史")

    def test_list_and_get_profile_extractions(self):
        self._login()
        run_obj = self._sample_run()
        with patch("web_app.list_profile_extractions", return_value=[run_obj]) as mock_list:
            resp_list = self.client.get("/api/profile/extractions?limit=10&offset=5")
        self.assertEqual(resp_list.status_code, 200, resp_list.text)
        self._assert_no_store(resp_list)
        mock_list.assert_called_once_with(self.app.state.settings, self.user_id, limit=10, offset=5)
        self.assertEqual(len(resp_list.json()["runs"]), 1)
        self.assertEqual(resp_list.json()["runs"][0]["id"], str(run_obj["id"]))

        bad_query = self.client.get("/api/profile/extractions?limit=abc")
        self.assertEqual(bad_query.status_code, 400)
        self._assert_no_store(bad_query)

        with patch("web_app.get_profile_extraction", return_value=run_obj) as mock_get:
            resp_one = self.client.get(f"/api/profile/extractions/{run_obj['id']}")
        self.assertEqual(resp_one.status_code, 200, resp_one.text)
        self._assert_no_store(resp_one)
        mock_get.assert_called_once_with(self.app.state.settings, self.user_id, run_obj["id"])
        self.assertEqual(resp_one.json()["id"], str(run_obj["id"]))

        bad_id = self.client.get("/api/profile/extractions/not-a-uuid")
        self.assertEqual(bad_id.status_code, 400)
        self._assert_no_store(bad_id)

        with patch("web_app.get_profile_extraction", side_effect=ProfileRunNotFoundError("提取记录不存在或不属于当前用户")):
            missing = self.client.get(f"/api/profile/extractions/{uuid4()}")
        self.assertEqual(missing.status_code, 404)
        self._assert_no_store(missing)

    def test_apply_and_discard_profile_extraction(self):
        self._login()
        run_id = uuid4()
        applied_run = self._sample_run(run_id=run_id, status="applied")
        applied_profile = self._sample_memory(revision=4)
        apply_res = {"status": "applied", "run": applied_run, "profile": applied_profile}

        with patch("web_app.apply_profile_extraction", return_value=apply_res) as mock_apply:
            resp_apply = self.client.post(
                f"/api/profile/extractions/{run_id}/apply",
                headers={"Origin": self.origin},
                json={"expected_revision": 3, "profile_data": {"general": "Adjusted"}, "rejected_items": {"skill": ["Go"]}},
            )
        self.assertEqual(resp_apply.status_code, 200, resp_apply.text)
        self._assert_no_store(resp_apply)
        self.assertEqual(resp_apply.json()["status"], "applied")
        self.assertEqual(resp_apply.json()["profile"]["revision"], 4)
        self.assertEqual(
            mock_apply.call_args.kwargs,
            {
                "expected_revision": 3,
                "profile_data": {"general": "Adjusted"},
                "rejected_items": {"skill": ["Go"]},
            },
        )

        with patch("web_app.apply_profile_extraction", side_effect=ProfileRevisionConflictError("版本冲突")):
            rev_conflict = self.client.post(
                f"/api/profile/extractions/{run_id}/apply",
                headers={"Origin": self.origin},
                json={"expected_revision": 1},
            )
        self.assertEqual(rev_conflict.status_code, 409)
        self._assert_no_store(rev_conflict)
        self.assertEqual(rev_conflict.json()["code"], "revision_conflict")

        with patch("web_app.apply_profile_extraction", side_effect=ProfileRunStateError("仅 pending_review 可操作")):
            state_conflict = self.client.post(
                f"/api/profile/extractions/{run_id}/apply",
                headers={"Origin": self.origin},
                json={"expected_revision": 3},
            )
        self.assertEqual(state_conflict.status_code, 409)
        self._assert_no_store(state_conflict)
        self.assertEqual(state_conflict.json()["code"], "invalid_run_state")

        with patch("web_app.apply_profile_extraction", side_effect=ProfileRunNotFoundError("不存在")):
            not_found = self.client.post(
                f"/api/profile/extractions/{run_id}/apply",
                headers={"Origin": self.origin},
                json={"expected_revision": 3},
            )
        self.assertEqual(not_found.status_code, 404)
        self._assert_no_store(not_found)

        discarded_run = self._sample_run(run_id=run_id, status="discarded")
        with patch("web_app.discard_profile_extraction", return_value={"status": "discarded", "run": discarded_run}) as mock_discard:
            resp_discard = self.client.post(
                f"/api/profile/extractions/{run_id}/discard",
                headers={"Origin": self.origin},
            )
        self.assertEqual(resp_discard.status_code, 200, resp_discard.text)
        self._assert_no_store(resp_discard)
        self.assertEqual(resp_discard.json()["status"], "discarded")
        mock_discard.assert_called_once_with(self.app.state.settings, self.user_id, run_id)

        with patch("web_app.discard_profile_extraction", side_effect=ProfileRunStateError("已应用")):
            discard_conflict = self.client.post(
                f"/api/profile/extractions/{run_id}/discard",
                headers={"Origin": self.origin},
            )
        self.assertEqual(discard_conflict.status_code, 409)
        self._assert_no_store(discard_conflict)
        self.assertEqual(discard_conflict.json()["code"], "invalid_run_state")

    def test_psycopg_and_unexpected_errors_are_sanitized_with_no_store(self):
        self._login()
        with patch("web_app.get_profile_config", side_effect=PsycopgOperationalError("secret dsn postgres://...")):
            db_err = self.client.get("/api/profile/config")
        self.assertEqual(db_err.status_code, 503)
        self._assert_no_store(db_err)
        self.assertNotIn("secret dsn", db_err.text)

        with self.assertLogs("web_app", level="ERROR") as captured_logs:
            with patch("web_app.get_user_memory_profile", side_effect=RuntimeError("C:\\secret\\path\\boom")):
                internal_err = self.client.get("/api/profile/memory")
        self.assertEqual(internal_err.status_code, 500)
        self._assert_no_store(internal_err)
        self.assertNotIn("secret", internal_err.text)
        self.assertTrue(any("读取正式用户画像失败" in msg for msg in captured_logs.output))


if __name__ == "__main__":
    unittest.main()
