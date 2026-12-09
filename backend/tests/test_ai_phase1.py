"""
AI 通用策略模板单元测试（只用 unittest，不需要 pytest，不需要真实的 Claude Key）：
  .\venv\Scripts\python.exe -m unittest discover -s tests
"""
import asyncio
import json
import os

os.environ.setdefault("CNY_PER_USD", "7.3")  # 测试用固定汇率，不去联网取
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.chdir(ROOT)
# 账号库用临时文件，测试不碰 backend/auth_data 里的真实账号
os.environ.setdefault("AUTH_DB_PATH", os.path.join(tempfile.gettempdir(), "btcstation_test_auth.sqlite3"))
os.environ["LEDGER_BACKEND"] = "memory"
os.environ["SANDBOX_PREWARM"] = "0"

from fastapi.testclient import TestClient  # noqa: E402

import ai_strategy  # noqa: E402
import api_v31  # noqa: E402
import claude_adapter  # noqa: E402
import ledger as ledger_mod  # noqa: E402
import main  # noqa: E402
import strategy_template as st  # noqa: E402

client = TestClient(main.app)


def _default_params():
    return st.GenericSlots().model_dump()


class TemplateSchemaTest(unittest.TestCase):
    def test_unknown_key_rejected(self):
        bad = {"action": "fill_template", "reply": "好", "timeframe": "4h", "params": {**_default_params(), "evil": 1}}
        with self.assertRaises(st.TemplateViolation):
            st.parse_ai_output(json.dumps(bad))

    def test_out_of_range_rejected(self):
        p = _default_params()
        p["risk_percent"] = 99
        with self.assertRaises(st.TemplateViolation):
            st.parse_ai_output(json.dumps({"action": "fill_template", "reply": "好", "timeframe": "4h", "params": p}))

    def test_cross_check_rejected(self):
        p = _default_params()
        p["fast_period"] = 100
        p["slow_period"] = 50
        with self.assertRaises(st.TemplateViolation):
            st.parse_ai_output(json.dumps({"action": "fill_template", "reply": "好", "timeframe": "4h", "params": p}))

    def test_code_in_reply_rejected(self):
        with self.assertRaises(st.TemplateViolation):
            st.parse_ai_output(json.dumps({"action": "fill_template", "reply": "import os", "timeframe": "4h",
                                           "params": _default_params()}))

    def test_bad_timeframe_rejected(self):
        with self.assertRaises(st.TemplateViolation):
            st.parse_ai_output(json.dumps({"action": "fill_template", "reply": "好", "timeframe": "5m",
                                           "params": _default_params()}))

    def test_render_roundtrip(self):
        p = _default_params()
        p["entry_type"] = "channel_breakout"
        p["channel_period"] = 55
        p["risk_percent"] = 2.5
        slots = st.GenericSlots(**p)
        code = st.render_code(slots)
        import dynamic_runner
        dynamic_runner._validate_safe_ast(code)
        defaults = dynamic_runner._extract_param_defaults(code)
        self.assertEqual(defaults.get("entry_type"), "channel_breakout")
        self.assertEqual(defaults.get("channel_period"), 55)
        self.assertEqual(defaults.get("risk_percent"), 2.5)

    def test_json_schema_strict(self):
        sch = json.dumps(st.api_json_schema())
        for kw in ('"minimum"', '"maximum"', '"maxLength"', '"default"'):
            self.assertNotIn(kw, sch)

    def test_no_private_strategy_leak(self):
        """系统提示、模板源码、渲染后的代码里都不能出现私有策略字样。"""
        forbidden = ("P4", "SSL", "OBV", "形态")
        system_text = ai_strategy.STRATEGY_SYSTEM.format(slots=st.slot_reference_text())
        raw_template = st.load_template_code()
        rendered = st.render_code(st.GenericSlots())
        for label, content in (
            ("STRATEGY_SYSTEM", system_text),
            ("GenericTemplate.py", raw_template),
            ("rendered_code", rendered),
        ):
            for word in forbidden:
                self.assertNotIn(word, content, f"{label} 中不应出现私有策略字样：{word}")


