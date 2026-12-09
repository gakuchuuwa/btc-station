"""
自有账号体系测试（只用 unittest，不联网，不发真实邮件）：
  python -m unittest backend/tests/test_auth.py -v
"""
import json
import os

os.environ.setdefault("CNY_PER_USD", "7.3")  # 测试用固定汇率，不去联网取
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.chdir(ROOT)
_TMP = tempfile.mkdtemp(prefix="auth_test_")
os.environ["USER_PROJECTS_ROOT"] = os.path.join(_TMP, "projects")
os.environ["AUTH_SCRYPT_N"] = str(2 ** 12)        # 测试里降低成本，生产默认 2^15
os.environ["LEDGER_BACKEND"] = "memory"
os.environ["SANDBOX_PREWARM"] = "0"
os.environ.pop("SMTP_HOST", None)

from fastapi.testclient import TestClient  # noqa: E402

import api_v31  # noqa: E402
import auth_api  # noqa: E402
import auth_mailer  # noqa: E402
import auth_store  # noqa: E402
import main  # noqa: E402
import user_projects  # noqa: E402
from auth_security import limiter, token_hash  # noqa: E402

PW = "correct-horse-42"
SENT: list = []


def _fake_send(to, token):
    SENT.append((to, token))


class AuthTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.store = auth_store.SqliteAuthStore(os.path.join(_TMP, "auth.sqlite3"))
        auth_store.reset_store_for_tests(cls.store)
        cls._orig_send = auth_mailer.send_verification
        auth_mailer.send_verification = _fake_send
        cls._dev = api_v31.DEV_MODE
        api_v31.DEV_MODE = False

    @classmethod
    def tearDownClass(cls):
        auth_mailer.send_verification = cls._orig_send
        api_v31.DEV_MODE = cls._dev
        auth_store.reset_store_for_tests(None)
        cls.store._conn.close()
        shutil.rmtree(_TMP, ignore_errors=True)

    def setUp(self):
        limiter.reset()
        auth_api._SESSION_CACHE.clear()
        SENT.clear()
        self.c = TestClient(main.app, base_url="https://testserver")

    def _signup_verify(self, email):
        r = self.c.post("/api/auth/signup", json={"email": email, "password": PW})
        self.assertEqual(r.status_code, 202)
        token = SENT[-1][1]
        r = self.c.post("/api/auth/verify", json={"token": token})
        self.assertEqual(r.status_code, 200, r.text)
        return token

    def _login(self, email, client=None, **extra):
        return (client or self.c).post("/api/auth/login", json={"email": email, "password": PW, **extra})

    def test_password_rules_and_email(self):
        r = self.c.post("/api/auth/signup", json={"email": "a@example.com", "password": "short"})
        self.assertEqual(r.status_code, 400)
        r = self.c.post("/api/auth/signup", json={"email": "not-an-email", "password": PW})
        self.assertEqual(r.status_code, 400)
        r = self.c.post("/api/auth/signup", json={"email": "a@example.com", "password": "a" * 129})
        self.assertEqual(r.status_code, 400)

    def test_full_flow(self):
        email = "Alice@Example.com"
        r = self.c.post("/api/auth/signup", json={"email": email, "password": PW})
        self.assertEqual(r.status_code, 202)
        u = self.store.get_user_by_email("alice@example.com")
        self.assertTrue(u["password_hash"].startswith("scrypt$"))
        self.assertNotIn(PW, u["password_hash"])
        # 未验证不能登录
        self.assertEqual(self._login("alice@example.com").status_code, 403)
        token = SENT[-1][1]
        # 库里只存令牌哈希
        rows = self.store._q("select token_hash from email_verifications")
        self.assertNotIn(token, [r["token_hash"] for r in rows])
        self.assertEqual(self.c.post("/api/auth/verify", json={"token": token}).status_code, 200)
        self.assertEqual(self.c.post("/api/auth/verify", json={"token": token}).status_code, 400, "令牌只能用一次")
        # 项目目录
        pdir = Path(os.environ["USER_PROJECTS_ROOT"]) / u["id"]
        for sub in user_projects.SUBDIRS:
            self.assertTrue((pdir / sub).is_dir())
        meta = json.loads((pdir / "project.json").read_text(encoding="utf-8"))
        self.assertEqual(meta["user_id"], u["id"])
        # 登录 → Cookie
        r = self._login("ALICE@example.com")
        self.assertEqual(r.status_code, 200, r.text)
        sc = r.headers.get("set-cookie", "")
        self.assertIn("HttpOnly", sc)
        self.assertIn("Secure", sc)
        self.assertIn("samesite=lax", sc.lower())
        self.assertNotIn("token", r.json())
        me = self.c.get("/api/auth/me")
        self.assertEqual(me.status_code, 200)
        self.assertEqual(me.json()["id"], u["id"])
        self.assertIs(me.json().get("is_admin"), False)
        # 受保护的业务接口（current_user）
        self.assertEqual(self.c.get("/api/billing/balance").status_code, 200)
        # 注销
        self.assertEqual(self.c.post("/api/auth/logout").status_code, 200)
        self.c.cookies.clear()
        self.assertEqual(self.c.get("/api/auth/me").status_code, 401)

    def test_generic_errors_no_enumeration(self):
        self._signup_verify("bob@example.com")
        r1 = self.c.post("/api/auth/login", json={"email": "bob@example.com", "password": "wrong-password-1"})
        r2 = self.c.post("/api/auth/login", json={"email": "nobody@example.com", "password": "wrong-password-1"})
        self.assertEqual((r1.status_code, r1.json()), (r2.status_code, r2.json()))
        a = self.c.post("/api/auth/signup", json={"email": "bob@example.com", "password": "another-pass-99"})
        b = self.c.post("/api/auth/signup", json={"email": "new1@example.com", "password": "another-pass-99"})
        self.assertEqual((a.status_code, a.json()), (b.status_code, b.json()))
        # 重复注册不覆盖原密码
        self.assertEqual(self._login("bob@example.com").status_code, 200)

    def test_unverified_duplicate_does_not_overwrite_password(self):
        self.c.post("/api/auth/signup", json={"email": "carol@example.com", "password": PW})
        self.c.post("/api/auth/signup", json={"email": "carol@example.com", "password": "attacker-pass-77"})
        self.c.post("/api/auth/verify", json={"token": SENT[-1][1]})
        self.assertEqual(self._login("carol@example.com").status_code, 200)
        r = self.c.post("/api/auth/login", json={"email": "carol@example.com", "password": "attacker-pass-77"})
        self.assertEqual(r.status_code, 401)

    def test_bearer_and_logout_all(self):
        self._signup_verify("dave@example.com")
        r = self._login("dave@example.com", client=TestClient(main.app, base_url="https://testserver"), return_token=True)
        tok = r.json()["token"]
        h = {"Authorization": f"Bearer {tok}"}
        bare = TestClient(main.app, base_url="https://testserver")
        self.assertEqual(bare.get("/api/auth/me", headers=h).status_code, 200)
        self.assertEqual(self._login("dave@example.com").status_code, 200)   # 第二个会话（cookie）
        self.assertEqual(bare.post("/api/auth/logout-all", headers=h).status_code, 200)
        self.assertEqual(bare.get("/api/auth/me", headers=h).status_code, 401)
        self.assertEqual(self.c.get("/api/auth/me").status_code, 401, "logout-all 必须注销所有会话")

    def test_session_expiry(self):
        self._signup_verify("erin@example.com")
        self._login("erin@example.com")
        self.store._x("update app_sessions set expires_at=?", (time.time() - 1,))
        auth_api._SESSION_CACHE.clear()
        self.assertEqual(self.c.get("/api/auth/me").status_code, 401)

    def test_expired_verification(self):
        self.c.post("/api/auth/signup", json={"email": "frank@example.com", "password": PW})
        token = SENT[-1][1]
        self.store._x("update email_verifications set expires_at=? where token_hash=?", (time.time() - 1, token_hash(token)))
        self.assertEqual(self.c.post("/api/auth/verify", json={"token": token}).status_code, 400)
        # 重发后旧令牌作废、新令牌可用
        self.c.post("/api/auth/resend-verification", json={"email": "frank@example.com"})
        self.assertEqual(self.c.post("/api/auth/verify", json={"token": SENT[-1][1]}).status_code, 200)

    def test_rate_limit_signup(self):
        codes = [self.c.post("/api/auth/signup", json={"email": f"rl{i}@example.com", "password": PW}).status_code
                 for i in range(6)]
        self.assertEqual(codes[:5], [202] * 5)
        self.assertEqual(codes[5], 429)

    def test_rate_limit_login(self):
        codes = [self.c.post("/api/auth/login", json={"email": "x@example.com", "password": "wrong-password"}).status_code
                 for _ in range(11)]
        self.assertEqual(codes[-1], 429)

    def test_csrf_origin(self):
        self._signup_verify("gina@example.com")
        self._login("gina@example.com")
        r = self.c.post("/api/auth/logout-all", headers={"Origin": "https://evil.example"})
        self.assertEqual(r.status_code, 403)
        r = self.c.post("/api/auth/logout-all", headers={"Origin": "https://quant-lab.org"})
        self.assertEqual(r.status_code, 200)

    def test_change_password(self):
        self._signup_verify("hank@example.com")
        self._login("hank@example.com")
        r = self.c.post("/api/auth/change-password", json={"current_password": "nope-nope-nope", "new_password": "brand-new-pass-1"})
        self.assertEqual(r.status_code, 401)
        r = self.c.post("/api/auth/change-password", json={"current_password": PW, "new_password": "brand-new-pass-1"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.c.get("/api/auth/me").status_code, 200, "修改密码后当前浏览器换发新会话")
        r = self.c.post("/api/auth/login", json={"email": "hank@example.com", "password": "brand-new-pass-1"})
        self.assertEqual(r.status_code, 200)

    def test_me_is_admin_flag(self):
        self._signup_verify("adminflag@example.com")
        self._login("adminflag@example.com")
        self.assertIs(self.c.get("/api/auth/me").json()["is_admin"], False)
        old = os.environ.get("ADMIN_EMAILS")
        os.environ["ADMIN_EMAILS"] = "adminflag@example.com, other@x.com"
        try:
            self.assertIs(self.c.get("/api/auth/me").json()["is_admin"], True)
        finally:
            if old is None:
                os.environ.pop("ADMIN_EMAILS", None)
            else:
                os.environ["ADMIN_EMAILS"] = old

    def test_dev_guard_seeded_user(self):
        api_v31.DEV_MODE = True
        os.environ["DEV_MODE_LOCAL_ONLY"] = "1"
        os.environ["DEV_USER_EMAIL"] = "dev-test@example.com"
        auth_api._dev_user_id = None
        try:
            bare = TestClient(main.app, base_url="https://testserver")
            self.assertEqual(bare.get("/api/billing/balance").status_code, 200)
            u = self.store.get_user_by_email("dev-test@example.com")
            self.assertIsNone(u["password_hash"], "开发用户没有密码")
            r = bare.get("/api/billing/balance", headers={"cf-connecting-ip": "1.2.3.4"})
            self.assertEqual(r.status_code, 401, "经 Cloudflare 的请求不能走 DEV 通道")
        finally:
            api_v31.DEV_MODE = False
            os.environ.pop("DEV_MODE_LOCAL_ONLY", None)
            os.environ.pop("DEV_USER_EMAIL", None)
            auth_api._dev_user_id = None

    def test_project_dir_guards(self):
        for bad in ("../etc", "..\\x", "abc", "", "00000000-0000-0000-0000-00000000000G"):
            with self.assertRaises(ValueError):
                user_projects.project_dir(bad)
        import uuid
        uid = str(uuid.uuid4())
        with self.assertRaises(ValueError):
            user_projects.project_dir(uid.upper())
        p = user_projects.ensure_user_project(uid)
        before = (p / "project.json").read_text(encoding="utf-8")
        user_projects.ensure_user_project(uid)
        self.assertEqual((p / "project.json").read_text(encoding="utf-8"), before)
        self.assertEqual(p.parent, user_projects.projects_root())


if __name__ == "__main__":
    unittest.main()
