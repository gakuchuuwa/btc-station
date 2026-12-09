"""
AI 策略模板约束：通用策略模板（strategies/GenericTemplate.py）的槽位 schema、严格校验与代码渲染。

AI 只能返回一个 JSON 对象，填写这里声明的槽位；任何未知字段、越界数值、非法枚举或夹带代码的输出一律拒绝。
自由代码路径只保留给登录用户在编辑器里手动编写，AI 输出永远走这里。
"""
import json
import os
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

TEMPLATE_ID = "GenericTemplate"
TEMPLATE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "strategies", f"{TEMPLATE_ID}.py")

ALLOWED_TIMEFRAMES = ("15m", "1h", "4h", "1d")
DirectionMode = Literal["long_only", "short_only", "both"]
EntryType = Literal["ma_cross", "channel_breakout", "rsi", "bollinger"]
MaType = Literal["SMA", "EMA"]
BbMode = Literal["breakout", "reversion"]

# AI 输出的最大字节数（防止超长输出夹带内容）
MAX_AI_OUTPUT_CHARS = 20000


def _f(default, ge, le, desc):
    return Field(default, ge=ge, le=le, description=f"{desc}（范围 {ge}~{le}，默认 {default}）")


class GenericSlots(BaseModel):
    """通用策略模板的全部可调槽位。字段名与模板里的 p.get("参数名", 默认值) 一一对应。"""
    model_config = ConfigDict(extra="forbid", strict=True)

    # 方向与入场方式
    direction: DirectionMode = Field("both", description="交易方向：long_only=只做多，short_only=只做空，both=多空都做")
    entry_type: EntryType = Field(
        "ma_cross",
        description="入场方式（四选一）：ma_cross=均线交叉，channel_breakout=通道突破，rsi=RSI超买超卖，bollinger=布林带",
    )

    # 均线交叉参数
    ma_type: MaType = Field("EMA", description="均线类型：SMA 或 EMA（仅 entry_type=ma_cross 生效）")
    fast_period: int = _f(20, 2, 200, "快均线周期，必须小于慢均线周期")
    slow_period: int = _f(60, 5, 500, "慢均线周期")

    # 通道突破参数
    channel_period: int = _f(55, 5, 300, "通道突破回看 K 线根数（N 根最高价/最低价）")

    # RSI 参数
    rsi_period: int = _f(14, 2, 100, "RSI 计算周期")
    rsi_lower: float = _f(30.0, 5.0, 49.0, "RSI 超卖买入阈值，必须小于超买阈值")
    rsi_upper: float = _f(70.0, 51.0, 95.0, "RSI 超买卖出/做空阈值")

    # 布林带参数
    bb_period: int = _f(20, 5, 200, "布林带中轨周期")
    bb_std: float = _f(2.0, 0.5, 5.0, "布林带标准差倍数")
    bb_mode: BbMode = Field("breakout", description="布林带模式：breakout=突破上轨做多/跌破下轨做空，reversion=跌破下轨做多/突破上轨做空")

    # 可选趋势过滤
    use_trend_filter: bool = Field(False, description="是否启用长均线趋势过滤（收盘在长均线之上才做多、之下才做空）")
    trend_ma_period: int = _f(200, 20, 600, "趋势过滤长均线（EMA）周期")

    # 出场与风控
    atr_period: int = _f(14, 5, 100, "ATR 计算周期")
    atr_sl_mult: float = _f(2.0, 0.5, 10.0, "ATR 初始止损倍数（同时用于计算止损距离与仓位）")
    use_trailing_stop: bool = Field(True, description="是否启用 ATR 追踪止损")
    atr_trail_mult: float = _f(2.5, 0.5, 15.0, "ATR 追踪止损倍数")
    use_tp_r: bool = Field(False, description="是否启用按 R 倍数止盈")
    tp_r_mult: float = _f(3.0, 0.5, 20.0, "止盈 R 倍数（相对初始止损距离）")
    exit_on_reverse: bool = Field(True, description="出现反向入场信号时是否平仓")

    # 仓位管理
    risk_percent: float = _f(2.0, 0.1, 5.0, "单笔风险占当前权益百分比（%）")
    max_leverage: float = _f(3.0, 0.5, 10.0, "最大名义杠杆上限")
    initial_capital: float = _f(10000.0, 1000.0, 1000000.0, "回测初始本金（USDT）")

    @model_validator(mode="after")
    def _cross_checks(self):
        if self.fast_period >= self.slow_period:
            raise ValueError("fast_period 必须小于 slow_period")
        if self.rsi_lower >= self.rsi_upper:
            raise ValueError("rsi_lower 必须小于 rsi_upper")
        return self


_CODE_PATTERNS = [
    re.compile(r"```"),
    re.compile(r"\bdef\s+\w+\s*\("),
    re.compile(r"^\s*(import|from)\s+\w+", re.M),
    re.compile(r"\b(exec|eval|__import__|compile|open)\s*\("),
    re.compile(r"\blambda\b"),
    re.compile(r"__\w+__"),
]


