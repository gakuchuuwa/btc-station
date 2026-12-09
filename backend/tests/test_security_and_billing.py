"""
上线前安全与计费加固单元测试（用临时数据库与临时目录，不调真实 Claude）：
  venv\\Scripts\\python.exe -m unittest tests/test_security_and_billing.py -v
"""
import math
import os

os.environ.setdefault("CNY_PER_USD", "7.3")  # 测试用固定汇率，不去联网取
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import uuid

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.chdir(ROOT)

_TMP_DIR = tempfile.mkdtemp(prefix="btcstation_sec_bill_")
os.environ.setdefault("AUTH_DB_PATH", os.path.join(_TMP_DIR, "auth.sqlite3"))
os.environ.setdefault("LEDGER_BACKEND", "memory")
os.environ["SANDBOX_PREWARM"] = "0"

from fastapi.testclient import TestClient  # noqa: E402

import api_v31  # noqa: E402
import auth_security  # noqa: E402
import auth_store  # noqa: E402
import ledger as ledger_mod  # noqa: E402
import ledger_admin  # noqa: E402
import main  # noqa: E402
import strategy_template as st  # noqa: E402

client = TestClient(main.app)


def _valid_params(**overrides):
    p = st.GenericSlots().model_dump()
    p.update(overrides)
    return p


class AiBacktestAndAdminGuardTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        store = auth_store.get_store()
        cls.normal_email = f"normal_{uuid.uuid4().hex[:6]}@quant-lab.org"
        cls.admin_email = f"admin_{uuid.uuid4().hex[:6]}@quant-lab.org"
        pw = auth_security.hash_password("TestPass2026!")
        cls.normal_user = store.create_user(cls.normal_email, pw, verified=True)
        cls.admin_user = store.create_user(cls.admin_email, pw, verified=True)

    def setUp(self):
        self._old_admins = os.environ.get("ADMIN_EMAILS")
        os.environ["ADMIN_EMAILS"] = self.admin_email

    def tearDown(self):
        main.app.dependency_overrides.clear()
        if self._old_admins is None:
            os.environ.pop("ADMIN_EMAILS", None)
        else:
            os.environ["ADMIN_EMAILS"] = self._old_admins

    def test_ai_backtest_unauthenticated(self):
        r = client.post("/api/ai/backtest", json={"params": _valid_params(), "timeframe": "4h"})
        self.assertEqual(r.status_code, 401)

    def test_ai_backtest_validation_and_success(self):
        main.app.dependency_overrides[api_v31.current_user] = lambda: self.normal_user["id"]

        # 夹带 code 字段必须被拒绝（422）
        r_code = client.post("/api/ai/backtest", json={"params": _valid_params(), "timeframe": "4h", "code": "import os"})
        self.assertIn(r_code.status_code, (400, 422))

        # 参数越界必须被拒绝（400/422）
        r_oor = client.post("/api/ai/backtest", json={"params": _valid_params(risk_percent=99.0), "timeframe": "4h"})
        self.assertIn(r_oor.status_code, (400, 422))

        # 多余字段必须被拒绝（400/422）
        r_extra = client.post("/api/ai/backtest", json={"params": {**_valid_params(), "hack": 1}, "timeframe": "4h"})
        self.assertIn(r_extra.status_code, (400, 422))

        # 合法参数成功回测并产生交易
        r_ok = client.post("/api/ai/backtest", json={"params": _valid_params(), "timeframe": "4h"})
        self.assertEqual(r_ok.status_code, 200, r_ok.text)
        data = r_ok.json()
        self.assertGreater(data["metrics"]["total_trades"], 0)
        for key in ("metrics", "trades", "indicators", "equity", "balance", "csv_token", "xlsx_token"):
            self.assertIn(key, data)

    def test_code_endpoints_admin_only(self):
        """全部 8 个接收代码的接口：普通用户一律 403，管理员不返回 403。"""
        cases = [
            ("POST", "/api/backtest/dynamic", {"code": "x", "timeframe": "4h"}),
            ("POST", "/api/optimize", {"code": "x", "timeframe": "4h", "grid": {}}),
            ("POST", "/api/optimize/stream", {"code": "x", "timeframe": "4h", "grid": {}}),
            ("POST", "/api/backtest/ftmo_scan", {"code": "x", "timeframe": "4h"}),
            ("POST", "/api/strategies", {"name": "s", "code": "def execute(df,p): pass"}),
            ("PUT", f"/api/strategies/{uuid.uuid4()}", {"name": "s", "code": "def execute(df,p): pass"}),
            ("POST", "/api/backtests", {"strategy_id": str(uuid.uuid4())}),
        ]

        # 普通用户调用全部 403
        main.app.dependency_overrides[api_v31.current_user] = lambda: self.normal_user["id"]
        for method, url, body in cases:
            r = client.request(method, url, json=body)
            self.assertEqual(r.status_code, 403, f"普通用户访问 {method} {url} 应返回 403，实际 {r.status_code}")
            self.assertIn("管理员", r.text)

        # 管理员调用均放行（mock 掉旧接口的 Supabase 网络调用，确保离线单测稳定）
        main.app.dependency_overrides[api_v31.current_user] = lambda: self.admin_user["id"]
        old_sb = api_v31._sb
        api_v31._sb = lambda method, path, payload=None, token=None: [{"id": "mock-id", "name": "s", "code": "x"}]
        no_raise_client = TestClient(main.app, raise_server_exceptions=False)
        try:
            for method, url, body in cases:
                r = no_raise_client.request(method, url, json=body)
                self.assertNotEqual(r.status_code, 403, f"管理员访问 {method} {url} 不应返回 403")
                self.assertNotEqual(r.status_code, 401, f"管理员访问 {method} {url} 不应返回 401")
        finally:
            api_v31._sb = old_sb


