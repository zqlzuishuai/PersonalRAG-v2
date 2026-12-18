
import hashlib
import json
import logging
import os
from datetime import datetime
from ipaddress import ip_address
from pathlib import Path
from uuid import UUID

from psycopg import Error as PsycopgError
from psycopg.errors import UniqueViolation
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile
from starlette.middleware import Middleware
from starlette.middleware.sessions import SessionMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, Response
from starlette.routing import Route

from auth import (
    MAX_AVATAR_SIZE,
    authenticate_password,
    authenticate_token,
    change_password,
    delete_user_avatar,
    get_active_user_profile,
    read_user_avatar,
    revoke_mcp_token,
    rotate_mcp_token,
    save_user_avatar,
    set_mcp_write_enabled,
    update_display_name,
    user_can_write_mcp,
)
from config import env_bool, load_settings, required_env
from documents import (
    ALLOWED_SOURCE_TYPES,
    MAX_TEXT_BYTES,
    DocumentNotFoundError,
    EditConflictError,
    EditTooLargeError,
    edit_document,
    DocumentContentUnavailableError,
    DocumentRestoreConflictError,
    FolderNotFoundError,
    SourceDocumentDeletedError,
    UnsupportedDocumentContentError,
    get_document,
    get_source_documents_status,
    list_deleted_documents,
    list_document_versions,
    list_documents,
    move_document,
    read_document_version_content,
    rename_document,
    restore_document,
    set_document_tags,
    soft_delete_document,
    upload_bytes,
    upsert_source_document,
)
from dsh_parser import (
    MAX_COMPRESSED_BYTES,
    DshParseError,
    DshPayloadTooLargeError,
    parse_dsh_zstd,
)
from folder import (
    FolderMoveConflictError,
    FolderRestoreConflictError,
    create_folder,
    list_deleted_folders,
    list_folders,
    move_folder,
    rename_folder,
    restore_folder_tree,
    soft_delete_folder_tree,
)
from knowledge_service import search_knowledge
from origin_guard import origin_allowed
from web_chat import handle_chat
from processing import (
    VersionNotFoundError,
    list_version_processing_runs,
    process_version,
)
from profile_service import (
    ProfileExtractionExecutionError,
    ProfileExtractionInProgressError,
    ProfileRevisionConflictError,
    ProfileRunNotFoundError,
    ProfileRunStateError,
    apply_profile_extraction,
    discard_profile_extraction,
    get_profile_config,
    get_profile_extraction,
    get_user_memory_profile,
    list_profile_extractions,
    run_profile_extraction,
    save_profile_config,
    update_user_memory_profile,
)
from registration import (
    LoginGuard,
    RegistrationGuard,
    client_address,
    register_endpoint,
    turnstile_site_key,
)

logger = logging.getLogger(__name__)
MAX_FILE_SIZE = MAX_TEXT_BYTES
# 敏感认证/凭据接口统一禁止浏览器与中间代理缓存。
NO_STORE_HEADERS = {"Cache-Control": "private, no-store"}
DEFAULT_MCP_PUBLIC_URL = "https://mcp.191226269.xyz/mcp"


def _mcp_public_url() -> str:
    """读取展示给用户的公网 MCP 接入地址，未配置时回落默认域名。"""
    value = os.getenv("PERSONALRAG_MCP_PUBLIC_URL", "").strip()
    return value or DEFAULT_MCP_PUBLIC_URL


def _ingest_public_url(web_origin: str) -> str:
    """读取展示给用户的外部源同步基地址，未配置时基于 Web Origin 拼接 /api/ingest。"""
    value = os.getenv("PERSONALRAG_INGEST_PUBLIC_URL", "").strip()
    return value or f"{web_origin.rstrip('/')}/api/ingest"
def _avatar_url_for(storage_key: str | None) -> str | None:
    """生成带短哈希版本号的同源头像 URL（不暴露真实磁盘相对路径，且换图自动破缓存）。"""
    if not storage_key:
        return None
    version = hashlib.sha256(storage_key.encode("utf-8")).hexdigest()[:12]
    return f"/api/auth/avatar?v={version}"


async def require_active_user(
    request: Request,
    *,
    headers: dict[str, str] | None = None,
) -> tuple[dict | None, Response | None]:
    """校验当前会话对应的账号在数据库中仍处于 active 状态。

    设计目的：保证管理员禁用账号后，Web 既有 8 小时签名 Cookie 与 MCP Bearer Token
    能够同步立即失效，而不会出现“MCP 已禁用但 Web 还能继续用”的状态分裂。
    """
    raw_user_id = request.session.get("user_id")
    if not raw_user_id:
        return None, JSONResponse({"error": "未登录"}, status_code=401, headers=headers)

    try:
        profile = await run_in_threadpool(
            get_active_user_profile,
            request.app.state.settings,
            raw_user_id,
        )
    except PsycopgError:
        return None, JSONResponse({"error": "认证服务暂不可用"}, status_code=503, headers=headers)

    if profile is None:
        # 账号已停用或不存在，立即清理当前浏览器会话 Cookie。
        request.session.clear()
        return None, JSONResponse(
            {"error": "账号已失效或已停用，请重新登录"},
            status_code=401,
            headers=headers,
        )
    return profile, None


async def require_bearer_user(
    request: Request,
    *,
    require_write: bool = False,
) -> tuple[UUID | None, Response | None]:
    """校验外部同步接口的 Authorization: Bearer <token> 凭据与可选写入权限。"""
    bearer_401_headers = {**NO_STORE_HEADERS, "WWW-Authenticate": "Bearer"}
    auth_header = request.headers.get("authorization", "").strip()
    parts = auth_header.split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1].strip():
        return None, JSONResponse(
            {"error": "缺少或无效的 Bearer 访问令牌"},
            status_code=401,
            headers=bearer_401_headers,
        )

    raw_token = parts[1].strip()
    try:
        user_id = await run_in_threadpool(
            authenticate_token,
            request.app.state.settings,
            raw_token,
        )
    except PermissionError:
        return None, JSONResponse(
            {"error": "无效或已停用的访问令牌"},
            status_code=401,
            headers=bearer_401_headers,
        )
    except PsycopgError:
        return None, JSONResponse(
            {"error": "认证服务暂不可用"},
            status_code=503,
            headers=NO_STORE_HEADERS,
        )

    if require_write:
        try:
            can_write = await run_in_threadpool(
                user_can_write_mcp,
                request.app.state.settings,
                user_id,
            )
        except PsycopgError:
            return None, JSONResponse(
                {"error": "认证服务暂不可用"},
                status_code=503,
                headers=NO_STORE_HEADERS,
            )
        if not can_write:
            return None, JSONResponse(
                {"error": "当前账号未开启外部写入权限，请在账号设置中开启"},
                status_code=403,
                headers=NO_STORE_HEADERS,
            )

    return user_id, None

def _is_plain_http(request):
    """Cloudflare Tunnel 同时接受 http 和 https；明文页面会让 Secure Cookie 失效，
    也让 Origin 变成 http:// 形式。"""
    if request.url.scheme != "http":
        return False
    forwarded=request.headers.get("x-forwarded-proto","").split(",")[0].strip().lower()
    if forwarded:
        return forwarded=="http"
    client=request.client
    if client is None:
        return False
    try:
        return not ip_address(client.host).is_loopback
    except ValueError:
        return True

class ForceHTTPSMiddleware:
    """页面请求强制跳到 https；写接口直接拒绝，避免明文提交密码。"""

    def __init__(self,app):
        self.app=app

    async def __call__(self,scope,receive,send):
        if scope["type"]!="http":
            await self.app(scope,receive,send)
            return
        request=Request(scope)
        if not _is_plain_http(request):
            await self.app(scope,receive,send)
            return
        if request.method in ("GET","HEAD"):
            response=RedirectResponse(str(request.url.replace(scheme="https")),status_code=308)
        else:
            response=JSONResponse({"error":"请通过 HTTPS 访问本站"},status_code=403)
        await response(scope,receive,send)

def healthz(request):
    return JSONResponse({"status": "ok"})