class AIStrategyOutput(BaseModel):
    """AI 必须返回的唯一结构。"""
    model_config = ConfigDict(extra="forbid", strict=True)

    action: Literal["fill_template", "answer_only"] = Field(
        description="fill_template=按用户描述填写模板参数并回测；answer_only=只回答问题，params 原样给默认值",
    )
    reply: str = Field(max_length=1500, description="给用户的中文说明，不得包含任何代码")
    timeframe: Literal["15m", "1h", "4h", "1d"] = Field(description="回测 K 线周期")
    params: GenericSlots

    @model_validator(mode="after")
    def _no_free_code(self):
        for pat in _CODE_PATTERNS:
            if pat.search(self.reply):
                raise ValueError("reply 中夹带了代码，AI 只能填写模板参数，不能输出代码")
        return self


class TemplateViolation(ValueError):
    """AI 输出越界 / 格式错误。message 为中文，可直接回传给 AI 修正或展示给用户。"""


def parse_ai_output(text: str) -> AIStrategyOutput:
    """严格解析 AI 输出：必须是单个 JSON 对象，且完全符合 AIStrategyOutput。"""
    if not text or not text.strip():
        raise TemplateViolation("AI 没有返回内容")
    if len(text) > MAX_AI_OUTPUT_CHARS:
        raise TemplateViolation(f"AI 输出超长（{len(text)} 字符）")
    try:
        data = json.loads(text)
    except json.JSONDecodeError as e:
        raise TemplateViolation(f"AI 输出不是合法 JSON：{e.msg}（第 {e.lineno} 行）")
    if not isinstance(data, dict):
        raise TemplateViolation("AI 输出必须是 JSON 对象")
    try:
        return AIStrategyOutput.model_validate(data)
    except ValidationError as e:
        problems = []
        for err in e.errors()[:8]:
            loc = ".".join(str(x) for x in err.get("loc", ()))
            problems.append(f"{loc or '(根)'}: {err.get('msg')}")
        raise TemplateViolation("模板参数校验失败：" + "；".join(problems))


def validate_slots(params: dict) -> GenericSlots:
    """手动/接口传入的模板参数校验（允许只给部分字段，其余取默认）。"""
    try:
        return GenericSlots.model_validate(params or {})
    except ValidationError as e:
        raise TemplateViolation("模板参数校验失败：" + "；".join(
            f"{'.'.join(str(x) for x in err.get('loc', ()))}: {err.get('msg')}" for err in e.errors()[:8]
        ))


# ── 给 Claude 结构化输出用的 JSON Schema ─────────────────────────────────────
# 结构化输出不支持 minimum/maximum 等数值约束，也限制可选字段数量，
# 所以这里把范围写进 description、所有字段都设为 required，范围由上面的 pydantic 严格复核。

def _strip(schema):
    if isinstance(schema, dict):
        out = {}
        for k, v in schema.items():
            if k in ("minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "maxLength", "minLength", "title", "default"):
                continue
            out[k] = _strip(v)
        if out.get("type") == "object" and "properties" in out:
            out["required"] = list(out["properties"].keys())
            out["additionalProperties"] = False
        return out
    if isinstance(schema, list):
        return [_strip(x) for x in schema]
    return schema


def api_json_schema() -> dict:
    """生成发给 Claude output_config.format 的 schema（内联 $defs，去掉不支持的约束）。"""
    schema = AIStrategyOutput.model_json_schema()
    defs = schema.pop("$defs", {})

    def _inline(node):
        if isinstance(node, dict):
            if "$ref" in node:
                name = node["$ref"].split("/")[-1]
                merged = {**_inline(defs[name]), **{k: v for k, v in node.items() if k != "$ref"}}
                return merged
            return {k: _inline(v) for k, v in node.items()}
        if isinstance(node, list):
            return [_inline(x) for x in node]
        return node

    return _strip(_inline(schema))


def slot_reference_text() -> str:
    """系统提示词里的槽位说明表（字段 / 类型 / 范围 / 默认值）。"""
    lines = []
    for name, f in GenericSlots.model_fields.items():
        desc = f.description or ""
        if "默认" not in desc:  # 数值字段的说明里已带范围和默认值；开关和选项字段要补上，否则 AI 会自己猜（Haiku 会全关）
            d = f.default
            desc += f"（默认 {'开启 true' if d is True else '关闭 false' if d is False else d}）"
        lines.append(f"- {name}: {desc}")
    return "\n".join(lines)


# ── 代码渲染：把校验后的参数写回模板的 p.get 默认值 ──────────────────────────

def load_template_code() -> str:
    with open(TEMPLATE_PATH, "r", encoding="utf-8") as f:
        return f.read()


def render_code(slots: GenericSlots) -> str:
    """把模板里每个 p.get("槽位名", 默认值) 的默认值替换成校验后的值，得到可直接回测的完整代码。"""
    code = load_template_code()
    for name, value in slots.model_dump().items():
        literal = repr(value) if not isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        pattern = re.compile(r'(p\.get\("' + re.escape(name) + r'",\s*)("[^"\n]*"|[^()\n]+?)(\))')
        code, count = pattern.subn(lambda m: m.group(1) + literal + m.group(3), code, count=1)
        if count != 1:
            raise RuntimeError(f"模板中找不到槽位 {name}，模板与 schema 不一致")
    return code
