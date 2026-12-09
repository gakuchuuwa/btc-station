"""
个人 AI 策略存储、下载、账户隔离与 current_params 上下文单元测试：
  venv\\Scripts\\python.exe -m unittest tests/test_my_strategies.py -v
"""
import asyncio
import json
import os

os.environ.setdefault("CNY_PER_USD", "7.3")  # 测试用固定汇率，不去联网取
import sys
import tempfile
import unittest
import uuid

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.chdir(ROOT)

_TMP_ROOT = tempfile.mkdtemp(prefix="btcstation_my_strat_")
os.environ.setdefault("AUTH_DB_PATH", os.path.join(_TMP_ROOT, "auth.sqlite3"))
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


def _valid_params(**overrides):
    p = st.GenericSlots().model_dump()
    p.update(overrides)
    return p


class MyStrategiesApiTest(unittest.TestCase):
    def setUp(self):
        self._old_root = os.environ.get("USER_PROJECTS_ROOT")
        self._tmp_dir = tempfile.mkdtemp(prefix="btcstation_proj_")
        os.environ["USER_PROJECTS_ROOT"] = self._tmp_dir
        self.user_a = str(uuid.uuid4())
        self.user_b = str(uuid.uuid4())

    def tearDown(self):
        main.app.dependency_overrides.clear()
        if self._old_root is None:
            os.environ.pop("USER_PROJECTS_ROOT", None)
        else:
            os.environ["USER_PROJECTS_ROOT"] = self._old_root

    def _as_user(self, uid: str):
        main.app.dependency_overrides[api_v31.current_user] = lambda: uid

    def test_full_crud_and_download_flow(self):
        self._as_user(self.user_a)
        payload = {
            "name": "EMA20/60:趋势/测试",
            "timeframe": "4h",
            "params": _valid_params(entry_type="ma_cross", fast_period=20, slow_period=60, risk_percent=2.0),
            "summary": {
                "total_return_pct": 257.32,
                "max_drawdown_pct": 15.94,
                "win_rate_pct": 28.5,
                "total_trades": 123,
            },
        }
        r = client.post("/api/ai/strategies", json=payload)
        self.assertEqual(r.status_code, 200, r.text)
        created = r.json()
        sid = created["id"]
        self.assertEqual(str(uuid.UUID(sid)), sid)
        self.assertEqual(created["name"], payload["name"])
        self.assertNotIn("code", created)

        # 列表不含 code
        r_list = client.get("/api/ai/strategies")
        self.assertEqual(r_list.status_code, 200)
        items = r_list.json()["items"]
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["id"], sid)
        self.assertNotIn("code", items[0])

        # 读取单条含渲染后的 code
        r_get = client.get(f"/api/ai/strategies/{sid}")
        self.assertEqual(r_get.status_code, 200)
        detail = r_get.json()
        self.assertIn("def execute(df, parameters):", detail["code"])
        self.assertEqual(detail["params"]["fast_period"], 20)

        # 改名与覆盖更新
        r_put = client.put(f"/api/ai/strategies/{sid}", json={"name": "新策略名称"})
        self.assertEqual(r_put.status_code, 200)
        self.assertEqual(r_put.json()["name"], "新策略名称")

        # 下载 json
        r_json = client.get(f"/api/ai/strategies/{sid}/download", params={"format": "json"})
        self.assertEqual(r_json.status_code, 200)
        self.assertIn("attachment;", r_json.headers.get("content-disposition", ""))
        dl_data = json.loads(r_json.content.decode("utf-8"))
        self.assertEqual(dl_data["name"], "新策略名称")
        self.assertEqual(dl_data["params"]["slow_period"], 60)

        # 下载 py
        r_py = client.get(f"/api/ai/strategies/{sid}/download", params={"format": "py"})
        self.assertEqual(r_py.status_code, 200)
        self.assertIn("def execute(df, parameters):", r_py.content.decode("utf-8"))

        # 删除
        r_del = client.delete(f"/api/ai/strategies/{sid}")
        self.assertEqual(r_del.status_code, 200)
        self.assertEqual(client.get(f"/api/ai/strategies/{sid}").status_code, 404)

    def test_cross_account_isolation(self):
        self._as_user(self.user_a)
        r = client.post("/api/ai/strategies", json={
            "name": "用户A的策略",
            "timeframe": "4h",
            "params": _valid_params(),
        })
        self.assertEqual(r.status_code, 200)
        sid = r.json()["id"]

        # 切换到用户 B，全部访问均必须返回 404
        self._as_user(self.user_b)
        self.assertEqual(client.get("/api/ai/strategies").json()["items"], [])
        self.assertEqual(client.get(f"/api/ai/strategies/{sid}").status_code, 404)
        self.assertEqual(client.put(f"/api/ai/strategies/{sid}", json={"name": "篡改"}).status_code, 404)
        self.assertEqual(client.delete(f"/api/ai/strategies/{sid}").status_code, 404)
        self.assertEqual(client.get(f"/api/ai/strategies/{sid}/download", params={"format": "json"}).status_code, 404)
        self.assertEqual(client.get(f"/api/ai/strategies/{sid}/download", params={"format": "py"}).status_code, 404)

    def test_invalid_ids_and_params_and_limit(self):
        self._as_user(self.user_a)
        # 路径穿越与非 UUID 字符串均返回 404
        for bad_id in ("..%2Fx", "not-a-uuid", str(uuid.uuid4()).upper(), "12345"):
            self.assertEqual(client.get(f"/api/ai/strategies/{bad_id}").status_code, 404, bad_id)
            self.assertEqual(client.delete(f"/api/ai/strategies/{bad_id}").status_code, 404, bad_id)

        # 参数越界与多余字段返回 400 或 422
        r_oor = client.post("/api/ai/strategies", json={
            "name": "越界测试",
            "timeframe": "4h",
            "params": _valid_params(risk_percent=99.0),
        })
        self.assertIn(r_oor.status_code, (400, 422))

        r_extra = client.post("/api/ai/strategies", json={
            "name": "多余字段测试",
            "timeframe": "4h",
            "params": {**_valid_params(), "unknown_slot": 1},
        })
        self.assertIn(r_extra.status_code, (400, 422))

        # 超过 100 个策略返回 400
        for i in range(100):
            rr = client.post("/api/ai/strategies", json={
                "name": f"策略{i}",
                "timeframe": "4h",
                "params": _valid_params(),
            })
            self.assertEqual(rr.status_code, 200)
        r_101 = client.post("/api/ai/strategies", json={
            "name": "第101个策略",
            "timeframe": "4h",
            "params": _valid_params(),
        })
        self.assertEqual(r_101.status_code, 400)


