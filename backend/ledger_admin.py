"""
手动账本与充值订单管理命令行（只在服务器本机运行）：

  venv\\Scripts\\python.exe ledger_admin.py topup <邮箱> <人民币金额> [备注]
  venv\\Scripts\\python.exe ledger_admin.py balance <邮箱>
  venv\\Scripts\\python.exe ledger_admin.py refund <邮箱> <人民币金额> [备注]
  venv\\Scripts\\python.exe ledger_admin.py orders
  venv\\Scripts\\python.exe ledger_admin.py confirm <订单号> [--force]
  venv\\Scripts\\python.exe ledger_admin.py reject <订单号> [原因]

充值单次最低 70 元（MIN_TOPUP_CNY，最高 50000 元）；退款范围 0.01 ～ 50000 元。
"""
import pathlib
import sys
import uuid
from decimal import Decimal, InvalidOperation

from dotenv import load_dotenv

load_dotenv(pathlib.Path(__file__).parent / ".env")

from auth_security import normalize_email  # noqa: E402
from auth_store import get_store  # noqa: E402
from billing_orders import OrderError, get_order_store  # noqa: E402
from ledger import LedgerError, get_ledger, min_topup_micro  # noqa: E402

MIN_CNY = Decimal("0.01")
MAX_CNY = Decimal("50000")


def _parse_cny_to_micro(raw: str) -> int:
    try:
        dec = Decimal(raw.strip())
    except (InvalidOperation, AttributeError):
        raise ValueError("金额必须是合法数字")
    if not dec.is_finite() or dec < MIN_CNY or dec > MAX_CNY:
        raise ValueError("金额必须在 0.01～50000 元之间")
    return int((dec * Decimal("1000000")).quantize(Decimal("1")))


def _fmt_cny(micro: int) -> str:
    return f"¥{micro / 1_000_000:.4f}"


def _resolve_user(email: str) -> dict:
    norm = normalize_email(email)
    user = get_store().get_user_by_email(norm)
    if not user:
        raise ValueError(f"找不到邮箱对应的用户：{norm}")
    return user


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print(__doc__)
        return 2

    cmd = argv[1].strip().lower()

    # ── 充值订单管理命令（不需要传邮箱）──
    if cmd == "orders":
        store = get_store()
        orders = get_order_store().list_pending_confirm()
        if not orders:
            print("当前没有待确认的充值订单。")
            return 0
        print(f"待确认订单（共 {len(orders)} 笔）：")
        for o in orders:
            u = store.get_user_by_id(o["user_id"])
            email = (u or {}).get("email", o["user_id"])
            proof = o["txid"] or o["payer_note"] or "（无）"
            overdue = " 【超时】" if o.get("confirm_overdue") else ""
            print(
                f"  {o['order_id']}{overdue} | {email} | {o['method_label']} | "
                f"充值 ¥{o['amount_cny']:.2f} | 应付 {o['pay_amount']} {o['pay_currency']} | "
                f"凭证={proof} | 提交时间={o['paid_at'][:19]}"
            )
        return 0

    if cmd == "confirm":
        if len(argv) < 3:
            print("用法：ledger_admin.py confirm <订单号> [--force]")
            return 2
        force = "--force" in argv[2:]
        args = [a for a in argv[2:] if a != "--force"]
        if not args:
            print("用法：ledger_admin.py confirm <订单号> [--force]")
            return 2
        order_id = args[0].strip()
        try:
            order, bal, newly = get_order_store().confirm_order(order_id, force=force)
            if newly:
                print(
                    f"确认入账成功：{order['order_id']}（+¥{order['amount_cny']:.2f}），"
                    f"用户当前可用余额 {_fmt_cny(bal['available_micro_cny'])}"
                )
            else:
                print(
                    f"订单 {order['order_id']} 此前已入账（未重复入账），"
                    f"用户当前可用余额 {_fmt_cny(bal['available_micro_cny'])}"
                )
            return 0
        except OrderError as e:
            print(f"操作被拒绝：{e}")
            return 1

    if cmd == "reject":
        if len(argv) < 3:
            print("用法：ledger_admin.py reject <订单号> [原因]")
            return 2
        order_id = argv[2].strip()
        reason = " ".join(argv[3:]).strip() if len(argv) > 3 else ""
        try:
            order = get_order_store().reject_order(order_id, reason)
            print(f"已拒绝订单：{order['order_id']}（原因：{order['reject_reason'] or '无'}）")
            return 0
        except OrderError as e:
            print(f"操作被拒绝：{e}")
            return 1

    # ── 账户余额管理命令（需要传邮箱）──
    if len(argv) < 3:
        print(__doc__)
        return 2

    email = argv[2]
    try:
        user = _resolve_user(email)
    except ValueError as e:
        print(f"错误：{e}")
        return 1

    uid = user["id"]
    ledger = get_ledger()

    if cmd == "balance":
        bal = ledger.balance(uid)
        print(f"用户：{user['email']} ({uid})")
        print(f"  总余额：{_fmt_cny(bal['balance_micro_cny'])}")
        print(f"  冻结中：{_fmt_cny(bal['held_micro_cny'])}")
        print(f"  可用额：{_fmt_cny(bal['available_micro_cny'])}")
        if hasattr(ledger, "history"):
            rows = ledger.history(uid, limit=20)
            print(f"最近 {len(rows)} 条流水：")
            for r in rows:
                print(
                    f"  [{r.get('created_at', '')[:19]}] {r.get('kind', ''):7s} "
                    f"余额变动={_fmt_cny(int(r.get('delta_balance', 0))):>10s} "
                    f"冻结变动={_fmt_cny(int(r.get('delta_held', 0))):>10s} "
                    f"来源={r.get('source', '')} 备注={r.get('note', '')}"
                )
        return 0

    if cmd in ("topup", "refund"):
        if len(argv) < 4:
            print(f"用法：ledger_admin.py {cmd} <邮箱> <人民币金额> [备注]")
            return 2
        try:
            micro = _parse_cny_to_micro(argv[3])
        except ValueError as e:
            print(f"错误：{e}")
            return 2
        if cmd == "topup" and micro < min_topup_micro():
            print(f"错误：单次充值不能低于 {_fmt_cny(min_topup_micro())}")
            return 2
        note = " ".join(argv[4:]).strip() if len(argv) > 4 else ""
        idem = f"manual:{cmd}:{uid}:{uuid.uuid4().hex}"
        try:
            if cmd == "topup":
                bal = ledger.topup(uid, micro, idem, source="manual", note=note)
                print(f"充值成功：{user['email']} +{_fmt_cny(micro)}（备注：{note or '无'}），当前可用余额 {_fmt_cny(bal['available_micro_cny'])}")
            else:
                bal = ledger.refund(uid, micro, idem, source="manual", note=note)
                print(f"扣回成功：{user['email']} -{_fmt_cny(micro)}（备注：{note or '无'}），当前可用余额 {_fmt_cny(bal['available_micro_cny'])}")
            return 0
        except LedgerError as e:
            print(f"操作被拒绝：{e}")
            return 1

    print(__doc__)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
