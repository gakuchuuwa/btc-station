"""
AI 策略生成 + 自动回测闭环（Claude）。
  POST /api/ai/strategy-chat  —— AI 只输出模板参数 JSON → 严格校验 → 渲染模板代码 → 沙箱回测 → 返回指标；
                                 解析/校验/回测失败把错误回传给 AI 自动修复，最多 2 次，之后给中文兜底提示。
  POST /api/ai/report         —— 对回测指标生成中文分析报告（流式文本）。
两个接口都要求登录、计每日次数，并在每次调用 Claude 前冻结额度、按真实 usage 扣费。
"""
import asyncio
import json
import logging
import math
import re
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
from ledger import PRICES, LedgerError, estimate_hold, get_ledger, record_unsettled, upstream_cost, with_markup
from sandbox_runner import SandboxError, run_in_sandbox
from strategy_template import (GenericSlots, TemplateViolation, api_json_schema, parse_ai_output, render_code,
                               slot_reference_text)
from timeframes import ALLOWED_TIMEFRAMES

logger = logging.getLogger(__name__)
router = APIRouter()

MAX_REPAIRS = 2


def _max_tokens() -> int:
    return int(os.environ.get("AI_MAX_OUTPUT_TOKENS", "8000"))


STRATEGY_SYSTEM = """你是 BTC Station（quant-lab.org）的通用比特币量化策略助手（标的：BTC/USDT 永续）。
你的唯一工作：把用户用自然语言描述的交易想法，翻译成通用策略模板的参数，并返回一个严格符合 JSON schema 的对象。

通用模板支持的组件（仅限以下公开常见组件，不支持加仓）：
1. 方向：只做多（long_only）、只做空（short_only）、多空都做（both）。
2. 入场方式（四选一）：
   - ma_cross：均线交叉（SMA 或 EMA，快均线上穿慢均线做多，下穿做空）
   - channel_breakout：通道突破（收盘突破过去 N 根最高价做多，跌破过去 N 根最低价做空）
   - rsi：RSI 超买超卖（下穿超卖阈值做多，上穿超买阈值做空）
   - bollinger：布林带（breakout=突破上轨做多/跌破下轨做空；reversion=跌破下轨做多/突破上轨做空）
3. 可选趋势过滤：开启后仅在收盘价高于长均线（EMA）时做多、低于长均线时做空。
4. 出场与风控：ATR 初始止损、ATR 追踪止损（开关与倍数）、按 R 倍数止盈（开关与倍数）、反向信号平仓（开关）。
5. 仓位管理：按当前权益的单笔风险百分比（0.1%~5%）与初始止损距离计算仓位（盈利后仓位变大、亏损后变小），受最大杠杆上限约束。
6. 成交规则：信号 K 线收盘确认，下一根 K 线开盘成交；不使用未来数据；手续费 0.1%、固定滑点。

可调参数（字段名：含义（范围，默认值））：
{slots}

规则：
1. 只返回 JSON 对象，字段必须齐全；数值必须在给定范围内。
2. 如果用户提出的需求超出上述通用组件（例如要求加仓、网格马丁、成交量指标、自定义多指标组合或询问不存在的私有规则），必须如实在 reply 里说明当前通用模板不支持该功能，不要硬凑参数，action 设为 answer_only。
3. 当上下文中提供了「当前策略参数」时：
   - 如果用户说“改一下/放宽/收紧/换成/只做多/加上过滤”等修改指令，必须在当前策略参数的基础上修改，用户没有提到的所有其他参数必须严格保持与当前参数完全一致，绝不能擅自重置为默认值；
   - 如果用户只是提问（action 为 answer_only），params 必须原样返回当前策略参数（无当前参数时返回默认值）。
4. 没有「当前策略参数」时（新建策略），用户没提到的参数一律使用上面列出的默认值，不得自行关闭或改动；reply 里只说明用户提到并被你设置的参数，不要罗列其余默认值。
5. reply 用中文简要说明你配置或修改了哪些参数、为什么；reply 里绝对不能出现任何代码、import、函数定义或代码块。
6. 不给任何买卖建议、收益承诺或行情预测；回测结果不代表未来收益。
7. timeframe 只能是 15m / 1h / 4h / 1d；周期类参数均按当前所选 K 线根数计算。
8. 收到“校验失败”或“回测报错”的反馈时，修正参数后重新返回完整 JSON。
"""

REPORT_SYSTEM = """你是专业的量化分析师，审阅 BTC Station 的 VectorBT 回测报告。
- 一律用中文，分四节：## 策略摘要 ## 盈利能力分析 ## 风险评估 ## 改进建议
- 直接、批判，不说空话；数字格式清晰（如 "+12.34%"、"最大回撤 -8.12%"）。
- 不给买卖建议、不承诺收益，提醒回测不代表未来表现。
"""


