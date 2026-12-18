import hashlib
import secrets
from typing import Any
from uuid import UUID, uuid4

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from psycopg.rows import dict_row

from config import Settings
from db import auth_connection, user_transaction
from documents import save_snapshot, storage_path

# MCP 个人访问令牌统一前缀，便于用户辨识及后续做密钥泄露扫描。
MCP_TOKEN_PREFIX = "prk_"
# 头像文件大小上限：2 MiB（仅允许真实 PNG / JPEG / WebP 位图，禁止 SVG 防 XSS）。
MAX_AVATAR_SIZE = 2 * 1024 * 1024


def detect_avatar_image(content: bytes) -> tuple[str, str]:
    """按文件魔数识别合法头像图片格式，返回 (media_type, 扩展名)。

    不信任前端传入的 Content-Type 或文件名后缀，明确拒绝 SVG/HTML 等非位图内容。
    """
    if not isinstance(content, bytes) or not content:
        raise ValueError("请上传有效的图片文件")
    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png", ".png"
    if content.startswith(b"\xff\xd8\xff"):
        return "image/jpeg", ".jpg"
    if len(content) >= 12 and content[:4] == b"RIFF" and content[8:12] == b"WEBP":
        return "image/webp", ".webp"
    raise ValueError("仅支持上传 PNG、JPEG 或 WebP 格式的图片")


def validate_password(password: str) -> None:
    """校验密码长度与内容规则，与注册接口保持一致。"""
    if not isinstance(password, str) or not 10 <= len(password) <= 128 or not password.strip():
        raise ValueError("密码长度须为 10–128 位，不能全为空格")


def hash_mcp_token(raw_token: str) -> str:
    """计算 MCP 原始令牌的 SHA-256 十六进制摘要（数据库只存哈希，不存明文）。"""
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def authenticate_token(settings: Settings, token: str) -> UUID:
    """验证原始 MCP Bearer Token，返回对应的活跃用户 ID。"""
    if not isinstance(token, str) or not token.strip():
        raise PermissionError("无效的访问令牌")

    token_hash = hash_mcp_token(token)

    with auth_connection(settings) as conn:
        row = conn.execute(
            """
            SELECT id
            FROM rag.users
            WHERE mcp_token_hash = %s
                AND status = 'active'
            """,
            (token_hash,),
        ).fetchone()

    if row is None:
        raise PermissionError("无效的访问令牌")
    return UUID(str(row[0]))


def user_can_write_mcp(settings: Settings, user_id: UUID) -> bool:
    """使用只读认证角色检查指定活跃用户是否开启了 MCP 写入权限。"""
    normalized_id = UUID(str(user_id))
    with auth_connection(settings) as conn:
        row = conn.execute(
            """
            SELECT mcp_write_enabled
            FROM rag.users
            WHERE id = %s AND status = 'active'
            """,
            (normalized_id,),
        ).fetchone()
    return row is not None and row[0] is True


def get_active_user_profile(settings: Settings, user_id: UUID | str) -> dict[str, Any] | None:
    """查询处于 active 状态的用户资料与 MCP 凭据摘要；禁用或不存在时返回 None。

    供 Web 会话鉴权与账号设置页共用，确保禁用账号后 Web 与 MCP 同步失效。
    """
    try:
        normalized_id = UUID(str(user_id))
    except (ValueError, TypeError):
        return None

    with auth_connection(settings) as conn, conn.cursor(row_factory=dict_row) as cur:
        row = cur.execute(
            """
            SELECT
                id,
                login_name,
                display_name,
                avatar_storage_key,
                mcp_write_enabled,
                (mcp_token_hash IS NOT NULL) AS has_mcp_token
            FROM rag.users
            WHERE id = %s
                AND status = 'active'
            """,
            (normalized_id,),
        ).fetchone()
    return dict(row) if row is not None else None


def rotate_mcp_token(settings: Settings, user_id: UUID | str) -> str:
    """为当前活跃用户生成或轮换个人 MCP Token。

    - 写入走 user_transaction，受 rag.users 的强制行级安全策略 users_self 约束；
    - 数据库仅保存 SHA-256 哈希，明文令牌仅在本次返回给调用方展示一次；
    - 轮换后旧令牌立即失效。
    """
    normalized_id = UUID(str(user_id))
    raw_token = f"{MCP_TOKEN_PREFIX}{secrets.token_urlsafe(32)}"
    token_hash = hash_mcp_token(raw_token)

    with user_transaction(settings, normalized_id) as conn:
        row = conn.execute(
            """
            UPDATE rag.users
            SET mcp_token_hash = %s
            WHERE id = %s
                AND status = 'active'
            RETURNING id
            """,
            (token_hash, normalized_id),
        ).fetchone()

    if row is None:
        raise PermissionError("当前账号不可用，无法更新 MCP 凭据")
    return raw_token


