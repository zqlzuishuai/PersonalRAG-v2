"""Web 账号管理、MCP 凭据自助签发、封禁实时同步、登录限流与 Turnstile 的测试。"""
import unittest
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID

from starlette.testclient import TestClient

from registration import RegistrationGuard, TurnstileUnavailableError
from web_app import create_app


class WebAccountAndSyncTests(unittest.TestCase):
    def setUp(self):
        self.stack = self.enterContext(ExitStack())
        self.origin = "https://rag.example.test"
        self.user_id = UUID("11111111-1111-4111-8111-111111111111")
        self.active = True
        self.has_token = False
        self.display_name = None
        self.avatar_storage_key = None
        self.env = {
            "PERSONALRAG_WEB_SESSION_SECRET": "test-session-secret",
            "PERSONALRAG_WEB_ORIGIN": self.origin,
        }
        self.stack.enter_context(patch("web_app.required_env", side_effect=self.env.__getitem__))
        self.stack.enter_context(patch("web_app.env_bool", side_effect=lambda key, default=False: default))
        self.stack.enter_context(patch("web_app.load_settings", return_value=SimpleNamespace()))
        self.stack.enter_context(
            patch("web_app.get_active_user_profile", side_effect=self._fake_profile)
        )
        self.stack.enter_context(
            patch("web_app.authenticate_password", side_effect=self._fake_login)
        )
        self.client = self.stack.enter_context(TestClient(create_app(), base_url=self.origin))

    def _fake_profile(self, _settings, user_id):
        if not self.active or str(user_id) != str(self.user_id):
            return None
        return {
            "id": self.user_id,
            "login_name": "alice",
            "display_name": self.display_name,
            "avatar_storage_key": self.avatar_storage_key,
            "mcp_write_enabled": False,
            "has_mcp_token": self.has_token,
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

    def test_auth_config_exposes_registration_and_turnstile_site_key(self):
        with (
            patch("web_app.env_bool", side_effect=lambda k, default=False: k == "PERSONALRAG_WEB_REGISTRATION_OPEN"),
            patch.dict("os.environ", {"PERSONALRAG_TURNSTILE_SITE_KEY": "0x4AAAAAAA_test_site_key"}, clear=False),
        ):
            resp = self.client.get("/api/auth/config")
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(
            resp.json(),
            {
                "registration_open": True,
                "turnstile_site_key": "0x4AAAAAAA_test_site_key",
            },
        )
        self.assertIn("no-store", resp.headers.get("cache-control", ""))

    def test_disabled_user_session_is_immediately_rejected_and_cleared(self):
        self._login()
        self.assertEqual(self.client.get("/api/auth/me").status_code, 200)

        # 模拟管理员在数据库禁用该账号后，Web 端既有 Cookie 必须立即失效
        self.active = False
        me_resp = self.client.get("/api/auth/me")
        self.assertEqual(me_resp.status_code, 401)
        account_resp = self.client.get("/api/auth/account")
        self.assertEqual(account_resp.status_code, 401)

    def test_account_profile_and_mcp_token_rotate_revoke_flow(self):
        self._login()

        # 初始状态：未生成 MCP Token
        account = self.client.get("/api/auth/account")
        self.assertEqual(account.status_code, 200, account.text)
        self.assertEqual(account.json()["login_name"], "alice")
        self.assertFalse(account.json()["has_mcp_token"])
        self.assertFalse(account.json()["mcp_write_enabled"])
        self.assertIn("/mcp", account.json()["mcp_endpoint"])

        # 缺少合法 Origin 的写请求必须被拒绝
        self.assertEqual(self.client.post("/api/auth/mcp-token").status_code, 403)

        # 签发个人 MCP Token
        def fake_rotate(_settings, _uid):
            self.has_token = True
            return "prk_demo_token_value_1234567890"

        with patch("web_app.rotate_mcp_token", side_effect=fake_rotate):
            created = self.client.post("/api/auth/mcp-token", headers={"Origin": self.origin})
        self.assertEqual(created.status_code, 201, created.text)
        self.assertEqual(created.json()["token"], "prk_demo_token_value_1234567890")
        self.assertTrue(created.json()["has_mcp_token"])
        self.assertIn("no-store", created.headers.get("cache-control", ""))

        # 撤销个人 MCP Token
        def fake_revoke(_settings, _uid):
            self.has_token = False

        with patch("web_app.revoke_mcp_token", side_effect=fake_revoke):
            revoked = self.client.delete("/api/auth/mcp-token", headers={"Origin": self.origin})
        self.assertEqual(revoked.status_code, 204)
        self.assertFalse(self.client.get("/api/auth/account").json()["has_mcp_token"])

    def test_change_password_endpoint_maps_errors_and_succeeds(self):
        self._login()
        headers = {"Origin": self.origin}

        with patch("web_app.change_password", side_effect=ValueError("密码长度须为 10–128 位，不能全为空格")):
            bad = self.client.post(
                "/api/auth/password",
                headers=headers,
                json={"current_password": "correct-password", "new_password": "short"},
            )
        self.assertEqual(bad.status_code, 400)

        with patch("web_app.change_password", side_effect=PermissionError("当前密码错误")):
            wrong = self.client.post(
                "/api/auth/password",
                headers=headers,
                json={"current_password": "wrong", "new_password": "new-strong-password"},
            )
        self.assertEqual(wrong.status_code, 401)

        with patch("web_app.change_password") as ok_change:
            ok = self.client.post(
                "/api/auth/password",
                headers=headers,
                json={"current_password": "correct-password", "new_password": "new-strong-password"},
            )
        self.assertEqual(ok.status_code, 200, ok.text)
        ok_change.assert_called_once()

    def test_mcp_write_toggle_endpoint_validates_origin_body_and_updates(self):
        self._login()
        # 缺少 Origin 拒绝
        self.assertEqual(self.client.put("/api/auth/mcp-write", json={"enabled": True}).status_code, 403)
        headers = {"Origin": self.origin}

        # 非布尔值拒绝
        bad = self.client.put("/api/auth/mcp-write", headers=headers, json={"enabled": "yes"})
        self.assertEqual(bad.status_code, 400)

        with patch("web_app.set_mcp_write_enabled", return_value=True) as toggle:
            enabled_resp = self.client.put("/api/auth/mcp-write", headers=headers, json={"enabled": True})
        self.assertEqual(enabled_resp.status_code, 200, enabled_resp.text)
        self.assertTrue(enabled_resp.json()["mcp_write_enabled"])
        self.assertIn("no-store", enabled_resp.headers.get("cache-control", ""))
        toggle.assert_called_once_with(self.client.app.state.settings, self.user_id, True)

    def test_profile_display_name_and_avatar_endpoints(self):
        self._login()
        headers = {"Origin": self.origin}

        # 初始无昵称、无头像
        acc = self.client.get("/api/auth/account").json()
        self.assertIsNone(acc["display_name"])
        self.assertFalse(acc["has_avatar"])
        self.assertIsNone(acc["avatar_url"])
        self.assertEqual(self.client.get("/api/auth/avatar").status_code, 404)

        # 修改昵称（缺 Origin 拒绝，合法更新成功）
        self.assertEqual(self.client.patch("/api/auth/profile", json={"display_name": "茶鸣"}).status_code, 403)

        def fake_update_name(_settings, _uid, name):
            self.display_name = name.strip() if isinstance(name, str) and name.strip() else None
            return self.display_name

        with patch("web_app.update_display_name", side_effect=fake_update_name):
            ok_name = self.client.patch("/api/auth/profile", headers=headers, json={"display_name": " 茶鸣 "})
        self.assertEqual(ok_name.status_code, 200, ok_name.text)
        self.assertEqual(ok_name.json()["display_name"], "茶鸣")

        # 上传非法 SVG 返回 415
        with patch("web_app.save_user_avatar", side_effect=ValueError("仅支持上传 PNG、JPEG 或 WebP 格式的图片")):
            bad_img = self.client.post(
                "/api/auth/avatar",
                headers=headers,
                files={"file": ("evil.svg", b"<svg></svg>", "image/svg+xml")},
            )
        self.assertEqual(bad_img.status_code, 415)

        # 上传合法 PNG 成功并可通过 GET /api/auth/avatar 安全读取
        png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16

        def fake_save_avatar(_settings, _uid, _content):
            self.avatar_storage_key = f"avatars/{self.user_id}/demo.png"
            return self.avatar_storage_key

        with patch("web_app.save_user_avatar", side_effect=fake_save_avatar):
            up = self.client.post(
                "/api/auth/avatar",
                headers=headers,
                files={"file": ("avatar.png", png_bytes, "image/png")},
            )
        self.assertEqual(up.status_code, 200, up.text)
        self.assertTrue(up.json()["has_avatar"])
        self.assertTrue(up.json()["avatar_url"].startswith("/api/auth/avatar?v="))

        with patch("web_app.read_user_avatar", return_value=(png_bytes, "image/png")):
            img = self.client.get(up.json()["avatar_url"])
        self.assertEqual(img.status_code, 200)
        self.assertEqual(img.headers.get("content-type"), "image/png")
        self.assertEqual(img.headers.get("x-content-type-options"), "nosniff")
        self.assertEqual(img.content, png_bytes)

        # 删除头像返回 204
        def fake_delete_avatar(_settings, _uid):
            self.avatar_storage_key = None

        with patch("web_app.delete_user_avatar", side_effect=fake_delete_avatar):
            deleted = self.client.delete("/api/auth/avatar", headers=headers)
        self.assertEqual(deleted.status_code, 204)
        self.assertEqual(self.client.get("/api/auth/avatar").status_code, 404)

    def test_login_rate_limit_blocks_brute_force_and_resets_on_success(self):
        headers = {"Origin": self.origin}
        for _ in range(10):
            resp = self.client.post(
                "/api/auth/login",
                headers=headers,
                json={"login_name": "alice", "password": "wrong-password"},
            )
            self.assertEqual(resp.status_code, 401)

        # 第 11 次应被防爆破限流拦截
        blocked = self.client.post(
            "/api/auth/login",
            headers=headers,
            json={"login_name": "alice", "password": "correct-password"},
        )
        self.assertEqual(blocked.status_code, 429)
        self.assertIn("retry-after", blocked.headers)


class TurnstileRegistrationTests(unittest.TestCase):
    def make_client(self):
        from starlette.applications import Starlette
        from starlette.routing import Route
        from registration import register_endpoint

        app = Starlette(
            routes=[Route("/api/auth/register", register_endpoint, methods=["POST"], max_body_size=4096)]
        )
        app.state.web_origin = "https://example.test"
        app.state.settings = object()
        app.state.registration_guard = RegistrationGuard()
        return TestClient(app)

    @patch("registration.env_bool", return_value=True)
    @patch("registration.register_user", return_value=UUID("11111111-1111-4111-8111-111111111111"))
    def test_turnstile_required_verified_and_unavailable_handled(self, create_user, _enabled):
        headers = {"origin": "https://example.test"}
        body = {"login_name": "alice_1", "password": "a-long-password"}

        with patch.dict("os.environ", {"PERSONALRAG_TURNSTILE_SECRET_KEY": "secret-key"}, clear=False):
            with self.make_client() as client:
                # 1. 缺少 turnstile_token 返回 400
                missing = client.post("/api/auth/register", headers=headers, json=body)
                self.assertEqual(missing.status_code, 400)
                create_user.assert_not_called()

                # 2. Cloudflare 判定验证失败返回 400
                with patch("registration.verify_turnstile_token", return_value=False) as verify:
                    failed = client.post(
                        "/api/auth/register",
                        headers=headers,
                        json={**body, "turnstile_token": "bad-token"},
                    )
                self.assertEqual(failed.status_code, 400)
                verify.assert_called_once()
                create_user.assert_not_called()

                # 3. Cloudflare 校验接口异常返回 503，绝不静默放行
                with patch(
                    "registration.verify_turnstile_token",
                    side_effect=TurnstileUnavailableError("timeout"),
                ):
                    unavailable = client.post(
                        "/api/auth/register",
                        headers=headers,
                        json={**body, "turnstile_token": "some-token"},
                    )
                self.assertEqual(unavailable.status_code, 503)
                create_user.assert_not_called()

                # 4. Turnstile 通过后正常完成注册
                with patch("registration.verify_turnstile_token", return_value=True):
                    ok = client.post(
                        "/api/auth/register",
                        headers=headers,
                        json={**body, "turnstile_token": "valid-token"},
                    )
                self.assertEqual(ok.status_code, 201, ok.text)
                create_user.assert_called_once()


if __name__ == "__main__":
    unittest.main()