def create_app():
    middleware=[
        Middleware(ForceHTTPSMiddleware),
        Middleware(
            SessionMiddleware,
            secret_key=required_env("PERSONALRAG_WEB_SESSION_SECRET"),
            https_only=env_bool("PERSONALRAG_WEB_COOKIE_SECURE", default=True),
            same_site="lax",
            max_age=8*60*60),
    ]


    routes=[
            Route("/api/healthz",healthz,methods=["GET"]),
            Route("/api/auth/config",auth_config_endpoint,methods=["GET"]),
            Route("/api/auth/me",get_current_user_id,methods=["GET"]),
            Route("/api/auth/account",get_account_endpoint,methods=["GET"]),
            Route("/api/auth/profile",update_profile_endpoint,max_body_size=2048,methods=["PATCH"]),
            Route("/api/auth/avatar",get_avatar_endpoint,methods=["GET"]),
            Route("/api/auth/avatar",upload_avatar_endpoint,max_body_size=MAX_AVATAR_SIZE + 256*1024,methods=["POST"]),
            Route("/api/auth/avatar",delete_avatar_endpoint,methods=["DELETE"]),
            Route("/api/auth/mcp-token",rotate_mcp_token_endpoint,max_body_size=1024,methods=["POST"]),
            Route("/api/auth/mcp-token",revoke_mcp_token_endpoint,methods=["DELETE"]),
            Route("/api/auth/mcp-write",set_mcp_write_endpoint,max_body_size=1024,methods=["PUT"]),
            Route("/api/auth/password",change_password_endpoint,max_body_size=4096,methods=["POST"]),
            Route("/api/auth/login",login,methods=["POST"]),
            Route("/api/auth/register",register_endpoint,max_body_size=4096,methods=["POST"]),
            Route("/api/auth/logout",logout,methods=["POST"]),
            Route("/api/documents",list_documents_endpoint,methods=["GET"]),
            Route("/api/documents",upload_bytes_endpoint,max_body_size=MAX_FILE_SIZE + 1024*1024,methods=["POST"]),
            Route("/api/folders",list_folders_endpoint,methods=["GET"]),
            Route("/api/folders/{scope}/{folder_id}",list_folders_endpoint,methods=["GET"]),
            Route("/api/folders",create_folder_endpoint,methods=["POST"]),
            Route("/api/folders/{folder_id}",rename_folder_endpoint,methods=["PATCH"]),
            Route("/api/documents/{document_id}",get_document_endpoint,methods=["GET"]),
            # A byte can expand to six characters in an escaped JSON string.
            Route("/api/documents/{document_id}/edits", edit_document_endpoint,
                  max_body_size=6 * MAX_FILE_SIZE + 1024, methods=["POST"]),
            Route("/api/documents/{document_id}/versions",list_document_versions_endpoint,methods=["GET"]),
            Route("/api/documents/{document_id}/versions/{version_id}/content",read_document_version_content_endpoint,methods=["GET"]),
            Route("/api/documents/{document_id}/versions",upload_bytes_with_document_id_endpoint,max_body_size=MAX_FILE_SIZE + 1024*1024,methods=["POST"]),
            Route("/api/documents/{document_id}",rename_document_endpoint,methods=["PATCH"]),
            Route("/api/documents/{document_id}/tags",set_document_tags_endpoint,methods=["PUT"]),
            Route("/api/documents/{document_id}/folder",move_document_endpoint,methods=["PUT"]),
            Route("/api/documents/{document_id}",soft_delete_document_endpoint,methods=["DELETE"]),
            Route("/api/trash/documents",list_deleted_documents_endpoint,methods=["GET"]),
            Route("/api/documents/{document_id}/restore",restore_document_endpoint,methods=["POST"]),
            Route("/api/folders/{folder_id}/parent",move_folder_endpoint,methods=["PUT"]),
            Route("/api/folders/{folder_id}", soft_delete_folder_tree_endpoint, methods=["DELETE"]),
            Route("/api/trash/folders", list_deleted_folders_endpoint, methods=["GET"]),
            Route("/api/folders/{folder_id}/restore", restore_folder_tree_endpoint, methods=["POST"]),
            Route("/api/versions/{version_id}/process",process_version_endpoint,methods=["POST"]),
            Route("/api/versions/{version_id}/processing-runs",list_version_processing_runs_endpoint,methods=["GET"]),
            Route("/api/conversations", chat_endpoint, methods=["GET", "POST"], max_body_size=4096),
            Route("/api/conversations/{conversation_id}/answers", chat_endpoint, methods=["POST"], max_body_size=65536),
            Route("/api/conversations/{conversation_id}/messages", chat_endpoint, methods=["GET"]),
            Route("/api/answer-runs/{run_id}", chat_endpoint, methods=["GET"]),
            Route("/api/search",search_knowledge_endpoint,methods=["POST"]),
            Route("/api/ingest/documents", ingest_upsert_document_endpoint, max_body_size=MAX_FILE_SIZE + 1024 * 1024, methods=["PUT"]),
            Route("/api/ingest/documents/status", ingest_documents_status_endpoint, max_body_size=64 * 1024, methods=["POST"]),
            Route("/api/ingest/versions/{version_id}/process", ingest_process_version_endpoint, max_body_size=1024, methods=["POST"]),
            Route("/api/dsh/parse", parse_dsh_endpoint, max_body_size=MAX_COMPRESSED_BYTES + 1024 * 1024, methods=["POST"]),
            Route("/api/dsh/confirm", confirm_dsh_endpoint, max_body_size=MAX_FILE_SIZE + 1024 * 1024, methods=["POST"]),
            Route("/api/profile/config", get_profile_config_endpoint, methods=["GET"]),
            Route("/api/profile/config", save_profile_config_endpoint, max_body_size=64 * 1024, methods=["PUT"]),
            Route("/api/profile/memory", get_profile_memory_endpoint, methods=["GET"]),
            Route("/api/profile/memory", update_profile_memory_endpoint, max_body_size=64 * 1024, methods=["PUT"]),
            Route("/api/profile/extractions", run_profile_extraction_endpoint, max_body_size=16 * 1024, methods=["POST"]),
            Route("/api/profile/extractions", list_profile_extractions_endpoint, methods=["GET"]),
            Route("/api/profile/extractions/{run_id}", get_profile_extraction_endpoint, methods=["GET"]),
            Route("/api/profile/extractions/{run_id}/apply", apply_profile_extraction_endpoint, max_body_size=64 * 1024, methods=["POST"]),
            Route("/api/profile/extractions/{run_id}/discard", discard_profile_extraction_endpoint, max_body_size=1024, methods=["POST"]),
        ]
    app = Starlette(
        debug=env_bool("PERSONALRAG_WEB_DEBUG",default=False),
        routes=routes,
        middleware=middleware,
        )

    app.state.settings = load_settings()
    app.state.registration_guard = RegistrationGuard()
    app.state.login_guard = LoginGuard()
    app.state.web_origin = required_env("PERSONALRAG_WEB_ORIGIN")
    if env_bool("PERSONALRAG_WEB_SERVE_FRONTEND", default=False):
        from web_frontend import add_frontend_routes
        add_frontend_routes(app, Path(__file__).resolve().parent / "frontend" / "dist")
    return app

async def chat_endpoint(request: Request):
    if request.method == "POST" and not origin_allowed(request):
        return JSONResponse({"error": "请求来源不允许"}, status_code=403, headers=NO_STORE_HEADERS)
    profile, error = await require_active_user(request, headers=NO_STORE_HEADERS)
    if error is not None:
        return error
    return await handle_chat(request, profile["id"])
async def auth_config_endpoint(request: Request):
    """公开认证配置接口：供注册页判断注册是否开放以及是否需要渲染 Turnstile。"""
    return JSONResponse(
        {
            "registration_open": env_bool("PERSONALRAG_WEB_REGISTRATION_OPEN", default=False),
            "turnstile_site_key": turnstile_site_key(),
        },
        status_code=200,
        headers=NO_STORE_HEADERS,
    )


async def get_current_user_id(request: Request):
    """会话探活接口：核验 Cookie 对应账号仍处于 active 状态。"""
    profile, error = await require_active_user(request, headers=NO_STORE_HEADERS)
    if error is not None:
        return error

    return JSONResponse(
        {"user_id": str(profile["id"])},
        status_code=200,
        headers=NO_STORE_HEADERS,
    )


async def get_account_endpoint(request: Request):
    """返回当前登录账号资料与 MCP 凭据状态摘要（不返回任何密钥、哈希或磁盘路径）。"""
    profile, error = await require_active_user(request, headers=NO_STORE_HEADERS)
    if error is not None:
        return error

    avatar_key = profile.get("avatar_storage_key")
    return JSONResponse(
        {
            "user_id": str(profile["id"]),
            "login_name": profile["login_name"],
            "display_name": profile.get("display_name"),
            "has_avatar": bool(avatar_key),
            "avatar_url": _avatar_url_for(avatar_key),
            "has_mcp_token": bool(profile["has_mcp_token"]),
            "mcp_write_enabled": bool(profile["mcp_write_enabled"]),
            "mcp_endpoint": _mcp_public_url(),
            "ingest_endpoint": _ingest_public_url(request.app.state.web_origin),
        },
        status_code=200,
        headers=NO_STORE_HEADERS,
    )


async def update_profile_endpoint(request: Request):
    """更新当前登录用户的展示昵称（传空串或 null 时清空昵称）。"""
    if not origin_allowed(request):
        return JSONResponse({"error": "请求来源不允许"}, status_code=403, headers=NO_STORE_HEADERS)

    profile, error = await require_active_user(request, headers=NO_STORE_HEADERS)
    if error is not None:
        return error

    try:
        body = await request.json()
    except ValueError:
        return JSONResponse({"error": "请求体必须是有效的JSON"}, status_code=400, headers=NO_STORE_HEADERS)

    if not isinstance(body, dict) or "display_name" not in body:
        return JSONResponse({"error": "请提供 display_name 字段"}, status_code=400, headers=NO_STORE_HEADERS)

    try:
        updated_name = await run_in_threadpool(
            update_display_name,
            request.app.state.settings,
            profile["id"],
            body["display_name"],
        )
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400, headers=NO_STORE_HEADERS)
    except PermissionError:
        request.session.clear()
        return JSONResponse({"error": "账号已失效或已停用，请重新登录"}, status_code=401, headers=NO_STORE_HEADERS)
    except PsycopgError:
        return JSONResponse({"error": "资料保存服务暂不可用，请稍后重试"}, status_code=503, headers=NO_STORE_HEADERS)

    return JSONResponse(
        {
            "display_name": updated_name,
            "message": "昵称已更新" if updated_name else "已清除自定义昵称",
        },
        status_code=200,
        headers=NO_STORE_HEADERS,
    )


async def get_avatar_endpoint(request: Request):
    """返回当前登录用户自己的头像图片字节（禁止内容嗅探，仅私有缓存）。"""
    profile, error = await require_active_user(request, headers=NO_STORE_HEADERS)
    if error is not None:
        return error

    avatar_key = profile.get("avatar_storage_key")
    if not avatar_key:
        return Response(status_code=404, headers=NO_STORE_HEADERS)

    loaded = await run_in_threadpool(
        read_user_avatar,
        request.app.state.settings,
        profile["id"],
        avatar_key,
    )
    if loaded is None:
        return Response(status_code=404, headers=NO_STORE_HEADERS)

    content, media_type = loaded
    return Response(
        content=content,
        media_type=media_type,
        headers={
            "Cache-Control": "private, max-age=300",
            "X-Content-Type-Options": "nosniff",
        },
    )


async def upload_avatar_endpoint(request: Request):
    """上传并替换当前登录用户的头像图片（仅支持真实 PNG / JPEG / WebP，≤ 2 MB）。"""
    if not origin_allowed(request):
        return JSONResponse({"error": "请求来源不允许"}, status_code=403, headers=NO_STORE_HEADERS)

    profile, error = await require_active_user(request, headers=NO_STORE_HEADERS)
    if error is not None:
        return error

    async with request.form(max_files=1, max_fields=0) as form:
        file = form.get("file")
        if not isinstance(file, UploadFile):
            return JSONResponse({"error": "请选择要上传的头像图片"}, status_code=400, headers=NO_STORE_HEADERS)
        content = await file.read(MAX_AVATAR_SIZE + 1)

    if not content:
        return JSONResponse({"error": "上传的图片文件为空"}, status_code=400, headers=NO_STORE_HEADERS)
    if len(content) > MAX_AVATAR_SIZE:
        return JSONResponse({"error": "头像图片大小不能超过 2 MB"}, status_code=413, headers=NO_STORE_HEADERS)

    try:
        storage_key = await run_in_threadpool(
            save_user_avatar,
            request.app.state.settings,
            profile["id"],
            content,
        )
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=415, headers=NO_STORE_HEADERS)
    except PermissionError:
        request.session.clear()
        return JSONResponse({"error": "账号已失效或已停用，请重新登录"}, status_code=401, headers=NO_STORE_HEADERS)
    except (PsycopgError, OSError):
        logger.exception("头像保存失败，user_id=%s", profile["id"])
        return JSONResponse({"error": "头像保存失败，请稍后重试"}, status_code=503, headers=NO_STORE_HEADERS)

    return JSONResponse(
        {
            "has_avatar": True,
            "avatar_url": _avatar_url_for(storage_key),
            "message": "头像已更新",
        },
        status_code=200,
        headers=NO_STORE_HEADERS,
    )


async def delete_avatar_endpoint(request: Request):
    """移除当前登录用户的自定义头像并恢复默认首字母/图标显示。"""
    if not origin_allowed(request):
        return JSONResponse({"error": "请求来源不允许"}, status_code=403, headers=NO_STORE_HEADERS)

    profile, error = await require_active_user(request, headers=NO_STORE_HEADERS)
    if error is not None:
        return error

    try:
        await run_in_threadpool(
            delete_user_avatar,
            request.app.state.settings,
            profile["id"],
        )
    except PermissionError:
        request.session.clear()
        return JSONResponse({"error": "账号已失效或已停用，请重新登录"}, status_code=401, headers=NO_STORE_HEADERS)
    except PsycopgError:
        return JSONResponse({"error": "移除头像失败，请稍后重试"}, status_code=503, headers=NO_STORE_HEADERS)

    return Response(status_code=204, headers=NO_STORE_HEADERS)