class ChatMsg(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(max_length=8000)


ModelId = Literal["claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5"]  # 与 claude_adapter.MODELS 一致


class StrategyChatRequest(BaseModel):
    messages: list[ChatMsg] = Field(min_length=1, max_length=40)
    model: ModelId = claude_adapter.DEFAULT_MODEL
    timeframe: str = "4h"
    auto_backtest: bool = True
    current_params: GenericSlots | None = None
    current_timeframe: str | None = None

    @field_validator("timeframe")
    @classmethod
    def _tf(cls, v):
        if v not in ALLOWED_TIMEFRAMES:
            raise ValueError("只允许 15m / 1h / 4h / 1d")
        return v

    @field_validator("current_timeframe")
    @classmethod
    def _cur_tf(cls, v):
        if v is not None and v not in ALLOWED_TIMEFRAMES:
            raise ValueError("只允许 15m / 1h / 4h / 1d")
        return v


class ReportRequest(BaseModel):
    metrics: dict
    model: ModelId = claude_adapter.DEFAULT_MODEL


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
    while out and out[-1]["role"] != "user":  # 必须以用户消息结尾：Sonnet/Haiku 5.5 不接受 assistant 预填
        out.pop()
    return out


_BACKGROUND: set[asyncio.Task] = set()  # 客户断开后仍在跑完并结算的上游调用（防止被垃圾回收）


async def _billed_stream(user_id, adapter, *, system, messages, endpoint, json_schema=None):
    """冻结 → 调 Claude（流式）→ 按真实 usage 结算。yield ("delta", t) …… ("done", final, balance, charged)。

    上游调用放在独立任务里跑：客户中途断开（关页面、点停止）时本生成器被关闭，但任务会把这次调用跑完并按真实
    usage 扣费——上游已经向平台收钱了，不能让断开变成免费使用。最多花到 max_tokens 为止。
    """
    ledger = get_ledger()
    max_tokens = _max_tokens()
    est_in = await adapter.count_input_tokens(system, messages)
    if est_in is None:  # 计数接口不可用：按字符数 × 1.5 保守估计（中文约 1 字 1 token，Haiku 新分词器还要多约 30%）
        est_in = math.ceil((len(system) + len(json.dumps(messages, ensure_ascii=False))) * 1.5)
    if json_schema is not None:  # count_tokens 不含结构化输出的 schema，按字符数补上
        est_in += len(json.dumps(json_schema, ensure_ascii=False))
    amount = estimate_hold(adapter.model, est_in, max_tokens)
    hold_id = await run_in_threadpool(ledger.hold, user_id, amount, f"hold:{uuid.uuid4()}")
    queue: asyncio.Queue = asyncio.Queue()

    async def call_and_settle():
        final = None
        try:
            async for kind, val in adapter.stream(system=system, messages=messages, max_tokens=max_tokens,
                                                  json_schema=json_schema):
                if kind == "delta":
                    queue.put_nowait(("delta", val))
                else:
                    final = val
            if final is None:
                raise RuntimeError("AI 没有返回完整结果")
            cost = upstream_cost(adapter.model, final["usage"])
            charge = with_markup(cost)
            call = {"endpoint": endpoint, "model": adapter.model, **final["usage"],
                    "upstream_cost_micro_usd": cost, "request_id": final.get("request_id")}
        except BaseException as e:
            # 上游没给出完整结果：没有 usage 可结算，释放冻结并通知读端，否则请求会一直挂着
            try:
                await run_in_threadpool(ledger.release, hold_id, f"{type(e).__name__}: {e}")
            except Exception:
                logger.exception("释放冻结失败，hold=%s（下次启动会清理）", hold_id)
            queue.put_nowait(("error", e))
            return
        # 上游已经收了我们的钱：结算失败（多半是数据库被锁）就重试，绝不直接放掉冻结
        err = None
        for wait in (0, 1, 2, 4, 8):
            if wait:
                await asyncio.sleep(wait)
            try:
                balance = await run_in_threadpool(ledger.settle, hold_id, charge, call)
                break
            except Exception as e:
                err = e
        else:
            logger.error("AI 调用已完成但结算连续失败，hold=%s 记入待补扣，下次启动补扣：%s", hold_id, err)
            record_unsettled(hold_id, charge, call)
            queue.put_nowait(("error", LedgerError("扣费暂时失败，系统稍后会按实际用量补扣，请勿重复提交")))
            return
        queue.put_nowait(("done", final, balance, balance.pop("charged_micro_cny", charge)))

    task = asyncio.create_task(call_and_settle())
    _BACKGROUND.add(task)
    task.add_done_callback(_BACKGROUND.discard)
    while True:
        # 兜底超时：正常情况下上游 180 秒超时（含重试）前一定会有 done 或 error
        item = await asyncio.wait_for(queue.get(), timeout=900)
        if item[0] == "error":
            raise item[1]
        yield item
        if item[0] == "done":
            return


def _metric_summary(m: dict) -> dict:
    keys = ("total_return_pct", "net_profit_pct", "max_drawdown_pct", "closed_max_drawdown_pct", "win_rate_pct",
            "total_trades", "profit_factor", "sharpe_ratio", "initial_capital", "final_value")
    return {k: m.get(k) for k in keys if k in m}


async def _strategy_events(user_id: str, req: StrategyChatRequest):
    try:
        adapter = claude_adapter.get_adapter(req.model)
    except claude_adapter.ClaudeNotConfigured as e:
        yield _sse({"type": "error", "message": str(e)})
        return
    convo = _normalize([m.model_dump() for m in req.messages])
    if not convo:
        yield _sse({"type": "error", "message": "消息为空"})
        return
    convo[-1]["content"] += f"\n\n（当前图表周期：{req.timeframe}）"
    if req.current_params is not None:
        cur_tf = req.current_timeframe or req.timeframe
        cur_json = json.dumps(req.current_params.model_dump(), ensure_ascii=False)
        convo[-1]["content"] += (
            f"\n\n【当前策略参数（周期：{cur_tf}，如用户要求修改请在此基础上仅改动提到的参数，其余原样保留；"
            f"如只是答疑请原样返回此参数）】\n{cur_json}"
        )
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
                    yield _sse({"type": "billing", "model": adapter.model, "charged_micro_cny": charge, **balance})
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
        if final.get("stop_reason") == "max_tokens":  # 输出被截断，重试只会再截断再扣钱
            last_err = "AI 输出过长被截断，请把需求说得更简短，或分几步说"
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
                    "params": out.params.model_dump()})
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