class SqliteLedgerTest(unittest.TestCase):
    def setUp(self):
        self._old_plat = os.environ.get("AI_PLATFORM_DAILY_CAP_USD")
        os.environ["AI_PLATFORM_DAILY_CAP_USD"] = "20"
        self.db_path = os.path.join(tempfile.mkdtemp(prefix="btcstation_ledger_"), "ledger.sqlite3")
        self.ledger = ledger_mod.SqliteLedger(self.db_path)

    def tearDown(self):
        if self._old_plat is None:
            os.environ.pop("AI_PLATFORM_DAILY_CAP_USD", None)
        else:
            os.environ["AI_PLATFORM_DAILY_CAP_USD"] = self._old_plat

    def test_topup_idempotent_hold_settle_release_and_persistence(self):
        uid = str(uuid.uuid4())
        # 余额不足拒绝
        with self.assertRaises(ledger_mod.LedgerError):
            self.ledger.hold(uid, 100_000, "h-fail")

        # 幂等充值
        self.ledger.topup(uid, 1_000_000, "topup-idem-1", source="manual", note="首次充值")
        self.ledger.topup(uid, 1_000_000, "topup-idem-1", source="manual", note="重复充值")
        self.assertEqual(self.ledger.balance(uid)["balance_micro_cny"], 1_000_000)

        # 冻结 → 结算
        h1 = self.ledger.hold(uid, 200_000, "h1")
        self.assertEqual(self.ledger.balance(uid)["held_micro_cny"], 200_000)
        self.assertEqual(self.ledger.balance(uid)["available_micro_cny"], 800_000)
        bal = self.ledger.settle(h1, 60_000, {"endpoint": "strategy-chat", "model": "claude-sonnet-5-5",
                                              "upstream_cost_micro_usd": 40_000})
        self.assertEqual(bal["balance_micro_cny"], 940_000)
        self.assertEqual(bal["held_micro_cny"], 0)
        self.assertEqual(bal["available_micro_cny"], 940_000)

        # 冻结 → 释放
        h2 = self.ledger.hold(uid, 100_000, "h2")
        self.ledger.release(h2, "模拟失败")
        self.assertEqual(self.ledger.balance(uid)["held_micro_cny"], 0)
        self.assertEqual(self.ledger.balance(uid)["available_micro_cny"], 940_000)

        # 模拟重启：重新构造 SqliteLedger 对象，余额与流水仍在
        restarted = ledger_mod.SqliteLedger(self.db_path)
        self.assertEqual(restarted.balance(uid)["balance_micro_cny"], 940_000)
        self.assertGreaterEqual(len(restarted.history(uid, limit=20)), 4)

    def test_concurrent_holds_never_overdraw(self):
        uid = str(uuid.uuid4())
        self.ledger.topup(uid, 500_000, "conc-topup", source="manual")
        results = []
        lock = threading.Lock()

        def worker(i: int):
            try:
                self.ledger.hold(uid, 200_000, f"conc-h-{i}")
                with lock:
                    results.append("ok")
            except ledger_mod.LedgerError:
                with lock:
                    results.append("rejected")

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        # 总余额 500k，每次冻 200k，并发 6 线程最多只能成功 2 次，绝不超额
        self.assertEqual(results.count("ok"), 2)
        self.assertEqual(results.count("rejected"), 4)
        bal = self.ledger.balance(uid)
        self.assertEqual(bal["held_micro_cny"], 400_000)
        self.assertEqual(bal["available_micro_cny"], 100_000)

    def test_stale_hold_cleanup(self):
        uid = str(uuid.uuid4())
        self.ledger.topup(uid, 500_000, "stale-topup", source="manual")
        hid = self.ledger.hold(uid, 150_000, "stale-h")
        # 人为把创建时间回拨 40 分钟
        conn = sqlite3.connect(self.db_path)
        conn.execute("UPDATE holds SET created_ts = ? WHERE hold_id = ?", (time.time() - 40 * 60, hid))
        conn.commit()
        conn.close()

        released = self.ledger.release_stale_holds(30)
        self.assertEqual(released, 1)
        self.assertEqual(self.ledger.balance(uid)["held_micro_cny"], 0)
        self.assertEqual(self.ledger.balance(uid)["available_micro_cny"], 500_000)

    def test_platform_daily_cap_blocks_calls(self):
        os.environ["AI_PLATFORM_DAILY_CAP_USD"] = "0.05"  # 50,000 micro-USD
        uid = str(uuid.uuid4())
        self.ledger.topup(uid, 2_000_000, "cap-topup", source="manual")
        h1 = self.ledger.hold(uid, 100_000, "cap-h1")
        # 结算 50,000 上游成本（达到全平台当日上限）
        self.ledger.settle(h1, 75_000, {"endpoint": "strategy-chat", "model": "claude-sonnet-5-5",
                                        "upstream_cost_micro_usd": 50_000})
        with self.assertRaises(ledger_mod.LedgerError) as cm:
            self.ledger.hold(uid, 10_000, "cap-h2")
        self.assertIn("今日 AI 服务额度已满", str(cm.exception))

    def test_daily_spend_cap_zero_means_unlimited(self):
        old = os.environ.get("AI_DAILY_SPEND_CAP_CNY")
        os.environ["AI_DAILY_SPEND_CAP_CNY"] = "0"
        try:
            uid = str(uuid.uuid4())
            self.ledger.topup(uid, 10_000_000, "z-topup", source="manual")
            # 0 = 不限：冻结额远超默认 50 元上限也应成功
            hid = self.ledger.hold(uid, 5_000_000, "z-hold")
            self.assertTrue(hid)
            self.ledger.release(hid)
        finally:
            if old is None:
                os.environ.pop("AI_DAILY_SPEND_CAP_CNY", None)
            else:
                os.environ["AI_DAILY_SPEND_CAP_CNY"] = old