async def rotate_mcp_token_endpoint(request: Request):
    """生成或轮换个人 MCP Bearer Token，明文仅在此响应中返回一次。"""
    if not origin_allowed(request):
        return JSONResponse({"error": "请求来源不允许"}, status_code=403, headers=NO_STORE_HEADERS)

    profile, error = await require_active_user(request, headers=NO_STORE_HEADERS)
    if error is not None:
        return error

    try:
        raw_token = await run_in_threadpool(
            rotate_mcp_token,
            request.app.state.settings,
            profile["id"],
        )
    except PermissionError:
        request.session.clear()
        return JSONResponse({"error": "账号已失效或已停用，请重新登录"}, status_code=401, headers=NO_STORE_HEADERS)
    except PsycopgError:
        return JSONResponse({"error": "凭据服务暂不可用，请稍后重试"}, status_code=503, headers=NO_STORE_HEADERS)

    return JSONResponse(
        {
            "token": raw_token,
            "has_mcp_token": True,
            "mcp_write_enabled": bool(profile["mcp_write_enabled"]),
            "mcp_endpoint": _mcp_public_url(),
            "message": "已生成新的 MCP 访问令牌，仅展示这一次，请立即复制保存",
        },
        status_code=201,
        headers=NO_STORE_HEADERS,
    )


async def revoke_mcp_token_endpoint(request: Request):
    """撤销当前账号的个人 MCP Bearer Token，撤销后 MCP 端立即失效。"""
    if not origin_allowed(request):
        return JSONResponse({"error": "请求来源不允许"}, status_code=403, headers=NO_STORE_HEADERS)

    profile, error = await require_active_user(request, headers=NO_STORE_HEADERS)
    if error is not None:
        return error

    try:
        await run_in_threadpool(
            revoke_mcp_token,
            request.app.state.settings,
            profile["id"],
        )
    except PermissionError:
        request.session.clear()
        return JSONResponse({"error": "账号已失效或已停用，请重新登录"}, status_code=401, headers=NO_STORE_HEADERS)
    except PsycopgError:
        return JSONResponse({"error": "凭据服务暂不可用，请稍后重试"}, status_code=503, headers=NO_STORE_HEADERS)

    return Response(status_code=204, headers=NO_STORE_HEADERS)


async def set_mcp_write_endpoint(request: Request):
    """自助切换当前账号的 MCP 写入权限（只读 / 可读写），变更后 MCP 端即时生效。"""
    if not origin_allowed(request):
        return JSONResponse({"error": "请求来源不允许"}, status_code=403, headers=NO_STORE_HEADERS)

    profile, error = await require_active_user(request, headers=NO_STORE_HEADERS)
    if error is not None:
        return error

    try:
        body = await request.json()
    except ValueError:
        return JSONResponse({"error": "请求体必须是有效的JSON"}, status_code=400, headers=NO_STORE_HEADERS)

    enabled = body.get("enabled") if isinstance(body, dict) else None
    if type(enabled) is not bool:
        return JSONResponse({"error": "enabled 必须是布尔值"}, status_code=400, headers=NO_STORE_HEADERS)

    try:
        updated = await run_in_threadpool(
            set_mcp_write_enabled,
            request.app.state.settings,
            profile["id"],
            enabled,
        )
    except PermissionError:
        request.session.clear()
        return JSONResponse({"error": "账号已失效或已停用，请重新登录"}, status_code=401, headers=NO_STORE_HEADERS)
    except PsycopgError:
        return JSONResponse({"error": "权限更新服务暂不可用，请稍后重试"}, status_code=503, headers=NO_STORE_HEADERS)

    return JSONResponse(
        {
            "mcp_write_enabled": updated,
            "message": "已开启 MCP 写入权限" if updated else "已切换为 MCP 只读模式",
        },
        status_code=200,
        headers=NO_STORE_HEADERS,
    )


async def change_password_endpoint(request: Request):
    """修改当前登录账号密码（需校验原密码，新密码遵循与注册相同的强度规则）。"""
    if not origin_allowed(request):
        return JSONResponse({"error": "请求来源不允许"}, status_code=403, headers=NO_STORE_HEADERS)

    profile, error = await require_active_user(request, headers=NO_STORE_HEADERS)
    if error is not None:
        return error

    try:
        body = await request.json()
    except ValueError:
        return JSONResponse({"error": "请求体必须是有效的JSON"}, status_code=400, headers=NO_STORE_HEADERS)

    if (
        not isinstance(body, dict)
        or not isinstance(body.get("current_password"), str)
        or not isinstance(body.get("new_password"), str)
    ):
        return JSONResponse({"error": "请提供当前密码和新密码"}, status_code=400, headers=NO_STORE_HEADERS)

    try:
        await run_in_threadpool(
            change_password,
            request.app.state.settings,
            profile["id"],
            body["current_password"],
            body["new_password"],
        )
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400, headers=NO_STORE_HEADERS)
    except PermissionError as exc:
        return JSONResponse({"error": str(exc)}, status_code=401, headers=NO_STORE_HEADERS)
    except PsycopgError:
        return JSONResponse({"error": "密码更新服务暂不可用，请稍后重试"}, status_code=503, headers=NO_STORE_HEADERS)

    return JSONResponse({"message": "密码已更新"}, status_code=200, headers=NO_STORE_HEADERS)


async def login(request:Request):
    if not origin_allowed(request):
        return JSONResponse({"error": "请求来源不允许"}, status_code=403)

    try:
        body = await request.json()
    except ValueError:
        return JSONResponse({"error": "请求体必须是有效的JSON"}, status_code=400)

    if (
        not isinstance(body, dict)
        or not isinstance(body.get("login_name"), str)
        or not isinstance(body.get("password"), str)
    ):
        return JSONResponse({"error": "请提供用户名和密码"}, status_code=400)

    guard = request.app.state.login_guard
    address = client_address(request)
    if guard.is_blocked(address, body["login_name"]):
        return JSONResponse(
            {"error": "登录失败次数过多，请在 15 分钟后重试"},
            status_code=429,
            headers={"Retry-After": str(guard.WINDOW_SECONDS)},
        )

    try:
        user_id = await run_in_threadpool(
            authenticate_password,
            request.app.state.settings,
            body["login_name"],
            body["password"],
        )
    except PermissionError:
        guard.record_failure(address, body["login_name"])
        return JSONResponse({"error": "用户名或密码错误"}, status_code=401)
    except PsycopgError:
        return JSONResponse({"error": "认证服务暂不可用"}, status_code=503)

    guard.clear_account(address, body["login_name"])
    request.session.clear()
    request.session["user_id"] = str(user_id)
    return JSONResponse({"message": "登录成功"})

async def logout(request: Request):
    if not origin_allowed(request):
        return JSONResponse({"error": "请求来源不允许"}, status_code=403)

    request.session.clear()
    return Response(status_code=204)

async def list_folders_endpoint(request: Request):

    profile, auth_error = await require_active_user(request)
    if auth_error is not None:
        return auth_error
    user_id = str(profile["id"])

    raw_parent_id = request.query_params.get("parent_id")
    try:
        parent_id = UUID(raw_parent_id) if raw_parent_id else None
    except ValueError:
        return JSONResponse({"error": "parent_id必须是有效的UUID"}, status_code=400)

    folders = await run_in_threadpool(
        list_folders,
        request.app.state.settings,
        UUID(user_id),
        parent_id
    )
    return JSONResponse({
        "folders":[
            {
                "id": str(folder["id"]),
                "name": folder["name"],
                "parent_id": (
                    str(folder["parent_id"]) if folder["parent_id"] else None
                )
            }
            for folder in folders
        ]
    })

async def list_documents_endpoint(request: Request):
    profile, auth_error = await require_active_user(request)
    if auth_error is not None:
        return auth_error
    user_id = str(profile["id"])

    params = request.query_params
    scope = params.get("scope", "folder").strip().lower()
    if scope not in {"folder", "all", "subtree"}:
        return JSONResponse({"error": "scope 必须是 folder、all 或 subtree"}, status_code=400)

    raw_folder_id = params.get("folder_id", "").strip()
    try:
        folder_id = UUID(raw_folder_id) if raw_folder_id else None
    except ValueError:
        return JSONResponse({"error": "folder_id 必须是有效的 UUID"}, status_code=400)
    if scope == "subtree" and folder_id is None:
        return JSONResponse({"error": "subtree 范围必须指定 folder_id"}, status_code=400)
    if scope == "all" and folder_id is not None:
        return JSONResponse({"error": "all 范围不能同时指定 folder_id"}, status_code=400)

    q = params.get("q", "").strip() or None
    raw_source_type = params.get("source_type", "").strip().lower()
    source_type = raw_source_type or None
    if source_type is not None and source_type not in ALLOWED_SOURCE_TYPES:
        return JSONResponse({"error": "source_type 必须是 conversation、file 或 web"}, status_code=400)
    tags = [tag.strip() for tag in params.getlist("tag")]
    if any(not 1 <= len(tag) <= 50 for tag in tags):
        return JSONResponse({"error": "标签长度必须在 1 到 50 之间"}, status_code=400)

    try:
        limit = int(params.get("limit", 50))
        offset = int(params.get("offset", 0))
    except ValueError:
        return JSONResponse({"error": "limit 和 offset 必须是有效的整数"}, status_code=400)
    if not 1 <= limit <= 100:
        return JSONResponse({"error": "limit 必须在 1 到 100 之间"}, status_code=400)
    if offset < 0:
        return JSONResponse({"error": "offset 必须是非负整数"}, status_code=400)

    documents = await run_in_threadpool(
        list_documents,
        request.app.state.settings,
        UUID(user_id),
        folder_id,
        limit,
        offset,
        scope=scope,
        q=q,
        tags=tags,
        source_type=source_type,
    )
    return JSONResponse({
        "documents": [
            {
                "id": str(doc["id"]),
                "title": doc["title"],
                "folder_id": str(doc["folder_id"]) if doc["folder_id"] else None,
                "tags": doc["tags"],
                "source_type": doc.get("source_type") or "file",
                "metadata": doc.get("metadata") if doc.get("metadata") is not None else {},
                "latest_version_id": str(doc["latest_version_id"]) if doc["latest_version_id"] else None,
                "updated_at": doc["updated_at"].isoformat(),
            }
            for doc in documents
        ]
    })