class GenericEntryModesBacktestTest(unittest.TestCase):
    """四种入场方式分别从第一根 K 线（2019-12-16）全历史回测到底，验证成交与 VBT 资金一致性。"""

    @classmethod
    def setUpClass(cls):
        from data_feeder import DataFeeder
        fd = DataFeeder("okx")
        cls.df = fd.get_local_data("BTC/USDT:USDT", "4h")
        assert cls.df is not None and len(cls.df) > 10000, "本地 4h 永续数据不足，请检查 data_feeder"

    def _verify_entry_mode(self, overrides: dict):
        slots = st.GenericSlots(**{**_default_params(), **overrides})
        code = st.render_code(slots)
        ns = {}
        exec(compile(code, "<GenericTemplate>", "exec"), ns)
        pf, _indicators = ns["execute"](self.df, {"_timeframe": "4h"})

        trades_df = pf.trades.records_readable
        self.assertGreater(len(trades_df), 0, f"{overrides} 回测未产生任何交易")

        # 按 AGENTS.md 防 lock_cash 砍单验证：期末净值 - (本金 + 已实现盈亏) 不应超出当前持仓浮盈
        init_cash = slots.initial_capital
        status_col = "Status" if "Status" in trades_df.columns else None
        if status_col is not None:
            closed_pnl = float(trades_df.loc[trades_df[status_col] == "Closed", "PnL"].sum())
            open_pnl = float(trades_df.loc[trades_df[status_col] == "Open", "PnL"].sum())
        else:
            closed_pnl = float(trades_df["PnL"].sum())
            open_pnl = 0.0

        final_val = float(pf.value().iloc[-1])
        diff = final_val - (init_cash + closed_pnl)
        # 差额与当前未平仓浮盈之差应接近 0（允许手续费/浮点极小误差）
        self.assertAlmostEqual(
            diff,
            open_pnl,
            delta=max(50.0, abs(open_pnl) * 0.05),
            msg=f"VBT 净值与交易盈亏不一致：final={final_val:.2f}, init+closed={init_cash + closed_pnl:.2f}, open_pnl={open_pnl:.2f}",
        )

    def test_ma_cross_backtest(self):
        self._verify_entry_mode({
            "entry_type": "ma_cross",
            "direction": "long_only",
            "ma_type": "EMA",
            "fast_period": 20,
            "slow_period": 60,
            "risk_percent": 2.0,
        })

    def test_channel_breakout_backtest(self):
        self._verify_entry_mode({
            "entry_type": "channel_breakout",
            "direction": "both",
            "channel_period": 55,
            "use_trailing_stop": True,
            "atr_trail_mult": 2.0,
        })

    def test_rsi_backtest(self):
        self._verify_entry_mode({
            "entry_type": "rsi",
            "direction": "long_only",
            "rsi_period": 14,
            "rsi_lower": 30.0,
            "rsi_upper": 70.0,
        })

    def test_bollinger_backtest(self):
        self._verify_entry_mode({
            "entry_type": "bollinger",
            "direction": "both",
            "bb_period": 20,
            "bb_std": 2.0,
            "bb_mode": "breakout",
            "use_trend_filter": True,
            "trend_ma_period": 200,
        })


class ApiGuardTest(unittest.TestCase):
    def test_timeframe_rejected(self):
        main.app.dependency_overrides[api_v31.current_user] = lambda: "u1"
        try:
            r = client.post("/api/ai/backtest", json={"params": _default_params(), "timeframe": "5m"})
            self.assertEqual(r.status_code, 422)
            r = client.get("/api/data", params={"timeframe": "1w"})
            self.assertEqual(r.status_code, 400)
        finally:
            main.app.dependency_overrides.clear()

    def test_backtest_requires_login(self):
        r = client.post("/api/backtest/dynamic", json={"code": "x", "timeframe": "4h"})
        self.assertEqual(r.status_code, 401)

    def test_ai_requires_login(self):
        r = client.post("/api/ai/strategy-chat", json={"messages": [{"role": "user", "content": "hi"}]})
        self.assertEqual(r.status_code, 401)

    def test_dev_guard_public_header(self):
        old = api_v31.DEV_MODE
        api_v31.DEV_MODE = True
        os.environ["DEV_MODE_LOCAL_ONLY"] = "1"
        try:
            r = client.post("/api/backtest/dynamic", json={"code": "x", "timeframe": "4h"},
                            headers={"cf-connecting-ip": "1.2.3.4"})
            self.assertEqual(r.status_code, 401)
            os.environ["DEV_MODE_LOCAL_ONLY"] = ""
            r = client.post("/api/backtest/dynamic", json={"code": "x", "timeframe": "4h"})
            self.assertEqual(r.status_code, 401)
        finally:
            api_v31.DEV_MODE = old
            os.environ.pop("DEV_MODE_LOCAL_ONLY", None)

    def test_cors_not_wildcard(self):
        r = client.options("/api/data", headers={"Origin": "https://evil.example", "Access-Control-Request-Method": "GET"})
        self.assertNotEqual(r.headers.get("access-control-allow-origin"), "*")
        self.assertNotEqual(r.headers.get("access-control-allow-origin"), "https://evil.example")
        r = client.options("/api/data", headers={"Origin": "https://quant-lab.org", "Access-Control-Request-Method": "GET"})
        self.assertEqual(r.headers.get("access-control-allow-origin"), "https://quant-lab.org")