class LedgerChargeSafetyTest(unittest.TestCase):
    def setUp(self):
        self.ledger = ledger_mod.SqliteLedger(os.path.join(tempfile.mkdtemp(prefix="btcstation_cap_"), "l.sqlite3"))

    def test_haiku_long_context_price(self):
        base = {"output_tokens": 0, "cache_creation_input_tokens": 0}
        short = ledger_mod.upstream_cost("claude-haiku-5-5", {**base, "input_tokens": 100_000, "cache_read_input_tokens": 0})
        self.assertEqual(short, 10_000)  # 10 万 × $0.10/百万
        # 输入 + 缓存读取合计超过 10 万：整单按 5 倍价
        long = ledger_mod.upstream_cost("claude-haiku-5-5", {**base, "input_tokens": 99_000, "cache_read_input_tokens": 1_001})
        self.assertEqual(long, math.ceil(99_000 * 0.5 + 1_001 * 0.05))
        # 冻结在估算达到分档线 70%（7 万）时就按长档，留出估算误差
        self.assertGreater(ledger_mod.estimate_hold("claude-haiku-5-5", 70_001, 0),
                           ledger_mod.estimate_hold("claude-haiku-5-5", 70_000, 0) * 4)

    def test_estimate_covers_worst_case_charge(self):
        for m in ledger_mod.PRICES:
            for n in (2_000, 60_000, 150_000):
                worst = ledger_mod.with_markup(ledger_mod.upstream_cost(m, {
                    "input_tokens": 0, "cache_creation_input_tokens": n, "cache_read_input_tokens": 0,
                    "output_tokens": 8_000}))
                self.assertLessEqual(worst, ledger_mod.estimate_hold(m, n, 8_000), (m, n))

    def test_settle_never_eats_other_holds(self):
        uid = str(uuid.uuid4())
        self.ledger.topup(uid, 100, "t")
        h1 = self.ledger.hold(uid, 50, "h1")
        self.ledger.hold(uid, 50, "h2")
        bal = self.ledger.settle(h1, 80, {"endpoint": "t", "model": "claude-sonnet-5-5"})
        self.assertEqual(bal["charged_micro_cny"], 50)  # 不超过本笔冻结
        self.assertGreaterEqual(bal["balance_micro_cny"], bal["held_micro_cny"])


