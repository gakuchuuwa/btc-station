"""
预付按量账本：用户先充值，AI 调用前冻结预估额度，结束后按 Claude 返回的真实 usage 扣费，多冻的退回。
客户的钱一律用整数“微元”人民币（1 元 = 1,000,000）。Claude 上游成本是美元（upstream_cost_micro_usd），
只在 with_markup() 一处按 CNY_PER_USD 汇率 × AI_MARKUP_BPS 加价换算成人民币扣费。平台不垫付：余额不足直接拒绝调用。
新用户不送任何额度。

后端（LEDGER_BACKEND）：
  sqlite   —— 默认。数据持久化到 backend/auth_data/ledger_cny.sqlite3（可用 LEDGER_DB_PATH 覆盖），BEGIN IMMEDIATE 事务防并发超扣
  memory   —— 进程内实现，仅供本地单元测试（重启清零）
"""
import json
import logging
import math
import os
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

logger = logging.getLogger(__name__)
_JST = timezone(timedelta(hours=9))
# 改人民币计价时换了新文件名：旧的 ledger.sqlite3 是美元单位的测试数据，原样保留不再读取
_DEFAULT_DB_PATH = Path(__file__).resolve().parent / "auth_data" / "ledger_cny.sqlite3"

# 每百万 token 的美元价格（= 每 token 的 micro-USD）。来源：Anthropic 模型文档（2026-12）。
# cache_write 按 5 分钟缓存 = 输入价 1.25×；cache_read：Opus/Sonnet 5.5 为输入价 0.05×，Haiku 5.5 为 0.1×。
# Haiku 5.5 有两档：整单输入（含缓存读写）超过 10 万 token 时，四项单价全部换成 long 档（5 倍）。
PRICES = {
    "claude-sonnet-5-5": {"input": 2.0, "output": 10.0, "cache_write": 2.5, "cache_read": 0.1},
    "claude-haiku-5-5": {"input": 0.10, "output": 0.50, "cache_write": 0.125, "cache_read": 0.01,
                         "long_above": 100_000,
                         "long": {"input": 0.50, "output": 2.50, "cache_write": 0.625, "cache_read": 0.05}},
    "claude-opus-5-5": {"input": 4.0, "output": 20.0, "cache_write": 5.0, "cache_read": 0.2},
}


class LedgerError(Exception):
    """可直接展示给用户的中文错误。"""


def markup_bps() -> int:
    return int(os.environ.get("AI_MARKUP_BPS", "20000"))  # 20000 = 上游成本 × 2


_FX_FILE = Path(__file__).resolve().parent / "auth_data" / "fx_usd_cny.json"
_FX_URL = "https://open.er-api.com/v6/latest/USD"  # ExchangeRate-API 免费接口，每天更新一次，无需密钥
_FX_REFRESH_SEC = 6 * 3600      # 6 小时内不重复取
_FX_RETRY_SEC = 30 * 60         # 取失败后 30 分钟内不再试，免得每个请求都卡 5 秒
_fx_lock = threading.Lock()
_fx = {"rate": None, "fetched_ts": 0.0, "tried_ts": 0.0, "source_date": ""}


def _fx_load_file() -> None:
    try:
        d = json.loads(_FX_FILE.read_text(encoding="utf-8"))
        if 5 < float(d["rate"]) < 10:
            _fx.update(rate=float(d["rate"]), fetched_ts=float(d["fetched_ts"]), source_date=d.get("source_date", ""))
    except Exception:
        pass


def _fx_fetch() -> None:
    import requests
    r = requests.get(_FX_URL, timeout=5)
    d = r.json()
    rate = float(d["rates"]["CNY"])
    if not (5 < rate < 10):  # 美元兑人民币不可能跑出这个区间，跑出来就是接口出错
        raise ValueError(f"汇率异常：{rate}")
    _fx.update(rate=rate, fetched_ts=time.time(), source_date=str(d.get("time_last_update_utc", "")))
    try:
        _FX_FILE.parent.mkdir(parents=True, exist_ok=True)
        _FX_FILE.write_text(json.dumps({k: _fx[k] for k in ("rate", "fetched_ts", "source_date")}), encoding="utf-8")
    except OSError:
        pass


