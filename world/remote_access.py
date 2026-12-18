"""独立的远程聊天入口，使用账号密码和有期限的浏览器会话。"""
import asyncio
from collections import deque
from dataclasses import dataclass
import hashlib
import re
import secrets
import time
from urllib.parse import urlsplit

from aiohttp import web

from config import Config, ConfigError, ROOT

COOKIE = "__Host-qqbot_session"
SESSION_SECONDS = 8 * 60 * 60
ACCOUNT_NAME = re.compile(r"[A-Za-z0-9_-]{1,40}")
PAGES = ROOT / "world" / "web"


@dataclass(frozen=True)
class Account:
    username: str
    password_hash: str
    user_id: str = ""
    admin: bool = False


def hash_password(password: str, salt=None) -> str:
    salt = secrets.token_bytes(16) if salt is None else salt
    digest = hashlib.scrypt(password.encode("utf-8"), salt=salt,
                            n=2**15, r=8, p=3, maxmem=64 * 1024**2, dklen=32)
    return f"{salt.hex()}:{digest.hex()}"


def read_accounts(config):
    accounts = {}
    configured = config.get("web.remote_accounts", {})
    if not isinstance(configured, dict):
        raise ConfigError("web.remote_accounts 必须是账号对象")
    for name, entry in configured.items():
        if not ACCOUNT_NAME.fullmatch(name) or not isinstance(entry, dict):
            raise ConfigError("secrets.local.json 的 web.remote_accounts 有无效账号")
        role = entry.get("role")
        user_id = entry.get("user_id", "")
        password_hash = entry.get("password_hash")
        if (role not in ("admin", "chat") or not isinstance(password_hash, str)
                or not re.fullmatch(r"[0-9a-f]{32}:[0-9a-f]{64}", password_hash)
                or not isinstance(user_id, str)
                or user_id.strip().startswith(("group:", "qq:group:"))
                or (role == "chat" and not user_id.strip())):
            raise ConfigError(f"远程账号 {name} 的角色、身份或密码哈希无效")
        accounts[name] = Account(name, password_hash, user_id.strip(), role == "admin")
    if not any(account.admin for account in accounts.values()):
        raise ConfigError("远程聊天至少需要一个管理员账号")
    return accounts


class RemoteAccess:
    def __init__(self, origin, accounts):
        try:
            url = urlsplit(origin if isinstance(origin, str) else "")
            valid = (url.scheme == "https" and url.hostname and not url.username
                     and not url.password and url.path in ("", "/")
                     and not url.query and not url.fragment)
            port = url.port
        except ValueError:
            valid = False
        if not valid:
            raise ConfigError("web.remote.origin 必须是对外访问的 HTTPS 源，例如 https://chat.example.com")
        # 浏览器的 Origin 会省略 HTTPS 的默认端口。
        host = f"[{url.hostname}]" if ":" in url.hostname else url.hostname
        self.origin = "https://" + host + (f":{port}" if port and port != 443 else "")
        self.accounts = accounts
        self.sessions = {}
        self.attempts = deque()
        self.password_workers = asyncio.Semaphore(1)

    def account(self, request):
        session = self.sessions.get(request.cookies.get(COOKIE, ""))
        if session is not None and time.time() < session[1]:
            return session[0]
        return None

    @web.middleware
    async def authorize(self, request, handler):
        if request.method not in ("GET", "HEAD") and request.headers.get("Origin") != self.origin:
            raise web.HTTPForbidden(text="请求来源无效")
        account = self.account(request)
        if request.path == "/login":
            return await handler(request)
        if account is None:
            if request.path == "/" and request.method in ("GET", "HEAD"):
                raise web.HTTPSeeOther("/login")
            raise web.HTTPUnauthorized(text="请重新登录")
        # 独立监听端口只挂载聊天控制台使用的路由；本机 Token 在这里无效。
        if not account.admin and request.path not in ("/", "/events", "/api/say", "/api/history", "/logout"):
            raise web.HTTPForbidden(text="此操作仅限管理员")
        request["remote_access"] = self
        request["remote_account"] = account
        response = await handler(request)
        if not response.prepared:
            response.headers["Cache-Control"] = "no-store"
        return response

    async def login_page(self, request):
        if self.account(request) is not None:
            raise web.HTTPSeeOther("/")
        return web.FileResponse(PAGES / "login.html", headers={"Cache-Control": "no-store"})

    async def login(self, request):
        fields = await request.post()
        name, password = fields.get("username"), fields.get("password")
        if (not isinstance(name, str) or not isinstance(password, str)
                or not ACCOUNT_NAME.fullmatch(name) or not 1 <= len(password) <= 256):
            raise web.HTTPUnauthorized(text="账号或密码错误")
        now = time.monotonic()
        while self.attempts and self.attempts[0] <= now - 60:
            self.attempts.popleft()
        if len(self.attempts) >= 20:
            raise web.HTTPTooManyRequests(text="登录尝试过多，请稍后再试")
        self.attempts.append(now)

        account = self.accounts.get(name)
        expected = account.password_hash if account else "0" * 32 + ":" + "0" * 64
        async with self.password_workers:
            actual = await asyncio.to_thread(hash_password, password, bytes.fromhex(expected[:32]))
        if not secrets.compare_digest(expected, actual) or account is None:
            raise web.HTTPUnauthorized(text="账号或密码错误")
        now = time.time()
        self.sessions = {key: value for key, value in self.sessions.items() if value[1] > now}
        self.sessions.pop(request.cookies.get(COOKIE, ""), None)
        token = secrets.token_urlsafe(32)
        self.sessions[token] = (account, now + SESSION_SECONDS)
        response = web.Response(status=303, headers={"Location": "/"})
        response.set_cookie(COOKIE, token, max_age=SESSION_SECONDS,
                            secure=True, httponly=True, samesite="Strict", path="/")
        response.headers["Cache-Control"] = "no-store"
        return response

    async def logout(self, request):
        self.sessions.pop(request.cookies.get(COOKIE, ""), None)
        response = web.Response(status=303, headers={"Location": "/login"})
        response.set_cookie(COOKIE, "", max_age=0, secure=True, httponly=True,
                            samesite="Strict", path="/")
        response.headers["Cache-Control"] = "no-store"
        return response

    def build_app(self, hub):
        app = web.Application(middlewares=[self.authorize], client_max_size=64 * 1024)
        app.add_routes([
            web.get("/login", self.login_page),
            web.post("/login", self.login),
            web.post("/logout", self.logout),
            web.get("/", hub.handle_index),
            web.get("/events", hub.handle_events),
            web.post("/api/say", hub.handle_say),
            web.get("/api/history", hub.handle_history),
            web.get("/api/identities", hub.handle_identities),
            web.get("/api/room", hub.handle_room),
            web.get("/api/file", hub.handle_file),
            web.get("/api/state", hub.handle_state),
            web.get("/avatar", hub.handle_avatar_page),
            web.get("/api/scene/events", hub.handle_scene_events),
            web.get("/api/faces", hub.handle_faces),
            web.get("/api/audio", hub.handle_audio),
            web.get("/api/asset", hub.handle_asset),
        ])
        from .voice_web import mount
        mount(hub, app)
        return app


def load_remote(app: Config, secrets_config: Config):
    if not app.get("web.remote.enabled", False):
        return None, 0
    port = app.get("web.remote.port", 8788)
    if type(port) is not int or not 1 <= port <= 65535:
        raise ConfigError("web.remote.port 必须是有效端口")
    return RemoteAccess(app.get("web.remote.origin"), read_accounts(secrets_config)), port