async def create_folder_endpoint(request: Request):
    if not origin_allowed(request):
        return JSONResponse({"error": "请求来源不允许"}, status_code=403)



    profile, auth_error = await require_active_user(request)
    if auth_error is not None:
        return auth_error
    user_id = str(profile["id"])
    
    try:
        body = await request.json()
    except ValueError:
        return JSONResponse({"error": "请求体必须是有效的JSON"}, status_code=400)



    if not isinstance(body, dict):
        return JSONResponse({"error": "请提供有效的名称和父文件夹ID"}, status_code=400)

    raw_name = body.get("name")
    name = raw_name.strip() if isinstance(raw_name, str) else ""
    if not 1 <= len(name) <= 200:
        return JSONResponse({"error": "名称长度必须在 1 到 200 之间"}, status_code=400)


    
    raw_parent_id = body.get("parent_id")
    if raw_parent_id is None or raw_parent_id == "":
        parent_id = None
    elif isinstance(raw_parent_id, str):
        try:
            parent_id = UUID(raw_parent_id)
        except ValueError:
            return JSONResponse({"error": "parent_id 必须是有效的 UUID"}, status_code=400)
    else:
        return JSONResponse({"error": "parent_id 必须是 UUID 或 null"}, status_code=400)

    try:
        folder_id = await run_in_threadpool(
            create_folder,
            request.app.state.settings,
            UUID(user_id),
            name,
            parent_id
        )
    except UniqueViolation:
        return JSONResponse({"error": "同级文件夹已存在同名目录"}, status_code=409)
    except ValueError:
        return JSONResponse({"error": "父文件夹不存在"}, status_code=404)
    
    return JSONResponse({
        "id": str(folder_id),
        "name": name,
        "parent_id": (
            str(parent_id) if parent_id else None
        )
    }, status_code=201)

async def rename_folder_endpoint(request: Request):
    if not origin_allowed(request):
        return JSONResponse({"error": "请求来源不允许"}, status_code=403)


    profile, auth_error = await require_active_user(request)
    if auth_error is not None:
        return auth_error
    user_id = str(profile["id"])

    try:
        body = await request.json()
    except ValueError:
        return JSONResponse({"error": "请求体必须是有效的JSON"}, status_code=400)

    raw_name = body.get("name") if isinstance(body, dict) else None
    name = raw_name.strip() if isinstance(raw_name, str) else ""
    if not 1 <= len(name) <= 200:
        return JSONResponse({"error": "名称长度必须在 1 到 200 之间"}, status_code=400)

    try:
        folder_id = UUID(request.path_params["folder_id"])
    except ValueError:
        return JSONResponse({"error": "folder_id 必须是有效的 UUID"}, status_code=400)

    try:
        renamed_id = await run_in_threadpool(
            rename_folder,
            request.app.state.settings,
            UUID(user_id),
            folder_id,
            name,
        )
    except UniqueViolation:
        return JSONResponse({"error": "同级文件夹已存在同名目录"}, status_code=409)
    except ValueError:
        return JSONResponse({"error": "文件夹不存在"}, status_code=404)

    return JSONResponse({"id": str(renamed_id), "name": name})

async def upload_bytes_endpoint(request: Request):
    if not origin_allowed(request):
        return JSONResponse({"error": "请求来源不允许"}, status_code=403)

    profile, auth_error = await require_active_user(request)
    if auth_error is not None:
        return auth_error
    user_id = str(profile["id"])

    async with request.form(max_files=1,max_fields=1) as form:
        file = form.get("file")
        raw_folder_id = form.get("folder_id")

        if not isinstance(raw_folder_id, str):
            return JSONResponse({"error": "请提供有效的 folder_id"}, status_code=400)
        if not isinstance(file,UploadFile) or not file.filename:
            return JSONResponse({"error": "请上传有效的文件"}, status_code=400)

        filename = file.filename.strip()
        if Path(filename).suffix.lower() not in {".txt",".md"}:
            return JSONResponse({"error": "仅支持上传 .txt 和 .md 文件"}, status_code=415)

        content =await file.read(MAX_FILE_SIZE + 1)
        if len(content) > MAX_FILE_SIZE:
            return JSONResponse({"error": "文件大小不能超过 10 MB"}, status_code=413)

        try:
            content.decode("utf-8")
        except UnicodeDecodeError:
            return JSONResponse({"error": "文件必须是有效的 UTF-8 编码文本"}, status_code=400)

        try:
            folder_id = UUID(raw_folder_id.strip()) if raw_folder_id.strip() else None
        except ValueError:
            return JSONResponse({"error": "folder_id 必须是有效的 UUID"}, status_code=400)


    try:
        upload_result=await run_in_threadpool(
            upload_bytes,
            request.app.state.settings,
            user_id,
            filename,
            content,
            folder_id=folder_id
        )
    except FolderNotFoundError:
        return JSONResponse({"error": "指定的文件夹不存在或不属于当前用户"}, status_code=404)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=404)

    return JSONResponse(
        {
            "document_id": str(upload_result.document_id), 
            "version_id": str(upload_result.version_id), 
            "version_no": upload_result.version_no
        }, 
        status_code=201
    )

async def get_document_endpoint(request: Request):
    profile, auth_error = await require_active_user(request)
    if auth_error is not None:
        return auth_error
    user_id = str(profile["id"])

    try:
        document_id = UUID(request.path_params["document_id"])
    except ValueError:
        return JSONResponse({"error": "document_id 必须是有效的 UUID"}, status_code=400)

    try:
        document_data = await run_in_threadpool(
            get_document,
            request.app.state.settings,
            UUID(user_id),
            document_id
        )
    except ValueError:
        return JSONResponse({"error": "文件不存在或不属于当前用户"}, status_code=404)

    return JSONResponse({
        "id": str(document_data["id"]),
        "title": document_data["title"],
        "folder_id": str(document_data["folder_id"]) if document_data["folder_id"] else None,
        "tags": document_data["tags"],
        "source_type": document_data.get("source_type") or "file",
        "source_key": document_data.get("source_key"),
        "metadata": document_data.get("metadata") if document_data.get("metadata") is not None else {},
        "latest_version_id": str(document_data["latest_version_id"]) if document_data["latest_version_id"] else None,
        "created_at": document_data["created_at"].isoformat(),
        "updated_at": document_data["updated_at"].isoformat(),
    })

async def edit_document_endpoint(request: Request):
    def fail(status, message):
        return JSONResponse({"error": message}, status_code=status, headers=NO_STORE_HEADERS)

    if not origin_allowed(request):
        return fail(403, "请求来源不允许")
    profile, error = await require_active_user(request, headers=NO_STORE_HEADERS)
    if error is not None:
        return error
    try:
        document_id = UUID(request.path_params["document_id"])
        body = await request.json()
        if not isinstance(body, dict) or set(body) != {"base_version_id", "content"}:
            raise ValueError
        if not isinstance(body["content"], str) or not isinstance(body["base_version_id"], str):
            raise ValueError
        base_id = UUID(body["base_version_id"])
    except (ValueError, RecursionError):
        return fail(400, "请提供有效的资料编号、基准版本和正文。")

    try:
        result = await run_in_threadpool(edit_document, request.app.state.settings,
                                         profile["id"], document_id, base_id, body["content"])
    except DocumentNotFoundError:
        return fail(404, "找不到这份资料。")
    except EditConflictError:
        return fail(409, "已有更新版本。请先复制草稿，再打开最新原文核对修改。")
    except EditTooLargeError:
        return fail(413, "正文不能超过 10 MiB。")
    except UnicodeEncodeError:
        return fail(400, "正文必须是有效的 UTF-8 文本。")
    except UnsupportedDocumentContentError:
        return fail(415, "仅支持编辑 UTF-8 TXT 和 Markdown 原文。")
    except DocumentContentUnavailableError:
        return fail(503, "原文缺失或损坏，无法保存。")
    except (PsycopgError, OSError, ValueError):
        return fail(503, "无法确认保存结果，请先核对版本历史。")
    return JSONResponse({
        "document_id": str(document_id), "version_id": str(result.version_id),
        "version_no": result.version_no, "created_version": result.created_version,
    }, status_code=201 if result.created_version else 200, headers=NO_STORE_HEADERS)


async def read_document_version_content_endpoint(request: Request):
    headers = {"Cache-Control": "private, no-store"}
    profile, auth_error = await require_active_user(request, headers=headers)
    if auth_error is not None:
        return auth_error
    user_id = str(profile["id"])
    try:
        document_id = UUID(request.path_params["document_id"])
        version_id = UUID(request.path_params["version_id"])
    except ValueError:
        return JSONResponse({"error": "资料或版本 ID 无效。"}, status_code=400, headers=headers)
    try:
        original = await run_in_threadpool(
            read_document_version_content, request.app.state.settings, UUID(user_id), document_id, version_id,
        )
    except UnsupportedDocumentContentError:
        return JSONResponse({"error": "此版本无法作为 UTF-8 文本显示。"}, status_code=415, headers=headers)
    except DocumentContentUnavailableError:
        logger.warning("Original unavailable for document %s version %s", document_id, version_id)
        return JSONResponse({"error": "此版本的原文文件缺失或损坏。"}, status_code=503, headers=headers)
    if original is None:
        return JSONResponse({"error": "找不到此资料版本。"}, status_code=404, headers=headers)
    return JSONResponse(original, headers=headers)


async def list_document_versions_endpoint(request: Request):

    profile, auth_error = await require_active_user(request)
    if auth_error is not None:
        return auth_error
    user_id = str(profile["id"])

    try:
        document_id = UUID(request.path_params["document_id"])
    except ValueError:
        return JSONResponse({"error": "document_id 必须是有效的 UUID"}, status_code=400)

    try:
        limit = int(request.query_params.get("limit", 20))
        offset = int(request.query_params.get("offset", 0))
    except ValueError:
        return JSONResponse({"error": "limit 和 offset 必须是有效的整数"}, status_code=400)

    if limit < 1 or limit > 100:
        return JSONResponse({"error": "limit 必须在 1 到 100 之间"}, status_code=400)

    if offset < 0:
        return JSONResponse({"error": "offset 必须是非负整数"}, status_code=400)

    try:
        versions = await run_in_threadpool(
            list_document_versions,
            request.app.state.settings,
            UUID(user_id),
            document_id,
            limit=limit,
            offset=offset
        )
    except ValueError:
        return JSONResponse({"error": "文件不存在或不属于当前用户"}, status_code=404)

    return JSONResponse({
        "versions":[
            {
                "id": str(version["id"]),
                "version_no": version["version_no"],
                "media_type": version["media_type"],
                "byte_size": version["byte_size"],
                "captured_at": version["captured_at"].isoformat(),
            }
            for version in versions
        ]
    })