class StartupCleanupAndFxTest(unittest.TestCase):
    def test_startup_cleanup_only_releases_holds_before_boot(self):
        L = ledger_mod.SqliteLedger(os.path.join(tempfile.mkdtemp(prefix="btcstation_boot_"), "l.sqlite3"))
        uid = str(uuid.uuid4())
        L.topup(uid, 1_000_000, "t")
        L.hold(uid, 100, "old")
        boot = time.time()
        time.sleep(0.01)
        L.hold(uid, 200, "new")  # 另一个进程启动后才建的冻结
        self.assertEqual(L.release_stale_holds(before_ts=boot), 1)
        self.assertEqual(L.balance(uid)["held_micro_cny"], 200)

    def test_fx_fixed_override_and_fallback(self):
        from unittest import mock
        old = os.environ.get("CNY_PER_USD")
        saved = dict(ledger_mod._fx)
        try:
            os.environ["CNY_PER_USD"] = "7.1"
            self.assertEqual(ledger_mod.cny_per_usd(), 7.1)
            os.environ["CNY_PER_USD"] = ""
            os.environ["FX_MARKUP_PCT"] = "0"
            # 取汇率失败：用上次取到的值
            ledger_mod._fx.update(rate=6.9, fetched_ts=0.0, tried_ts=time.time())  # 不让后台线程去联网
            with mock.patch("requests.get", side_effect=RuntimeError("断网")):
                self.assertFalse(ledger_mod.refresh_fx())
                self.assertEqual(ledger_mod.cny_per_usd(), 6.9)
            # 接口返回离谱汇率：不采用
            ledger_mod._fx.update(rate=6.9, fetched_ts=0.0, tried_ts=time.time())  # 不让后台线程去联网
            bad = mock.Mock(); bad.json.return_value = {"rates": {"CNY": 0.5}}
            with mock.patch("requests.get", return_value=bad), mock.patch.object(ledger_mod, "_FX_FILE",
                    ledger_mod.Path(tempfile.mkdtemp()) / "fx.json"):
                self.assertFalse(ledger_mod.refresh_fx())
                self.assertEqual(ledger_mod.cny_per_usd(), 6.9)
            # 正常取到：更新
            ledger_mod._fx.update(rate=6.9, fetched_ts=0.0, tried_ts=time.time())  # 不让后台线程去联网
            good = mock.Mock(); good.json.return_value = {"rates": {"CNY": 6.68}, "time_last_update_utc": "x"}
            with mock.patch("requests.get", return_value=good), mock.patch.object(ledger_mod, "_FX_FILE",
                    ledger_mod.Path(tempfile.mkdtemp()) / "fx.json"):
                self.assertTrue(ledger_mod.refresh_fx())
                self.assertEqual(ledger_mod.cny_per_usd(), 6.68)
            os.environ["FX_MARKUP_PCT"] = "3"  # 手续费上浮 3%
            self.assertEqual(ledger_mod.cny_per_usd(), round(6.68 * 1.03, 4))
            # 手续费必须真的收到：USDT 充值按市场价换算，AI 扣费按加价汇率。
            # 客户付 X USDT，能花掉的上游成本应为 X / (2 × 1.03) 美元，而不是 X / 2
            import billing_orders as bo
            from decimal import Decimal
            usdt, _ = bo._compute_pay_amount(Decimal("70"), "usdt_trc20")
            self.assertAlmostEqual(float(usdt), 70 / 6.68, delta=0.01)
            budget_usd = 70_000_000 / ledger_mod.with_markup(1_000_000)  # 70 元能买多少美元上游成本
            self.assertAlmostEqual(float(usdt) / budget_usd, 2 * 1.03, delta=0.01)
        finally:
            os.environ.pop("FX_MARKUP_PCT", None)
            ledger_mod._fx.clear(); ledger_mod._fx.update(saved)
            if old is None:
                os.environ.pop("CNY_PER_USD", None)
            else:
                os.environ["CNY_PER_USD"] = old


