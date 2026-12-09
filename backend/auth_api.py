"""
自有账号体系（替换原来的 Supabase Auth 校验）：
  POST /api/auth/signup               注册（邮箱 + 密码），发验证邮件
  POST /api/auth/verify               提交邮件里的一次性令牌，完成验证并创建用户项目目录
  POST /api/auth/resend-verification  重发验证邮件
  POST /api/auth/login                登录（必须已验证邮箱），下发 HttpOnly 会话 Cookie
  POST /api/auth/logout               注销当前会话
  POST /api/auth/logout-all           注销该用户所有会话
  GET  /api/auth/me                   当前用户
  POST /api/auth/change-password      修改密码（会注销其它所有会话）
其它接口统一用 api_v31.current_user（内部调用本模块的 resolve_user_id）。
"""
import logging
import os
import time
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field

import auth_mailer
from auth_security import (hash_password, limiter, new_token, normalize_email, password_problem, token_hash,
                           valid_email, verify_password)
from auth_store import EmailTaken, get_store
from user_projects import ensure_user_project

logger = logging.getLogger(__name__)
router = APIRouter()

GENERIC_SIGNUP = "如果该邮箱可以注册，我们已发送验证邮件，请查收（包括垃圾邮件箱）"
GENERIC_RESEND = "如果该邮箱已注册且尚未验证，我们已重新发送验证邮件"
BAD_LOGIN = "邮箱或密码错误"


def cookie_name() -> str:
    return os.environ.get("AUTH_COOKIE_NAME", "ql_session").strip() or "ql_session"


def _session_ttl() -> int:
    return int(float(os.environ.get("AUTH_SESSION_DAYS", "30")) * 86400)


def _verify_ttl() -> int:
    return int(float(os.environ.get("AUTH_VERIFY_TTL_HOURS", "24")) * 3600)


def _cookie_secure() -> bool:
    return os.environ.get("AUTH_COOKIE_SECURE", "1").strip() != "0"


def client_ip(request: Request) -> str:
    # 经 Cloudflare 隧道进来时直连地址都是 127.0.0.1，真实来源在 cf-connecting-ip
    ip = request.headers.get("cf-connecting-ip") or ""
    if not ip:
        xff = request.headers.get("x-forwarded-for", "")
        ip = xff.split(",")[0].strip() if xff else ""
    return ip or (request.client.host if request.client else "unknown")


def _limit(key: tuple, limit: int, window: int):
    if not limiter.hit(key, limit, window):
        raise HTTPException(status_code=429, detail="操作过于频繁，请稍后再试")


# ── 会话解析（供 current_user 使用）────────────────────────────────────────────

_SESSION_CACHE: dict = {}   # token_hash -> (user_id, cache_until)
_CACHE_SEC = 30


def _drop_cache(th: str | None = None, uid: str | None = None):
    for k in list(_SESSION_CACHE):
        if k == th or (uid and _SESSION_CACHE.get(k, (None,))[0] == uid):
            _SESSION_CACHE.pop(k, None)


def _token_from_request(request: Request, authorization: str | None):
    if authorization and authorization.startswith("Bearer "):
        tok = authorization.split(" ", 1)[1].strip()
        return (tok, "bearer") if tok else (None, None)
    tok = request.cookies.get(cookie_name())
    return (tok, "cookie") if tok else (None, None)


def _allowed_origins() -> set:
    raw = os.environ.get("CORS_ALLOW_ORIGINS",
                         "https://quant-lab.org,https://www.quant-lab.org,https://btc-station.vercel.app,"
                         "http://localhost:3000,http://127.0.0.1:3000")
    return {o.strip().rstrip("/") for o in raw.split(",") if o.strip()}


def _check_csrf(request: Request):
    """Cookie 鉴权的写请求：带 Origin 时必须在白名单内（SameSite=Lax 之外再加一层）。"""
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return
    origin = request.headers.get("origin")
    if not origin:
        return
    o = urlsplit(origin)
    if f"{o.scheme}://{o.netloc}" not in _allowed_origins():
        raise HTTPException(status_code=403, detail="来源不被允许")


