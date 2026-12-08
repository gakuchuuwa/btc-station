"""
AI 第一期单元测试（只用 unittest，不需要 pytest，不需要真实的 Claude Key）：
  python -m unittest backend/tests/test_ai_phase1.py -v
"""
import asyncio
import json
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.chdir(ROOT)
# 账号库用临时文件，测试不碰 backend/auth_data 里的真实账号
import tempfile  # noqa: E402
os.environ.setdefault("AUTH_DB_PATH", os.path.join(tempfile.gettempdir(), "btcstation_test_auth.sqlite3"))
os.environ["LEDGER_BACKEND"] = "memory"
os.environ.setdefault("AI_FREE_CREDIT_MICRO_USD", "1000000")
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
    return st.Pattern4HSlots().model_dump()


class TemplateSchemaTest(unittest.TestCase):
    def test_unknown_key_rejected(self):
        bad = {"action": "fill_template", "reply": "好", "timeframe": "4h", "params": {**_default_params(), "evil": 1}}
        with self.assertRaises(st.TemplateViolation):
            st.parse_ai_output(json.dumps(bad))

    def test_out_of_range_rejected(self):
        p = _default_params()
        p["base_risk_percent"] = 999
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
        p["add_mode_p2"] = "转P1(空P4)才加"
        p["base_risk_percent"] = 3.5
        slots = st.Pattern4HSlots(**p)
        code = st.render_code(slots)
        import dynamic_runner
        dynamic_runner._validate_safe_ast(code)
        defaults = dynamic_runner._extract_param_defaults(code)
        self.assertEqual(defaults.get("add_mode_p2"), p["add_mode_p2"])
        self.assertEqual(defaults.get("base_risk_percent"), p["base_risk_percent"])

    def test_json_schema_strict(self):
        sch = json.dumps(st.api_json_schema())
        for kw in ('"minimum"', '"maximum"', '"maxLength"', '"default"'):
            self.assertNotIn(kw, sch)


class ApiGuardTest(unittest.TestCase):
    def test_timeframe_rejected(self):
        main.app.dependency_overrides[api_v31.current_user] = lambda: "u1"
        try:
            r = client.post("/api/backtest/dynamic", json={"code": "x", "timeframe": "5m"})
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
        self.assertEqual(L.balance("a")["balance_micro_usd"], 100_000 + int(os.environ["AI_FREE_CREDIT_MICRO_USD"]))
        h = L.hold("a", 50_000, "h1")
        b = L.settle(h, 20_000, {"endpoint": "t"})
        self.assertEqual(b["balance_micro_usd"], 80_000 + int(os.environ["AI_FREE_CREDIT_MICRO_USD"]))
        h2 = L.hold("a", 10_000, "h2")
        L.release(h2)
        self.assertEqual(L.balance("a")["held_micro_usd"], 0)

    def test_insufficient(self):
        L = ledger_mod.MemoryLedger()
        with self.assertRaises(ledger_mod.LedgerError):
            L.hold("b", 10**12, "h")

    def test_cost(self):
        c = ledger_mod.upstream_cost("claude-sonnet-5-5", {"input_tokens": 1000, "output_tokens": 1000,
                                                             "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0})
        self.assertEqual(c, 12_000)  # 1000×2 + 1000×10 微美元
        self.assertEqual(ledger_mod.with_markup(c), 18_000)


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


class RepairLoopTest(unittest.TestCase):
    def _run(self, fake, auto_backtest=False):
        old = claude_adapter.get_adapter
        claude_adapter.get_adapter = lambda: fake
        try:
            req = ai_strategy.StrategyChatRequest(messages=[{"role": "user", "content": "更激进一点"}],
                                                  timeframe="4h", auto_backtest=auto_backtest)

            async def collect():
                return [c async for c in ai_strategy._strategy_events("loop-user", req)]
            chunks = asyncio.run(collect())
        finally:
            claude_adapter.get_adapter = old
        return [json.loads(c[6:]) for c in chunks]

    def test_repair_then_success(self):
        good = json.dumps({"action": "fill_template", "reply": "提高了风险比例", "timeframe": "4h",
                           "params": _default_params()}, ensure_ascii=False)
        events = self._run(_FakeAdapter(["{\"oops\": 1}", good]))
        types = [e["type"] for e in events]
        self.assertIn("repair", types)
        self.assertIn("strategy", types)
        strat = next(e for e in events if e["type"] == "strategy")
        self.assertIn("def execute", strat["code"])

    def test_fallback_after_two_repairs(self):
        events = self._run(_FakeAdapter(["不是 JSON"]))
        self.assertEqual(sum(e["type"] == "repair" for e in events), 2)
        self.assertEqual(events[-1]["type"], "fallback")
        self.assertIn("AI 生成的策略未能通过校验/回测", events[-1]["message"])


class SandboxTest(unittest.TestCase):
    """真实子进程：模板回测成功 + 死循环被强杀（首次要 import vectorbt，约 10~60 秒）。"""

    def test_template_and_timeout(self):
        import sandbox_runner
        code = st.render_code(st.Pattern4HSlots())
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