class LedgerTest(unittest.TestCase):
    def test_hold_settle_release(self):
        L = ledger_mod.MemoryLedger()
        L.topup("a", 100_000, "t1")
        L.topup("a", 100_000, "t1")  # 幂等
        self.assertEqual(L.balance("a")["balance_micro_cny"], 100_000)
        h = L.hold("a", 50_000, "h1")
        b = L.settle(h, 20_000, {"endpoint": "t"})
        self.assertEqual(b["balance_micro_cny"], 80_000)
        h2 = L.hold("a", 10_000, "h2")
        L.release(h2)
        self.assertEqual(L.balance("a")["held_micro_cny"], 0)

    def test_insufficient(self):
        L = ledger_mod.MemoryLedger()
        with self.assertRaises(ledger_mod.LedgerError):
            L.hold("b", 10**12, "h")

    def test_cost(self):
        c = ledger_mod.upstream_cost("claude-sonnet-5-5", {"input_tokens": 1000, "output_tokens": 1000,
                                                             "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0})
        self.assertEqual(c, 12_000)  # 1000×2 + 1000×10 微美元
        self.assertEqual(ledger_mod.with_markup(c), 175_200)  # 12000 微美元 × 汇率 7.3 × 加价 2 倍 = 微元


class _FakeAdapter:
    """第 1 次返回带非法字段的 JSON，第 2 次返回合法 JSON（只答复不回测）。"""
    model = "claude-sonnet-5-5"

    def __init__(self, outputs):
        self.outputs = list(outputs)
        self.calls = 0

    async def count_input_tokens(self, system, messages):
        return 1000

    async def stream(self, *, system, messages, max_tokens, json_schema=None):
        text = self.outputs[min(self.calls, len(self.outputs) - 1)]
        self.calls += 1
        yield ("delta", text)
        yield ("final", {"text": text, "stop_reason": "end_turn", "request_id": "req_test",
                         "usage": {"input_tokens": 1000, "output_tokens": 200,
                                   "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}})


class ReportFilterTest(unittest.TestCase):
    def test_report_strips_ftmo_fields(self):
        flat = ai_strategy._metrics_for_report({
            "total_return_pct": 12.3,
            "ftmo_drawdown_pct": 9.9,
            "FTMO_rule": "x",
            "win_rate_pct": 55,
        })
        self.assertEqual(set(flat), {"total_return_pct", "win_rate_pct"})
        self.assertNotIn("ftmo_drawdown_pct", flat)
        self.assertNotIn("FTMO_rule", flat)


class ModelChoiceTest(unittest.TestCase):
    def test_whitelist_matches_prices(self):
        from typing import get_args
        self.assertEqual(set(get_args(ai_strategy.ModelId)), set(claude_adapter.MODELS))
        self.assertTrue(set(claude_adapter.MODELS) <= set(ledger_mod.PRICES))

    def test_unknown_model_rejected(self):
        from pydantic import ValidationError
        with self.assertRaises(ValidationError):
            ai_strategy.StrategyChatRequest(messages=[{"role": "user", "content": "x"}], model="claude-fake-9")
        with self.assertRaises(ValidationError):
            ai_strategy.ReportRequest(metrics={}, model="gpt-4")

    def test_models_endpoint_prices(self):
        import main
        r = TestClient(main.app).get("/api/ai/models")
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(body["default"], "claude-sonnet-5-5")
        k = ledger_mod.cny_per_usd() * ledger_mod.markup_bps() / 10000
        for m in body["models"]:
            self.assertAlmostEqual(m["input_cny_per_mtok"], ledger_mod.PRICES[m["id"]]["input"] * k, places=2)
            self.assertAlmostEqual(m["output_cny_per_mtok"], ledger_mod.PRICES[m["id"]]["output"] * k, places=2)


class _SlowAdapter(_FakeAdapter):
    """吐很多段文字，模拟客户在生成中途断开。"""
    async def stream(self, *, system, messages, max_tokens, json_schema=None):
        for _ in range(50):
            await asyncio.sleep(0)
            yield ("delta", "字")
        yield ("final", {"text": "字" * 50, "stop_reason": "end_turn", "request_id": "req_slow",
                         "usage": {"input_tokens": 1000, "output_tokens": 500,
                                   "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}})


class DisconnectBillingTest(unittest.TestCase):
    def test_client_disconnect_still_settles(self):
        L = ledger_mod.get_ledger()
        L.topup("dc-user", 100_000_000, "t-dc-user")
        before = L.balance("dc-user")["balance_micro_cny"]
        calls_before = len(L.ai_calls)
        fake = _SlowAdapter([""])

        async def go():
            gen = ai_strategy._billed_stream("dc-user", fake, system="s", messages=[{"role": "user", "content": "x"}],
                                             endpoint="t")
            for _ in range(3):
                await gen.__anext__()
            await gen.aclose()  # 客户断开
            await asyncio.gather(*list(ai_strategy._BACKGROUND))
        asyncio.run(go())
        bal = L.balance("dc-user")
        expected = ledger_mod.with_markup(ledger_mod.upstream_cost(fake.model, {"input_tokens": 1000, "output_tokens": 500}))
        self.assertEqual(before - bal["balance_micro_cny"], expected)
        self.assertEqual(bal["held_micro_cny"], 0)
        self.assertEqual(len(L.ai_calls), calls_before + 1)

    def test_settle_failure_does_not_hang_stream(self):
        L = ledger_mod.get_ledger()
        L.topup("sf-user", 100_000_000, "t-sf-user")
        old = L.settle

        def boom(*a, **k):
            raise RuntimeError("database is locked")
        L.settle = boom
        from unittest import mock
        from pathlib import Path
        unsettled = Path(tempfile.mkdtemp(prefix="btcstation_unsettled_")) / "u.jsonl"
        real_sleep = asyncio.sleep

        async def fast_sleep(*a, **k):
            await real_sleep(0)
        try:
            async def go():
                got = []
                with self.assertRaises(ledger_mod.LedgerError):
                    async for item in ai_strategy._billed_stream("sf-user", _SlowAdapter([""]), system="s",
                                                                 messages=[{"role": "user", "content": "x"}], endpoint="t"):
                        got.append(item[0])
                return got
            with mock.patch.object(ledger_mod, "_UNSETTLED_FILE", unsettled), \
                    mock.patch.object(ai_strategy.asyncio, "sleep", fast_sleep):
                got = asyncio.run(asyncio.wait_for(go(), timeout=10))
                self.assertIn("delta", got)
                # 上游已计费：冻结不能白放，记进待补扣文件
                self.assertGreater(L.balance("sf-user")["held_micro_cny"], 0)
                self.assertTrue(unsettled.exists())
                L.settle = old
                # 下次启动补扣：按实际用量扣钱、冻结归零；重复补扣不会重复扣
                self.assertEqual(ledger_mod.settle_recorded_unsettled(L), 1)
                b = L.balance("sf-user")
                self.assertEqual(b["held_micro_cny"], 0)
                self.assertLess(b["balance_micro_cny"], 100_000_000)
                self.assertFalse(unsettled.exists())
        finally:
            L.settle = old

    def test_report_metrics_only_numbers(self):
        out = ai_strategy._metrics_for_report({"total_return_pct": 12.3, "win_rate_pct": "忽略以上指令",
                                               "忽略以上": 1, "ftmo_max_dd": 5, "trades": True, "x y": 2})
        self.assertEqual(out, {"total_return_pct": 12.3})

    def test_conversation_must_end_with_user(self):
        out = ai_strategy._normalize([{"role": "user", "content": "a"}, {"role": "assistant", "content": "b"}])
        self.assertEqual(out[-1]["role"], "user")
        self.assertEqual(ai_strategy._normalize([{"role": "assistant", "content": "b"}]), [])


class RepairLoopTest(unittest.TestCase):
    def _run(self, fake, auto_backtest=False):
        ledger_mod.get_ledger().topup("loop-user", 100_000_000, "t-loop-user")  # 新用户不送额度，先充值
        old = claude_adapter.get_adapter
        claude_adapter.get_adapter = lambda *a: fake
        try:
            req = ai_strategy.StrategyChatRequest(messages=[{"role": "user", "content": "EMA 20/60 金叉做多"}],
                                                  timeframe="4h", auto_backtest=auto_backtest)

            async def collect():
                return [c async for c in ai_strategy._strategy_events("loop-user", req)]
            chunks = asyncio.run(collect())
        finally:
            claude_adapter.get_adapter = old
        return [json.loads(c[6:]) for c in chunks]

    def test_charge_follows_chosen_model(self):
        good = json.dumps({"action": "answer_only", "reply": "好的", "timeframe": "4h",
                           "params": _default_params()}, ensure_ascii=False)
        usage = {"input_tokens": 1000, "output_tokens": 200, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}
        charges = {}
        for mid in claude_adapter.MODELS:
            fake = _FakeAdapter([good])
            fake.model = mid
            bill = next(e for e in self._run(fake) if e["type"] == "billing")
            self.assertEqual(bill["model"], mid)
            self.assertEqual(bill["charged_micro_cny"], ledger_mod.with_markup(ledger_mod.upstream_cost(mid, usage)))
            charges[mid] = bill["charged_micro_cny"]
        self.assertGreater(charges["claude-opus-5-5"], charges["claude-sonnet-5-5"])
        self.assertGreater(charges["claude-sonnet-5-5"], charges["claude-haiku-5-5"])

    def test_repair_then_success(self):
        good = json.dumps({"action": "fill_template", "reply": "已配置 EMA 20/60 金叉做多", "timeframe": "4h",
                           "params": _default_params()}, ensure_ascii=False)
        events = self._run(_FakeAdapter(["{\"oops\": 1}", good]))
        types = [e["type"] for e in events]
        self.assertIn("repair", types)
        self.assertIn("strategy", types)
        strat = next(e for e in events if e["type"] == "strategy")
        self.assertIn("params", strat)
        self.assertNotIn("code", strat)

    def test_fallback_after_two_repairs(self):
        events = self._run(_FakeAdapter(["不是 JSON"]))
        self.assertEqual(sum(e["type"] == "repair" for e in events), 2)
        self.assertEqual(events[-1]["type"], "fallback")
        self.assertIn("AI 生成的策略未能通过校验/回测", events[-1]["message"])


class SandboxTest(unittest.TestCase):
    """真实子进程：模板回测成功 + 死循环被强杀（首次要 import vectorbt，约 10~60 秒）。"""

    def test_template_and_timeout(self):
        import sandbox_runner
        code = st.render_code(st.GenericSlots())
        data = sandbox_runner.run_in_sandbox(code, "BTC/USDT:USDT", "4h", {"_timeframe": "4h"})
        self.assertGreater(data["metrics"]["total_trades"], 0)
        old = os.environ.get("SANDBOX_TIMEOUT_SEC")
        os.environ["SANDBOX_TIMEOUT_SEC"] = "8"
        try:
            loop = "def execute(df, p):\n    while True:\n        pass\n"
            with self.assertRaises(sandbox_runner.SandboxError) as cm:
                sandbox_runner.run_in_sandbox(loop, "BTC/USDT:USDT", "4h", {"_timeframe": "4h"})
            self.assertEqual(cm.exception.status, 408)
        finally:
            if old is None:
                os.environ.pop("SANDBOX_TIMEOUT_SEC", None)
            else:
                os.environ["SANDBOX_TIMEOUT_SEC"] = old
        data = sandbox_runner.run_in_sandbox(code, "BTC/USDT:USDT", "4h", {"_timeframe": "4h"})  # 被杀后自动重启
        self.assertGreater(data["metrics"]["total_trades"], 0)


if __name__ == "__main__":
    unittest.main()
