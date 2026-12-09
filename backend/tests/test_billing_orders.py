"""
充值订单系统单元测试（用临时数据库与临时环境变量，不连真实支付）：
  venv\\Scripts\\python.exe -m unittest tests/test_billing_orders.py -v
"""
import os

os.environ.setdefault("CNY_PER_USD", "7.3")  # 测试用固定汇率，不去联网取
import sqlite3
import sys
import tempfile
import time
import unittest
import uuid
from datetime import datetime, timedelta
from decimal import Decimal

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.chdir(ROOT)

_TMP_DIR = tempfile.mkdtemp(prefix="btcstation_billing_orders_")
os.environ.setdefault("AUTH_DB_PATH", os.path.join(_TMP_DIR, "auth.sqlite3"))
os.environ["SANDBOX_PREWARM"] = "0"

from fastapi.testclient import TestClient  # noqa: E402

import api_v31  # noqa: E402
import auth_security  # noqa: E402
import auth_store  # noqa: E402
import billing_orders as bo  # noqa: E402
import ledger as ledger_mod  # noqa: E402
import ledger_admin  # noqa: E402
import main  # noqa: E402

client = TestClient(main.app)


def _txid(n: int = 1) -> str:
    """生成合法的 64 位十六进制交易哈希。"""
    return f"{n:064x}"


