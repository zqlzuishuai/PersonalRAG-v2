"""公开网页注册、Cloudflare Turnstile 人机校验与登录/注册限流守卫。

所有写入仍严格遵守既有 PostgreSQL 租户行级安全策略（RLS）。
"""
import asyncio
import json
import os
import re
import time
from collections import deque
from ipaddress import ip_address
from urllib import error as urllib_error
from urllib import parse as urllib_parse
from urllib import request as urllib_request
from uuid import uuid4

from argon2 import PasswordHasher
from psycopg import Error as DatabaseError
from psycopg.errors import UniqueViolation
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse

from auth import validate_password
from config import env_bool
from db import user_transaction
from origin_guard import origin_allowed

# Cloudflare Turnstile 官方服务端校验地址。
TURNSTILE_VERIFY_URL = "https://challenges.cloudflare.com/turnstile/v0/siteverify"


class TurnstileUnavailableError(RuntimeError):
    """Cloudflare Turnstile 校验接口超时、网络异常或响应格式无效时抛出。"""


def turnstile_site_key() -> str | None:
    """读取前端渲染 Turnstile 小组件所需的公钥；未配置时返回 None。"""
    value = os.getenv("PERSONALRAG_TURNSTILE_SITE_KEY", "").strip()
    return value or None


def turnstile_secret_key() -> str | None:
    """读取后端校验 Turnstile 令牌所需的私钥；未配置时返回 None。"""
    value = os.getenv("PERSONALRAG_TURNSTILE_SECRET_KEY", "").strip()
    return value or None


def client_address(request) -> str:
    """解析客户端真实 IP。

    Cloudflare 会覆盖 cf-connecting-ip；仅当直接来源为本机回环地址
    （cloudflared 隧道）时才信任该头，防止公网直连伪造 IP 绕过限流。
    """
    address = request.client.host if request.client else "unknown"
    try:
        if ip_address(address).is_loopback and request.headers.get("cf-connecting-ip"):
            address = str(ip_address(request.headers["cf-connecting-ip"]))
    except ValueError:
        pass
    return address