class MoneyGuardsTest(unittest.TestCase):
    def test_fixed_rate_out_of_range_ignored(self):
        old = os.environ.get("CNY_PER_USD")
        saved = dict(ledger_mod._fx)
        try:
            ledger_mod._fx.update(rate=7.0, fetched_ts=time.time(), tried_ts=time.time())
            os.environ["CNY_PER_USD"] = "3"  # 填错：低于 5 不采用，改用自动汇率
            self.assertEqual(ledger_mod.market_cny_per_usd(), 7.0)
            os.environ["CNY_PER_USD"] = "7.2"
            self.assertEqual(ledger_mod.cny_per_usd(), 7.2)
        finally:
            ledger_mod._fx.clear(); ledger_mod._fx.update(saved)
            os.environ["CNY_PER_USD"] = old if old is not None else "7.3"

    def test_haiku_near_threshold_holds_long_tier(self):
        # 估算 9 万 token（离 10 万线很近）：按长档冻结，实际跨到 11 万也冻够
        hold = ledger_mod.estimate_hold("claude-haiku-5-5", 90_000, 8000)
        charge = ledger_mod.with_markup(ledger_mod.upstream_cost(
            "claude-haiku-5-5", {"input_tokens": 100_001, "output_tokens": 8000}))
        self.assertGreaterEqual(hold, charge)

    def test_platform_cap_counts_active_holds(self):
        old = os.environ.get("AI_PLATFORM_DAILY_CAP_USD")
        os.environ["AI_PLATFORM_DAILY_CAP_USD"] = "1"  # 全站每天 1 美元上游
        try:
            L = ledger_mod.SqliteLedger(os.path.join(tempfile.mkdtemp(prefix="btcstation_cap_"), "l.sqlite3"))
            uid = str(uuid.uuid4())
            L.topup(uid, 1_000_000_000, "t")
            one_usd_cny = ledger_mod.with_markup(1_000_000)  # 1 美元上游对应的冻结额
            L.hold(uid, one_usd_cny // 2, "a")
            with self.assertRaises(ledger_mod.LedgerError):  # 进行中的冻结已占一半，再冻 0.6 美元就超了
                L.hold(uid, int(one_usd_cny * 0.6), "b")
        finally:
            if old is None:
                os.environ.pop("AI_PLATFORM_DAILY_CAP_USD", None)
            else:
                os.environ["AI_PLATFORM_DAILY_CAP_USD"] = old


class LedgerAdminCliTest(unittest.TestCase):
    def setUp(self):
        self._old_backend = os.environ.get("LEDGER_BACKEND")
        self._old_db = os.environ.get("LEDGER_DB_PATH")
        os.environ["LEDGER_BACKEND"] = "sqlite"
        os.environ["LEDGER_DB_PATH"] = os.path.join(tempfile.mkdtemp(prefix="btcstation_cli_"), "ledger.sqlite3")
        ledger_mod.reset_ledger()

        store = auth_store.get_store()
        self.email = f"cli_{uuid.uuid4().hex[:6]}@quant-lab.org"
        self.user = store.create_user(self.email, auth_security.hash_password("CliPass2026!"), verified=True)

    def tearDown(self):
        ledger_mod.reset_ledger()
        if self._old_backend is None:
            os.environ.pop("LEDGER_BACKEND", None)
        else:
            os.environ["LEDGER_BACKEND"] = self._old_backend
        if self._old_db is None:
            os.environ.pop("LEDGER_DB_PATH", None)
        else:
            os.environ["LEDGER_DB_PATH"] = self._old_db

    def test_topup_balance_refund(self):
        self.assertEqual(ledger_admin.main(["ledger_admin.py", "topup", self.email, "100.50", "线下转账"]), 0)
        self.assertEqual(ledger_mod.get_ledger().balance(self.user["id"])["balance_micro_cny"], 100_500_000)

        self.assertEqual(ledger_admin.main(["ledger_admin.py", "balance", self.email]), 0)

        self.assertEqual(ledger_admin.main(["ledger_admin.py", "refund", self.email, "3.25", "部分退款"]), 0)
        self.assertEqual(ledger_mod.get_ledger().balance(self.user["id"])["balance_micro_cny"], 97_250_000)

        # 超额扣回必须被拒绝
        self.assertEqual(ledger_admin.main(["ledger_admin.py", "refund", self.email, "1000", "超额"]), 1)
        self.assertEqual(ledger_mod.get_ledger().balance(self.user["id"])["balance_micro_cny"], 97_250_000)

        # 金额越界与不存在邮箱均报错
        self.assertEqual(ledger_admin.main(["ledger_admin.py", "topup", self.email, "0.001"]), 2)
        self.assertEqual(ledger_admin.main(["ledger_admin.py", "topup", self.email, "9.99"]), 2)  # 低于最低充值
        self.assertEqual(ledger_admin.main(["ledger_admin.py", "topup", "nobody@quant-lab.org", "5"]), 1)


if __name__ == "__main__":
    unittest.main()
