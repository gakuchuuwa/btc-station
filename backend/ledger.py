"""
预付按量账本（最小版）：用户先充值，AI 调用前冻结预估额度，结束后按 Claude 返回的真实 usage × 固定加价扣费，多冻的退回。
金额一律用整数 micro-USD（1 美元 = 1,000,000）。平台不垫付：余额不足直接拒绝调用。

后端二选一（LEDGER_BACKEND）：
  supabase —— 调用 migrations/20261208_ai_ledger.sql 里的 Postgres 函数（行锁保证并发安全）
  memory   —— 进程内实现，仅供本地开发 / 测试（重启清零）
未设置时：配置了 SUPABASE_URL + SUPABASE_SERVICE_KEY 用 supabase，否则 memory。
"""
import math
import os
import threading
import uuid
from datetime import datetime, timedelta, timezone

_JST = timezone(timedelta(hours=9))

# 每百万 token 的美元价格（= 每 token 的 micro-USD）。来源：Anthropic 模型总览页（2026-12）。
# cache_write 按 5 分钟缓存 1.25× 输入价估算，cache_read 按文档 Sonnet 5.5 为输入价 5%。
PRICES = {
    "claude-sonnet-5-5": {"input": 2.0, "output": 10.0, "cache_write": 2.5, "cache_read": 0.1},
    "claude-haiku-5-5": {"input": 0.10, "output": 0.50, "cache_write": 0.125, "cache_read": 0.01},
    "claude-opus-5-5": {"input": 4.0, "output": 20.0, "cache_write": 5.0, "cache_read": 0.2},
}


class LedgerError(Exception):
    """可直接展示给用户的中文错误。"""


def markup_bps() -> int:
    return int(os.environ.get("AI_MARKUP_BPS", "15000"))  # 15000 = 上游成本 × 1.5


def daily_cap() -> int:
    return int(os.environ.get("AI_DAILY_SPEND_CAP_MICRO_USD", "5000000"))  # 每人每天最多 5 美元


def _price(model: str) -> dict:
    if model not in PRICES:
        raise LedgerError(f"模型 {model} 没有配置价格，已拒绝调用")
    return PRICES[model]


def upstream_cost(model: str, usage: dict) -> int:
    p = _price(model)
    cost = (usage.get("input_tokens", 0) * p["input"] + usage.get("output_tokens", 0) * p["output"]
            + usage.get("cache_creation_input_tokens", 0) * p["cache_write"]
            + usage.get("cache_read_input_tokens", 0) * p["cache_read"])
    return math.ceil(cost)


def with_markup(cost_micro: int) -> int:
    return math.ceil(cost_micro * markup_bps() / 10000)


def estimate_hold(model: str, input_tokens: int, max_output_tokens: int) -> int:
    p = _price(model)
    return with_markup(math.ceil(input_tokens * p["input"] + max_output_tokens * p["output"]))