async def rename_document_endpoint(request: Request):
    if not origin_allowed(request):
        return JSONResponse({"error": "请求来源不允许"}, status_code=403)

    profile, auth_error = await require_active_user(request)
    if auth_error is not None:
        return auth_error
    user_id = str(profile["id"])

    try:
        document_id = UUID(request.path_params["document_id"])
    except ValueError:
        return JSONResponse({"error": "document_id 必须是有效的 UUID"}, status_code=400)

    try:
        body = await request.json()
    except ValueError:
        return JSONResponse({"error": "请求体必须是有效的JSON"}, status_code=400)

    raw_title = body.get("title") if isinstance(body, dict) else None
    title = raw_title.strip() if isinstance(raw_title, str) else ""
    if not 1 <= len(title) <= 200:
        return JSONResponse({"error": "标题长度必须在 1 到 200 之间"}, status_code=400)

    try:
        renamed_id = await run_in_threadpool(
            rename_document,
            request.app.state.settings,
            UUID(user_id),
            document_id,
            title,
        )
    except ValueError:
        return JSONResponse({"error": "文件不存在或不属于当前用户"}, status_code=404)

    return Response(status_code=204)

async def set_document_tags_endpoint(request: Request):
    if not origin_allowed(request):
        return JSONResponse({"error": "请求来源不允许"}, status_code=403)

    profile, auth_error = await require_active_user(request)
    if auth_error is not None:
        return auth_error
    user_id = str(profile["id"])

    try:
        document_id = UUID(request.path_params["document_id"])
    except ValueError:
        return JSONResponse({"error": "document_id 必须是有效的 UUID"}, status_code=400)

    try:
        body = await request.json()
    except ValueError:
        return JSONResponse({"error": "请求体必须是有效的JSON"}, status_code=400)

    tags = body.get("tags") if isinstance(body, dict) else None
    if not isinstance(tags, list) or not all(isinstance(tag, str) for tag in tags):
        return JSONResponse({"error": "tags 必须是字符串数组"}, status_code=400)
    tags = [tag.strip() for tag in tags]
    if any(not tag or len(tag) > 50 for tag in tags) or len(tags) > 50:
        return JSONResponse({"error": "标签数量或长度无效"}, status_code=400)

    try:
        result = await run_in_threadpool(
            set_document_tags,
            request.app.state.settings,
            UUID(user_id),
            document_id,
            tags,
        )
    except ValueError:
        return JSONResponse({"error": "文件不存在或不属于当前用户"}, status_code=404)

    return Response(status_code=204)

async def move_document_endpoint(request: Request):
    if not origin_allowed(request):
        return JSONResponse({"error": "请求来源不允许"}, status_code=403)

    profile, auth_error = await require_active_user(request)
    if auth_error is not None:
        return auth_error
    user_id = str(profile["id"])

    try:
        document_id = UUID(request.path_params["document_id"])
    except ValueError:
        return JSONResponse({"error": "document_id 必须是有效的 UUID"}, status_code=400)

    try:
        body = await request.json()
    except ValueError:
        return JSONResponse({"error": "请求体必须是有效的JSON"}, status_code=400)
    
    if not isinstance(body, dict) or "folder_id" not in body:
        return JSONResponse({"error": "请求体必须包含 folder_id"}, status_code=400)

    raw_folder_id = body["folder_id"]
    if raw_folder_id in (None, ""):
        folder_id = None
    elif isinstance(raw_folder_id, str):
        try:
            folder_id = UUID(raw_folder_id)
        except ValueError:
            return JSONResponse({"error": "folder_id 必须是有效的 UUID"}, status_code=400)
    else:
        return JSONResponse({"error": "folder_id 必须是 UUID 或 null"}, status_code=400)

    try:
        result = await run_in_threadpool(
            move_document,
            request.app.state.settings,
            UUID(user_id),
            document_id,
            folder_id,
        )
    except FolderNotFoundError:
        return JSONResponse({"error": "指定的文件夹不存在或不属于当前用户"}, status_code=404)
    except ValueError:
        return JSONResponse({"error": "文件不存在或不属于当前用户"}, status_code=404)

    return Response(status_code=204)

async def upload_bytes_with_document_id_endpoint(request: Request):
    if not origin_allowed(request):
        return JSONResponse({"error": "请求来源不允许"}, status_code=403)

    profile, auth_error = await require_active_user(request)
    if auth_error is not None:
        return auth_error
    user_id = str(profile["id"])

    try:
        document_id = UUID(request.path_params["document_id"])
    except ValueError:
        return JSONResponse({"error": "document_id 必须是有效的 UUID"}, status_code=400)

    async with request.form(max_files=1,max_fields=0) as form:
        file = form.get("file")

        if not isinstance(file,UploadFile) or not file.filename:
            return JSONResponse({"error": "请上传有效的文件"}, status_code=400)

        filename = file.filename.strip()
        if Path(filename).suffix.lower() not in {".txt",".md"}:
            return JSONResponse({"error": "仅支持上传 .txt 和 .md 文件"}, status_code=415)

        content =await file.read(MAX_FILE_SIZE + 1)
        if len(content) > MAX_FILE_SIZE:
            return JSONResponse({"error": "文件大小不能超过 10 MB"}, status_code=413)

        try:
            content.decode("utf-8")
        except UnicodeDecodeError:
            return JSONResponse({"error": "文件必须是有效的 UTF-8 编码文本"}, status_code=400)


    try:
        upload_result=await run_in_threadpool(
            upload_bytes,
            request.app.state.settings,
            user_id,
            filename,
            content,
            document_id=document_id
        )
    except FolderNotFoundError:
        return JSONResponse({"error": "指定的文件夹不存在或不属于当前用户"}, status_code=404)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=404)

    return JSONResponse(
        {
            "document_id": str(upload_result.document_id), 
            "version_id": str(upload_result.version_id), 
            "version_no": upload_result.version_no,
            "created_version": upload_result.created_version
        }, 
        status_code=201 if upload_result.created_version else 200
    )

async def soft_delete_document_endpoint(request: Request):
    if not origin_allowed(request):
        return JSONResponse({"error": "请求来源不允许"}, status_code=403)

    profile, auth_error = await require_active_user(request)
    if auth_error is not None:
        return auth_error
    user_id = str(profile["id"])

    try:
        document_id = UUID(request.path_params["document_id"])
    except ValueError:
        return JSONResponse({"error": "document_id 必须是有效的 UUID"}, status_code=400)

    try:
        result = await run_in_threadpool(
            soft_delete_document,
            request.app.state.settings,
            UUID(user_id),
            document_id,
        )
    except ValueError:
        return JSONResponse({"error": "文件不存在或不属于当前用户"}, status_code=404)
    except RuntimeError:
        return JSONResponse({"error": "软删除资料失败，可能是因为不存在或其他原因"}, status_code=400)
    if not result:
        return JSONResponse({"error": "文件删除失败"}, status_code=400)
    return Response(status_code=204)

async def list_deleted_documents_endpoint(request: Request):
    # if request.headers.get("origin") != request.app.state.web_origin:
    #     return JSONResponse({"error": "请求来源不允许"}, status_code=403)

    profile, auth_error = await require_active_user(request)
    if auth_error is not None:
        return auth_error
    user_id = str(profile["id"])
    
    params = request.query_params
    try:
        limit = int(params.get("limit", 50))
        offset = int(params.get("offset", 0))
    except ValueError:
        return JSONResponse({"error": "limit 和 offset 必须是有效的整数"}, status_code=400)
    if not 1 <= limit <= 100:
        return JSONResponse({"error": "limit 必须在 1 到 100 之间"}, status_code=400)
    if offset < 0:
        return JSONResponse({"error": "offset 必须是非负整数"}, status_code=400)

    try:
        deleted_documents = await run_in_threadpool(
            list_deleted_documents,
            request.app.state.settings,
            UUID(user_id),
            limit,
            offset,
        )
    except ValueError:
        return JSONResponse({"error": "用户不存在"}, status_code=404)
    return JSONResponse({
        "documents":[
            {
                "id":str(doc["id"]),
                "title":doc["title"],
                "folder_id":str(doc["folder_id"]) if doc["folder_id"] else None,
                "tags":doc["tags"],
                "deleted_at":doc["deleted_at"].isoformat(),
            }
            for doc in deleted_documents
        ]
        }, status_code=200)

async def restore_document_endpoint(request: Request):
    if not origin_allowed(request):
        return JSONResponse({"error": "请求来源不允许"}, status_code=403)

    profile, auth_error = await require_active_user(request)
    if auth_error is not None:
        return auth_error
    user_id = str(profile["id"])

    try:
        document_id = UUID(request.path_params["document_id"])
    except ValueError:
        return JSONResponse({"error": "document_id 必须是有效的 UUID"}, status_code=400)

    try:
        result = await run_in_threadpool(
            restore_document,
            request.app.state.settings,
            UUID(user_id),
            document_id,
        )
    except DocumentRestoreConflictError as exc:
        return JSONResponse({"error": str(exc)}, status_code=409)
    except ValueError:
        return JSONResponse({"error": "文件不存在或不属于当前用户"}, status_code=404)
    except RuntimeError:
        return JSONResponse({"error": "恢复资料失败，可能是因为不存在或其他原因"}, status_code=400)
    if not result:
        return JSONResponse({"error": "文件恢复失败"}, status_code=400)
    return Response(status_code=204)

async def move_folder_endpoint(request: Request):
    if not origin_allowed(request):
        return JSONResponse({"error": "请求来源不允许"}, status_code=403)

    profile, auth_error = await require_active_user(request)
    if auth_error is not None:
        return auth_error
    user_id = str(profile["id"])

    try:
        folder_id = UUID(request.path_params["folder_id"])
    except ValueError:
        return JSONResponse({"error": "folder_id 必须是有效的 UUID"}, status_code=400)

    try:
        body = await request.json()
    except ValueError:
        return JSONResponse({"error": "请求体必须是有效的JSON"}, status_code=400)
    
    if not isinstance(body, dict) or "parent_id" not in body:
        return JSONResponse({"error": "请求体必须包含 parent_id"}, status_code=400)

    raw_parent_id = body["parent_id"]
    if raw_parent_id in (None, ""):
        parent_id = None
    elif isinstance(raw_parent_id, str):
        try:
            parent_id = UUID(raw_parent_id)
        except ValueError:
            return JSONResponse({"error": "parent_id 必须是有效的 UUID"}, status_code=400)
    else:
        return JSONResponse({"error": "parent_id 必须是 UUID 或 null"}, status_code=400)

    try:
        result = await run_in_threadpool(
            move_folder,
            request.app.state.settings,
            UUID(user_id),
            folder_id,
            parent_id,
        )
    except UniqueViolation:
        return JSONResponse({"error": "同级文件夹已存在同名目录"}, status_code=409)
    except FolderMoveConflictError:
        return JSONResponse({"error": "目标位置会使目录树形成环"}, status_code=409)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=404)

    return Response(status_code=204)

async def soft_delete_folder_tree_endpoint(request: Request):
    if not origin_allowed(request):
        return JSONResponse({"error": "请求来源不允许"}, status_code=403)
    profile, auth_error = await require_active_user(request)
    if auth_error is not None:
        return auth_error
    user_id = str(profile["id"])
    try:
        folder_id = UUID(request.path_params["folder_id"])
    except ValueError:
        return JSONResponse({"error": "folder_id 必须是有效的 UUID"}, status_code=400)
    try:
        await run_in_threadpool(
            soft_delete_folder_tree, 
            request.app.state.settings, 
            UUID(user_id), 
            folder_id,
        )
    except ValueError:
        return JSONResponse({"error": "文件夹不存在或不属于当前用户"}, status_code=404)
    return Response(status_code=204)