@router.get("/ai/models")
async def ai_models():
    """客户可选的模型与人民币单价（每百万 token，已含加价），前端只从这里取价格。"""
    from ledger import cny_per_usd, markup_bps
    k = cny_per_usd() * markup_bps() / 10000
    return {"default": claude_adapter.DEFAULT_MODEL, "models": [
        {"id": mid, **meta, "input_cny_per_mtok": round(PRICES[mid]["input"] * k, 2),
         "output_cny_per_mtok": round(PRICES[mid]["output"] * k, 2),
         **({"price_note": f"单次输入超过 {PRICES[mid]['long_above'] // 10000} 万 token 时整次按 "
                           f"{PRICES[mid]['long']['input'] / PRICES[mid]['input']:g} 倍价计费"}
            if "long" in PRICES[mid] else {})}
        for mid, meta in claude_adapter.MODELS.items()]}


@router.post("/ai/strategy-chat")
async def strategy_chat(req: StrategyChatRequest, user_id: str = Depends(current_user)):
    usage_limits.consume(user_id, "ai")

    async def gen():
        async for chunk in _strategy_events(user_id, req):
            yield chunk
        yield "data: [DONE]\n\n"

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


_METRIC_KEY_RE = re.compile(r"^[a-z][a-z0-9_]{0,40}$")


def _metrics_for_report(src: dict) -> dict:
    """挑出可发给客户解读的指标：只要英文小写字段名 + 数值，客户没法借字段名或文字值往提示词里塞话；
    站内自用的 ftmo_* 字段一律丢掉。"""
    return {k: v for k, v in list(src.items())[:80]
            if isinstance(k, str) and _METRIC_KEY_RE.match(k) and not k.startswith("ftmo")
            and isinstance(v, (int, float)) and not isinstance(v, bool)}


@router.post("/ai/report")
async def ai_report(req: ReportRequest, user_id: str = Depends(current_user)):
    usage_limits.consume(user_id, "ai")
    src = req.metrics.get("metrics") if isinstance(req.metrics.get("metrics"), dict) else req.metrics
    flat = _metrics_for_report(src if isinstance(src, dict) else {})
    text = "请分析以下 BTC Station 回测结果并生成专业报告：\n\n" + "\n".join(f"- {k}: {v}" for k, v in flat.items())

    async def gen():
        try:
            adapter = claude_adapter.get_adapter(req.model)
            async for item in _billed_stream(user_id, adapter, system=REPORT_SYSTEM,
                                             messages=[{"role": "user", "content": text}], endpoint="report"):
                if item[0] == "delta":
                    yield _sse({"delta": item[1]})
                else:
                    yield _sse({"type": "billing", "model": adapter.model, "charged_micro_cny": item[3], **item[2]})
                    final = item[1]
                    if final.get("stop_reason") == "refusal":
                        yield _sse({"error": "AI 拒绝生成这份解读，请换个模型或稍后重试"})
                    elif not (final.get("text") or "").strip():
                        yield _sse({"error": "AI 没有返回解读内容，请重试"})
        except (claude_adapter.ClaudeNotConfigured, LedgerError) as e:
            yield _sse({"error": str(e)})
        except Exception as e:  # noqa: BLE001
            logger.exception("AI 报告失败")
            yield _sse({"error": f"AI 服务调用失败（{type(e).__name__}）"})
        yield "data: [DONE]\n\n"

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
