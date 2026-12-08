"""
账号数据存储。两种后端，接口相同：
- sqlite（默认）：标准库 sqlite3，文件 AUTH_DB_PATH（默认 backend/auth_data/auth.sqlite3），重启不丢用户；
- supabase：AUTH_BACKEND=supabase 时经 PostgREST（service key）读写 migrations/20261208_auth.sql 建的表。
所有时间在接口层统一为 UNIX 秒（float）。只存令牌的 SHA-256，不存明文令牌。
"""
import os
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path


class EmailTaken(Exception):
    pass


_SCHEMA = """
create table if not exists app_users (
  id                text primary key,
  email             text not null unique,
  password_hash     text,
  email_verified_at real,
  disabled          integer not null default 0,
  created_at        real not null,
  updated_at        real not null
);
create table if not exists app_sessions (
  id           text primary key,
  user_id      text not null references app_users(id) on delete cascade,
  token_hash   text not null unique,
  created_at   real not null,
  expires_at   real not null,
  last_seen_at real,
  revoked_at   real,
  ip           text,
  user_agent   text
);
create index if not exists app_sessions_user_idx on app_sessions(user_id);
create table if not exists email_verifications (
  id          text primary key,
  user_id     text not null references app_users(id) on delete cascade,
  token_hash  text not null unique,
  created_at  real not null,
  expires_at  real not null,
  used_at     real
);
create index if not exists email_verifications_user_idx on email_verifications(user_id);
create table if not exists user_projects (
  user_id     text primary key references app_users(id) on delete cascade,
  path        text not null,
  created_at  real not null
);
"""


class SqliteAuthStore:
    def __init__(self, path: str | None = None):
        default = Path(__file__).resolve().parent / "auth_data" / "auth.sqlite3"
        self.path = Path(path or os.environ.get("AUTH_DB_PATH", "").strip() or default)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("pragma journal_mode=wal")
        self._conn.execute("pragma foreign_keys=on")
        self._conn.executescript(_SCHEMA)

    def _q(self, sql, args=()):
        with self._lock:
            return [dict(r) for r in self._conn.execute(sql, args).fetchall()]

    def _x(self, sql, args=()):
        with self._lock:
            return self._conn.execute(sql, args).rowcount

    # ── users
    def create_user(self, email, password_hash, verified=False):
        now = time.time()
        uid = str(uuid.uuid4())
        try:
            self._x("insert into app_users(id,email,password_hash,email_verified_at,created_at,updated_at) values(?,?,?,?,?,?)",
                    (uid, email, password_hash, now if verified else None, now, now))
        except sqlite3.IntegrityError:
            raise EmailTaken()
        return self.get_user_by_id(uid)

    def get_user_by_email(self, email):
        r = self._q("select * from app_users where email=?", (email,))
        return r[0] if r else None

    def get_user_by_id(self, uid):
        r = self._q("select * from app_users where id=?", (uid,))
        return r[0] if r else None

    def set_password(self, uid, password_hash):
        self._x("update app_users set password_hash=?, updated_at=? where id=?", (password_hash, time.time(), uid))

    def mark_verified(self, uid):
        now = time.time()
        self._x("update app_users set email_verified_at=coalesce(email_verified_at, ?), updated_at=? where id=?", (now, now, uid))

    # ── email verification
    def add_verification(self, uid, th, expires_at):
        now = time.time()
        # 新链接发出后，旧的未使用链接全部作废
        self._x("update email_verifications set used_at=? where user_id=? and used_at is null", (now, uid))
        self._x("insert into email_verifications(id,user_id,token_hash,created_at,expires_at) values(?,?,?,?,?)",
                (str(uuid.uuid4()), uid, th, now, expires_at))

    def consume_verification(self, th):
        """原子地把未过期、未使用的令牌标记为已用，返回 user_id；否则 None。"""
        now = time.time()
        with self._lock:
            row = self._conn.execute(
                "update email_verifications set used_at=? where token_hash=? and used_at is null and expires_at>? returning user_id",
                (now, th, now)).fetchone()
        return row["user_id"] if row else None

    # ── sessions
    def create_session(self, uid, th, expires_at, ip=None, ua=None):
        now = time.time()
        self._x("insert into app_sessions(id,user_id,token_hash,created_at,expires_at,last_seen_at,ip,user_agent) values(?,?,?,?,?,?,?,?)",
                (str(uuid.uuid4()), uid, th, now, expires_at, now, ip, (ua or "")[:300]))

    def get_session(self, th):
        r = self._q("select user_id, expires_at, revoked_at from app_sessions where token_hash=?", (th,))
        return r[0] if r else None

    def touch_session(self, th):
        self._x("update app_sessions set last_seen_at=? where token_hash=?", (time.time(), th))

    def revoke_session(self, th):
        self._x("update app_sessions set revoked_at=? where token_hash=? and revoked_at is null", (time.time(), th))

    def revoke_all(self, uid, except_th=None):
        self._x("update app_sessions set revoked_at=? where user_id=? and revoked_at is null and token_hash<>?",
                (time.time(), uid, except_th or ""))

    # ── projects
    def record_project(self, uid, path):
        self._x("insert into user_projects(user_id,path,created_at) values(?,?,?) on conflict(user_id) do nothing",
                (uid, path, time.time()))


