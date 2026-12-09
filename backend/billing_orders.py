"""
充值订单存储与状态机（先采用“客户下单 → 站长人工确认 → 自动入账”，不接第三方支付）。

与 SqliteLedger 共用同一个 SQLite 数据库（LEDGER_DB_PATH 或默认 backend/auth_data/ledger_cny.sqlite3）。
安全约束：
- 收款地址与收款码文件名只从环境变量读取，绝不信任前端传入的地址；
- 客户只能查看与操作自己的订单，访问他人订单一律返回 404；
- 加密货币必须提供交易哈希（txid），且同一 txid 不能用于两个订单；
- 管理员 confirm 使用幂等键 "order:<订单号>" 入账，重复确认不会重复加钱；已拒绝订单不可再 confirm。
"""
import logging
import os
import random
import re
import secrets
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

from ledger import LedgerError, _DEFAULT_DB_PATH, get_ledger, market_cny_per_usd, min_topup_micro

logger = logging.getLogger(__name__)
_JST = timezone(timedelta(hours=9))
_AUTH_DATA_DIR = Path(__file__).resolve().parent / "auth_data"

MAX_OPEN_ORDERS_PER_USER = 3
MAX_ORDERS_PER_DAY = 20
ORDER_TTL_MINUTES = 30
CONFIRM_STALE_HOURS = 72
MAX_TOPUP_CNY = Decimal("50000")

STATUS_PENDING_PAYMENT = "pending_payment"  # 待付款
STATUS_PENDING_CONFIRM = "pending_confirm"  # 待确认
STATUS_CONFIRMED = "confirmed"              # 已入账
STATUS_REJECTED = "rejected"                # 已拒绝
STATUS_EXPIRED = "expired"                  # 已过期
STATUS_CANCELLED = "cancelled"              # 已取消

STATUS_LABELS = {
    STATUS_PENDING_PAYMENT: "待付款",
    STATUS_PENDING_CONFIRM: "待确认",
    STATUS_CONFIRMED: "已入账",
    STATUS_REJECTED: "已拒绝",
    STATUS_EXPIRED: "已过期",
    STATUS_CANCELLED: "已取消",
}

METHOD_META = {
    "usdt_trc20": {"label": "USDT (TRC20)", "currency": "USDT", "kind": "crypto", "env": "PAY_USDT_TRC20_ADDRESS"},
    "wechat": {"label": "微信支付", "currency": "CNY", "kind": "qr", "env": "PAY_WECHAT_QR"},
    "alipay": {"label": "支付宝", "currency": "CNY", "kind": "qr", "env": "PAY_ALIPAY_QR"},
}

_ORDER_ID_RE = re.compile(r"^ORD-\d{8}-[A-F0-9]{8}$")
_TXID_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")  # USDT-TRC20 交易哈希为 64 位十六进制


class OrderError(Exception):
    """可直接展示给前端或命令行的中文业务错误。"""

    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


def _now_iso() -> str:
    return datetime.now(_JST).isoformat()


def _db_path() -> Path:
    env_path = os.environ.get("LEDGER_DB_PATH", "").strip()
    return Path(env_path).expanduser().resolve() if env_path else _DEFAULT_DB_PATH


def get_qr_file_path(method: str) -> Path | None:
    """安全解析二维码图片路径：只允许读取 backend/auth_data/ 下的单层文件名，防路径穿越。"""
    meta = METHOD_META.get(method)
    if not meta or meta["kind"] != "qr":
        return None
    filename = os.environ.get(meta["env"], "").strip()
    if not filename:
        return None
    # 拒绝包含路径分隔符或 .. 的文件名
    if Path(filename).name != filename or ".." in filename or "/" in filename or "\\" in filename:
        return None
    base = _AUTH_DATA_DIR.resolve()
    target = (base / filename).resolve()
    if target.parent != base or not target.is_file():
        return None
    return target


def get_configured_methods() -> list[dict]:
    """返回当前环境变量已配置的收款方式（未配置的隐藏）。"""
    out = []
    for mid, meta in METHOD_META.items():
        val = os.environ.get(meta["env"], "").strip()
        if not val:
            continue
        if meta["kind"] == "qr" and get_qr_file_path(mid) is None:
            continue  # 文件名不合法或图片还没放进 auth_data/，不展示这个付款方式，免得客户看到破图
        out.append({
            "id": mid,
            "label": meta["label"],
            "currency": meta["currency"],
            "kind": meta["kind"],
        })
    return out