async def list_deleted_folders_endpoint(request: Request):
    profile, auth_error = await require_active_user(request)
    if auth_error is not None:
        return auth_error
    user_id = str(profile["id"])
    try:
        limit = int(request.query_params.get("limit", 50))
        offset = int(request.query_params.get("offset", 0))
    except ValueError:
        return JSONResponse({"error": "limit 和 offset 必须是有效的整数"}, status_code=400)
    if not 1 <= limit <= 100 or offset < 0:
        return JSONResponse({"error": "limit 必须在 1 到 100 之间，offset 必须非负"}, status_code=400)
    folders = await run_in_threadpool(
        list_deleted_folders, request.app.state.settings, UUID(user_id), limit, offset,
    )
    return JSONResponse({"folders": [
        {
            "id": str(folder["id"]),
            "name": folder["name"],
            "parent_id": str(folder["parent_id"]) if folder["parent_id"] else None,
            "deleted_at": folder["deleted_at"].isoformat(),
        }
        for folder in folders
    ]})

async def restore_folder_tree_endpoint(request: Request):
    if not origin_allowed(request):
        return JSONResponse({"error": "请求来源不允许"}, status_code=403)
    profile, auth_error = await require_active_user(request)
    if auth_error is not None:
        return auth_error
    user_id = str(profile["id"])
    try:
        folder_id = UUID(request.path_params["folder_id"])
    except ValueError:
        return JSONResponse({"error": "folder_id 必须是有效的 UUID"}, status_code=400)
    try:
        await run_in_threadpool(
            restore_folder_tree, 
            request.app.state.settings, 
            UUID(user_id), 
            folder_id,
        )
    except FolderRestoreConflictError as exc:
        return JSONResponse({"error": str(exc)}, status_code=409)
    except ValueError:
        return JSONResponse({"error": "文件夹不存在或不属于当前用户"}, status_code=404)
    return Response(status_code=204)

async def process_version_endpoint(request: Request):
    if not origin_allowed(request):
        return JSONResponse({"error": "请求来源不允许"}, status_code=403)
    profile, auth_error = await require_active_user(request)
    if auth_error is not None:
        return auth_error
    user_id = str(profile["id"])
    try:
        version_id = UUID(request.path_params["version_id"])
    except ValueError:
        return JSONResponse({"error": "version_id 必须是有效的 UUID"}, status_code=400)
    try:
        await run_in_threadpool(
            process_version, 
            request.app.state.settings, 
            UUID(user_id), 
            version_id,
        )
    except VersionNotFoundError:
        return JSONResponse({"error": "版本不存在或不属于当前用户"}, status_code=404)
    except Exception:
        logger.exception("版本处理失败，version_id=%s", version_id)
        return JSONResponse({"error": "处理失败，请查看运行状态"}, status_code=500)
    return Response(status_code=200)

async def list_version_processing_runs_endpoint(request: Request):
    # if request.headers.get("origin") != request.app.state.web_origin:
    #     return JSONResponse({"error": "请求来源不允许"}, status_code=403)
    profile, auth_error = await require_active_user(request)
    if auth_error is not None:
        return auth_error
    user_id = str(profile["id"])
    try:
        version_id = UUID(request.path_params["version_id"])
    except ValueError:
        return JSONResponse({"error": "version_id 必须是有效的 UUID"}, status_code=400)
    try:
        limit = int(request.query_params.get("limit", 50))
        offset = int(request.query_params.get("offset", 0))
    except ValueError:
        return JSONResponse({"error": "limit 和 offset 必须是有效的整数"}, status_code=400)
    if not 1 <= limit <= 100 or offset < 0:
        return JSONResponse({"error": "limit 必须在 1 到 100 之间，offset 必须非负"}, status_code=400)
    try:
        runs = await run_in_threadpool(
            list_version_processing_runs, 
            request.app.state.settings, 
            UUID(user_id), 
            version_id,
            limit,
            offset,
        )
    except VersionNotFoundError:
        return JSONResponse({"error": "版本不存在或不属于当前用户"}, status_code=404)
    except Exception:
        logger.exception("版本处理失败，version_id=%s", version_id)
        return JSONResponse({"error": "处理失败，请查看运行状态"}, status_code=500)
    return JSONResponse({"runs": [
        {
            "id": str(run["id"]),
            "version_id": str(run["version_id"]),
            "status": run["status"],
            "chunk_count": run["chunk_count"] if run["chunk_count"] is not None else None,
            "finished_at": run["finished_at"].isoformat() if run["finished_at"] else None,
            "error_summary": run["error_summary"] if run["error_summary"] else None,
            "is_published": run["is_published"],
            "is_latest_version": run["is_latest_version"],
        }
        for run in runs
    ]})

async def search_knowledge_endpoint(request: Request):
    if not origin_allowed(request):
        return JSONResponse({"error": "请求来源不允许"}, status_code=403)
    profile, auth_error = await require_active_user(request)
    if auth_error is not None:
        return auth_error
    user_id = str(profile["id"])
    try:
        body = await request.json()
    except ValueError:
        return JSONResponse({"error": "请求体必须是有效的JSON"}, status_code=400)
    query = body.get("query", "") if isinstance(body, dict) else ""
    if not isinstance(query, str):
        return JSONResponse({"error": "查询内容必须是字符串"}, status_code=400)
    query=query.strip()
    if not query:
        return JSONResponse({"error": "查询内容不能为空"}, status_code=400)


    top_k = body.get("top_k", 5) if isinstance(body, dict) else 5
    if type(top_k) is not int or top_k < 1 or top_k > 20:
        return JSONResponse({"error": "top_k 必须是 1 到 20 之间的整数"}, status_code=400)
    
    try:
        results = await run_in_threadpool(
            search_knowledge,
            request.app.state.settings,
            UUID(user_id),
            query,
            top_k
        )
    except Exception:
        logger.exception("知识搜索失败，user_id=%s, query=%s", user_id, query)
        return JSONResponse({"error": "搜索失败，请稍后重试"}, status_code=500)

    return JSONResponse({
        "results": [
            {
                "chunk_id": str(result["chunk_id"]),
                "document_id": str(result["document_id"]),
                "version_id": str(result["version_id"]),
                "run_id": str(result["run_id"]),
                "title": result["title"],
                "version_no": result["version_no"],
                "content": result["content"],
                "locator": result["locator"],
            }
            for result in results
        ]
    })


async def _read_ingest_json_object(request: Request) -> tuple[dict | None, Response | None]:
    """解析 /api/ingest/* JSON 请求体并确保其为字典对象。"""
    try:
        body = await request.json()
    except ValueError:
        return None, JSONResponse(
            {"error": "请求体必须是有效的JSON"},
            status_code=400,
            headers=NO_STORE_HEADERS,
        )
    if not isinstance(body, dict):
        return None, JSONResponse(
            {"error": "请求体必须是JSON对象"},
            status_code=400,
            headers=NO_STORE_HEADERS,
        )
    return body, None


def _parse_source_modified_at(raw_value) -> datetime | None:
    """解析可选的带时区 ISO-8601 时间戳；拒绝无时区时间或非法格式。"""
    if raw_value is None:
        return None
    if not isinstance(raw_value, str):
        raise TypeError("source_modified_at必须是ISO-8601时间字符串")
    text = raw_value.strip()
    if not text:
        raise ValueError("source_modified_at不能为空字符串")
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("source_modified_at必须包含时区信息")
    return parsed


def _parse_optional_uuid_field(raw_value, field_name: str) -> UUID | None:
    """解析可选 UUID 字段；非字符串或格式错误统一抛出校验异常。"""
    if raw_value is None:
        return None
    if isinstance(raw_value, UUID):
        return raw_value
    if not isinstance(raw_value, str):
        raise TypeError(f"{field_name} 必须是有效的 UUID")
    try:
        return UUID(raw_value)
    except ValueError as exc:
        raise ValueError(f"{field_name} 必须是有效的 UUID") from exc


def _serialize_iso_timestamp(value) -> str | None:
    """将 datetime 或已格式化的时间字段统一转为 ISO-8601 字符串。"""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


async def ingest_upsert_document_endpoint(request: Request):
    """Bearer 鉴权的外部源文档幂等 Upsert 接口。"""
    user_id, auth_error = await require_bearer_user(request, require_write=True)
    if auth_error is not None:
        return auth_error

    body, body_error = await _read_ingest_json_object(request)
    if body_error is not None:
        return body_error

    try:
        folder_id = _parse_optional_uuid_field(body.get("folder_id"), "folder_id")
        source_modified_at = _parse_source_modified_at(body.get("source_modified_at"))
    except (ValueError, TypeError) as exc:
        return JSONResponse({"error": str(exc)}, status_code=400, headers=NO_STORE_HEADERS)

    try:
        result = await run_in_threadpool(
            upsert_source_document,
            request.app.state.settings,
            user_id,
            source_type=body.get("source_type"),
            source_key=body.get("source_key"),
            title=body.get("title"),
            content=body.get("content"),
            media_type="text/markdown" if body.get("media_type") is None else body.get("media_type"),
            folder_id=folder_id,
            tags=body.get("tags"),
            metadata=body.get("metadata"),
            source_modified_at=source_modified_at,
        )
    except SourceDocumentDeletedError as exc:
        return JSONResponse(
            {
                "error": str(exc),
                "code": "document_deleted",
                "document_id": str(exc.document_id),
            },
            status_code=409,
            headers=NO_STORE_HEADERS,
        )
    except FolderNotFoundError as exc:
        return JSONResponse({"error": str(exc)}, status_code=404, headers=NO_STORE_HEADERS)
    except DocumentContentUnavailableError as exc:
        return JSONResponse({"error": str(exc)}, status_code=503, headers=NO_STORE_HEADERS)
    except (ValueError, TypeError) as exc:
        return JSONResponse({"error": str(exc)}, status_code=400, headers=NO_STORE_HEADERS)
    except PsycopgError:
        return JSONResponse(
            {"error": "外部源同步服务暂不可用，请稍后重试"},
            status_code=503,
            headers=NO_STORE_HEADERS,
        )
    except OSError:
        logger.exception("外部源文档落盘失败，user_id=%s", user_id)
        return JSONResponse(
            {"error": "文档存储服务暂不可用，请稍后重试"},
            status_code=503,
            headers=NO_STORE_HEADERS,
        )
    except Exception:
        logger.exception("外部源文档同步失败，user_id=%s", user_id)
        return JSONResponse(
            {"error": "外部源同步失败，请稍后重试"},
            status_code=500,
            headers=NO_STORE_HEADERS,
        )

    return JSONResponse(
        {
            "document_id": str(result.document_id),
            "version_id": str(result.version_id),
            "version_no": result.version_no,
            "raw_sha256": result.raw_sha256,
            "source_type": result.source_type,
            "source_key": result.source_key,
            "created_document": result.created_document,
            "created_version": result.created_version,
            "is_published": result.is_published,
        },
        status_code=201 if result.created_document else 200,
        headers=NO_STORE_HEADERS,
    )


