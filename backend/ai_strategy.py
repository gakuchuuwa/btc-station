"""
AI 策略生成 + 自动回测闭环（Claude）。
  POST /api/ai/strategy-chat  —— AI 只输出模板参数 JSON → 严格校验 → 渲染模板代码 → 沙箱回测 → 返回指标；
                                 解析/校验/回测失败把错误回传给 AI 自动修复，最多 2 次，之后给中文兜底提示。
  POST /api/ai/report         —— 对回测指标生成中文分析报告（流式文本）。
两个接口都要求登录、计每日次数，并在每次调用 Claude 前冻结额度、按真实 usage 扣费。
"""
import json
import logging
import os
import uuid
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, field_validator

import claude_adapter
import usage_limits
from api_v31 import current_user
from ledger import LedgerError, estimate_hold, get_ledger, upstream_cost, with_markup
from sandbox_runner import SandboxError, run_in_sandbox
from strategy_template import (TemplateViolation, api_json_schema, parse_ai_output, render_code,
                               slot_reference_text)
from timeframes import ALLOWED_TIMEFRAMES

logger = logging.getLogger(__name__)
router = APIRouter()

MAX_REPAIRS = 2


def _max_tokens() -> int:
    return int(os.environ.get("AI_MAX_OUTPUT_TOKENS", "8000"))


STRATEGY_SYSTEM = """你是 BTC Station（quant-lab.org）的策略参数助手。平台只有一个策略模板：Pattern 4H ATR 动态仓位策略（BTC/USDT 永续）。
你的唯一工作：把用户用自然语言描述的想法，翻译成这个模板的参数，并返回一个严格符合 JSON schema 的对象。

模板逻辑（不可修改，只能调参数）：
- 两条 SSL 通道（短通道 ma1、长通道 ma3）+ 通道大小关系划分 6 种形态：
  P1 多头排列→收盘突破 S2 上轨做多；P2/P3 回调→先跌破 S2 下轨就绪，再 MACD 金叉做多；
  P4 空头排列→收盘跌破 S2 下轨做空；P5 反弹→在 P5/P6 突破上轨就绪后，MACD 死叉做空；P6→突破上轨做多；P7=加仓。
- 非对称 OBV 过滤 MACD 接力单；仓位 = 本金 × 风险% × 形态倍数 ÷ (ATR × 初始止损倍数)。
- 出场：ATR 初始/追踪止损、盘中百分比止损与 R 封顶、形态切换平仓、通道反向突破平仓。
- 成交规则：信号 K 线收盘确认，下一根 K 线开盘成交；不使用未来数据；手续费 0.1%、滑点固定。

可调参数（字段名：含义（范围，默认值））：
{slots}

规则：
1. 只返回 JSON 对象，字段必须齐全；数值必须在给定范围内；不认识的需求不要硬塞，改在 reply 里说明做不到。
2. reply 用中文简要说明你改了哪些参数、为什么；reply 里绝对不能出现任何代码、import、函数定义或代码块。
3. 不给任何买卖建议、收益承诺或行情预测；回测结果不代表未来收益。
4. 用户只是提问、不需要改参数时，action 用 answer_only，params 保持当前值。
5. timeframe 只能是 15m / 1h / 4h / 1d；模板按 4 小时设计，其他周期下周期类参数按 K 线根数计算，要在 reply 里提醒。
6. 收到"校验失败"或"回测报错"的反馈时，修正参数后重新返回完整 JSON。
"""

REPORT_SYSTEM = """你是专业的量化分析师，审阅 BTC Station 的 VectorBT 回测报告。
- 一律用中文，分四节：## 策略摘要 ## 盈利能力分析 ## 风险评估 ## 改进建议
- 直接、批判，不说空话；数字格式清晰（如 "+12.34%"、"最大回撤 -8.12%"）。
- 不给买卖建议、不承诺收益，提醒回测不代表未来表现。
"""


