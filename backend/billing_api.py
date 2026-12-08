"""收款接口占位（第一期不接真实支付）：余额查询、充值入口占位、Stripe webhook 骨架。"""
import hashlib
import hmac
import json
import logging
import os
import time

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool

from api_v31 import current_user
from ledger import LedgerError, get_ledger

logger = logging.getLogger(__name__)
router = APIRouter()


@router.get("/billing/balance")
async def billing_balance(user_id: str = Depends(current_user)):
    try:
        return await run_in_threadpool(get_ledger().balance, user_id)
    except LedgerError as e:
        raise HTTPException(503, str(e))


@router.post("/billing/topup")
async def billing_topup(user_id: str = Depends(current_user)):
    """TODO: 创建 Stripe Checkout Session（一次性付款充值包），metadata 带 user_id 与 amount_micro_usd。"""
    raise HTTPException(501, "充值功能尚未开放")


def verify_stripe_signature(payload: bytes, sig_header: str, secret: str, tolerance: int = 300) -> None:
    """按 Stripe 文档校验 Stripe-Signature（t=时间戳, v1=HMAC-SHA256(secret, f"{t}.{payload}")）。"""
    parts = dict(p.split("=", 1) for p in (sig_header or "").split(",") if "=" in p)
    ts = parts.get("t")
    sigs = [v for k, v in (p.split("=", 1) for p in (sig_header or "").split(",") if "=" in p) if k == "v1"]
    if not ts or not sigs:
        raise HTTPException(400, "缺少 Stripe 签名")
    if abs(time.time() - int(ts)) > tolerance:
        raise HTTPException(400, "Stripe 签名已过期")
    expected = hmac.new(secret.encode(), f"{ts}.".encode() + payload, hashlib.sha256).hexdigest()
    if not any(hmac.compare_digest(expected, s) for s in sigs):
        raise HTTPException(400, "Stripe 签名无效")


@router.post("/billing/webhook")
async def stripe_webhook(request: Request):
    secret = os.environ.get("STRIPE_WEBHOOK_SECRET", "").strip()
    if not secret:
        raise HTTPException(503, "Stripe webhook 未配置")
    payload = await request.body()
    verify_stripe_signature(payload, request.headers.get("stripe-signature", ""), secret)
    event = json.loads(payload)
    # TODO（接真实支付时）：checkout.session.completed → get_ledger().topup(user_id, amount, idem=event["id"])
    logger.info("[Stripe] 收到事件 %s（占位，未入账）", event.get("type"))
    return {"received": True, "handled": False}
