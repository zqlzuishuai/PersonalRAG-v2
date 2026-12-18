"""账号与 MCP 凭据同步服务层的单元测试。"""
import hashlib
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import UUID

from argon2 import PasswordHasher

from auth import (
    change_password,
    delete_user_avatar,
    detect_avatar_image,
    get_active_user_profile,
    read_user_avatar,
    revoke_mcp_token,
    rotate_mcp_token,
    save_user_avatar,
    set_mcp_write_enabled,
    update_display_name,
)


class AccountSyncServiceTests(unittest.TestCase):
    def setUp(self):
        self.settings = object()
        self.user_id = UUID("11111111-1111-4111-8111-111111111111")

    def test_get_active_user_profile_returns_profile_or_none(self):
        # 活跃用户应返回账号基础资料与 MCP 状态摘要
        row = {
            "id": self.user_id,
            "login_name": "alice",
            "mcp_write_enabled": False,
            "has_mcp_token": True,
        }
        auth_ctx = MagicMock()
        cursor = auth_ctx.__enter__.return_value.cursor.return_value.__enter__.return_value
        cursor.execute.return_value.fetchone.return_value = row

        with patch("auth.auth_connection", return_value=auth_ctx):
            profile = get_active_user_profile(self.settings, self.user_id)

        self.assertEqual(profile, row)
        query, params = cursor.execute.call_args.args
        self.assertIn("status = 'active'", query)
        self.assertEqual(params, (self.user_id,))

        # 账号被禁用或不存在时返回 None
        cursor.execute.return_value.fetchone.return_value = None
        with patch("auth.auth_connection", return_value=auth_ctx):
            self.assertIsNone(get_active_user_profile(self.settings, self.user_id))

    def test_rotate_mcp_token_stores_only_sha256_hash_and_returns_plaintext(self):
        tx_ctx = MagicMock()
        conn = tx_ctx.__enter__.return_value
        conn.execute.return_value.fetchone.return_value = (self.user_id,)

        with patch("auth.user_transaction", return_value=tx_ctx) as tx:
            raw_token = rotate_mcp_token(self.settings, self.user_id)

        self.assertTrue(raw_token.startswith("prk_"))
        self.assertGreaterEqual(len(raw_token), 40)
        tx.assert_called_once_with(self.settings, self.user_id)

        query, params = conn.execute.call_args.args
        self.assertIn("UPDATE rag.users", query)
        self.assertIn("status = 'active'", query)
        stored_hash, target_user_id = params
        self.assertEqual(target_user_id, self.user_id)
        self.assertNotEqual(stored_hash, raw_token)
        self.assertEqual(stored_hash, hashlib.sha256(raw_token.encode("utf-8")).hexdigest())

    def test_rotate_and_revoke_mcp_token_reject_disabled_user(self):
        tx_ctx = MagicMock()
        conn = tx_ctx.__enter__.return_value
        conn.execute.return_value.fetchone.return_value = None

        with patch("auth.user_transaction", return_value=tx_ctx):
            with self.assertRaises(PermissionError):
                rotate_mcp_token(self.settings, self.user_id)
            with self.assertRaises(PermissionError):
                revoke_mcp_token(self.settings, self.user_id)

    def test_revoke_mcp_token_clears_hash_for_active_user(self):
        tx_ctx = MagicMock()
        conn = tx_ctx.__enter__.return_value
        conn.execute.return_value.fetchone.return_value = (self.user_id,)

        with patch("auth.user_transaction", return_value=tx_ctx) as tx:
            revoke_mcp_token(self.settings, self.user_id)

        tx.assert_called_once_with(self.settings, self.user_id)
        query, params = conn.execute.call_args.args
        self.assertIn("mcp_token_hash = NULL", query)
        self.assertIn("status = 'active'", query)
        self.assertEqual(params, (self.user_id,))

    def test_change_password_validates_old_and_new_password_and_updates_hash(self):
        old_hash = PasswordHasher().hash("old-strong-password")
        tx_ctx = MagicMock()
        conn = tx_ctx.__enter__.return_value
        cursor = conn.cursor.return_value.__enter__.return_value

        # 1. 新密码不满足长度/空白要求时，应在写库前直接拒绝
        for bad_password in ("short", " " * 12, "x" * 129, 1234567890):
            with self.subTest(bad_password=bad_password), self.assertRaises(ValueError):
                change_password(self.settings, self.user_id, "old-strong-password", bad_password)

        # 2. 旧密码不匹配时拒绝修改
        cursor.execute.return_value.fetchone.return_value = {"password_hash": old_hash}
        with patch("auth.user_transaction", return_value=tx_ctx):
            with self.assertRaises(PermissionError):
                change_password(
                    self.settings,
                    self.user_id,
                    "wrong-old-password",
                    "new-strong-password",
                )

        # 3. 合法旧密码与新密码会写入新的 Argon2 哈希
        cursor.execute.reset_mock()
        cursor.execute.side_effect = [
            MagicMock(fetchone=MagicMock(return_value={"password_hash": old_hash})),
            MagicMock(fetchone=MagicMock(return_value={"id": self.user_id})),
        ]
        with patch("auth.user_transaction", return_value=tx_ctx):
            change_password(
                self.settings,
                self.user_id,
                "old-strong-password",
                "new-strong-password",
            )

        self.assertEqual(cursor.execute.call_count, 2)
        update_query, update_params = cursor.execute.call_args_list[1].args
        self.assertIn("UPDATE rag.users", update_query)
        self.assertIn("password_hash = %s", update_query)
        new_hash, target_user_id = update_params
        self.assertEqual(target_user_id, self.user_id)
        self.assertNotEqual(new_hash, "new-strong-password")
        self.assertTrue(PasswordHasher().verify(new_hash, "new-strong-password"))

    def test_set_mcp_write_enabled_updates_active_user_and_validates_bool(self):
        # 非严格布尔值必须拒绝
        for bad in ("true", 1, 0, None):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                set_mcp_write_enabled(self.settings, self.user_id, bad)

        tx_ctx = MagicMock()
        conn = tx_ctx.__enter__.return_value
        conn.execute.return_value.fetchone.return_value = (True,)
        with patch("auth.user_transaction", return_value=tx_ctx) as tx:
            result = set_mcp_write_enabled(self.settings, self.user_id, True)
        self.assertTrue(result)
        tx.assert_called_once_with(self.settings, self.user_id)
        query, params = conn.execute.call_args.args
        self.assertIn("mcp_write_enabled = %s", query)
        self.assertIn("status = 'active'", query)
        self.assertEqual(params, (True, self.user_id))

        # 禁用用户不可修改写权限
        conn.execute.return_value.fetchone.return_value = None
        with patch("auth.user_transaction", return_value=tx_ctx):
            with self.assertRaises(PermissionError):
                set_mcp_write_enabled(self.settings, self.user_id, False)

    def test_update_display_name_trims_allows_clear_and_rejects_too_long(self):
        with self.assertRaises(ValueError):
            update_display_name(self.settings, self.user_id, "a" * 51)
        with self.assertRaises(ValueError):
            update_display_name(self.settings, self.user_id, 123)

        tx_ctx = MagicMock()
        conn = tx_ctx.__enter__.return_value
        conn.execute.return_value.fetchone.return_value = ("茶鸣",)
        with patch("auth.user_transaction", return_value=tx_ctx):
            updated = update_display_name(self.settings, self.user_id, "  茶鸣  ")
        self.assertEqual(updated, "茶鸣")
        _, params = conn.execute.call_args.args
        self.assertEqual(params, ("茶鸣", self.user_id))

        # 纯空白视为清空昵称（写 NULL）
        conn.execute.return_value.fetchone.return_value = (None,)
        with patch("auth.user_transaction", return_value=tx_ctx):
            cleared = update_display_name(self.settings, self.user_id, "   ")
        self.assertIsNone(cleared)
        _, params = conn.execute.call_args.args
        self.assertEqual(params, (None, self.user_id))

    def test_avatar_detect_save_read_replace_and_delete(self):
        png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
        jpeg_bytes = b"\xff\xd8\xff\xe0" + b"\x00" * 32
        webp_bytes = b"RIFF\x24\x00\x00\x00WEBP" + b"\x00" * 32

        self.assertEqual(detect_avatar_image(png_bytes), ("image/png", ".png"))
        self.assertEqual(detect_avatar_image(jpeg_bytes), ("image/jpeg", ".jpg"))
        self.assertEqual(detect_avatar_image(webp_bytes), ("image/webp", ".webp"))
        with self.assertRaises(ValueError):
            detect_avatar_image(b"<svg><script>alert(1)</script></svg>")

        with tempfile.TemporaryDirectory() as tmp:
            settings = SimpleNamespace(raw_storage_dir=Path(tmp))
            tx_ctx = MagicMock()
            conn = tx_ctx.__enter__.return_value
            conn.execute.side_effect = [
                MagicMock(fetchone=MagicMock(return_value=(None,))),
                MagicMock(fetchone=MagicMock(return_value=(self.user_id,))),
            ]
            with patch("auth.user_transaction", return_value=tx_ctx):
                key1 = save_user_avatar(settings, self.user_id, png_bytes)

            self.assertTrue(key1.startswith(f"avatars/{self.user_id}/"))
            self.assertTrue(key1.endswith(".png"))
            self.assertTrue((Path(tmp) / key1).is_file())

            # 读取头像返回原字节与正确 MIME
            loaded = read_user_avatar(settings, self.user_id, key1)
            self.assertEqual(loaded, (png_bytes, "image/png"))
            # 拒绝越权读取他人目录
            self.assertIsNone(read_user_avatar(settings, UUID(int=2), key1))

            # 替换头像会清理旧磁盘文件
            conn.execute.reset_mock()
            conn.execute.side_effect = [
                MagicMock(fetchone=MagicMock(return_value=(key1,))),
                MagicMock(fetchone=MagicMock(return_value=(self.user_id,))),
            ]
            with patch("auth.user_transaction", return_value=tx_ctx):
                key2 = save_user_avatar(settings, self.user_id, jpeg_bytes)
            self.assertFalse((Path(tmp) / key1).exists())
            self.assertTrue((Path(tmp) / key2).is_file())

            # 删除头像会置空并删除磁盘文件
            conn.execute.reset_mock()
            conn.execute.side_effect = [
                MagicMock(fetchone=MagicMock(return_value=(key2,))),
                MagicMock(fetchone=MagicMock(return_value=(self.user_id,))),
            ]
            with patch("auth.user_transaction", return_value=tx_ctx):
                delete_user_avatar(settings, self.user_id)
            self.assertFalse((Path(tmp) / key2).exists())


if __name__ == "__main__":
    unittest.main()
