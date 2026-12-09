"""收款与余额接口（全部要求登录）：
- GET  /api/billing/balance               查询余额
- GET  /api/billing/methods               查询已配置的付款方式与最低充值额
- POST /api/billing/orders                创建充值订单
- GET  /api/billing/orders                列出当前用户自己的充值订单
- GET  /api/billing/orders/{order_id}     查询单条订单（仅本人）
- POST /api/billing/orders/{order_id}/paid 客户标记已付款（加密货币必填交易哈希）
- POST /api/billing/orders/{order_id}/cancel 客户取消自己的待付款订单
- GET  /api/billing/qr/{method}           获取收款码图片（需登录）
"""
import logging
import mimetypes
import os

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field

from api_v31 import current_user
from billing_orders import (
    MAX_TOPUP_CNY,
    OrderError,
    get_configured_methods,
    get_order_store,
    get_qr_file_path,
)
from ledger import LedgerError, fx_info, get_ledger, min_topup_micro

logger = logging.getLogger(__name__)
router = APIRouter()


class CreateOrderRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    amount_cny: float = Field(gt=0)
    method: str = Field(min_length=1, max_length=32)


class MarkPaidRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    txid: str = Field(default="", max_length=128)
    note: str = Field(default="", max_length=200)


@router.get("/billing/balance")
async def billing_balance(user_id: str = Depends(current_user)):
    try:
        return await run_in_threadpool(get_ledger().balance, user_id)
    except LedgerError as e:
        raise HTTPException(503, str(e))


@router.get("/billing/methods")
async def billing_methods(user_id: str = Depends(current_user)):
    return {
        "min_topup_cny": round(min_topup_micro() / 1_000_000, 2),
        "max_topup_cny": float(MAX_TOPUP_CNY),
        "methods": get_configured_methods(),
        **fx_info(),
    }


@router.post("/billing/orders")
async def billing_create_order(req: CreateOrderRequest, user_id: str = Depends(current_user)):
    try:
        return await run_in_threadpool(get_order_store().create_order, user_id, req.amount_cny, req.method)
    except OrderError as e:
        raise HTTPException(e.status_code, str(e))


@router.get("/billing/orders")
async def billing_list_orders(user_id: str = Depends(current_user)):
    items = await run_in_threadpool(get_order_store().list_user_orders, user_id)
    return {"items": items}


@router.get("/billing/orders/{order_id}")
async def billing_get_order(order_id: str, user_id: str = Depends(current_user)):
    try:
        return await run_in_threadpool(get_order_store().get_user_order, user_id, order_id)
    except OrderError as e:
        raise HTTPException(e.status_code, str(e))


@router.post("/billing/orders/{order_id}/paid")
async def billing_mark_paid(order_id: str, req: MarkPaidRequest, user_id: str = Depends(current_user)):
    try:
        return await run_in_threadpool(get_order_store().mark_paid, user_id, order_id, req.txid, req.note)
    except OrderError as e:
        raise HTTPException(e.status_code, str(e))


@router.post("/billing/orders/{order_id}/cancel")
async def billing_cancel_order(order_id: str, user_id: str = Depends(current_user)):
    try:
        return await run_in_threadpool(get_order_store().cancel_order, user_id, order_id)
    except OrderError as e:
        raise HTTPException(e.status_code, str(e))


@router.get("/billing/qr/{method}")
async def billing_qr_image(method: str, user_id: str = Depends(current_user)):
    path = get_qr_file_path(method)
    if path is None:
        raise HTTPException(404, "收款码未配置")
    mime, _ = mimetypes.guess_type(str(path))
    if not mime or not mime.startswith("image/"):
        mime = "image/png"
    try:
        data = path.read_bytes()
    except OSError:
        raise HTTPException(404, "收款码不可用")
    return Response(content=data, media_type=mime, headers={"Cache-Control": "private, max-age=300"})
