"""
AI 策略模板约束：Pattern 4H 模板（strategies/Pattern4HTemplate.py）的槽位 schema、严格校验与代码渲染。

AI 只能返回一个 JSON 对象，填写这里声明的槽位；任何未知字段、越界数值、非法枚举或夹带代码的输出一律拒绝。
自由代码路径只保留给登录用户在编辑器里手动编写，AI 输出永远走这里。
"""
import json
import os
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

TEMPLATE_ID = "Pattern4HTemplate"
TEMPLATE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "strategies", f"{TEMPLATE_ID}.py")

ALLOWED_TIMEFRAMES = ("15m", "1h", "4h", "1d")
AddMode = Literal["追踪激活即加", "突破前高才加", "转P1(空P4)才加", "不加仓"]
MaType = Literal["RMA", "SMA", "EMA", "WMA", "VWMA"]

# AI 输出的最大字节数（防止超长输出夹带内容）
MAX_AI_OUTPUT_CHARS = 20000


def _f(default, ge, le, desc):
    return Field(default, ge=ge, le=le, description=f"{desc}（范围 {ge}~{le}，默认 {default}）")


class Pattern4HSlots(BaseModel):
    """Pattern 4H 模板的全部可调槽位。字段名与模板里的 p.get("参数名", 默认值) 一一对应。"""
    model_config = ConfigDict(extra="forbid", strict=True)

    # 形态开关
    enable_p1_long: bool = Field(True, description="P1 多头排列突破做多")
    enable_p2_long: bool = Field(True, description="P2 回调后 MACD 金叉做多")
    enable_p3_long: bool = Field(True, description="P3 回调后 MACD 金叉做多")
    enable_p4_short: bool = Field(True, description="P4 空头排列跌破做空")
    enable_p5_short: bool = Field(True, description="P5 反弹后 MACD 死叉做空")
    enable_p6_long: bool = Field(True, description="P6 突破做多")
    # 形态仓位倍数
    mult_p1_l: float = _f(1.0, 0.0, 3.0, "P1 做多仓位倍数")
    mult_p2_l: float = _f(1.0, 0.0, 3.0, "P2 做多仓位倍数")
    mult_p3_l: float = _f(1.0, 0.0, 3.0, "P3 做多仓位倍数")
    mult_p4_s: float = _f(1.0, 0.0, 3.0, "P4 做空仓位倍数")
    mult_p5_s: float = _f(1.0, 0.0, 3.0, "P5 做空仓位倍数")
    mult_p6_l: float = _f(1.0, 0.0, 3.0, "P6 做多仓位倍数")
    # 突破通道 / SSL 通道
    system2_period: int = _f(144, 24, 400, "S2 唐奇安突破周期（K线根数）")
    ma1_length: int = _f(144, 10, 600, "SSL 通道1（短）均线周期")
    ma1_type: MaType = Field("RMA", description="SSL 通道1 均线类型")
    ma3_length: int = _f(576, 20, 1500, "SSL 通道2（长）均线周期，必须大于通道1")
    ma3_type: MaType = Field("RMA", description="SSL 通道2 均线类型")
    # MACD / OBV
    macd_fast: int = _f(13, 2, 50, "MACD 快线周期，必须小于慢线")
    macd_slow: int = _f(21, 3, 100, "MACD 慢线周期")
    macd_signal: int = _f(8, 2, 50, "MACD 信号线周期")
    enable_obv_filter: bool = Field(True, description="非对称 OBV 过滤 MACD 接力单")
    obv_length: int = _f(13, 2, 100, "OBV 振荡器 EMA 周期")
    enable_obv_breakout_exempt: bool = Field(True, description="突破信号（P1/P4/P6）豁免 OBV")
    # 资金管理
    base_risk_percent: float = _f(5.0, 0.1, 10.0, "每笔基础风险占本金百分比")
    real_capital: float = _f(20000.0, 1000.0, 1000000.0, "计算仓位用的固定本金（USDT）")
    # 加仓 P7
    pyramid_enable: bool = Field(True, description="启用加仓")
    pyramid_max_count_long: int = _f(1, 0, 1, "多头最大加仓次数")
    pyramid_max_count_short: int = _f(0, 0, 1, "空头最大加仓次数")
    add_mode_p1: AddMode = Field("追踪激活即加", description="P1 底仓加仓方式")
    add_mode_p2: AddMode = Field("转P1(空P4)才加", description="P2 底仓加仓方式")
    add_mode_p3: AddMode = Field("追踪激活即加", description="P3 底仓加仓方式")
    add_mode_p4: AddMode = Field("突破前高才加", description="P4 底仓加仓方式（空）")
    add_mode_p5: AddMode = Field("不加仓", description="P5 底仓加仓方式（空）")
    add_mode_p6: AddMode = Field("追踪激活即加", description="P6 底仓加仓方式")
    mult_p7: float = _f(1.7, 0.0, 3.0, "P7 加仓仓位倍数")
    # 价格止损
    enable_realtime_stop: bool = Field(True, description="启用盘中百分比止损")
    realtime_stop_percent: float = _f(4.0, 1.0, 10.0, "盘中止损比例（%）")
    enable_add_cap: bool = Field(True, description="加仓后全仓亏损封顶")
    add_cap_r: float = _f(2.25, 0.5, 5.0, "加仓后全仓最大亏损（倍 R）")
    enable_base_cap: bool = Field(True, description="底仓亏损封顶")
    base_cap_r: float = _f(2.0, 0.5, 5.0, "底仓最大亏损（倍 R）")
    enable_pre_stop: bool = Field(True, description="入场/加仓当根预挂止损")
    # ATR 止损 / 追踪
    atr_period: int = _f(55, 5, 200, "ATR 周期")
    atr_mult_init: float = _f(2.0, 0.5, 10.0, "ATR 初始止损倍数（也决定仓位大小）")
    atr_mult_long_trail: float = _f(11.0, 0.5, 20.0, "多头 ATR 追踪止损倍数")
    atr_mult_short_trail: float = _f(3.0, 0.5, 20.0, "空头 ATR 追踪止损倍数")
    enable_trailing_stop: bool = Field(True, description="启用追踪止损")
    profit_atr_mult_long: float = _f(4.0, 0.5, 20.0, "多头追踪止损激活所需浮盈（ATR 倍数）")
    profit_atr_mult_short: float = _f(5.0, 0.5, 20.0, "空头追踪止损激活所需浮盈（ATR 倍数）")
    use_breakeven: bool = Field(True, description="激活追踪时保本止损")
    # 形态切换 / 通道离场
    enable_p1_switch_exit: bool = Field(True, description="持多到过 P1 后形态切换平多")
    enable_p4_switch_exit: bool = Field(True, description="持空到过 P4 后形态切换平空")
    switch_exit_min_days: int = _f(1, 0, 30, "形态切换平仓的最短持仓天数")
    enable_channel_exit: bool = Field(True, description="通道反向突破平仓总开关")
    channel_exit_long: bool = Field(True, description="多头收盘跌破 S2 下轨平多")
    channel_exit_short: bool = Field(True, description="空头收盘升破 S2 上轨平空")

    @model_validator(mode="after")
    def _cross_checks(self):
        if self.macd_fast >= self.macd_slow:
            raise ValueError("macd_fast 必须小于 macd_slow")
        if self.ma1_length >= self.ma3_length:
            raise ValueError("ma1_length 必须小于 ma3_length")
        if not any([self.enable_p1_long, self.enable_p2_long, self.enable_p3_long,
                    self.enable_p4_short, self.enable_p5_short, self.enable_p6_long]):
            raise ValueError("至少要启用一个入场形态")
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
        description="fill_template=按用户描述填写模板参数并回测；answer_only=只回答问题，params 原样给默认值")
    reply: str = Field(max_length=1500, description="给用户的中文说明，不得包含任何代码")
    timeframe: Literal["15m", "1h", "4h", "1d"] = Field(description="回测 K 线周期")
    params: Pattern4HSlots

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


