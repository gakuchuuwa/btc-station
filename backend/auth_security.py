"""
账号安全基础：密码哈希（标准库 hashlib.scrypt，内存困难型）、随机令牌、邮箱/密码规则、简单限流。
不依赖任何第三方包。
"""
import base64
import hashlib
import hmac
import os
import re
import secrets
import threading
import time

# scrypt 参数：N=2^15, r=8, p=1 → 每次约 32MB 内存、几十到一百毫秒，足以拖慢离线爆破
_SCRYPT_N = int(os.environ.get("AUTH_SCRYPT_N", str(2 ** 15)))
_SCRYPT_R = 8
_SCRYPT_P = 1
_DKLEN = 32

PASSWORD_MIN = 10
PASSWORD_MAX = 128
_EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[A-Za-z0-9](?:[A-Za-z0-9-]{0,62}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,62}[A-Za-z0-9])?)+$")


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _scrypt(password: str, salt: bytes, n: int, r: int, p: int) -> bytes:
    return hashlib.scrypt(password.encode("utf-8"), salt=salt, n=n, r=r, p=p,
                          maxmem=256 * 1024 * 1024, dklen=_DKLEN)


def hash_password(password: str) -> str:
    """返回 'scrypt$N$r$p$盐$哈希'，每个用户独立 16 字节随机盐。"""
    salt = secrets.token_bytes(16)
    dk = _scrypt(password, salt, _SCRYPT_N, _SCRYPT_R, _SCRYPT_P)
    return f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${_b64(salt)}${_b64(dk)}"


_DUMMY_HASH = None


def verify_password(password: str, stored: str | None) -> bool:
    """常量时间比较。stored 为空（用户不存在/未设密码）时也做一次等价计算，避免按耗时枚举邮箱。"""
    global _DUMMY_HASH
    if not stored:
        if _DUMMY_HASH is None:
            _DUMMY_HASH = hash_password("dummy-password-for-timing")
        stored, ok_possible = _DUMMY_HASH, False
    else:
        ok_possible = True
    try:
        algo, n, r, p, salt, dk = stored.split("$")
        if algo != "scrypt":
            return False
        calc = _scrypt(password, _unb64(salt), int(n), int(r), int(p))
        return hmac.compare_digest(calc, _unb64(dk)) and ok_possible
    except Exception:
        return False


def new_token() -> str:
    """不透明随机令牌（256 bit）。数据库只存它的 SHA-256。"""
    return secrets.token_urlsafe(32)


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def normalize_email(email: str) -> str:
    return (email or "").strip().lower()


def valid_email(email: str) -> bool:
    return len(email) <= 254 and bool(_EMAIL_RE.match(email))


def password_problem(password: str, email: str = "") -> str | None:
    """返回中文问题描述；合格返回 None。"""
    if not isinstance(password, str) or len(password) < PASSWORD_MIN:
        return f"密码至少 {PASSWORD_MIN} 个字符"
    if len(password) > PASSWORD_MAX:
        return f"密码最多 {PASSWORD_MAX} 个字符"
    if len(set(password)) < 4:
        return "密码过于简单"
    if email and password.strip().lower() == email.lower():
        return "密码不能与邮箱相同"
    return None


class RateLimiter:
    """进程内滑动窗口限流（项目不用 Redis；重启清零）。"""

    def __init__(self):
        self._hits: dict = {}
        self._lock = threading.Lock()

    def hit(self, key: tuple, limit: int, window_sec: int) -> bool:
        """记一次；超过上限返回 False。"""
        now = time.time()
        with self._lock:
            arr = [t for t in self._hits.get(key, []) if now - t < window_sec]
            if len(arr) >= limit:
                self._hits[key] = arr
                return False
            arr.append(now)
            self._hits[key] = arr
            if len(self._hits) > 20000:  # 防止内存无限增长
                for k in list(self._hits)[:5000]:
                    self._hits.pop(k, None)
            return True

    def reset(self):
        with self._lock:
            self._hits.clear()


limiter = RateLimiter()