class BillingOrdersTest(unittest.TestCase):
    def setUp(self):
        self._saved_env = {
            k: os.environ.get(k)
            for k in (
                "LEDGER_BACKEND",
                "LEDGER_DB_PATH",
                "MIN_TOPUP_CNY",
                "PAY_USDT_TRC20_ADDRESS",
                "PAY_WECHAT_QR",
                "PAY_ALIPAY_QR",
                "CNY_PER_USD",
            )
        }
        self.db_path = os.path.join(tempfile.mkdtemp(prefix="btcstation_ord_db_"), "ledger.sqlite3")
        os.environ["LEDGER_BACKEND"] = "sqlite"
        os.environ["LEDGER_DB_PATH"] = self.db_path
        os.environ["MIN_TOPUP_CNY"] = "10"
        os.environ["PAY_USDT_TRC20_ADDRESS"] = "TTestAddressForUnitTest1234567890"
        os.environ["PAY_WECHAT_QR"] = ""
        os.environ["PAY_ALIPAY_QR"] = ""
        os.environ["CNY_PER_USD"] = "7.3"
        ledger_mod.reset_ledger()

        store = auth_store.get_store()
        pw = auth_security.hash_password("OrderPass2026!")
        self.user_a = store.create_user(f"ord_a_{uuid.uuid4().hex[:6]}@quant-lab.org", pw, verified=True)
        self.user_b = store.create_user(f"ord_b_{uuid.uuid4().hex[:6]}@quant-lab.org", pw, verified=True)

    def tearDown(self):
        main.app.dependency_overrides.clear()
        ledger_mod.reset_ledger()
        for k, v in self._saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def _as_user(self, uid: str):
        main.app.dependency_overrides[api_v31.current_user] = lambda: uid

    def test_validation_limits_and_address_tamper_rejected(self):
        self._as_user(self.user_a["id"])

        # 低于最低充值额（测试里设为 10 元）返回 400
        r_low = client.post("/api/billing/orders", json={"amount_cny": 9.99, "method": "usdt_trc20"})
        self.assertEqual(r_low.status_code, 400)

        # 未配置的付款方式返回 400
        r_unconf = client.post("/api/billing/orders", json={"amount_cny": 70, "method": "btc"})  # BTC 付款已取消
        self.assertEqual(r_unconf.status_code, 400)

        # 前端夹带收款地址企图篡改返回 422
        r_tamper = client.post(
            "/api/billing/orders",
            json={"amount_cny": 10, "method": "usdt_trc20", "pay_address": "THackerAddr"},
        )
        self.assertEqual(r_tamper.status_code, 422)

        # 连续创建 3 个未完成订单成功，第 4 个返回 400
        for _ in range(3):
            ok = client.post("/api/billing/orders", json={"amount_cny": 10, "method": "usdt_trc20"})
            self.assertEqual(ok.status_code, 200, ok.text)
            self.assertEqual(ok.json()["pay_address"], "TTestAddressForUnitTest1234567890")
        r_4th = client.post("/api/billing/orders", json={"amount_cny": 10, "method": "usdt_trc20"})
        self.assertEqual(r_4th.status_code, 400)

    def test_cross_account_order_isolation_and_duplicate_txid(self):
        self._as_user(self.user_a["id"])
        o1 = client.post("/api/billing/orders", json={"amount_cny": 10, "method": "usdt_trc20"}).json()
        o2 = client.post("/api/billing/orders", json={"amount_cny": 20, "method": "usdt_trc20"}).json()

        # 用户 B 看不到用户 A 的订单，查询/标记付款均返回 404
        self._as_user(self.user_b["id"])
        self.assertEqual(client.get("/api/billing/orders").json()["items"], [])
        self.assertEqual(client.get(f"/api/billing/orders/{o1['order_id']}").status_code, 404)
        self.assertEqual(
            client.post(f"/api/billing/orders/{o1['order_id']}/paid", json={"txid": _txid(99)}).status_code,
            404,
        )

        # 切回用户 A：同一 txid 不能用于两个订单（忽略大小写）
        self._as_user(self.user_a["id"])
        r_p1 = client.post(f"/api/billing/orders/{o1['order_id']}/paid", json={"txid": _txid(1)})
        self.assertEqual(r_p1.status_code, 200)
        self.assertEqual(r_p1.json()["status"], bo.STATUS_PENDING_CONFIRM)

        r_p2 = client.post(f"/api/billing/orders/{o2['order_id']}/paid", json={"txid": _txid(1).upper()})
        self.assertEqual(r_p2.status_code, 400)

        # 格式不对的 txid 拒绝
        o3 = client.post("/api/billing/orders", json={"amount_cny": 11, "method": "usdt_trc20"}).json()
        self.assertEqual(
            client.post(f"/api/billing/orders/{o3['order_id']}/paid", json={"txid": "too_short"}).status_code,
            400,
        )

    def test_confirm_idempotent_reject_blocks_confirm_and_expired_blocks_paid(self):
        self._as_user(self.user_a["id"])
        o1 = client.post("/api/billing/orders", json={"amount_cny": 10, "method": "usdt_trc20"}).json()
        o2 = client.post("/api/billing/orders", json={"amount_cny": 15, "method": "usdt_trc20"}).json()
        o3 = client.post("/api/billing/orders", json={"amount_cny": 20, "method": "usdt_trc20"}).json()

        # 订单 1：标记已付款 → 重复 confirm 两次，只入账一次（¥10）
        self.assertEqual(
            client.post(f"/api/billing/orders/{o1['order_id']}/paid", json={"txid": _txid(11)}).status_code,
            200,
        )
        self.assertEqual(ledger_admin.main(["ledger_admin.py", "orders"]), 0)
        self.assertEqual(ledger_admin.main(["ledger_admin.py", "confirm", o1["order_id"]]), 0)
        self.assertEqual(ledger_admin.main(["ledger_admin.py", "confirm", o1["order_id"]]), 0)
        self.assertEqual(ledger_mod.get_ledger().balance(self.user_a["id"])["balance_micro_cny"], 10_000_000)

        # 订单 2：标记已付款 → reject 后不能再 confirm
        self.assertEqual(
            client.post(f"/api/billing/orders/{o2['order_id']}/paid", json={"txid": _txid(22)}).status_code,
            200,
        )
        self.assertEqual(ledger_admin.main(["ledger_admin.py", "reject", o2["order_id"], "未查到账"]), 0)
        self.assertEqual(ledger_admin.main(["ledger_admin.py", "confirm", o2["order_id"]]), 1)
        self.assertEqual(ledger_mod.get_ledger().balance(self.user_a["id"])["balance_micro_cny"], 10_000_000)

        # 订单 3：人为设为过期后，不能再标记已付款（只读接口也显示 expired，不写库）
        conn = sqlite3.connect(self.db_path)
        conn.execute("UPDATE topup_orders SET expires_ts = ? WHERE order_id = ?", (time.time() - 60, o3["order_id"]))
        conn.commit()
        conn.close()
        detail = client.get(f"/api/billing/orders/{o3['order_id']}")
        self.assertEqual(detail.status_code, 200)
        self.assertEqual(detail.json()["status"], bo.STATUS_EXPIRED)
        row = sqlite3.connect(self.db_path).execute(
            "SELECT status FROM topup_orders WHERE order_id = ?", (o3["order_id"],)
        ).fetchone()
        self.assertEqual(row[0], bo.STATUS_PENDING_PAYMENT)  # 只读未落库
        r_exp = client.post(f"/api/billing/orders/{o3['order_id']}/paid", json={"txid": _txid(33)})
        self.assertEqual(r_exp.status_code, 400)
        self.assertIn("过期", r_exp.text)

    def test_pay_amount_conversion_and_random_tails(self):
        os.environ["PAY_WECHAT_QR"] = "wechat_test.png"
        qr_dir = tempfile.mkdtemp(prefix="btcstation_qr_")
        open(os.path.join(qr_dir, "wechat_test.png"), "wb").write(b"\x89PNG")
        old_dir, bo._AUTH_DATA_DIR = bo._AUTH_DATA_DIR, __import__("pathlib").Path(qr_dir)
        self.addCleanup(setattr, bo, "_AUTH_DATA_DIR", old_dir)
        self._as_user(self.user_a["id"])

        # 73 元 ÷ 7.3 = 10 USDT → 10.0001 ~ 10.0099（4 位小数）
        o_usdt = client.post("/api/billing/orders", json={"amount_cny": 73, "method": "usdt_trc20"}).json()
        v_usdt = Decimal(o_usdt["pay_amount"])
        self.assertEqual(o_usdt["pay_currency"], "USDT")
        self.assertEqual(len(o_usdt["pay_amount"].split(".")[1]), 4)
        self.assertTrue(Decimal("10.0001") <= v_usdt <= Decimal("10.0099"), o_usdt["pay_amount"])

        # 微信直接付人民币：73.00 → 73.01 ~ 73.09（2 位小数）
        o_wx = client.post("/api/billing/orders", json={"amount_cny": 73, "method": "wechat"}).json()
        v_wx = Decimal(o_wx["pay_amount"])
        self.assertEqual(o_wx["pay_currency"], "CNY")
        self.assertEqual(len(o_wx["pay_amount"].split(".")[1]), 2)
        self.assertTrue(Decimal("73.01") <= v_wx <= Decimal("73.09"), o_wx["pay_amount"])