def revoke_mcp_token(settings: Settings, user_id: UUID | str) -> None:
    """撤销当前活跃用户的个人 MCP Token，使其下一次 MCP 请求立即失效。"""
    normalized_id = UUID(str(user_id))
    with user_transaction(settings, normalized_id) as conn:
        row = conn.execute(
            """
            UPDATE rag.users
            SET mcp_token_hash = NULL
            WHERE id = %s
                AND status = 'active'
            RETURNING id
            """,
            (normalized_id,),
        ).fetchone()

    if row is None:
        raise PermissionError("当前账号不可用，无法撤销 MCP 凭据")


def set_mcp_write_enabled(settings: Settings, user_id: UUID | str, enabled: bool) -> bool:
    """切换当前活跃用户的 MCP 写入权限开关。

    写入走 user_transaction，受 rag.users 的强制 RLS 策略 users_self 限制，
    用户仅能修改自己的 mcp_write_enabled；变更后 MCP 端下一次请求立即生效。
    """
    if type(enabled) is not bool:
        raise ValueError("enabled 必须是布尔值")

    normalized_id = UUID(str(user_id))
    with user_transaction(settings, normalized_id) as conn:
        row = conn.execute(
            """
            UPDATE rag.users
            SET mcp_write_enabled = %s
            WHERE id = %s
                AND status = 'active'
            RETURNING mcp_write_enabled
            """,
            (enabled, normalized_id),
        ).fetchone()

    if row is None:
        raise PermissionError("当前账号不可用，无法更新 MCP 写入权限")
    return bool(row[0])


def update_display_name(
    settings: Settings,
    user_id: UUID | str,
    display_name: str | None,
) -> str | None:
    """更新当前活跃用户的展示昵称；传 None 或纯空白时清空昵称（回退显示 login_name）。"""
    if display_name is None:
        normalized_name: str | None = None
    elif isinstance(display_name, str):
        cleaned = display_name.strip()
        if len(cleaned) > 50:
            raise ValueError("昵称长度不能超过 50 个字符")
        normalized_name = cleaned or None
    else:
        raise ValueError("昵称必须是字符串或 null")

    normalized_id = UUID(str(user_id))
    with user_transaction(settings, normalized_id) as conn:
        row = conn.execute(
            """
            UPDATE rag.users
            SET display_name = %s
            WHERE id = %s
                AND status = 'active'
            RETURNING display_name
            """,
            (normalized_name, normalized_id),
        ).fetchone()

    if row is None:
        raise PermissionError("当前账号不可用，无法更新昵称")
    return row[0]


def _remove_avatar_file(settings: Settings, user_id: UUID, storage_key: str | None) -> None:
    """尽力清理指定用户目录下的旧头像磁盘文件，避免磁盘残留孤儿文件。"""
    if not storage_key or not storage_key.startswith(f"avatars/{user_id}/"):
        return
    try:
        target = storage_path(settings.raw_storage_dir.resolve(), storage_key)
        target.unlink(missing_ok=True)
    except (OSError, ValueError):
        pass


def save_user_avatar(settings: Settings, user_id: UUID | str, content: bytes) -> str:
    """校验并原子保存用户上传的头像图片，再更新 rag.users.avatar_storage_key。

    - 文件写入 raw_storage_dir/avatars/<user_id>/<uuid>.<ext>，数据库仅保存相对路径；
    - 数据库事务失败时回滚清理新写入文件；提交成功后清理旧头像文件。
    """
    if not isinstance(content, bytes) or not content:
        raise ValueError("请上传有效的图片文件")
    if len(content) > MAX_AVATAR_SIZE:
        raise ValueError("头像图片大小不能超过 2 MB")

    _, ext = detect_avatar_image(content)
    normalized_id = UUID(str(user_id))
    root = settings.raw_storage_dir.resolve()
    new_key = f"avatars/{normalized_id}/{uuid4()}{ext}"
    new_path = storage_path(root, new_key)

    # 先原子落盘，再在事务内更新数据库指针；若事务异常立即删除新文件防孤儿。
    save_snapshot(new_path, content)
    old_key: str | None = None
    try:
        with user_transaction(settings, normalized_id) as conn:
            current = conn.execute(
                """
                SELECT avatar_storage_key
                FROM rag.users
                WHERE id = %s
                    AND status = 'active'
                FOR UPDATE
                """,
                (normalized_id,),
            ).fetchone()
            if current is None:
                raise PermissionError("当前账号不可用，无法更新头像")
            old_key = current[0]
            updated = conn.execute(
                """
                UPDATE rag.users
                SET avatar_storage_key = %s
                WHERE id = %s
                    AND status = 'active'
                RETURNING id
                """,
                (new_key, normalized_id),
            ).fetchone()
            if updated is None:
                raise PermissionError("当前账号不可用，无法更新头像")
    except Exception:
        try:
            new_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise

    if old_key and old_key != new_key:
        _remove_avatar_file(settings, normalized_id, old_key)
    return new_key