def resolve_user_id(request: Request, authorization: str | None) -> str:
    tok, kind = _token_from_request(request, authorization)
    if not tok or len(tok) > 200:
        raise HTTPException(status_code=401, detail="未登录")
    if kind == "cookie":
        _check_csrf(request)
    th = token_hash(tok)
    now = time.time()
    hit = _SESSION_CACHE.get(th)
    if hit and now < hit[1]:
        return hit[0]
    store = get_store()
    try:
        s = store.get_session(th)
    except Exception:
        logger.exception("[AUTH] 读取会话失败")
        raise HTTPException(status_code=503, detail="账号服务暂不可用")
    if not s or s.get("revoked_at") or (s.get("expires_at") or 0) <= now:
        raise HTTPException(status_code=401, detail="登录已失效，请重新登录")
    u = store.get_user_by_id(s["user_id"])
    if not u or u.get("disabled") or not u.get("email_verified_at"):
        raise HTTPException(status_code=401, detail="登录已失效，请重新登录")
    _SESSION_CACHE[th] = (u["id"], min(now + _CACHE_SEC, s["expires_at"]))
    if len(_SESSION_CACHE) > 5000:
        _SESSION_CACHE.pop(next(iter(_SESSION_CACHE)), None)
    return u["id"]


def provision_project(uid: str):
    """建（或确认）用户项目目录并登记；失败只记日志，不影响登录/验证。"""
    try:
        path = ensure_user_project(uid)
        get_store().record_project(uid, str(path))
    except Exception:
        logger.exception("[AUTH] 创建用户项目目录失败 user=%s", uid)


_dev_user_id = None


def ensure_dev_user() -> str:
    """DEV_MODE 本机开发用户：从 env DEV_USER_EMAIL 播种，已验证、无密码（不能用密码登录）。"""
    global _dev_user_id
    if _dev_user_id:
        return _dev_user_id
    email = normalize_email(os.environ.get("DEV_USER_EMAIL", "") or "dev@btcstation.local")
    store = get_store()
    u = store.get_user_by_email(email)
    if not u:
        try:
            u = store.create_user(email, None, verified=True)
        except EmailTaken:
            u = store.get_user_by_email(email)
    _dev_user_id = u["id"]
    provision_project(_dev_user_id)
    return _dev_user_id


# ── Models ──────────────────────────────────────────────────────────────────

class SignupBody(BaseModel):
    email: str = Field(max_length=254)
    password: str = Field(max_length=1024)


class LoginBody(SignupBody):
    return_token: bool = False   # API 客户端用：在响应里返回令牌，之后以 Authorization: Bearer 调用


class TokenBody(BaseModel):
    token: str = Field(min_length=10, max_length=200)


class EmailBody(BaseModel):
    email: str = Field(max_length=254)


class ChangePasswordBody(BaseModel):
    current_password: str = Field(max_length=1024)
    new_password: str = Field(max_length=1024)


def _issue_verification(uid: str, email: str):
    tok = new_token()
    get_store().add_verification(uid, token_hash(tok), time.time() + _verify_ttl())
    auth_mailer.send_verification(email, tok)


def _set_session_cookie(resp: Response, tok: str):
    resp.set_cookie(cookie_name(), tok, max_age=_session_ttl(), httponly=True, secure=_cookie_secure(),
                    samesite="lax", path="/")


# ── Endpoints ───────────────────────────────────────────────────────────────

@router.post("/auth/signup", status_code=202)
def signup(body: SignupBody, request: Request):
    ip = client_ip(request)
    _limit(("signup-ip", ip), int(os.environ.get("AUTH_SIGNUP_PER_HOUR", "5")), 3600)
    email = normalize_email(body.email)
    if not valid_email(email):
        raise HTTPException(status_code=400, detail="邮箱格式不正确")
    problem = password_problem(body.password, email)
    if problem:
        raise HTTPException(status_code=400, detail=problem)
    pw_hash = hash_password(body.password)   # 无论邮箱是否已存在都计算，耗时一致
    store = get_store()
    existing = store.get_user_by_email(email)
    if existing is None:
        try:
            u = store.create_user(email, pw_hash)
            _issue_verification(u["id"], email)
        except EmailTaken:
            pass
    elif not existing.get("email_verified_at") and limiter.hit(("resend-email", email), 3, 3600):
        # 未验证的旧账号：只重发验证邮件，不覆盖密码（防止他人抢先设密码）
        _issue_verification(existing["id"], email)
    return {"ok": True, "message": GENERIC_SIGNUP}