class BillingHardeningTest(unittest.TestCase):
    def test_qr_method_hidden_when_file_missing(self):
        old = os.environ.get("PAY_WECHAT_QR")
        try:
            os.environ["PAY_WECHAT_QR"] = "不存在的收款码.png"
            self.assertNotIn("wechat", [m["id"] for m in bo.get_configured_methods()])
            os.environ["PAY_WECHAT_QR"] = "..\\x.png"
            self.assertIsNone(bo.get_qr_file_path("wechat"))
        finally:
            os.environ.pop("PAY_WECHAT_QR", None) if old is None else os.environ.__setitem__("PAY_WECHAT_QR", old)

    def test_legacy_db_with_duplicate_txid_boots(self):
        path = os.path.join(tempfile.mkdtemp(prefix="btcstation_legacy_"), "l.sqlite3")
        bo.OrderStore(path)
        conn = sqlite3.connect(path)
        conn.execute("DROP INDEX IF EXISTS idx_topup_orders_txid_lower")
        for oid in ("ORD-20261201-AAAAAAAA", "ORD-20261201-BBBBBBBB"):
            conn.execute("INSERT INTO topup_orders(order_id,user_id,method,amount_cny_micro,pay_amount,pay_currency,"
                         "status,txid,created_at,expires_at,expires_ts) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                         (oid, "u", "usdt_trc20", 1, "1", "USDT", "rejected", "ab" * 32, "2026-12-01", "x", 0))
        conn.commit(); conn.close()
        bo.OrderStore(path)  # 旧库有重复 txid 也不能起不来

    def test_order_store_is_singleton(self):
        self.assertIs(bo.get_order_store(), bo.get_order_store())


class BillingOrdersExtraTest(BillingOrdersTest):
    def test_cancel_own_pending_and_cross_account_404(self):
        self._as_user(self.user_a["id"])
        o = client.post("/api/billing/orders", json={"amount_cny": 10, "method": "usdt_trc20"}).json()
        self._as_user(self.user_b["id"])
        self.assertEqual(client.post(f"/api/billing/orders/{o['order_id']}/cancel").status_code, 404)
        self._as_user(self.user_a["id"])
        r = client.post(f"/api/billing/orders/{o['order_id']}/cancel")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["status"], bo.STATUS_CANCELLED)
        # 取消后名额释放，可再下单
        self.assertEqual(client.post("/api/billing/orders", json={"amount_cny": 10, "method": "usdt_trc20"}).status_code, 200)

    def test_open_slot_only_counts_pending_payment(self):
        self._as_user(self.user_a["id"])
        ids = []
        for i in range(3):
            o = client.post("/api/billing/orders", json={"amount_cny": 10 + i, "method": "usdt_trc20"}).json()
            ids.append(o["order_id"])
            self.assertEqual(
                client.post(f"/api/billing/orders/{o['order_id']}/paid", json={"txid": _txid(100 + i)}).status_code,
                200,
            )
        # 3 笔都在待确认，不占「待付款」名额，仍可再建 3 笔
        for _ in range(3):
            self.assertEqual(
                client.post("/api/billing/orders", json={"amount_cny": 12, "method": "usdt_trc20"}).status_code,
                200,
            )
        self.assertEqual(
            client.post("/api/billing/orders", json={"amount_cny": 12, "method": "usdt_trc20"}).status_code,
            400,
        )

    def test_daily_order_limit_429(self):
        self._as_user(self.user_a["id"])
        for i in range(bo.MAX_ORDERS_PER_DAY):
            r = client.post("/api/billing/orders", json={"amount_cny": 10, "method": "usdt_trc20"})
            self.assertEqual(r.status_code, 200, r.text)
            # 立刻取消，腾出待付款名额，只测每日上限
            client.post(f"/api/billing/orders/{r.json()['order_id']}/cancel")
        r = client.post("/api/billing/orders", json={"amount_cny": 10, "method": "usdt_trc20"})
        self.assertEqual(r.status_code, 429)
        self.assertIn("上限", r.text)

    def test_confirm_overdue_flag_without_auto_reject(self):
        self._as_user(self.user_a["id"])
        o = client.post("/api/billing/orders", json={"amount_cny": 10, "method": "usdt_trc20"}).json()
        self.assertEqual(
            client.post(f"/api/billing/orders/{o['order_id']}/paid", json={"txid": _txid(55)}).status_code,
            200,
        )
        old = datetime.now(bo._JST) - timedelta(hours=73)
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "UPDATE topup_orders SET paid_at = ? WHERE order_id = ?",
            (old.isoformat(), o["order_id"]),
        )
        conn.commit()
        conn.close()
        pending = bo.get_order_store().list_pending_confirm()
        hit = next(x for x in pending if x["order_id"] == o["order_id"])
        self.assertTrue(hit["confirm_overdue"])
        self.assertEqual(hit["status"], bo.STATUS_PENDING_CONFIRM)

    def test_qr_same_amount_requires_force(self):
        qr_dir = tempfile.mkdtemp(prefix="btcstation_qr_")
        open(os.path.join(qr_dir, "wechat_test.png"), "wb").write(b"\x89PNG")
        os.environ["PAY_WECHAT_QR"] = "wechat_test.png"
        old_dir, bo._AUTH_DATA_DIR = bo._AUTH_DATA_DIR, __import__("pathlib").Path(qr_dir)
        self.addCleanup(setattr, bo, "_AUTH_DATA_DIR", old_dir)
        self._as_user(self.user_a["id"])
        o1 = client.post("/api/billing/orders", json={"amount_cny": 70, "method": "wechat"}).json()
        o2 = client.post("/api/billing/orders", json={"amount_cny": 70, "method": "wechat"}).json()
        self.assertEqual(client.post(f"/api/billing/orders/{o1['order_id']}/paid", json={"note": "a"}).status_code, 200)
        self.assertEqual(client.post(f"/api/billing/orders/{o2['order_id']}/paid", json={"note": "b"}).status_code, 200)
        self.assertEqual(ledger_admin.main(["ledger_admin.py", "confirm", o1["order_id"]]), 1)
        self.assertEqual(ledger_admin.main(["ledger_admin.py", "confirm", o1["order_id"], "--force"]), 0)
        self.assertEqual(ledger_admin.main(["ledger_admin.py", "confirm", o2["order_id"]]), 1)
        self.assertEqual(ledger_admin.main(["ledger_admin.py", "confirm", o2["order_id"], "--force"]), 0)
        self.assertEqual(ledger_mod.get_ledger().balance(self.user_a["id"])["balance_micro_cny"], 140_000_000)
        # 金额不同但同用户还有别的待确认单：也要 --force（客户可能把 70.01 付成了另一单）
        o3 = client.post("/api/billing/orders", json={"amount_cny": 80, "method": "wechat"}).json()
        o4 = client.post("/api/billing/orders", json={"amount_cny": 90, "method": "wechat"}).json()
        client.post(f"/api/billing/orders/{o3['order_id']}/paid", json={"note": "c"})
        client.post(f"/api/billing/orders/{o4['order_id']}/paid", json={"note": "d"})
        self.assertEqual(ledger_admin.main(["ledger_admin.py", "confirm", o3["order_id"]]), 1)

    def test_txid_unique_index_exists(self):
        store = bo.get_order_store()
        conn = store._connect()
        try:
            rows = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND name='idx_topup_orders_txid_lower'"
            ).fetchall()
            self.assertEqual(len(rows), 1)
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