def fx_markup_pct() -> float:
    """自动汇率上浮的百分比（充值/换汇手续费），默认 3。"""
    try:
        v = float(os.environ.get("FX_MARKUP_PCT", "3"))
    except ValueError:
        v = 3.0
    return min(max(v, 0.0), 20.0)


def _fixed_rate() -> float | None:
    """CNY_PER_USD 填的固定汇率；不在 5～10 之间视为填错（填低了微信/支付宝收款会倒贴），改用自动汇率。"""
    raw = os.environ.get("CNY_PER_USD", "").strip()
    if not raw:
        return None
    try:
        v = float(raw)
    except ValueError:
        v = 0.0
    if 5 < v < 10:
        return v
    logger.error("CNY_PER_USD=%s 不在 5～10 之间，已忽略，改用每日自动汇率", raw)
    return None


def market_cny_per_usd() -> float:
    """不含手续费的美元→人民币汇率：USDT 充值换算用它。
    CNY_PER_USD 填了数字 = 固定汇率；留空 = 每天自动取市场汇率（失败时用上次取到的，从没取到过就用 6.8）。"""
    v = _fixed_rate()
    if v is not None:
        return v
    with _fx_lock:
        if _fx["rate"] is None and not _fx["tried_ts"]:
            _fx_load_file()
        now = time.time()
        due = now - _fx["fetched_ts"] > _FX_REFRESH_SEC and now - _fx["tried_ts"] > _FX_RETRY_SEC
        if due:
            _fx["tried_ts"] = now
        rate = _fx["rate"] or 6.8
    if due:
        # 联网放到后台线程：这里可能在扣费请求里、甚至在数据库写锁里被调用，不能卡 5 秒
        threading.Thread(target=refresh_fx, daemon=True).start()
    return rate


def refresh_fx() -> bool:
    """联网取一次市场汇率（同步）。启动时调用一次，之后由 market_cny_per_usd() 到期时在后台触发。"""
    try:
        _fx_fetch()
        return True
    except Exception as e:
        logger.warning("获取美元兑人民币汇率失败，继续用上次的汇率：%s", e)
        return False


def cny_per_usd() -> float:
    """AI 扣费用的汇率 = 市场汇率 × (1 + FX_MARKUP_PCT%)，手续费含在这里（固定汇率时不加）。
    USDT 充值必须用 market_cny_per_usd()：两边都用加价汇率时，客户少付的币正好抵掉手续费，等于没收。"""
    rate = market_cny_per_usd()
    if _fixed_rate() is not None:
        return rate
    return round(rate * (1 + fx_markup_pct() / 100), 4)


def fx_info() -> dict:
    """充值页展示用：USDT 换算实际用的汇率（不含手续费，和页面上算出的应付币数对得上）。"""
    rate = market_cny_per_usd()
    fixed = _fixed_rate() is not None
    return {"cny_per_usd": round(rate, 4), "auto": not fixed, "source_date": "" if fixed else _fx["source_date"]}


def min_topup_micro() -> int:
    """单次充值下限，单位微元（默认 70 元）。"""
    return int(float(os.environ.get("MIN_TOPUP_CNY", "70")) * 1_000_000)


def daily_cap() -> int:
    """每人每天 AI 消费上限，单位微元（默认 50 元）。0 = 不限。"""
    try:
        cny = float(os.environ.get("AI_DAILY_SPEND_CAP_CNY", "50"))
    except ValueError:
        cny = 50.0
    return max(0, int(cny * 1_000_000))


def _hold_to_upstream(hold_micro_cny: int) -> int:
    """冻结的人民币（微元）折回对应的上游美元成本上限（微美元）。"""
    return math.ceil(hold_micro_cny * 10000 / (cny_per_usd() * markup_bps()))


def platform_daily_cap_micro_usd() -> int:
    """全平台每日 AI 上游成本总上限（不含加价），默认 20 美元。"""
    raw = os.environ.get("AI_PLATFORM_DAILY_CAP_USD", "20").strip()
    try:
        usd = float(raw) if raw else 20.0
    except ValueError:
        usd = 20.0
    return max(0, int(round(usd * 1_000_000)))


def _price(model: str) -> dict:
    if model not in PRICES:
        raise LedgerError(f"模型 {model} 没有配置价格，已拒绝调用")
    return PRICES[model]