def verify_turnstile_token(
    secret_key: str,
    token: str,
    remote_ip: str | None = None,
    *,
    timeout: float = 5.0,
) -> bool:
    """向 Cloudflare Turnstile siteverify 发起服务端一次性令牌校验。

    返回值：
        True 表示通过人机验证，False 表示令牌无效/过期/已被使用。
    异常：
        TurnstileUnavailableError 表示上游网络或服务异常，调用方应返回 503 拒绝放行。
    """
    if not isinstance(token, str) or not token.strip():
        return False

    payload = {"secret": secret_key, "response": token.strip()}
    if remote_ip and remote_ip != "unknown":
        payload["remoteip"] = remote_ip

    encoded = urllib_parse.urlencode(payload).encode("utf-8")
    req = urllib_request.Request(
        TURNSTILE_VERIFY_URL,
        data=encoded,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    try:
        with urllib_request.urlopen(req, timeout=timeout) as resp:
            if resp.status != 200:
                raise TurnstileUnavailableError(f"Turnstile 上游状态码异常: {resp.status}")
            raw_body = resp.read().decode("utf-8")
    except (urllib_error.URLError, TimeoutError, OSError) as exc:
        raise TurnstileUnavailableError("无法连接 Cloudflare Turnstile 校验服务") from exc

    try:
        data = json.loads(raw_body)
    except ValueError as exc:
        raise TurnstileUnavailableError("Cloudflare Turnstile 返回了无效 JSON") from exc

    return isinstance(data, dict) and data.get("success") is True


def validate_registration(login_name, password):
    """规范化并校验注册用户名与密码。"""
    if not isinstance(login_name, str) or not isinstance(password, str):
        raise ValueError("请提供用户名和密码")
    name = login_name.strip().lower()
    if not re.fullmatch(r"[a-z0-9_][a-z0-9_-]{2,31}", name):
        raise ValueError("用户名须为 3–32 位字母、数字、下划线或短横线")
    validate_password(password)
    return name


def register_user(settings, login_name, password):
    """创建新用户账号：先生成 UUID 并绑定事务 RLS 身份，再写入 rag.users。"""
    name = validate_registration(login_name, password)
    digest = PasswordHasher().hash(password)
    user_id = uuid4()
    with user_transaction(settings, user_id) as conn:
        conn.execute(
            "INSERT INTO rag.users (id,login_name,password_hash) VALUES (%s,%s,%s)",
            (user_id, name, digest),
        )
    return user_id


class RegistrationGuard:
    """注册防刷守卫：限制单 IP 与全局 15 分钟请求数，并限制 Argon2 并发槽位。"""

    def __init__(self):
        self.addresses = {}
        self.global_attempts = deque()
        # 限制同时执行 Argon2 哈希的并发度，保护低配服务器 CPU/内存。
        self.hash_slots = asyncio.Semaphore(2)

    def allow(self, address, now=None):
        now = time.monotonic() if now is None else now
        cutoff = now - 900
        while self.global_attempts and self.global_attempts[0] <= cutoff:
            self.global_attempts.popleft()
        self.addresses = {
            key: deque(t for t in times if t > cutoff)
            for key, times in self.addresses.items()
            if times and times[-1] > cutoff
        }
        if len(self.global_attempts) >= 30 or (
            address not in self.addresses and len(self.addresses) >= 1024
        ):
            return False
        attempts = self.addresses.setdefault(address, deque())
        if len(attempts) >= 5:
            return False
        attempts.append(now)
        self.global_attempts.append(now)
        return True


class LoginGuard:
    """登录防爆破守卫：按「IP + 用户名」与「单 IP」两个维度记录失败次数。

    仅统计失败尝试，登录成功后清理对应账号的失败窗口，避免误伤正常用户。
    """

    WINDOW_SECONDS = 900
    MAX_PER_ACCOUNT = 10
    MAX_PER_IP = 30
    MAX_TRACKED_KEYS = 2048

    def __init__(self):
        self.account_failures: dict[tuple[str, str], deque[float]] = {}
        self.ip_failures: dict[str, deque[float]] = {}

    def _prune(self, now: float) -> None:
        cutoff = now - self.WINDOW_SECONDS
        self.account_failures = {
            key: deque(t for t in times if t > cutoff)
            for key, times in self.account_failures.items()
            if times and times[-1] > cutoff
        }
        self.ip_failures = {
            key: deque(t for t in times if t > cutoff)
            for key, times in self.ip_failures.items()
            if times and times[-1] > cutoff
        }

    def is_blocked(self, address: str, login_name: str, now: float | None = None) -> bool:
        """检查当前来源 IP 或 (IP, 用户名) 是否已触发登录防爆破封锁。"""
        now = time.monotonic() if now is None else now
        self._prune(now)
        account_key = (address, login_name.strip().lower())
        if len(self.account_failures.get(account_key, ())) >= self.MAX_PER_ACCOUNT:
            return True
        if len(self.ip_failures.get(address, ())) >= self.MAX_PER_IP:
            return True
        return False

    def record_failure(self, address: str, login_name: str, now: float | None = None) -> None:
        """记录一次登录失败，同时控制内存桶上限避免低内存机器被耗尽。"""
        now = time.monotonic() if now is None else now
        self._prune(now)
        account_key = (address, login_name.strip().lower())
        if account_key in self.account_failures or len(self.account_failures) < self.MAX_TRACKED_KEYS:
            self.account_failures.setdefault(account_key, deque()).append(now)
        if address in self.ip_failures or len(self.ip_failures) < self.MAX_TRACKED_KEYS:
            self.ip_failures.setdefault(address, deque()).append(now)

    def clear_account(self, address: str, login_name: str) -> None:
        """登录成功后清除该 IP 下对应账号的失败计数。"""
        self.account_failures.pop((address, login_name.strip().lower()), None)


async def register_endpoint(request):
    """公开注册接口：按顺序执行来源校验 -> 开关 -> 参数 -> 限流 -> Turnstile -> 写库。"""
    if not origin_allowed(request):
        return JSONResponse({"error": "请求来源不允许"}, status_code=403)
    if not env_bool("PERSONALRAG_WEB_REGISTRATION_OPEN", default=False):
        return JSONResponse({"error": "暂未开放注册"}, status_code=403)

    secret_key = turnstile_secret_key()
    try:
        body = await request.json()
        if not isinstance(body, dict):
            raise ValueError("请提供用户名和密码")
        name = validate_registration(body.get("login_name"), body.get("password"))
        turnstile_token = body.get("turnstile_token")
        if secret_key and (not isinstance(turnstile_token, str) or not turnstile_token.strip()):
            raise ValueError("请先完成人机验证")
    except ValueError as error:
        return JSONResponse({"error": str(error)}, status_code=400)

    guard = request.app.state.registration_guard
    address = client_address(request)

    # 先过本地限流再发起外网 Turnstile 校验与 Argon2 计算，避免上游或 CPU 被打满。
    if not guard.allow(address):
        return JSONResponse(
            {"error": "注册请求过于频繁，请在 15 分钟后重试"},
            status_code=429,
            headers={"Retry-After": "900"},
        )

    if secret_key:
        try:
            verified = await run_in_threadpool(
                verify_turnstile_token,
                secret_key,
                turnstile_token,
                address,
            )
        except TurnstileUnavailableError:
            return JSONResponse(
                {"error": "人机验证服务暂不可用，请稍后重试"},
                status_code=503,
            )
        if not verified:
            return JSONResponse({"error": "人机验证未通过，请刷新后重试"}, status_code=400)

    # 限制并发 Argon2 哈希，避免高并发注册导致服务堆积卡死。
    if guard.hash_slots.locked():
        return JSONResponse(
            {"error": "注册服务繁忙，请稍后重试"},
            status_code=429,
            headers={"Retry-After": "5"},
        )
    try:
        async with guard.hash_slots:
            await run_in_threadpool(
                register_user,
                request.app.state.settings,
                name,
                body["password"],
            )
    except UniqueViolation:
        return JSONResponse({"error": "该用户名已被使用"}, status_code=409)
    except DatabaseError:
        return JSONResponse({"error": "注册服务暂不可用，请稍后重试"}, status_code=503)
    return JSONResponse({"message": "注册成功，请使用新账号登录"}, status_code=201)