def _iso(ts):
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat() if ts else None


def _ts(v):
    if v in (None, ""):
        return None
    return datetime.fromisoformat(str(v).replace("Z", "+00:00")).timestamp()


class SupabaseAuthStore:
    """经 PostgREST 访问 Supabase Postgres（service key，仅后端持有）。"""

    def __init__(self):
        self.url = os.environ.get("SUPABASE_URL", "").strip().rstrip("/")
        self.key = os.environ.get("SUPABASE_SERVICE_KEY", "").strip()
        if not self.url or not self.key:
            raise RuntimeError("AUTH_BACKEND=supabase 但未配置 SUPABASE_URL / SUPABASE_SERVICE_KEY")

    def _req(self, method, path, json=None, prefer="return=representation"):
        import requests
        h = {"apikey": self.key, "Authorization": f"Bearer {self.key}", "Content-Type": "application/json",
             "Prefer": prefer}
        r = requests.request(method, f"{self.url}/rest/v1/{path}", headers=h, json=json, timeout=15)
        if r.status_code == 409 or (r.status_code == 400 and "23505" in r.text):
            raise EmailTaken()
        if not r.ok:
            raise RuntimeError(f"账号存储访问失败（HTTP {r.status_code}）")
        return r.json() if r.content else []

    @staticmethod
    def _user(row):
        if not row:
            return None
        return {**row, "email_verified_at": _ts(row.get("email_verified_at")), "created_at": _ts(row.get("created_at")),
                "disabled": 1 if row.get("disabled") else 0}

    def create_user(self, email, password_hash, verified=False):
        rows = self._req("post", "app_users", {"email": email, "password_hash": password_hash,
                                               "email_verified_at": _iso(time.time()) if verified else None})
        return self._user(rows[0])

    def get_user_by_email(self, email):
        from urllib.parse import quote
        rows = self._req("get", f"app_users?email=eq.{quote(email, safe='')}&limit=1")
        return self._user(rows[0]) if rows else None

    def get_user_by_id(self, uid):
        rows = self._req("get", f"app_users?id=eq.{uuid.UUID(uid)}&limit=1")
        return self._user(rows[0]) if rows else None

    def set_password(self, uid, password_hash):
        self._req("patch", f"app_users?id=eq.{uuid.UUID(uid)}", {"password_hash": password_hash, "updated_at": _iso(time.time())})

    def mark_verified(self, uid):
        self._req("patch", f"app_users?id=eq.{uuid.UUID(uid)}&email_verified_at=is.null",
                  {"email_verified_at": _iso(time.time())})

    def add_verification(self, uid, th, expires_at):
        self._req("patch", f"email_verifications?user_id=eq.{uuid.UUID(uid)}&used_at=is.null", {"used_at": _iso(time.time())})
        self._req("post", "email_verifications", {"user_id": uid, "token_hash": th, "expires_at": _iso(expires_at)})

    def consume_verification(self, th):
        now = _iso(time.time())
        rows = self._req("patch", f"email_verifications?token_hash=eq.{th}&used_at=is.null&expires_at=gt.{now}",
                         {"used_at": now})
        return rows[0]["user_id"] if rows else None

    def create_session(self, uid, th, expires_at, ip=None, ua=None):
        self._req("post", "app_sessions", {"user_id": uid, "token_hash": th, "expires_at": _iso(expires_at),
                                           "last_seen_at": _iso(time.time()), "ip": ip, "user_agent": (ua or "")[:300]},
                  prefer="return=minimal")

    def get_session(self, th):
        rows = self._req("get", f"app_sessions?token_hash=eq.{th}&select=user_id,expires_at,revoked_at&limit=1")
        if not rows:
            return None
        r = rows[0]
        return {"user_id": r["user_id"], "expires_at": _ts(r["expires_at"]), "revoked_at": _ts(r.get("revoked_at"))}

    def touch_session(self, th):
        self._req("patch", f"app_sessions?token_hash=eq.{th}", {"last_seen_at": _iso(time.time())}, prefer="return=minimal")

    def revoke_session(self, th):
        self._req("patch", f"app_sessions?token_hash=eq.{th}&revoked_at=is.null", {"revoked_at": _iso(time.time())},
                  prefer="return=minimal")

    def revoke_all(self, uid, except_th=None):
        q = f"app_sessions?user_id=eq.{uuid.UUID(uid)}&revoked_at=is.null"
        if except_th:
            q += f"&token_hash=neq.{except_th}"
        self._req("patch", q, {"revoked_at": _iso(time.time())}, prefer="return=minimal")

    def record_project(self, uid, path):
        self._req("post", "user_projects?on_conflict=user_id", {"user_id": uid, "path": path},
                  prefer="resolution=ignore-duplicates,return=minimal")


_store = None
_store_lock = threading.Lock()


def get_store():
    global _store
    with _store_lock:
        if _store is None:
            backend = os.environ.get("AUTH_BACKEND", "sqlite").strip().lower() or "sqlite"
            _store = SupabaseAuthStore() if backend == "supabase" else SqliteAuthStore()
        return _store


def reset_store_for_tests(store=None):
    global _store
    with _store_lock:
        _store = store