def _tier(model: str, prompt_tokens: int) -> dict:
    p = _price(model)
    return p["long"] if "long" in p and prompt_tokens > p["long_above"] else p


def upstream_cost(model: str, usage: dict) -> int:
    p = _tier(model, usage.get("input_tokens", 0) + usage.get("cache_creation_input_tokens", 0)
              + usage.get("cache_read_input_tokens", 0))
    cost = (usage.get("input_tokens", 0) * p["input"] + usage.get("output_tokens", 0) * p["output"]
            + usage.get("cache_creation_input_tokens", 0) * p["cache_write"]
            + usage.get("cache_read_input_tokens", 0) * p["cache_read"])
    return math.ceil(cost)


def with_markup(cost_micro_usd: int) -> int:
    """上游美元成本（微美元）→ 向客户收取的人民币（微元）= 成本 × 汇率 × 加价倍数。"""
    return math.ceil(cost_micro_usd * cny_per_usd() * markup_bps() / 10000)


def estimate_hold(model: str, input_tokens: int, max_output_tokens: int) -> int:
    """按最坏情况冻结：输入全按缓存写入价（比普通输入贵），输出按 max_tokens 打满（思考 token 也算输出）。
    这样实扣不会超过冻结，扣费也就不会动到同一账户其他请求冻着的钱。
    分档线附近（估算的输入 token 达到分档线的 70%）就按贵的那档冻，免得估算偏低时短档冻结、长档实扣。"""
    p = _tier(model, math.ceil(input_tokens / 0.7))
    return with_markup(math.ceil(input_tokens * max(p["input"], p["cache_write"]) + max_output_tokens * p["output"]))


_UNSETTLED_FILE = Path(__file__).resolve().parent / "auth_data" / "unsettled_calls.jsonl"


def record_unsettled(hold_id: str, charge: int, call: dict) -> None:
    """上游已计费但结算写库失败：记到文件（不进数据库，数据库此时可能正打不开），启动时补扣。"""
    try:
        _UNSETTLED_FILE.parent.mkdir(parents=True, exist_ok=True)
        with open(_UNSETTLED_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps({"hold_id": hold_id, "charge": int(charge), "call": call}, ensure_ascii=False) + "\n")
    except OSError:
        logger.exception("写待补扣记录失败 hold=%s charge=%s call=%s", hold_id, charge, call)


def settle_recorded_unsettled(ledger) -> int:
    """把待补扣文件里的调用逐笔结算（settle 对已结算的冻结是空操作，重复跑不会重复扣）。"""
    if not _UNSETTLED_FILE.exists():
        return 0
    lines = _UNSETTLED_FILE.read_text(encoding="utf-8").splitlines()
    done, left = 0, []
    for line in lines:
        try:
            r = json.loads(line)
            ledger.settle(r["hold_id"], int(r["charge"]), r["call"])
            done += 1
        except LedgerError:
            done += 1  # 冻结单已不存在：没法再扣，丢弃
        except Exception:
            left.append(line)
    if left:
        _UNSETTLED_FILE.write_text("\n".join(left) + "\n", encoding="utf-8")
    else:
        _UNSETTLED_FILE.unlink()
    return done


def _cap_charge(charge: int, hold_amount: int, balance: int, hold_id: str) -> int:
    """实扣不超过本笔冻结（否则会吃掉同账户其他请求冻着的钱）和余额；少收的记日志以便对账。"""
    actual = max(0, min(charge, hold_amount, balance))
    if actual < charge:
        logger.warning("扣费被封顶：hold=%s 应扣 %d 微元，实扣 %d 微元，平台少收 %d", hold_id, charge, actual, charge - actual)
    return actual


def _now_iso() -> str:
    return datetime.now(_JST).isoformat()