async def ingest_documents_status_endpoint(request: Request):
    """Bearer 鉴权的外部源文档批量状态查询接口（只读令牌即可）。"""
    user_id, auth_error = await require_bearer_user(request, require_write=False)
    if auth_error is not None:
        return auth_error

    body, body_error = await _read_ingest_json_object(request)
    if body_error is not None:
        return body_error

    try:
        items = await run_in_threadpool(
            get_source_documents_status,
            request.app.state.settings,
            user_id,
            source_type=body.get("source_type"),
            source_keys=body.get("source_keys"),
        )
    except (ValueError, TypeError) as exc:
        return JSONResponse({"error": str(exc)}, status_code=400, headers=NO_STORE_HEADERS)
    except PsycopgError:
        return JSONResponse(
            {"error": "外部源状态查询服务暂不可用，请稍后重试"},
            status_code=503,
            headers=NO_STORE_HEADERS,
        )
    except OSError:
        logger.exception("外部源状态查询IO失败，user_id=%s", user_id)
        return JSONResponse(
            {"error": "外部源状态查询服务暂不可用，请稍后重试"},
            status_code=503,
            headers=NO_STORE_HEADERS,
        )
    except Exception:
        logger.exception("外部源状态查询失败，user_id=%s", user_id)
        return JSONResponse(
            {"error": "外部源状态查询失败，请稍后重试"},
            status_code=500,
            headers=NO_STORE_HEADERS,
        )

    return JSONResponse(
        {
            "items": [
                {
                    "source_key": item["source_key"],
                    "exists": bool(item["exists"]),
                    "deleted": bool(item["deleted"]),
                    "deleted_at": _serialize_iso_timestamp(item.get("deleted_at")),
                    "document_id": str(item["document_id"]) if item.get("document_id") is not None else None,
                    "latest_version_id": (
                        str(item["latest_version_id"]) if item.get("latest_version_id") is not None else None
                    ),
                    "latest_version_no": item.get("latest_version_no"),
                    "raw_sha256": item.get("raw_sha256"),
                    "source_modified_at": _serialize_iso_timestamp(item.get("source_modified_at")),
                    "is_published": bool(item.get("is_published", False)),
                }
                for item in items
            ]
        },
        status_code=200,
        headers=NO_STORE_HEADERS,
    )


async def ingest_process_version_endpoint(request: Request):
    """Bearer 鉴权的外部源版本处理触发接口（需要写入权限）。"""
    user_id, auth_error = await require_bearer_user(request, require_write=True)
    if auth_error is not None:
        return auth_error

    # 先消费请求体，触发 Route(max_body_size=1024) 限制检查，避免超限请求先产生处理副作用。
    await request.body()

    try:
        version_id = UUID(request.path_params["version_id"])
    except ValueError:
        return JSONResponse(
            {"error": "version_id 必须是有效的 UUID"},
            status_code=400,
            headers=NO_STORE_HEADERS,
        )

    try:
        summary = await run_in_threadpool(
            process_version,
            request.app.state.settings,
            user_id,
            version_id,
        )
    except VersionNotFoundError:
        return JSONResponse(
            {"error": "版本不存在或不属于当前用户"},
            status_code=404,
            headers=NO_STORE_HEADERS,
        )
    except PsycopgError:
        return JSONResponse(
            {"error": "版本处理服务暂不可用，请稍后重试"},
            status_code=503,
            headers=NO_STORE_HEADERS,
        )
    except Exception:
        logger.exception("外部源版本处理失败，version_id=%s", version_id)
        return JSONResponse(
            {"error": "处理失败，请查看运行状态"},
            status_code=500,
            headers=NO_STORE_HEADERS,
        )

    return JSONResponse(
        {
            "run_id": str(summary["id"]),
            "version_id": str(summary["version_id"]),
            "status": summary["status"],
            "chunk_count": summary["chunk_count"],
            "is_published": bool(summary["is_published"]),
            "is_latest_version": bool(summary["is_latest_version"]),
            "finished_at": _serialize_iso_timestamp(summary.get("finished_at")),
            "error_summary": summary.get("error_summary"),
        },
        status_code=200,
        headers=NO_STORE_HEADERS,
    )


def _serialize_profile_value(value):
    """递归将画像接口返回的 UUID 与 datetime 转换为 JSON 可序列化的字符串。"""
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {
            (str(k) if isinstance(k, UUID) else k): _serialize_profile_value(v)
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_serialize_profile_value(item) for item in value]
    return value


def _profile_json_response(payload: dict, *, status_code: int = 200) -> JSONResponse:
    return JSONResponse(
        _serialize_profile_value(payload),
        status_code=status_code,
        headers=NO_STORE_HEADERS,
    )


async def _require_profile_write_auth(request: Request) -> tuple[dict | None, Response | None]:
    """校验画像写接口的同源 Origin 与有效登录会话。"""
    if not origin_allowed(request):
        return None, JSONResponse(
            {"error": "请求来源不允许"},
            status_code=403,
            headers=NO_STORE_HEADERS,
        )
    return await require_active_user(request, headers=NO_STORE_HEADERS)


async def _read_profile_json_object(
    request: Request,
    *,
    allow_empty: bool = False,
) -> tuple[dict | None, Response | None]:
    """读取并校验 /api/profile/* 的 JSON 对象请求体，确保触发 max_body_size 检查。"""
    raw_body = await request.body()
    if not raw_body.strip():
        if allow_empty:
            return {}, None
        return None, JSONResponse(
            {"error": "请求体必须是有效的JSON"},
            status_code=400,
            headers=NO_STORE_HEADERS,
        )
    try:
        parsed = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None, JSONResponse(
            {"error": "请求体必须是有效的JSON"},
            status_code=400,
            headers=NO_STORE_HEADERS,
        )
    if not isinstance(parsed, dict):
        return None, JSONResponse(
            {"error": "请求体必须是JSON对象"},
            status_code=400,
            headers=NO_STORE_HEADERS,
        )
    return parsed, None


def _parse_profile_run_id(request: Request) -> tuple[UUID | None, Response | None]:
    try:
        return UUID(request.path_params["run_id"]), None
    except ValueError:
        return None, JSONResponse(
            {"error": "run_id 必须是有效的 UUID"},
            status_code=400,
            headers=NO_STORE_HEADERS,
        )


def _profile_error_response(
    exc: Exception,
    *,
    action_label: str,
    user_id: UUID,
    run_id: UUID | None = None,
) -> JSONResponse:
    """将 profile_service 业务异常与底层异常映射为脱敏且带 no-store 的 HTTP 响应。"""
    if isinstance(exc, ProfileRevisionConflictError):
        return JSONResponse(
            {"error": str(exc), "code": "revision_conflict"},
            status_code=409,
            headers=NO_STORE_HEADERS,
        )
    if isinstance(exc, ProfileExtractionInProgressError):
        return JSONResponse(
            {"error": str(exc), "code": "extraction_in_progress"},
            status_code=409,
            headers=NO_STORE_HEADERS,
        )
    if isinstance(exc, ProfileRunStateError):
        return JSONResponse(
            {"error": str(exc), "code": "invalid_run_state"},
            status_code=409,
            headers=NO_STORE_HEADERS,
        )
    if isinstance(exc, ProfileRunNotFoundError):
        return JSONResponse(
            {"error": str(exc)},
            status_code=404,
            headers=NO_STORE_HEADERS,
        )
    if isinstance(exc, ProfileExtractionExecutionError):
        return JSONResponse(
            {"error": str(exc).strip() or "画像提取执行失败，请查看提取历史"},
            status_code=502,
            headers=NO_STORE_HEADERS,
        )
    if isinstance(exc, (ValueError, TypeError)):
        return JSONResponse(
            {"error": str(exc)},
            status_code=400,
            headers=NO_STORE_HEADERS,
        )
    if isinstance(exc, PsycopgError):
        return JSONResponse(
            {"error": "用户画像服务暂不可用，请稍后重试"},
            status_code=503,
            headers=NO_STORE_HEADERS,
        )
    logger.exception(
        "%s失败，user_id=%s, run_id=%s",
        action_label,
        user_id,
        run_id,
        exc_info=exc,
    )
    return JSONResponse(
        {"error": f"{action_label}失败，请稍后重试"},
        status_code=500,
        headers=NO_STORE_HEADERS,
    )


async def get_profile_config_endpoint(request: Request):
    """获取当前登录用户的画像提取规则配置。"""
    profile, auth_error = await require_active_user(request, headers=NO_STORE_HEADERS)
    if auth_error is not None:
        return auth_error

    try:
        config = await run_in_threadpool(
            get_profile_config,
            request.app.state.settings,
            profile["id"],
        )
    except Exception as exc:
        return _profile_error_response(exc, action_label="读取画像提取配置", user_id=profile["id"])
    return _profile_json_response(config)


async def save_profile_config_endpoint(request: Request):
    """校验并保存当前登录用户的画像提取规则配置。"""
    profile, auth_error = await _require_profile_write_auth(request)
    if auth_error is not None:
        return auth_error

    body, body_error = await _read_profile_json_object(request)
    if body_error is not None:
        return body_error

    try:
        saved = await run_in_threadpool(
            save_profile_config,
            request.app.state.settings,
            profile["id"],
            body,
        )
    except Exception as exc:
        return _profile_error_response(exc, action_label="保存画像提取配置", user_id=profile["id"])
    return _profile_json_response(saved)


async def get_profile_memory_endpoint(request: Request):
    """获取当前登录用户的正式画像、待提取计数与最新待审校草稿。"""
    profile, auth_error = await require_active_user(request, headers=NO_STORE_HEADERS)
    if auth_error is not None:
        return auth_error

    try:
        memory = await run_in_threadpool(
            get_user_memory_profile,
            request.app.state.settings,
            profile["id"],
        )
    except Exception as exc:
        return _profile_error_response(exc, action_label="读取正式用户画像", user_id=profile["id"])
    return _profile_json_response(memory)


async def update_profile_memory_endpoint(request: Request):
    """使用乐观锁手工更新正式用户画像、锁定维度与黑名单。"""
    profile, auth_error = await _require_profile_write_auth(request)
    if auth_error is not None:
        return auth_error

    body, body_error = await _read_profile_json_object(request)
    if body_error is not None:
        return body_error

    try:
        updated = await run_in_threadpool(
            update_user_memory_profile,
            request.app.state.settings,
            profile["id"],
            expected_revision=body.get("expected_revision"),
            profile_data=body.get("profile_data"),
            locked_keys=body.get("locked_keys"),
            rejected_items=body.get("rejected_items"),
        )
    except Exception as exc:
        return _profile_error_response(exc, action_label="更新正式用户画像", user_id=profile["id"])
    return _profile_json_response(updated)