class MemoryLedger:
    def __init__(self):
        self._lock = threading.Lock()
        self.wallets = {}   # user -> {"balance": int, "held": int}
        self.holds = {}     # hold_id -> {...}
        self.entries = []   # 只追加
        self._idem = set()
        self.ai_calls = []

    def _wallet(self, user_id):
        w = self.wallets.get(user_id)
        if w is None:
            w = self.wallets[user_id] = {"balance": 0, "held": 0}
            grant = int(os.environ.get("AI_FREE_CREDIT_MICRO_USD", "0"))
            if grant > 0:
                self._entry(user_id, "grant", grant, 0, f"grant:{user_id}")
                w["balance"] += grant
        return w

    def _entry(self, user_id, kind, d_bal, d_held, idem, **meta):
        if idem in self._idem:
            return False
        self._idem.add(idem)
        self.entries.append({"user_id": user_id, "kind": kind, "delta_balance": d_bal, "delta_held": d_held,
                             "idempotency_key": idem, "meta": meta, "created_at": datetime.now(_JST).isoformat()})
        return True

    def balance(self, user_id):
        with self._lock:
            w = self._wallet(user_id)
            return {"balance_micro_usd": w["balance"], "held_micro_usd": w["held"],
                    "available_micro_usd": w["balance"] - w["held"]}

    def _spent_today(self, user_id):
        today = datetime.now(_JST).date().isoformat()
        charged = -sum(e["delta_balance"] for e in self.entries
                       if e["user_id"] == user_id and e["kind"] == "charge" and e["created_at"][:10] == today)
        held = sum(h["amount"] for h in self.holds.values() if h["user_id"] == user_id and h["status"] == "active")
        return charged + held

    def hold(self, user_id, amount, idem):
        with self._lock:
            w = self._wallet(user_id)
            if w["balance"] - w["held"] < amount:
                raise LedgerError("余额不足，请先充值后再使用 AI 功能")
            if self._spent_today(user_id) + amount > daily_cap():
                raise LedgerError("已达到今日 AI 消费上限，请明天再试")
            hid = str(uuid.uuid4())
            self.holds[hid] = {"user_id": user_id, "amount": amount, "status": "active"}
            w["held"] += amount
            self._entry(user_id, "hold", 0, amount, idem, hold_id=hid)
            return hid

    def settle(self, hold_id, charge, call):
        with self._lock:
            h = self.holds[hold_id]
            if h["status"] != "active":
                return self._bal_unlocked(h["user_id"])
            w = self._wallet(h["user_id"])
            charge = min(charge, w["balance"])
            w["held"] -= h["amount"]
            w["balance"] -= charge
            h["status"] = "settled"
            self._entry(h["user_id"], "charge", -charge, -h["amount"], f"settle:{hold_id}", hold_id=hold_id)
            self.ai_calls.append({**call, "hold_id": hold_id, "charged_micro_usd": charge})
            return self._bal_unlocked(h["user_id"])

    def release(self, hold_id, reason=""):
        with self._lock:
            h = self.holds.get(hold_id)
            if not h or h["status"] != "active":
                return
            self._wallet(h["user_id"])["held"] -= h["amount"]
            h["status"] = "released"
            self._entry(h["user_id"], "release", 0, -h["amount"], f"release:{hold_id}", reason=reason[:300])

    def topup(self, user_id, amount, idem, source="stripe"):
        with self._lock:
            w = self._wallet(user_id)
            if self._entry(user_id, "topup", amount, 0, idem, source=source):
                w["balance"] += amount
            return self._bal_unlocked(user_id)

    def _bal_unlocked(self, user_id):
        w = self.wallets[user_id]
        return {"balance_micro_usd": w["balance"], "held_micro_usd": w["held"],
                "available_micro_usd": w["balance"] - w["held"]}


class SupabaseLedger:
    """通过 PostgREST RPC 调用迁移脚本里的函数，所有并发控制在数据库里（SELECT ... FOR UPDATE）。"""

    def _rpc(self, fn, payload):
        import requests
        url = os.environ.get("SUPABASE_URL", "").strip()
        key = os.environ.get("SUPABASE_SERVICE_KEY", "").strip()
        r = requests.post(f"{url}/rest/v1/rpc/{fn}", json=payload, timeout=15,
                          headers={"apikey": key, "Authorization": f"Bearer {key}", "Content-Type": "application/json"})
        if not r.ok:
            text = r.text
            if "INSUFFICIENT_FUNDS" in text:
                raise LedgerError("余额不足，请先充值后再使用 AI 功能")
            if "DAILY_CAP" in text:
                raise LedgerError("已达到今日 AI 消费上限，请明天再试")
            if "WALLET_FROZEN" in text:
                raise LedgerError("账户已被冻结，请联系客服")
            raise LedgerError("计费账本暂不可用，已拒绝本次 AI 调用（请确认已执行 migrations/20261208_ai_ledger.sql）")
        return r.json()

    def balance(self, user_id):
        return self._rpc("ledger_balance", {"p_user": user_id,
                                            "p_grant": int(os.environ.get("AI_FREE_CREDIT_MICRO_USD", "0"))})

    def hold(self, user_id, amount, idem):
        return self._rpc("ledger_hold", {"p_user": user_id, "p_amount": amount, "p_idem": idem,
                                         "p_daily_cap": daily_cap(),
                                         "p_grant": int(os.environ.get("AI_FREE_CREDIT_MICRO_USD", "0"))})

    def settle(self, hold_id, charge, call):
        return self._rpc("ledger_settle", {"p_hold": hold_id, "p_charge": charge, "p_call": call})

    def release(self, hold_id, reason=""):
        try:
            self._rpc("ledger_release", {"p_hold": hold_id, "p_reason": reason[:300]})
        except LedgerError:
            pass  # 定时任务 ledger_expire_holds() 会兜底释放

    def topup(self, user_id, amount, idem, source="stripe"):
        return self._rpc("ledger_topup", {"p_user": user_id, "p_amount": amount, "p_idem": idem, "p_source": source})


_ledger = None
_ledger_lock = threading.Lock()


def get_ledger():
    global _ledger
    with _ledger_lock:
        if _ledger is None:
            backend = os.environ.get("LEDGER_BACKEND", "").strip().lower()
            if not backend:
                backend = "supabase" if os.environ.get("SUPABASE_URL") and os.environ.get("SUPABASE_SERVICE_KEY") else "memory"
            _ledger = SupabaseLedger() if backend == "supabase" else MemoryLedger()
        return _ledger