def _today_prefix() -> str:
    return datetime.now(_JST).date().isoformat()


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
        return w

    def _entry(self, user_id, kind, d_bal, d_held, idem, source="system", note="", **meta):
        if idem in self._idem:
            return False
        self._idem.add(idem)
        self.entries.append({
            "user_id": user_id,
            "kind": kind,
            "delta_balance": d_bal,
            "delta_held": d_held,
            "source": source,
            "note": note,
            "idempotency_key": idem,
            "meta": meta,
            "created_at": _now_iso(),
        })
        return True

    def balance(self, user_id):
        with self._lock:
            w = self._wallet(user_id)
            return {"balance_micro_cny": w["balance"], "held_micro_cny": w["held"],
                    "available_micro_cny": w["balance"] - w["held"]}

    def _spent_today(self, user_id):
        today = _today_prefix()
        charged = -sum(e["delta_balance"] for e in self.entries
                       if e["user_id"] == user_id and e["kind"] == "charge" and e["created_at"][:10] == today)
        held = sum(h["amount"] for h in self.holds.values() if h["user_id"] == user_id and h["status"] == "active")
        return charged + held

    def _platform_upstream_today(self):
        today = _today_prefix()
        return sum(int(c.get("upstream_cost_micro_usd", 0)) for c in self.ai_calls
                   if str(c.get("created_at", ""))[:10] == today)

    def hold(self, user_id, amount, idem):
        with self._lock:
            cap_plat = platform_daily_cap_micro_usd()
            active = sum(h["amount"] for h in self.holds.values() if h["status"] == "active")
            if cap_plat > 0 and self._platform_upstream_today() + _hold_to_upstream(active + amount) > cap_plat:
                raise LedgerError("今日 AI 服务额度已满，请明天再试")
            w = self._wallet(user_id)
            if w["balance"] - w["held"] < amount:
                raise LedgerError(f"余额不足：本次最多需要先冻结 ¥{amount / 1_000_000:.2f}（结束后按实际用量扣费，多冻的退回），请先充值")
            cap = daily_cap()
            if cap > 0 and self._spent_today(user_id) + amount > cap:
                raise LedgerError("已达到今日 AI 消费上限，请明天再试")
            hid = str(uuid.uuid4())
            self.holds[hid] = {
                "user_id": user_id,
                "amount": amount,
                "status": "active",
                "created_ts": time.time(),
            }
            w["held"] += amount
            self._entry(user_id, "hold", 0, amount, idem, source="ai", hold_id=hid)
            return hid

    def settle(self, hold_id, charge, call):
        with self._lock:
            h = self.holds[hold_id]
            if h["status"] != "active":
                return self._bal_unlocked(h["user_id"])
            w = self._wallet(h["user_id"])
            charge = _cap_charge(charge, h["amount"], w["balance"], hold_id)
            w["held"] = max(0, w["held"] - h["amount"])
            w["balance"] -= charge
            h["status"] = "settled"
            self._entry(h["user_id"], "charge", -charge, -h["amount"], f"settle:{hold_id}", source="ai", hold_id=hold_id)
            self.ai_calls.append({**call, "hold_id": hold_id, "charged_micro_cny": charge, "created_at": _now_iso()})
            return {**self._bal_unlocked(h["user_id"]), "charged_micro_cny": charge}

    def release(self, hold_id, reason=""):
        with self._lock:
            h = self.holds.get(hold_id)
            if not h or h["status"] != "active":
                return
            w = self._wallet(h["user_id"])
            w["held"] = max(0, w["held"] - h["amount"])
            h["status"] = "released"
            self._entry(h["user_id"], "release", 0, -h["amount"], f"release:{hold_id}", source="ai", note=reason[:300])

    def release_stale_holds(self, max_age_minutes: int = 30, before_ts: float | None = None) -> int:
        """释放超时冻结；给了 before_ts 就释放该时刻之前建的全部冻结（启动时传本进程启动时刻）。"""
        cutoff = before_ts if before_ts is not None else time.time() - max_age_minutes * 60
        count = 0
        with self._lock:
            for hid, h in list(self.holds.items()):
                if h["status"] == "active" and h.get("created_ts", 0) <= cutoff:
                    w = self._wallet(h["user_id"])
                    w["held"] = max(0, w["held"] - h["amount"])
                    h["status"] = "released"
                    self._entry(h["user_id"], "release", 0, -h["amount"], f"release:{hid}", source="stale_cleanup", note="超时自动释放")
                    count += 1
        return count

    def topup(self, user_id, amount, idem, source="manual", note=""):
        with self._lock:
            w = self._wallet(user_id)
            if self._entry(user_id, "topup", amount, 0, idem, source=source, note=note):
                w["balance"] += amount
            return self._bal_unlocked(user_id)

    def refund(self, user_id, amount, idem, source="manual", note=""):
        with self._lock:
            w = self._wallet(user_id)
            if idem in self._idem:
                return self._bal_unlocked(user_id)
            if w["balance"] - w["held"] < amount:
                raise LedgerError("可用余额不足，无法扣回")
            if self._entry(user_id, "refund", -amount, 0, idem, source=source, note=note):
                w["balance"] -= amount
            return self._bal_unlocked(user_id)

    def history(self, user_id, limit: int = 20):
        with self._lock:
            rows = [e for e in self.entries if e["user_id"] == user_id]
            return list(reversed(rows[-limit:]))

    def _bal_unlocked(self, user_id):
        w = self.wallets[user_id]
        return {"balance_micro_cny": w["balance"], "held_micro_cny": w["held"],
                "available_micro_cny": w["balance"] - w["held"]}