class _CapturingAdapter:
    model = "claude-sonnet-5-5"

    def __init__(self):
        self.captured_messages = None
        self.captured_system = None

    async def count_input_tokens(self, system, messages):
        return 1000

    async def stream(self, *, system, messages, max_tokens, json_schema=None):
        self.captured_system = system
        self.captured_messages = messages
        reply_obj = {
            "action": "fill_template",
            "reply": "已将初始止损放宽至 3 倍 ATR，其余参数保持不变。",
            "timeframe": "4h",
            "params": _valid_params(entry_type="ma_cross", fast_period=20, slow_period=60, atr_sl_mult=3.0),
        }
        text = json.dumps(reply_obj, ensure_ascii=False)
        yield ("delta", text)
        yield ("final", {"text": text, "stop_reason": "end_turn", "request_id": "req_cap",
                         "usage": {"input_tokens": 1000, "output_tokens": 200,
                                   "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}})


class CurrentParamsContextTest(unittest.TestCase):
    def test_current_params_passed_to_ai(self):
        fake = _CapturingAdapter()
        ledger_mod.get_ledger().topup("cap-user", 100_000_000, "t-cap-user")  # 新用户不送额度，先充值
        old = claude_adapter.get_adapter
        claude_adapter.get_adapter = lambda *a: fake
        try:
            cur = st.GenericSlots(**_valid_params(
                entry_type="ma_cross",
                direction="long_only",
                fast_period=20,
                slow_period=60,
                atr_sl_mult=2.0,
                risk_percent=2.0,
            ))
            req = ai_strategy.StrategyChatRequest(
                messages=[{"role": "user", "content": "止损放宽到 3 倍 ATR"}],
                timeframe="4h",
                auto_backtest=False,
                current_params=cur,
                current_timeframe="4h",
            )

            async def collect():
                return [c async for c in ai_strategy._strategy_events("cap-user", req)]

            events = [json.loads(c[6:]) for c in asyncio.run(collect())]
        finally:
            claude_adapter.get_adapter = old

        self.assertIsNotNone(fake.captured_messages)
        last_user_content = fake.captured_messages[-1]["content"]
        self.assertIn("当前策略参数", last_user_content)
        self.assertIn('"fast_period": 20', last_user_content)
        self.assertIn('"slow_period": 60', last_user_content)
        self.assertIn('"atr_sl_mult": 2.0', last_user_content)
        self.assertIn('"direction": "long_only"', last_user_content)
        strat = next(e for e in events if e["type"] == "strategy")
        self.assertEqual(strat["params"]["atr_sl_mult"], 3.0)


if __name__ == "__main__":
    unittest.main()