def _compute_pay_amount(amount_cny: Decimal, method: str) -> tuple[str, str]:
    """按付款方式把人民币金额换算成应付金额，并附加便于对账的微小随机尾数，返回 (pay_amount_str, currency)。"""
    # 用不含手续费的市场汇率：手续费已含在 AI 扣费汇率里，这里再用加价汇率客户就少付了币
    rate = Decimal(str(market_cny_per_usd()))
    if method == "usdt_trc20":
        # 按汇率换成 USDT，末尾加 0.0001 ~ 0.0099 随机 4 位小数
        tail = Decimal(random.randint(1, 99)) / Decimal("10000")
        val = (amount_cny / rate + tail).quantize(Decimal("0.0001"))
        return f"{val:.4f}", "USDT"

    if method in ("wechat", "alipay"):
        base_cny = amount_cny.quantize(Decimal("0.01"))
        # 加 0.01 ~ 0.09 随机分便于对账
        tail = Decimal(random.randint(1, 9)) / Decimal("100")
        val = (base_cny + tail).quantize(Decimal("0.01"))
        return f"{val:.2f}", "CNY"

    raise OrderError("不支持的付款方式", status_code=400)


class OrderStore:
    def __init__(self, db_path: str | Path | None = None):
        self.db_path = Path(db_path).expanduser().resolve() if db_path else _db_path()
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
                CREATE TABLE IF NOT EXISTS topup_orders (
                    order_id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    method TEXT NOT NULL,
                    amount_cny_micro INTEGER NOT NULL,
                    pay_amount TEXT NOT NULL,
                    pay_currency TEXT NOT NULL,
                    pay_address TEXT NOT NULL DEFAULT '',
                    qr_url TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL,
                    txid TEXT NOT NULL DEFAULT '',
                    payer_note TEXT NOT NULL DEFAULT '',
                    reject_reason TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    expires_ts REAL NOT NULL,
                    paid_at TEXT NOT NULL DEFAULT '',
                    confirmed_at TEXT NOT NULL DEFAULT '',
                    rejected_at TEXT NOT NULL DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS idx_topup_orders_user ON topup_orders(user_id, created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_topup_orders_status ON topup_orders(status, created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_topup_orders_txid ON topup_orders(txid);
                """
            )
            # 部分唯一索引：非空 txid 忽略大小写不可重复。旧库若已有冲突会建失败，这时保留业务层检查，不阻断启动。
            try:
                conn.execute(
                    "CREATE UNIQUE INDEX IF NOT EXISTS idx_topup_orders_txid_lower "
                    "ON topup_orders(lower(txid)) WHERE txid != ''"
                )
            except (sqlite3.OperationalError, sqlite3.IntegrityError) as e:
                # 旧库已有重复 txid 时建不了唯一索引：保留业务层检查，不能让充值功能整体起不来
                logger.warning("txid 唯一索引未建立（%s），继续使用业务层去重", e)
        finally:
            conn.close()

    def _expire_stale_unlocked(self, conn: sqlite3.Connection) -> None:
        """写接口里把过期的「待付款」落成 expired；只读接口不调用，只在序列化时计算。"""
        conn.execute(
            "UPDATE topup_orders SET status = ? WHERE status = ? AND expires_ts <= ?",
            (STATUS_EXPIRED, STATUS_PENDING_PAYMENT, time.time()),
        )

    def _effective_status(self, row: sqlite3.Row | dict) -> str:
        status = row["status"]
        if status == STATUS_PENDING_PAYMENT and float(row["expires_ts"]) <= time.time():
            return STATUS_EXPIRED
        return status

    def _confirm_overdue(self, status: str, paid_at: str) -> bool:
        if status != STATUS_PENDING_CONFIRM or not paid_at:
            return False
        try:
            paid_dt = datetime.fromisoformat(paid_at)
            if paid_dt.tzinfo is None:
                paid_dt = paid_dt.replace(tzinfo=_JST)
        except ValueError:
            return False
        return datetime.now(_JST) - paid_dt > timedelta(hours=CONFIRM_STALE_HOURS)

    def _serialize(self, row: sqlite3.Row) -> dict:
        d = dict(row)
        status = self._effective_status(d)
        d["status"] = status
        d["amount_cny"] = round(d["amount_cny_micro"] / 1_000_000, 2)
        d["status_label"] = STATUS_LABELS.get(status, status)
        d["method_label"] = METHOD_META.get(d["method"], {}).get("label", d["method"])
        d["confirm_overdue"] = self._confirm_overdue(status, d.get("paid_at") or "")
        return d

    def create_order(self, user_id: str, amount_cny_raw: float | str | Decimal, method: str) -> dict:
        if method not in METHOD_META:
            raise OrderError("不支持的付款方式", status_code=400)
        configured = {m["id"] for m in get_configured_methods()}
        if method not in configured:
            raise OrderError("该付款方式暂未开放", status_code=400)

        try:
            amt = Decimal(str(amount_cny_raw).strip())
        except (InvalidOperation, ValueError):
            raise OrderError("充值金额格式不正确", status_code=400)
        min_cny = Decimal(min_topup_micro()) / Decimal("1000000")
        if not amt.is_finite() or amt < min_cny or amt > MAX_TOPUP_CNY:
            raise OrderError(f"充值金额须在 {min_cny:g}～{MAX_TOPUP_CNY:g} 元之间", status_code=400)
        # 限制到最多 2 位小数
        amt = amt.quantize(Decimal("0.01"))
        amount_micro = int((amt * Decimal("1000000")).quantize(Decimal("1")))

        meta = METHOD_META[method]
        pay_address = os.environ.get(meta["env"], "").strip() if meta["kind"] == "crypto" else ""
        qr_url = f"/py-api/api/billing/qr/{method}" if meta["kind"] == "qr" else ""
        pay_amount, pay_currency = _compute_pay_amount(amt, method)

        now_dt = datetime.now(_JST)
        exp_dt = now_dt + timedelta(minutes=ORDER_TTL_MINUTES)
        exp_ts = time.time() + ORDER_TTL_MINUTES * 60
        order_id = f"ORD-{now_dt.strftime('%Y%m%d')}-{secrets.token_hex(4).upper()}"

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            self._expire_stale_unlocked(conn)
            # 未完成名额只算仍有效的「待付款」；已付款等确认的不占名额，避免锁死客户
            now_ts = time.time()
            row_cnt = conn.execute(
                "SELECT COUNT(*) AS cnt FROM topup_orders WHERE user_id = ? AND status = ? AND expires_ts > ?",
                (user_id, STATUS_PENDING_PAYMENT, now_ts),
            ).fetchone()
            if int(row_cnt["cnt"]) >= MAX_OPEN_ORDERS_PER_USER:
                raise OrderError(f"同时最多只能有 {MAX_OPEN_ORDERS_PER_USER} 个待付款订单，请先付款、取消或等待过期", status_code=400)

            today = datetime.now(_JST).date().isoformat()
            day_cnt = conn.execute(
                "SELECT COUNT(*) AS cnt FROM topup_orders WHERE user_id = ? AND substr(created_at, 1, 10) = ?",
                (user_id, today),
            ).fetchone()
            if int(day_cnt["cnt"]) >= MAX_ORDERS_PER_DAY:
                raise OrderError(f"今日创建订单已达上限（{MAX_ORDERS_PER_DAY} 笔），请明天再试", status_code=429)

            conn.execute(
                """INSERT INTO topup_orders
                   (order_id, user_id, method, amount_cny_micro, pay_amount, pay_currency,
                    pay_address, qr_url, status, created_at, expires_at, expires_ts)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    order_id,
                    user_id,
                    method,
                    amount_micro,
                    pay_amount,
                    pay_currency,
                    pay_address,
                    qr_url,
                    STATUS_PENDING_PAYMENT,
                    now_dt.isoformat(),
                    exp_dt.isoformat(),
                    exp_ts,
                ),
            )
            row = conn.execute("SELECT * FROM topup_orders WHERE order_id = ?", (order_id,)).fetchone()
            conn.execute("COMMIT")
            return self._serialize(row)
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def list_user_orders(self, user_id: str, limit: int = 50) -> list[dict]:
        # 只读：不写库；过期状态在序列化时计算
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT * FROM topup_orders WHERE user_id = ? ORDER BY created_at DESC LIMIT ?",
                (user_id, limit),
            ).fetchall()
            return [self._serialize(r) for r in rows]
        finally:
            conn.close()

    def get_user_order(self, user_id: str, order_id: str) -> dict:
        if not _ORDER_ID_RE.match(order_id or ""):
            raise OrderError("订单不存在", status_code=404)
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM topup_orders WHERE order_id = ? AND user_id = ?",
                (order_id, user_id),
            ).fetchone()
            if row is None:
                raise OrderError("订单不存在", status_code=404)
            return self._serialize(row)
        finally:
            conn.close()

    def mark_paid(self, user_id: str, order_id: str, txid: str = "", note: str = "") -> dict:
        if not _ORDER_ID_RE.match(order_id or ""):
            raise OrderError("订单不存在", status_code=404)
        clean_txid = (txid or "").strip()
        clean_note = (note or "").strip()[:200]

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            self._expire_stale_unlocked(conn)
            row = conn.execute(
                "SELECT * FROM topup_orders WHERE order_id = ? AND user_id = ?",
                (order_id, user_id),
            ).fetchone()
            if row is None:
                raise OrderError("订单不存在", status_code=404)

            status = self._effective_status(row)
            if status == STATUS_EXPIRED:
                raise OrderError("订单已过期，请重新下单", status_code=400)
            if status != STATUS_PENDING_PAYMENT:
                raise OrderError(f"当前订单状态为「{STATUS_LABELS.get(status, status)}」，无法重复标记已付款", status_code=400)

            method = row["method"]
            meta = METHOD_META.get(method, {})
            if meta.get("kind") == "crypto":
                if not _TXID_HEX_RE.match(clean_txid):
                    raise OrderError("交易哈希须为 64 位十六进制（USDT-TRC20）", status_code=400)
                dup = conn.execute(
                    "SELECT order_id FROM topup_orders WHERE lower(txid) = lower(?) AND order_id != ?",
                    (clean_txid, order_id),
                ).fetchone()
                if dup is not None:
                    raise OrderError("该交易哈希已被其他订单使用，请核对后重试", status_code=400)

            now = _now_iso()
            conn.execute(
                "UPDATE topup_orders SET status = ?, txid = ?, payer_note = ?, paid_at = ? WHERE order_id = ?",
                (STATUS_PENDING_CONFIRM, clean_txid, clean_note, now, order_id),
            )
            updated = conn.execute("SELECT * FROM topup_orders WHERE order_id = ?", (order_id,)).fetchone()
            conn.execute("COMMIT")
            return self._serialize(updated)
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def cancel_order(self, user_id: str, order_id: str) -> dict:
        """客户取消自己的「待付款」订单；他人订单一律 404。"""
        if not _ORDER_ID_RE.match(order_id or ""):
            raise OrderError("订单不存在", status_code=404)
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            self._expire_stale_unlocked(conn)
            row = conn.execute(
                "SELECT * FROM topup_orders WHERE order_id = ? AND user_id = ?",
                (order_id, user_id),
            ).fetchone()
            if row is None:
                raise OrderError("订单不存在", status_code=404)
            status = self._effective_status(row)
            if status == STATUS_EXPIRED:
                raise OrderError("订单已过期，无需取消", status_code=400)
            if status != STATUS_PENDING_PAYMENT:
                raise OrderError(f"当前订单状态为「{STATUS_LABELS.get(status, status)}」，无法取消", status_code=400)
            conn.execute(
                "UPDATE topup_orders SET status = ? WHERE order_id = ?",
                (STATUS_CANCELLED, order_id),
            )
            updated = conn.execute("SELECT * FROM topup_orders WHERE order_id = ?", (order_id,)).fetchone()
            conn.execute("COMMIT")
            return self._serialize(updated)
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def list_pending_confirm(self, limit: int = 100) -> list[dict]:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            self._expire_stale_unlocked(conn)
            rows = conn.execute(
                "SELECT * FROM topup_orders WHERE status = ? ORDER BY paid_at ASC, created_at ASC LIMIT ?",
                (STATUS_PENDING_CONFIRM, limit),
            ).fetchall()
            conn.execute("COMMIT")
            return [self._serialize(r) for r in rows]
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def confirm_order(self, order_id: str, force: bool = False) -> tuple[dict, dict, bool]:
        """管理员确认订单并幂等入账，返回 (order_dict, balance_dict, newly_confirmed)。"""
        if not _ORDER_ID_RE.match(order_id or ""):
            raise OrderError("订单不存在", status_code=404)

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            self._expire_stale_unlocked(conn)
            row = conn.execute("SELECT * FROM topup_orders WHERE order_id = ?", (order_id,)).fetchone()
            if row is None:
                raise OrderError("订单不存在", status_code=404)

            status = row["status"]
            if status == STATUS_CONFIRMED:
                # 已确认过：仍用同一幂等键补一次入账（上次若在入账前失败则补上，已入过账则不会重复）
                order_dict = self._serialize(row)
                conn.execute("COMMIT")
                try:
                    bal = get_ledger().topup(order_dict["user_id"], int(order_dict["amount_cny_micro"]),
                                             f"order:{order_id}", source=order_dict["method"],
                                             note=f"充值订单 {order_id}")
                except LedgerError as e:
                    raise OrderError(f"入账失败：{e}", status_code=500)
                return order_dict, bal, False
            if status == STATUS_REJECTED:
                raise OrderError("该订单已被拒绝，不能再确认入账", status_code=400)
            if status == STATUS_EXPIRED or status == STATUS_CANCELLED:
                raise OrderError("该订单已过期或已取消，不能确认入账", status_code=400)
            if status != STATUS_PENDING_CONFIRM:
                raise OrderError("客户尚未标记已付款，当前不能确认入账", status_code=400)

            # 微信/支付宝无 txid：同用户还有别的待确认订单（任何金额），或已入账过同金额订单，都可能是同一笔付款
            method = row["method"]
            if METHOD_META.get(method, {}).get("kind") == "qr" and not force:
                dup = conn.execute(
                    """SELECT order_id, status FROM topup_orders
                       WHERE user_id = ? AND order_id != ?
                         AND (status = ? OR (status = ? AND amount_cny_micro = ?)) LIMIT 1""",
                    (row["user_id"], order_id, STATUS_PENDING_CONFIRM,
                     STATUS_CONFIRMED, int(row["amount_cny_micro"])),
                ).fetchone()
                if dup is not None:
                    raise OrderError(
                        f"同用户还有订单 {dup['order_id']}（{STATUS_LABELS.get(dup['status'], dup['status'])}），"
                        f"可能是同一笔付款。请在收款记录里逐笔核对实收金额（含尾数）与订单应付金额，"
                        f"确认是两笔不同的付款后加 --force 再确认",
                        status_code=400,
                    )

            now = _now_iso()
            conn.execute(
                "UPDATE topup_orders SET status = ?, confirmed_at = ? WHERE order_id = ?",
                (STATUS_CONFIRMED, now, order_id),
            )
            updated = conn.execute("SELECT * FROM topup_orders WHERE order_id = ?", (order_id,)).fetchone()
            order_dict = self._serialize(updated)
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

        # 幂等键 "order:<订单号>" 确保即使并发/重试也绝不会重复入账
        try:
            bal = get_ledger().topup(
                order_dict["user_id"],
                int(order_dict["amount_cny_micro"]),
                f"order:{order_id}",
                source=order_dict["method"],
                note=f"充值订单 {order_id}",
            )
        except LedgerError as e:
            raise OrderError(f"入账失败：{e}", status_code=500)
        return order_dict, bal, True

    def reject_order(self, order_id: str, reason: str = "") -> dict:
        if not _ORDER_ID_RE.match(order_id or ""):
            raise OrderError("订单不存在", status_code=404)
        clean_reason = (reason or "").strip()[:200]
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            self._expire_stale_unlocked(conn)
            row = conn.execute("SELECT * FROM topup_orders WHERE order_id = ?", (order_id,)).fetchone()
            if row is None:
                raise OrderError("订单不存在", status_code=404)
            if row["status"] == STATUS_CONFIRMED:
                raise OrderError("该订单已确认入账，无法拒绝", status_code=400)
            if row["status"] == STATUS_REJECTED:
                order_dict = self._serialize(row)
                conn.execute("COMMIT")
                return order_dict
            now = _now_iso()
            conn.execute(
                "UPDATE topup_orders SET status = ?, reject_reason = ?, rejected_at = ? WHERE order_id = ?",
                (STATUS_REJECTED, clean_reason, now, order_id),
            )
            updated = conn.execute("SELECT * FROM topup_orders WHERE order_id = ?", (order_id,)).fetchone()
            conn.execute("COMMIT")
            return self._serialize(updated)
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()


_store: OrderStore | None = None
_store_path: Path | None = None


def get_order_store() -> OrderStore:
    """模块级单例（避免每个请求都重跑建表）；LEDGER_DB_PATH 变了（单元测试）就重建。"""
    global _store, _store_path
    path = _db_path()
    if _store is None or _store_path != path:
        _store, _store_path = OrderStore(path), path
    return _store