class SqliteLedger:
    """持久化 SQLite 账本：使用 BEGIN IMMEDIATE 事务保证并发安全，重启不丢余额。"""

    def __init__(self, db_path: str | Path | None = None):
        if db_path is None:
            env_path = os.environ.get("LEDGER_DB_PATH", "").strip()
            self.db_path = Path(env_path).expanduser().resolve() if env_path else _DEFAULT_DB_PATH
        else:
            self.db_path = Path(db_path).expanduser().resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA synchronous=NORMAL")
        return conn

    def _init_schema(self) -> None:
        conn = self._connect()
        try:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS wallets (
                    user_id TEXT PRIMARY KEY,
                    balance INTEGER NOT NULL DEFAULT 0,
                    held INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS holds (
                    hold_id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    amount INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    created_ts REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_holds_user_status ON holds(user_id, status);
                CREATE TABLE IF NOT EXISTS ledger_entries (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    delta_balance INTEGER NOT NULL,
                    delta_held INTEGER NOT NULL,
                    source TEXT NOT NULL,
                    note TEXT NOT NULL DEFAULT '',
                    idempotency_key TEXT NOT NULL UNIQUE,
                    meta_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_entries_user_id ON ledger_entries(user_id, id DESC);
                CREATE TABLE IF NOT EXISTS ai_calls (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    hold_id TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    endpoint TEXT NOT NULL DEFAULT '',
                    model TEXT NOT NULL DEFAULT '',
                    upstream_cost_micro_usd INTEGER NOT NULL DEFAULT 0,
                    charged_micro_cny INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_ai_calls_created_at ON ai_calls(created_at);
                """
            )
        finally:
            conn.close()

    def _ensure_wallet(self, conn: sqlite3.Connection, user_id: str) -> tuple[int, int]:
        row = conn.execute("SELECT balance, held FROM wallets WHERE user_id = ?", (user_id,)).fetchone()
        if row is not None:
            return int(row["balance"]), int(row["held"])
        conn.execute("INSERT INTO wallets(user_id, balance, held, updated_at) VALUES (?, 0, 0, ?)",
                     (user_id, _now_iso()))
        return 0, 0

    def _insert_entry(
        self,
        conn: sqlite3.Connection,
        user_id: str,
        kind: str,
        d_bal: int,
        d_held: int,
        idem: str,
        source: str,
        note: str = "",
        meta: dict | None = None,
    ) -> bool:
        cur = conn.execute(
            """INSERT OR IGNORE INTO ledger_entries
               (user_id, kind, delta_balance, delta_held, source, note, idempotency_key, meta_json, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (user_id, kind, d_bal, d_held, source, note[:300], idem, json.dumps(meta or {}, ensure_ascii=False), _now_iso()),
        )
        return cur.rowcount == 1

    def _bal_dict(self, bal: int, held: int) -> dict:
        return {"balance_micro_cny": bal, "held_micro_cny": held, "available_micro_cny": bal - held}

    def balance(self, user_id: str) -> dict:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            bal, held = self._ensure_wallet(conn, user_id)
            conn.execute("COMMIT")
            return self._bal_dict(bal, held)
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def hold(self, user_id: str, amount: int, idem: str) -> str:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            today = _today_prefix()

            # 平台总消费上限检查（全平台今日上游成本，不含加价）
            cap_plat = platform_daily_cap_micro_usd()
            if cap_plat > 0:
                row_plat = conn.execute(
                    "SELECT COALESCE(SUM(upstream_cost_micro_usd), 0) AS total FROM ai_calls WHERE substr(created_at, 1, 10) = ?",
                    (today,),
                ).fetchone()
                row_act = conn.execute("SELECT COALESCE(SUM(amount), 0) AS s FROM holds WHERE status = 'active'").fetchone()
                if int(row_plat["total"]) + _hold_to_upstream(int(row_act["s"]) + amount) > cap_plat:
                    raise LedgerError("今日 AI 服务额度已满，请明天再试")

            bal, held = self._ensure_wallet(conn, user_id)
            if bal - held < amount:
                raise LedgerError(f"余额不足：本次最多需要先冻结 ¥{amount / 1_000_000:.2f}（结束后按实际用量扣费，多冻的退回），请先充值")

            row_chg = conn.execute(
                "SELECT COALESCE(SUM(-delta_balance), 0) AS s FROM ledger_entries WHERE user_id = ? AND kind = 'charge' AND substr(created_at, 1, 10) = ?",
                (user_id, today),
            ).fetchone()
            row_hld = conn.execute(
                "SELECT COALESCE(SUM(amount), 0) AS s FROM holds WHERE user_id = ? AND status = 'active'",
                (user_id,),
            ).fetchone()
            cap = daily_cap()
            if cap > 0 and int(row_chg["s"]) + int(row_hld["s"]) + amount > cap:
                raise LedgerError("已达到今日 AI 消费上限，请明天再试")

            hid = str(uuid.uuid4())
            now = _now_iso()
            conn.execute(
                "INSERT INTO holds(hold_id, user_id, amount, status, created_at, created_ts) VALUES (?, ?, ?, 'active', ?, ?)",
                (hid, user_id, amount, now, time.time()),
            )
            conn.execute(
                "UPDATE wallets SET held = held + ?, updated_at = ? WHERE user_id = ?",
                (amount, now, user_id),
            )
            self._insert_entry(conn, user_id, "hold", 0, amount, idem, source="ai", meta={"hold_id": hid})
            conn.execute("COMMIT")
            return hid
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def settle(self, hold_id: str, charge: int, call: dict) -> dict:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            h = conn.execute("SELECT user_id, amount, status FROM holds WHERE hold_id = ?", (hold_id,)).fetchone()
            if h is None:
                raise LedgerError("冻结单不存在")
            user_id = h["user_id"]
            h_amt = int(h["amount"])
            bal, held = self._ensure_wallet(conn, user_id)
            if h["status"] != "active":
                conn.execute("COMMIT")
                return self._bal_dict(bal, held)

            actual_charge = _cap_charge(int(charge), h_amt, bal, hold_id)
            new_bal = bal - actual_charge
            new_held = max(0, held - h_amt)
            now = _now_iso()

            conn.execute("UPDATE holds SET status = 'settled' WHERE hold_id = ?", (hold_id,))
            conn.execute(
                "UPDATE wallets SET balance = ?, held = ?, updated_at = ? WHERE user_id = ?",
                (new_bal, new_held, now, user_id),
            )
            self._insert_entry(
                conn,
                user_id,
                "charge",
                -actual_charge,
                -h_amt,
                f"settle:{hold_id}",
                source="ai",
                note=str(call.get("endpoint") or ""),
                meta={"hold_id": hold_id, "model": call.get("model", "")},
            )
            conn.execute(
                """INSERT INTO ai_calls
                   (hold_id, user_id, endpoint, model, upstream_cost_micro_usd, charged_micro_cny, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (
                    hold_id,
                    user_id,
                    str(call.get("endpoint") or ""),
                    str(call.get("model") or ""),
                    int(call.get("upstream_cost_micro_usd") or 0),
                    actual_charge,
                    now,
                ),
            )
            conn.execute("COMMIT")
            return {**self._bal_dict(new_bal, new_held), "charged_micro_cny": actual_charge}
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def release(self, hold_id: str, reason: str = "") -> None:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            h = conn.execute("SELECT user_id, amount, status FROM holds WHERE hold_id = ?", (hold_id,)).fetchone()
            if h is None or h["status"] != "active":
                conn.execute("COMMIT")
                return
            user_id = h["user_id"]
            h_amt = int(h["amount"])
            bal, held = self._ensure_wallet(conn, user_id)
            new_held = max(0, held - h_amt)
            now = _now_iso()
            conn.execute("UPDATE holds SET status = 'released' WHERE hold_id = ?", (hold_id,))
            conn.execute("UPDATE wallets SET held = ?, updated_at = ? WHERE user_id = ?", (new_held, now, user_id))
            self._insert_entry(
                conn,
                user_id,
                "release",
                0,
                -h_amt,
                f"release:{hold_id}",
                source="ai",
                note=reason[:300],
                meta={"hold_id": hold_id},
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def release_stale_holds(self, max_age_minutes: int = 30, before_ts: float | None = None) -> int:
        """释放超时冻结；给了 before_ts 就释放该时刻之前建的全部冻结（启动时传本进程启动时刻）。"""
        cutoff = before_ts if before_ts is not None else time.time() - max_age_minutes * 60
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(
                "SELECT hold_id, user_id, amount FROM holds WHERE status = 'active' AND created_ts <= ?",
                (cutoff,),
            ).fetchall()
            count = 0
            now = _now_iso()
            for row in rows:
                hid = row["hold_id"]
                uid = row["user_id"]
                amt = int(row["amount"])
                _, held = self._ensure_wallet(conn, uid)
                new_held = max(0, held - amt)
                conn.execute("UPDATE holds SET status = 'released' WHERE hold_id = ?", (hid,))
                conn.execute("UPDATE wallets SET held = ?, updated_at = ? WHERE user_id = ?", (new_held, now, uid))
                self._insert_entry(
                    conn,
                    uid,
                    "release",
                    0,
                    -amt,
                    f"release:{hid}",
                    source="stale_cleanup",
                    note="清理超时或上个进程残留的未结算冻结单",
                    meta={"hold_id": hid},
                )
                count += 1
            conn.execute("COMMIT")
            return count
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def topup(self, user_id: str, amount: int, idem: str, source: str = "manual", note: str = "") -> dict:
        if amount <= 0:
            raise LedgerError("充值金额必须大于 0")
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            bal, held = self._ensure_wallet(conn, user_id)
            inserted = self._insert_entry(conn, user_id, "topup", amount, 0, idem, source=source, note=note)
            if inserted:
                bal += amount
                conn.execute("UPDATE wallets SET balance = ?, updated_at = ? WHERE user_id = ?", (bal, _now_iso(), user_id))
            conn.execute("COMMIT")
            return self._bal_dict(bal, held)
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def refund(self, user_id: str, amount: int, idem: str, source: str = "manual", note: str = "") -> dict:
        if amount <= 0:
            raise LedgerError("扣回金额必须大于 0")
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            bal, held = self._ensure_wallet(conn, user_id)
            exists = conn.execute("SELECT 1 FROM ledger_entries WHERE idempotency_key = ?", (idem,)).fetchone()
            if exists is not None:
                conn.execute("COMMIT")
                return self._bal_dict(bal, held)
            if bal - held < amount:
                raise LedgerError("可用余额不足，无法扣回")
            inserted = self._insert_entry(conn, user_id, "refund", -amount, 0, idem, source=source, note=note)
            if inserted:
                bal -= amount
                conn.execute("UPDATE wallets SET balance = ?, updated_at = ? WHERE user_id = ?", (bal, _now_iso(), user_id))
            conn.execute("COMMIT")
            return self._bal_dict(bal, held)
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def history(self, user_id: str, limit: int = 20) -> list[dict]:
        conn = self._connect()
        try:
            rows = conn.execute(
                """SELECT id, user_id, kind, delta_balance, delta_held, source, note, idempotency_key, created_at
                   FROM ledger_entries WHERE user_id = ? ORDER BY id DESC LIMIT ?""",
                (user_id, limit),
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()


_ledger = None
_ledger_lock = threading.Lock()


def reset_ledger():
    """测试专用：清空账本单例，便于切换 LEDGER_BACKEND 或 LEDGER_DB_PATH。"""
    global _ledger
    with _ledger_lock:
        _ledger = None


def get_ledger():
    global _ledger
    with _ledger_lock:
        if _ledger is None:
            backend = os.environ.get("LEDGER_BACKEND", "").strip().lower()
            if not backend:
                backend = "sqlite"
            if backend == "memory":
                _ledger = MemoryLedger()
            elif backend == "sqlite":
                _ledger = SqliteLedger()
            else:
                raise LedgerError(f"不支持的账本后端：{backend}")
        return _ledger