class ChatMsg(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(max_length=8000)


class StrategyChatRequest(BaseModel):
    messages: list[ChatMsg] = Field(min_length=1, max_length=40)
    timeframe: str = "4h"
    auto_backtest: bool = True

    @field_validator("timeframe")
    @classmethod
    def _tf(cls, v):
        if v not in ALLOWED_TIMEFRAMES:
            raise ValueError("只允许 15m / 1h / 4h / 1d")
        return v


class ReportRequest(BaseModel):
    metrics: dict


def _sse(obj) -> str:
    return f"data: {json.dumps(obj, ensure_ascii=False)}\n\n"


def _normalize(messages: list[dict]) -> list[dict]:
    """只保留最近 20 条，合并相邻同角色消息，保证以 user 开头（Messages API 要求）。"""
    out: list[dict] = []
    for m in messages[-20:]:
        text = (m["content"] or "").strip()[:4000]
        if not text:
            continue
        if out and out[-1]["role"] == m["role"]:
            out[-1]["content"] += "\n\n" + text
        else:
            out.append({"role": m["role"], "content": text})
    while out and out[0]["role"] != "user":
        out.pop(0)
    return out


async def _billed_stream(user_id, adapter, *, system, messages, endpoint, json_schema=None):
    """冻结 → 调 Claude（流式）→ 按真实 usage 结算。yield ("delta", t) …… ("done", final, balance, charged)。"""
    ledger = get_ledger()
    max_tokens = _max_tokens()
    est_in = await adapter.count_input_tokens(system, messages)
    if est_in is None:  # 计数接口不可用：按字符数保守估计（中文约 1 字 1 token）
        est_in = len(system) + len(json.dumps(messages, ensure_ascii=False)) + (len(json.dumps(json_schema)) if json_schema else 0)
    amount = estimate_hold(adapter.model, est_in, max_tokens)
    hold_id = await run_in_threadpool(ledger.hold, user_id, amount, f"hold:{uuid.uuid4()}")
    final = None
    try:
        async for kind, val in adapter.stream(system=system, messages=messages, max_tokens=max_tokens, json_schema=json_schema):
            if kind == "delta":
                yield ("delta", val)
            else:
                final = val
    except BaseException as e:
        await run_in_threadpool(ledger.release, hold_id, f"{type(e).__name__}: {e}")
        raise
    if final is None:
        await run_in_threadpool(ledger.release, hold_id, "no final message")
        raise RuntimeError("AI 没有返回完整结果")
    cost = upstream_cost(adapter.model, final["usage"])
    charge = with_markup(cost)
    call = {"endpoint": endpoint, "model": adapter.model, **final["usage"],
            "upstream_cost_micro_usd": cost, "request_id": final.get("request_id")}
    balance = await run_in_threadpool(ledger.settle, hold_id, charge, call)
    yield ("done", final, balance, charge)


def _metric_summary(m: dict) -> dict:
    keys = ("total_return_pct", "net_profit_pct", "max_drawdown_pct", "closed_max_drawdown_pct", "win_rate_pct",
            "total_trades", "profit_factor", "sharpe_ratio", "initial_capital", "final_value")
    return {k: m.get(k) for k in keys if k in m}


async def _strategy_events(user_id: str, req: StrategyChatRequest):
    try:
        adapter = claude_adapter.get_adapter()
    except claude_adapter.ClaudeNotConfigured as e:
        yield _sse({"type": "error", "message": str(e)})
        return
    convo = _normalize([m.model_dump() for m in req.messages])
    if not convo:
        yield _sse({"type": "error", "message": "消息为空"})
        return
    convo[-1]["content"] += f"\n\n（当前图表周期：{req.timeframe}）"
    system = STRATEGY_SYSTEM.format(slots=slot_reference_text())
    schema = api_json_schema()
    last_err = "未知错误"

    for attempt in range(MAX_REPAIRS + 1):
        if attempt:
            yield _sse({"type": "repair", "attempt": attempt, "reason": last_err[:500]})
        yield _sse({"type": "status", "text": "AI 正在生成策略参数…" if not attempt else f"AI 正在自动修正（第 {attempt} 次）…"})
        final = None
        try:
            async for item in _billed_stream(user_id, adapter, system=system, messages=convo,
                                             endpoint="strategy-chat", json_schema=schema):
                if item[0] == "done":
                    _, final, balance, charge = item
                    yield _sse({"type": "billing", "charged_micro_usd": charge, **balance})
        except LedgerError as e:
            yield _sse({"type": "error", "message": str(e)})
            return
        except Exception as e:  # noqa: BLE001  上游故障不做自动修复
            logger.exception("Claude 调用失败")
            last_err = f"AI 服务调用失败（{type(e).__name__}）"
            break

        text = final["text"]
        if final.get("stop_reason") == "refusal":
            last_err = "AI 拒绝了该请求"
            break
        try:
            out = parse_ai_output(text)
            code = render_code(out.params)
        except TemplateViolation as e:
            last_err = str(e)
            convo += [{"role": "assistant", "content": text[:4000] or "（空）"},
                      {"role": "user", "content": f"你的输出没有通过校验：{e}。请修正后只返回符合 schema 的完整 JSON 对象。"}]
            continue

        yield _sse({"type": "strategy", "action": out.action, "reply": out.reply, "timeframe": out.timeframe,
                    "params": out.params.model_dump(), "code": code})
        if out.action == "answer_only" or not req.auto_backtest:
            return

        yield _sse({"type": "status", "text": f"正在沙箱中回测（{out.timeframe}）…"})
        try:
            usage_limits.consume(user_id, "backtest")
            data = await run_in_threadpool(run_in_sandbox, code, "BTC/USDT:USDT", out.timeframe,
                                           {"_timeframe": out.timeframe, "_strategy_name": "AI 模板策略"})
        except HTTPException as e:
            yield _sse({"type": "error", "message": e.detail})
            return
        except SandboxError as e:
            if e.status in (503,):
                yield _sse({"type": "error", "message": str(e)})
                return
            last_err = "回测失败：" + str(e)[-800:]
            convo += [{"role": "assistant", "content": text[:4000]},
                      {"role": "user", "content": f"按这组参数回测报错：{str(e)[-800:]}。请调整参数后重新返回完整 JSON。"}]
            continue
        metrics = data.get("metrics", {})
        yield _sse({"type": "backtest", "timeframe": out.timeframe, "metrics": _metric_summary(metrics),
                    "trades": len(data.get("trades") or [])})
        return

    yield _sse({"type": "fallback",
                "message": f"AI 生成的策略未能通过校验/回测，原因：{last_err}，请调整描述后重试"})


@router.post("/ai/strategy-chat")
async def strategy_chat(req: StrategyChatRequest, user_id: str = Depends(current_user)):
    usage_limits.consume(user_id, "ai")

    async def gen():
        async for chunk in _strategy_events(user_id, req):
            yield chunk
        yield "data: [DONE]\n\n"

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@router.post("/ai/report")
async def ai_report(req: ReportRequest, user_id: str = Depends(current_user)):
    usage_limits.consume(user_id, "ai")
    src = req.metrics.get("metrics") if isinstance(req.metrics.get("metrics"), dict) else req.metrics
    flat = {k: v for k, v in list(src.items())[:80]
            if isinstance(v, (int, float, str, bool)) and v is not None and len(str(v)) < 200}
    text = "请分析以下 BTC Station 回测结果并生成专业报告：\n\n" + "\n".join(f"- {k}: {v}" for k, v in flat.items())

    async def gen():
        try:
            adapter = claude_adapter.get_adapter()
            async for item in _billed_stream(user_id, adapter, system=REPORT_SYSTEM,
                                             messages=[{"role": "user", "content": text}], endpoint="report"):
                if item[0] == "delta":
                    yield _sse({"delta": item[1]})
                else:
                    yield _sse({"type": "billing", "charged_micro_usd": item[3], **item[2]})
        except (claude_adapter.ClaudeNotConfigured, LedgerError) as e:
            yield _sse({"error": str(e)})
        except Exception as e:  # noqa: BLE001
            logger.exception("AI 报告失败")
            yield _sse({"error": f"AI 服务调用失败（{type(e).__name__}）"})
        yield "data: [DONE]\n\n"

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