async def run_profile_extraction_endpoint(request: Request):
    """手动触发一次增量用户画像提取（空体默认 limit=20）。"""
    profile, auth_error = await _require_profile_write_auth(request)
    if auth_error is not None:
        return auth_error

    body, body_error = await _read_profile_json_object(request, allow_empty=True)
    if body_error is not None:
        return body_error

    try:
        result = await run_in_threadpool(
            run_profile_extraction,
            request.app.state.settings,
            profile["id"],
            limit=body.get("limit", 20),
            document_ids=body.get("document_ids"),
            force_reextract=body.get("force_reextract", False),
        )
    except Exception as exc:
        return _profile_error_response(exc, action_label="执行画像提取", user_id=profile["id"])
    return _profile_json_response(result)


async def list_profile_extractions_endpoint(request: Request):
    """分页列出当前用户的画像提取历史记录。"""
    profile, auth_error = await require_active_user(request, headers=NO_STORE_HEADERS)
    if auth_error is not None:
        return auth_error

    try:
        limit = int(request.query_params.get("limit", 20))
        offset = int(request.query_params.get("offset", 0))
    except ValueError:
        return JSONResponse(
            {"error": "limit 和 offset 必须是有效的整数"},
            status_code=400,
            headers=NO_STORE_HEADERS,
        )

    try:
        runs = await run_in_threadpool(
            list_profile_extractions,
            request.app.state.settings,
            profile["id"],
            limit=limit,
            offset=offset,
        )
    except Exception as exc:
        return _profile_error_response(exc, action_label="查询画像提取历史", user_id=profile["id"])
    return _profile_json_response({"runs": runs})


async def get_profile_extraction_endpoint(request: Request):
    """查询单次画像提取运行详情。"""
    profile, auth_error = await require_active_user(request, headers=NO_STORE_HEADERS)
    if auth_error is not None:
        return auth_error

    run_id, run_id_error = _parse_profile_run_id(request)
    if run_id_error is not None:
        return run_id_error

    try:
        run_obj = await run_in_threadpool(
            get_profile_extraction,
            request.app.state.settings,
            profile["id"],
            run_id,
        )
    except Exception as exc:
        return _profile_error_response(
            exc,
            action_label="查询画像提取详情",
            user_id=profile["id"],
            run_id=run_id,
        )
    return _profile_json_response(run_obj)


async def apply_profile_extraction_endpoint(request: Request):
    """审校并应用 pending_review 草稿至正式用户画像。"""
    profile, auth_error = await _require_profile_write_auth(request)
    if auth_error is not None:
        return auth_error

    body, body_error = await _read_profile_json_object(request)
    if body_error is not None:
        return body_error

    run_id, run_id_error = _parse_profile_run_id(request)
    if run_id_error is not None:
        return run_id_error

    try:
        result = await run_in_threadpool(
            apply_profile_extraction,
            request.app.state.settings,
            profile["id"],
            run_id,
            expected_revision=body.get("expected_revision"),
            profile_data=body.get("profile_data"),
            rejected_items=body.get("rejected_items"),
        )
    except Exception as exc:
        return _profile_error_response(
            exc,
            action_label="应用画像提取草稿",
            user_id=profile["id"],
            run_id=run_id,
        )
    return _profile_json_response(result)


async def discard_profile_extraction_endpoint(request: Request):
    """放弃 pending_review 画像提取草稿。"""
    profile, auth_error = await _require_profile_write_auth(request)
    if auth_error is not None:
        return auth_error

    # 先消费请求体以触发 Route(max_body_size=1024) 限制检查。
    await request.body()

    run_id, run_id_error = _parse_profile_run_id(request)
    if run_id_error is not None:
        return run_id_error

    try:
        result = await run_in_threadpool(
            discard_profile_extraction,
            request.app.state.settings,
            profile["id"],
            run_id,
        )
    except Exception as exc:
        return _profile_error_response(
            exc,
            action_label="放弃画像提取草稿",
            user_id=profile["id"],
            run_id=run_id,
        )
    return _profile_json_response(result)


async def parse_dsh_endpoint(request: Request):
    """Web 端上传并流式受限解压清洗 DSH .zstd 会话文件（无状态预览接口）。"""
    if not origin_allowed(request):
        return JSONResponse({"error": "请求来源不允许"}, status_code=403, headers=NO_STORE_HEADERS)

    _, auth_error = await require_active_user(request, headers=NO_STORE_HEADERS)
    if auth_error is not None:
        return auth_error

    try:
        async with request.form(max_part_size=MAX_COMPRESSED_BYTES + 1024 * 1024) as form:
            upload = form.get("file")
            if not isinstance(upload, UploadFile):
                return JSONResponse(
                    {"error": "请上传 .zstd 或 .zst 会话文件"},
                    status_code=400,
                    headers=NO_STORE_HEADERS,
                )
            filename = (upload.filename or "").strip()
            raw_bytes = await upload.read(MAX_COMPRESSED_BYTES + 1)
    except Exception:
        return JSONResponse(
            {"error": "无法读取上传的表单文件，请确认文件大小不超过 20 MiB"},
            status_code=400,
            headers=NO_STORE_HEADERS,
        )

    if len(raw_bytes) > MAX_COMPRESSED_BYTES:
        return JSONResponse(
            {"error": f"压缩文件超过上限（最大 {MAX_COMPRESSED_BYTES // (1024 * 1024)} MiB）"},
            status_code=413,
            headers=NO_STORE_HEADERS,
        )

    try:
        parsed = await run_in_threadpool(
            parse_dsh_zstd,
            raw_bytes,
            filename=filename,
        )
    except DshPayloadTooLargeError as exc:
        return JSONResponse({"error": str(exc)}, status_code=413, headers=NO_STORE_HEADERS)
    except DshParseError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400, headers=NO_STORE_HEADERS)
    except Exception:
        logger.exception("解析 DSH 会话文件失败，filename=%s", filename)
        return JSONResponse(
            {"error": "解析会话文件失败，请确认文件格式正确"},
            status_code=500,
            headers=NO_STORE_HEADERS,
        )

    return JSONResponse(parsed.to_dict(), status_code=200, headers=NO_STORE_HEADERS)


async def confirm_dsh_endpoint(request: Request):
    """Web 端确认并幂等落盘清洗后的 DSH 会话，支持可选自动切块索引。"""
    if not origin_allowed(request):
        return JSONResponse({"error": "请求来源不允许"}, status_code=403, headers=NO_STORE_HEADERS)

    profile, auth_error = await require_active_user(request, headers=NO_STORE_HEADERS)
    if auth_error is not None:
        return auth_error
    user_id = profile["id"]

    body, body_error = await _read_ingest_json_object(request)
    if body_error is not None:
        return body_error

    auto_process = body.get("auto_process", True)
    if not isinstance(auto_process, bool):
        return JSONResponse(
            {"error": "auto_process 必须是布尔值"},
            status_code=400,
            headers=NO_STORE_HEADERS,
        )

    raw_metadata = body.get("metadata")
    if raw_metadata is None:
        metadata: dict = {"provider": "dsh"}
    elif isinstance(raw_metadata, dict):
        metadata = {**raw_metadata, "provider": "dsh"}
    else:
        return JSONResponse(
            {"error": "metadata 必须是 JSON 对象"},
            status_code=400,
            headers=NO_STORE_HEADERS,
        )

    raw_tags = body.get("tags")
    tags = ["dsh"] if raw_tags is None else raw_tags

    try:
        folder_id = _parse_optional_uuid_field(body.get("folder_id"), "folder_id")
        source_modified_at = _parse_source_modified_at(body.get("source_modified_at"))
    except (ValueError, TypeError) as exc:
        return JSONResponse({"error": str(exc)}, status_code=400, headers=NO_STORE_HEADERS)

    try:
        result = await run_in_threadpool(
            upsert_source_document,
            request.app.state.settings,
            user_id,
            source_type="conversation",
            source_key=body.get("source_key"),
            title=body.get("title"),
            content=body.get("content"),
            media_type="text/markdown",
            folder_id=folder_id,
            tags=tags,
            metadata=metadata,
            source_modified_at=source_modified_at,
        )
    except SourceDocumentDeletedError as exc:
        return JSONResponse(
            {
                "error": str(exc),
                "code": "document_deleted",
                "document_id": str(exc.document_id),
            },
            status_code=409,
            headers=NO_STORE_HEADERS,
        )
    except FolderNotFoundError as exc:
        return JSONResponse({"error": str(exc)}, status_code=404, headers=NO_STORE_HEADERS)
    except DocumentContentUnavailableError as exc:
        return JSONResponse({"error": str(exc)}, status_code=503, headers=NO_STORE_HEADERS)
    except (ValueError, TypeError) as exc:
        return JSONResponse({"error": str(exc)}, status_code=400, headers=NO_STORE_HEADERS)
    except PsycopgError:
        return JSONResponse(
            {"error": "会话保存服务暂不可用，请稍后重试"},
            status_code=503,
            headers=NO_STORE_HEADERS,
        )
    except OSError:
        logger.exception("DSH 会话落盘失败，user_id=%s", user_id)
        return JSONResponse(
            {"error": "文档存储服务暂不可用，请稍后重试"},
            status_code=503,
            headers=NO_STORE_HEADERS,
        )
    except Exception:
        logger.exception("DSH 会话确认上传失败，user_id=%s", user_id)
        return JSONResponse(
            {"error": "保存会话失败，请稍后重试"},
            status_code=500,
            headers=NO_STORE_HEADERS,
        )

    processed = bool(result.is_published)
    is_published = bool(result.is_published)
    chunk_count: int | None = None
    process_error: str | None = None

    if auto_process and not result.is_published:
        try:
            run_status = await run_in_threadpool(
                process_version,
                request.app.state.settings,
                user_id,
                result.version_id,
            )
            if isinstance(run_status, dict) and run_status.get("status") == "succeeded":
                processed = True
                is_published = bool(run_status.get("is_published", False))
                chunk_count = run_status.get("chunk_count")
            else:
                processed = False
                detail = run_status.get("error_summary") if isinstance(run_status, dict) else None
                process_error = detail or "文档已保存，但自动处理未完成，请前往详情页重试"
        except Exception:
            logger.exception("DSH 会话自动切块处理失败，version_id=%s", result.version_id)
            processed = False
            process_error = "文档已保存，但自动处理入库失败，请前往详情页手动重试"

    return JSONResponse(
        {
            "document_id": str(result.document_id),
            "version_id": str(result.version_id),
            "version_no": result.version_no,
            "raw_sha256": result.raw_sha256,
            "source_type": result.source_type,
            "source_key": result.source_key,
            "created_document": result.created_document,
            "created_version": result.created_version,
            "is_published": is_published,
            "processed": processed,
            "chunk_count": chunk_count,
            "process_error": process_error,
        },
        status_code=201 if result.created_document else 200,
        headers=NO_STORE_HEADERS,
    )


if __name__ == "__main__":
    import uvicorn
    app = create_app()
    uvicorn.run(app, host="127.0.0.1",port=8001)