def validate_slots(params: dict) -> Pattern4HSlots:
    """手动/接口传入的模板参数校验（允许只给部分字段，其余取默认）。"""
    try:
        return Pattern4HSlots.model_validate(params or {})
    except ValidationError as e:
        raise TemplateViolation("模板参数校验失败：" + "；".join(
            f"{'.'.join(str(x) for x in err.get('loc', ()))}: {err.get('msg')}" for err in e.errors()[:8]))


# ── 给 Claude 结构化输出用的 JSON Schema ─────────────────────────────────────
# 结构化输出不支持 minimum/maximum 等数值约束，也限制可选字段数量（≤24），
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
    for name, f in Pattern4HSlots.model_fields.items():
        lines.append(f"- {name}: {f.description}")
    return "\n".join(lines)


# ── 代码渲染：把校验后的参数写回模板的 p.get 默认值 ──────────────────────────

def load_template_code() -> str:
    with open(TEMPLATE_PATH, "r", encoding="utf-8") as f:
        return f.read()


def render_code(slots: Pattern4HSlots) -> str:
    """把模板里每个 p.get("槽位名", 默认值) 的默认值替换成校验后的值，得到可直接放进编辑器的完整代码。"""
    code = load_template_code()
    for name, value in slots.model_dump().items():
        literal = repr(value) if not isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        pattern = re.compile(r'(p\.get\("' + re.escape(name) + r'",\s*)("[^"\n]*"|[^()\n]+?)(\))')
        code, count = pattern.subn(lambda m: m.group(1) + literal + m.group(3), code, count=1)
        if count != 1:
            raise RuntimeError(f"模板中找不到槽位 {name}，模板与 schema 不一致")
    return code