def delete_user_avatar(settings: Settings, user_id: UUID | str) -> None:
    """清空当前活跃用户的自定义头像并清理对应磁盘文件。"""
    normalized_id = UUID(str(user_id))
    old_key: str | None = None
    with user_transaction(settings, normalized_id) as conn:
        current = conn.execute(
            """
            SELECT avatar_storage_key
            FROM rag.users
            WHERE id = %s
                AND status = 'active'
            FOR UPDATE
            """,
            (normalized_id,),
        ).fetchone()
        if current is None:
            raise PermissionError("当前账号不可用，无法移除头像")
        old_key = current[0]
        updated = conn.execute(
            """
            UPDATE rag.users
            SET avatar_storage_key = NULL
            WHERE id = %s
                AND status = 'active'
            RETURNING id
            """,
            (normalized_id,),
        ).fetchone()
        if updated is None:
            raise PermissionError("当前账号不可用，无法移除头像")

    _remove_avatar_file(settings, normalized_id, old_key)


def read_user_avatar(
    settings: Settings,
    user_id: UUID | str,
    storage_key: str | None,
) -> tuple[bytes, str] | None:
    """按用户目录边界安全读取当前用户的头像字节与真实 MIME 类型。"""
    normalized_id = UUID(str(user_id))
    if not storage_key or not storage_key.startswith(f"avatars/{normalized_id}/"):
        return None
    try:
        target = storage_path(settings.raw_storage_dir.resolve(), storage_key)
        if not target.is_file():
            return None
        content = target.read_bytes()
        media_type, _ = detect_avatar_image(content)
        return content, media_type
    except (OSError, ValueError):
        return None


def change_password(
    settings: Settings,
    user_id: UUID | str,
    current_password: str,
    new_password: str,
) -> None:
    """校验当前密码后修改用户登录密码，全程在单事务与租户 RLS 内完成。"""
    validate_password(new_password)
    if not isinstance(current_password, str) or not current_password.strip():
        raise PermissionError("当前密码错误")

    normalized_id = UUID(str(user_id))
    hasher = PasswordHasher()

    with user_transaction(settings, normalized_id) as conn, conn.cursor(row_factory=dict_row) as cur:
        user = cur.execute(
            """
            SELECT password_hash
            FROM rag.users
            WHERE id = %s
                AND status = 'active'
            """,
            (normalized_id,),
        ).fetchone()
        if user is None:
            raise PermissionError("当前账号不可用")

        try:
            hasher.verify(user["password_hash"], current_password)
        except (VerifyMismatchError, InvalidHashError, VerificationError):
            raise PermissionError("当前密码错误")

        new_hash = hasher.hash(new_password)
        updated = cur.execute(
            """
            UPDATE rag.users
            SET password_hash = %s
            WHERE id = %s
                AND status = 'active'
            RETURNING id
            """,
            (new_hash, normalized_id),
        ).fetchone()
        if updated is None:
            raise PermissionError("当前账号不可用")


def authenticate_password(settings: Settings, login_name: str, password: str) -> UUID:
    """验证登录名和密码，返回所属的活跃用户 ID。"""
    if not isinstance(login_name, str) or not login_name.strip():
        raise PermissionError("无效的登录名")

    normalized_login_name = login_name.strip().lower()

    if not isinstance(password, str) or not password.strip():
        raise PermissionError("无效的密码")

    with auth_connection(settings) as conn, conn.cursor(row_factory=dict_row) as cur:
        user = cur.execute(
            """
            SELECT id, password_hash
            FROM rag.users
            WHERE login_name = %s
                AND status = 'active'
            """,
            (normalized_login_name,),
        ).fetchone()

        if user is None:
            raise PermissionError("用户名或密码错误")

        try:
            ph = PasswordHasher()
            ph.verify(user["password_hash"], password)
        except (VerifyMismatchError, InvalidHashError, VerificationError):
            raise PermissionError("用户名或密码错误")

    return user["id"]


def resolve_cloudflare_user_id(
    settings: Settings,
    issuer: str,
    subject: str,
) -> UUID | None:
    """保留历史 Cloudflare Access 身份映射查询（供回退与既有测试使用）。"""
    with auth_connection(settings) as conn:
        row = conn.execute(
            """
            SELECT u.id
            FROM rag.mcp_access_identities AS identity
            JOIN rag.users AS u ON u.id = identity.user_id
            WHERE identity.issuer = %s
                AND identity.subject = %s
                AND u.status = 'active'
            """,
            (issuer, subject),
        ).fetchone()
    return row[0] if row else None