@router.post("/auth/verify")
def verify(body: TokenBody, request: Request):
    _limit(("verify-ip", client_ip(request)), 30, 3600)
    uid = get_store().consume_verification(token_hash(body.token.strip()))
    if not uid:
        raise HTTPException(status_code=400, detail="验证链接无效或已过期，请重新发送验证邮件")
    get_store().mark_verified(uid)
    provision_project(uid)
    return {"ok": True, "message": "邮箱验证成功，请登录"}


@router.post("/auth/resend-verification", status_code=202)
def resend(body: EmailBody, request: Request):
    ip = client_ip(request)
    _limit(("resend-ip", ip), 10, 3600)
    email = normalize_email(body.email)
    if valid_email(email) and limiter.hit(("resend-email", email), 3, 3600):
        u = get_store().get_user_by_email(email)
        if u and not u.get("email_verified_at") and not u.get("disabled"):
            _issue_verification(u["id"], email)
    return {"ok": True, "message": GENERIC_RESEND}


@router.post("/auth/login")
def login(body: LoginBody, request: Request, response: Response):
    ip = client_ip(request)
    email = normalize_email(body.email)
    _limit(("login-ip", ip), int(os.environ.get("AUTH_LOGIN_PER_15MIN", "30")), 900)
    _limit(("login-email", email), 10, 900)
    u = get_store().get_user_by_email(email) if valid_email(email) else None
    ok = verify_password(body.password, u.get("password_hash") if u else None)
    if not u or not ok or u.get("disabled"):
        raise HTTPException(status_code=401, detail=BAD_LOGIN)
    if not u.get("email_verified_at"):
        # 密码正确才会走到这里，不构成邮箱枚举
        raise HTTPException(status_code=403, detail="邮箱尚未验证，请先点击验证邮件中的链接")
    tok = new_token()
    get_store().create_session(u["id"], token_hash(tok), time.time() + _session_ttl(), ip,
                               request.headers.get("user-agent"))
    provision_project(u["id"])
    _set_session_cookie(response, tok)
    out = {"ok": True, "user": {"id": u["id"], "email": u["email"]}}
    if body.return_token:
        out["token"] = tok
    return out


@router.post("/auth/logout")
def logout(request: Request, response: Response):
    tok, kind = _token_from_request(request, request.headers.get("authorization"))
    if tok:
        if kind == "cookie":
            _check_csrf(request)
        th = token_hash(tok)
        get_store().revoke_session(th)
        _drop_cache(th=th)
    response.delete_cookie(cookie_name(), path="/", secure=_cookie_secure(), httponly=True, samesite="lax")
    return {"ok": True}


@router.post("/auth/logout-all")
def logout_all(request: Request, response: Response):
    uid = resolve_user_id(request, request.headers.get("authorization"))
    get_store().revoke_all(uid)
    _drop_cache(uid=uid)
    response.delete_cookie(cookie_name(), path="/", secure=_cookie_secure(), httponly=True, samesite="lax")
    return {"ok": True}


@router.get("/auth/me")
def me(request: Request):
    uid = resolve_user_id(request, request.headers.get("authorization"))
    u = get_store().get_user_by_id(uid)
    from api_v31 import is_admin_user
    return {"id": u["id"], "email": u["email"], "email_verified": bool(u.get("email_verified_at")),
            "created_at": u.get("created_at"), "is_admin": is_admin_user(uid)}


@router.post("/auth/change-password")
def change_password(body: ChangePasswordBody, request: Request, response: Response):
    uid = resolve_user_id(request, request.headers.get("authorization"))
    _limit(("chpw", uid), 10, 900)
    store = get_store()
    u = store.get_user_by_id(uid)
    if not verify_password(body.current_password, u.get("password_hash")):
        raise HTTPException(status_code=401, detail="当前密码不正确")
    problem = password_problem(body.new_password, u["email"])
    if problem:
        raise HTTPException(status_code=400, detail=problem)
    store.set_password(uid, hash_password(body.new_password))
    store.revoke_all(uid)
    _drop_cache(uid=uid)
    tok = new_token()
    store.create_session(uid, token_hash(tok), time.time() + _session_ttl(), client_ip(request),
                         request.headers.get("user-agent"))
    _set_session_cookie(response, tok)
    return {"ok": True}
