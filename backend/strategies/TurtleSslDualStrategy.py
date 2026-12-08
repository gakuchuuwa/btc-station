"""
海龟 SSL 6形态 突破 ATR 动态止损策略 — VectorBT 格式
与 Pine 版 20261123BTC4HPINE_突破做多.md 逐笔对齐（参数名、默认值、成交规则一致）。
默认：风险 5%、本金 20000 USDT（实盘模式固定本金）、手续费 0.1%、滑点 50 ticks×0.1、从第一根K线开始回测、不计资金费（与 TV 报告一致）。

规则（不判断牛熊；一个净持仓，只在空仓时开新单；信号K线收盘确认，下一根开盘成交）：
- 入场
  P1/P5/P6（价格在短通道上方）：收盘向上突破 S2 上轨（前144根最高价）→ 做多
  P2/P3（价格在短通道下方）：先收盘跌破 S2 下轨进入就绪（在 P4 里跌破也算），再 MACD 金叉 + OBV 振荡器 > 0 → 做多
  P4（两条通道都空头排列）：收盘向下突破 S2 下轨 → 做空（P4 不做多）
- 仓位：本金 × 风险% × 形态倍数（全部为 1）÷ 初始止损距离；整笔持仓名义价值 ≤ 本金 × 7
- 加仓 P9：默认方案「只P1加（BTC推荐）」= 只给 P1 多单在追踪止损激活（4 ATR）时加 1 次，倍数 1.7（其他方案见 add_preset）；加仓后止损按新均价更新，全仓亏损封顶为 2.25R
- 出场（谁先触发谁生效）
  多单：初始止损 2×ATR（收盘）｜盘中 4% 与 2R 封顶取近者｜浮盈 4×ATR 后保本、11×ATR 追踪｜离开 P1 平仓（满 1 天）｜收盘跌破 S2 下轨
  空单：初始止损 1.5×ATR（收盘）｜盘中 4% 与 2R 封顶取近者｜浮盈 5×ATR 后保本、3×ATR 追踪｜离开 P4 平仓（满 1 天）｜收盘升破 S2 上轨
- 资金费：funding_use_history=1 时按真实历史费率扣除（TV 报告不含资金费）
"""
import pandas as pd
import numpy as np
import vectorbt as vbt


# ── 加仓方案预设：P1~P6 各自的加仓方式（选项文字与 Pine 一致） ─────────────────
ADD_PRESET_P1 = "只P1加（BTC推荐）"
ADD_PRESET_CUSTOM = "自定义（按下方逐形态设置）"
_A, _T, _O = "追踪激活即加", "转P1(空P4)才加", "不加仓"
ADD_PRESETS = {
    ADD_PRESET_P1:   (_A, _O, _O, _O, _O, _O),
    "只P1加+P4空单加": (_A, _O, _O, _A, _O, _O),
    "全形态加":       (_A, _A, _A, _A, _A, _A),
    "多单都等转P1才加": (_A, _T, _T, _O, _T, _T),
}


# ── 工具函数 ──────────────────────────────────────────────────────────────────

def _rma(series: pd.Series, length: int) -> pd.Series:
    """
    严格模拟 Pine Script ta.rma：
    - 前 length-1 根返回 NaN
    - 第 length 根用简单均值（SMA）作为锚点
    - 之后用 alpha=1/length 的指数平滑
    Pandas ewm(adjust=False) 从第1根就开始平滑，冷启动结果与 Pine 不一致。
    """
    alpha = 1.0 / length
    result = np.full(len(series), np.nan)
    vals = series.values
    start = length - 1
    while start < len(vals) and np.isnan(vals[start - length + 1 : start + 1]).any():
        start += 1
    if start >= len(vals):
        return pd.Series(result, index=series.index)
    result[start] = np.nanmean(vals[start - length + 1 : start + 1])
    for j in range(start + 1, len(vals)):
        if np.isnan(vals[j]):
            result[j] = np.nan
        else:
            result[j] = alpha * vals[j] + (1 - alpha) * result[j - 1]
    return pd.Series(result, index=series.index)


def _ssl_channel(high, low, close, length):
    """SSL 通道：返回 (hlv, ssl_up, ssl_down, ma_high, ma_low)。
    ma_high/ma_low 一并返回，供 c1_gt_c2 复用，避免重复计算 RMA。"""
    ma_high = _rma(high, length)
    ma_low = _rma(low, length)

    hlv = pd.Series(np.nan, index=close.index)
    hlv_val = np.nan
    for i in range(len(close)):
        c = close.iloc[i]
        mh = ma_high.iloc[i]
        ml = ma_low.iloc[i]
        if c > mh:
            hlv_val = 1
        elif c < ml:
            hlv_val = -1
        hlv.iloc[i] = hlv_val

    ssl_up = np.where(hlv < 0, ma_low, ma_high)
    ssl_down = np.where(hlv < 0, ma_high, ma_low)
    return (hlv,
            pd.Series(ssl_up, index=close.index),
            pd.Series(ssl_down, index=close.index),
            ma_high,
            ma_low)


def _ema(series: pd.Series, length: int) -> pd.Series:
    """
    严格模拟 Pine Script ta.ema（与 _rma 同构，只是 alpha 不同）：
    - 前 length-1 根返回 NaN
    - 第 length 根用简单均值（SMA）作为锚点
    - 之后用 alpha=2/(length+1) 的指数平滑
    pandas ewm(adjust=False) 直接拿首值起步，裁剪数据后预热路径与 Pine 分叉。
    """
    alpha = 2.0 / (length + 1.0)
    result = np.full(len(series), np.nan)
    vals = series.values.astype(float)
    start = length - 1
    while start < len(vals) and np.isnan(vals[start - length + 1 : start + 1]).any():
        start += 1
    if start >= len(vals):
        return pd.Series(result, index=series.index)
    result[start] = np.nanmean(vals[start - length + 1 : start + 1])
    for j in range(start + 1, len(vals)):
        if np.isnan(vals[j]):
            result[j] = np.nan
        else:
            result[j] = alpha * vals[j] + (1 - alpha) * result[j - 1]
    return pd.Series(result, index=series.index)


def _macd(close, fast, slow, signal):
    """对齐 Pine ta.macd：内部三条线全部使用 Pine 口径的 ta.ema。"""
    macd_line = _ema(close, fast) - _ema(close, slow)
    signal_line = _ema(macd_line, signal)
    return macd_line, signal_line


def _obv_osc(close, volume, length):
    """非对称 OBV 振荡器 —— P2/P3 反转做多这类「逆当前小趋势」入场的量能确认。

    标准 OBV 对每一根下跌 K 线都扣 -volume，在 BTC 的上升趋势里每次回调都扣，
    导致振荡器频繁转负，把趋势中段的 P2/P3 回调买点大量误杀。

    这里改用非对称口径，只认「趋势是否真的走坏」：
        上涨 K 线                      -> +volume
        跌破上一个回调低点              -> -volume
        未跌破前低的普通回调            ->  0
    只在价格真正跌破前低时才关闭 MACD 反转单。

    与 Pine 端 obv_last_nonup 分支逐根等价。
    """
    c = close.values
    v = volume.values
    n = len(c)
    out = np.zeros(n, dtype=float)
    last_nonup = np.nan          # 上一根「非上涨」K 线的收盘价
    for i in range(n):
        ch = (c[i] - c[i - 1]) if i > 0 else np.nan
        if ch > 0:
            out[i] = v[i]
        else:
            out[i] = -v[i] if (not np.isnan(last_nonup) and c[i] < last_nonup) else 0.0
            last_nonup = c[i]
    obv = pd.Series(out, index=close.index).cumsum()
    return obv - _ema(obv, length)


def _bool_param(value, default=False):
    """从 JSON/表单字段传入的布尔参数安全解析。"""
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


# ── 主策略函数 ────────────────────────────────────────────────────────────────

def execute(df, parameters):
    # ── 参数读取 ────────────────────────────────────────────────────────────────
    p = parameters
    system2_period       = int(p.get("system2_period", 144))
    ma1_length           = int(p.get("ma1_length", 144))
    ma3_length           = int(p.get("ma3_length", 576))
    macd_fast            = int(p.get("macd_fast", 13))
    macd_slow            = int(p.get("macd_slow", 21))
    macd_signal_period   = int(p.get("macd_signal", 8))
    obv_length           = int(p.get("obv_length", 13))
    base_risk_percent    = float(p.get("base_risk_percent", 5.0))   # 20261111 Pine: 5%
    # 前端表单字段名为 initial_capital，此处兼容两种写法（否则页面设置的本金不生效）
    init_cash            = float(p.get("init_cash", p.get("initial_capital", 20000)))
    fees                 = float(p.get("fees", 0.001))          # Pine commission_value=0.1%
    # 永续资金费（TV 回测报告不计；两项都为 0 时不计，保持与 TV 逐笔一致）。多头付、空头收（正费率时）。
    #   funding_rate_pct_8h：固定费率估算（%/8h），与 Pine「资金费估算」同一算法：
    #       每根持仓 K 线收盘计一次 = 数量 × 收盘价 × 费率 × (K线小时数/8)
    #   funding_use_history=1：用真实历史费率（Binance BTCUSDT 永续，作 OKX 代理），
    #       每个结算时点（每 8 小时）= 数量 × 当时价格 × 当期费率；优先于固定费率
    funding_rate_pct_8h  = float(p.get("funding_rate_pct_8h", 0.0))
    funding_use_history  = _bool_param(p.get("funding_use_history", 0), False)
    use_real_capital     = _bool_param(p.get("use_real_capital"), True)
    real_capital         = float(p.get("real_capital", 20000))
    # 最大仓位上限（对齐 Pine max_notional_mult）：整笔持仓名义价值 ≤ 本金 × 本倍数，0 = 不设
    max_notional_mult    = float(p.get("max_notional_mult", 7.0))
    qty_step             = float(p.get("qty_step", 0.001))
    min_qty              = float(p.get("min_qty", 0.001))
    # 滑点两种口径，二选一：
    #   slippage_pct  —— 按成交价百分比计（跨品种通用，换标的不用改）
    #   slippage_ticks × tick_size —— 固定绝对值（Pine slippage=50 的复刻，仅适配 OKX BTC）
    # 不传 slippage_pct 时沿用 ticks 口径，保证已有 BTC 回测结果不变。
    slippage_pct         = p.get("slippage_pct", None)
    slippage_pct         = float(slippage_pct) if slippage_pct is not None else None
    slippage_ticks       = float(p.get("slippage_ticks", 50))   # Pine slippage=50
    tick_size            = float(p.get("tick_size", 0.1))
    # 原来借用 system1_period(55)；删除双系统后独立成参数，默认值不变（对齐 Pine「ATR周期」）
    atr_period           = int(p.get("atr_period", 55))
    # 固定滑点口径的合理性校验：滑点超过最低价的 1% 说明 tick_size 与标的不匹配。
    # 放任不管会得到"看起来能跑、其实全错"的回测结果，所以这里直接拦下并给出改法。
    if slippage_pct is None and len(df) > 0:
        try:
            _lo_px = float(pd.Series(df["low"]).min())
        except Exception:
            _lo_px = 0.0   # 列名异常时不拦截，交由后续正常流程报错
        _abs_slip = slippage_ticks * tick_size
        if _lo_px > 0 and _abs_slip > _lo_px * 0.01:
            raise ValueError(
                "固定滑点 %.6f（slippage_ticks=%g × tick_size=%g）达到标的最低价 %.6f 的 %.1f%%，"
                "该 tick_size 是按 OKX BTC 校准的，不适用于本标的。"
                "请改用百分比口径 slippage_pct（BTC 的等价值约 0.0125），"
                "或传入本标的真实的 tick_size。"
                % (_abs_slip, slippage_ticks, tick_size, _lo_px, 100 * _abs_slip / _lo_px))
    atr_mult_init        = float(p.get("atr_mult_init", 2.0))
    # 空单初始止损倍数（对齐 Pine atr_mult_init_short）：空单止损距离和空单仓位都按它算（止损距离 = 1R）
    atr_mult_init_short  = float(p.get("atr_mult_init_short", 1.5))
    atr_mult_long_trail  = float(p.get("atr_mult_long_trail", 11.0))
    profit_atr_mult_long = float(p.get("profit_atr_mult_long", 4.0))
    # P4 空单的追踪止损（沿用原版 Pine 的空头参数：激活 5 倍 ATR、追踪 3 倍 ATR）
    atr_mult_short_trail = float(p.get("atr_mult_short_trail", 3.0))
    profit_atr_mult_short= float(p.get("profit_atr_mult_short", 5.0))
    enable_trailing      = _bool_param(p.get("enable_trailing_stop"), True)
    use_breakeven        = _bool_param(p.get("use_breakeven"), True)
    # 入场选择（对齐 Pine「入场选择」）：P1/P5/P6 向上突破做多常开；P2/P3 突破反转做多、P4 向下突破做空默认开启
    enable_reversal_long = _bool_param(p.get("enable_reversal_long"), True)     # P2/P3 突破反转做多（向下突破后 MACD 金叉）
    enable_p4_short      = _bool_param(p.get("enable_p4_short"), True)          # P4 只做空：收盘向下突破 S2 下轨
    enable_obv           = _bool_param(p.get("enable_obv_filter"), True)
    # 突破信号豁免 OBV（对齐 Pine enable_obv_breakout_exempt）：
    # 只有 MACD 信号（P2/P3 反转做多）受 OBV 约束，突破单（向上突破做多、P4 向下突破做空）豁免。
    # 旧版接收了该参数却丢弃，导致 OBV 一律覆盖所有信号，与 Pine 不等价。
    obv_breakout_exempt  = _bool_param(p.get("enable_obv_breakout_exempt"), True)
    pyramid_enable       = _bool_param(p.get("pyramid_enable"), True)    # 默认开启（对齐 Pine）
    pyramid_max_count     = int(p.get("pyramid_max_count_long", 1))   # 沿用参数名，多空共用
    # 加仓统一按 P9 形态：绝对倍数，与底仓形态无关（对齐 Pine mult_p9）
    # 兼容旧参数名 mult_p7 / mult_P9 / pyramid_mult_u2
    _mult_p9_raw         = p.get("mult_p9", p.get("mult_P9", p.get("mult_p7", None)))
    # 默认 1.7（对齐 Pine）
    mult_p9              = float(_mult_p9_raw) if _mult_p9_raw is not None else 1.7
    # 按底仓形态分别选择加仓方式（对齐 Pine add_mode_p1..p6）：
    #   追踪激活即加    = 浮盈达到追踪激活倍数那一根立即加仓
    #   突破前高才加    = 追踪已激活后，等收盘突破前144根最高价才加
    #   转P1(空P4)才加 = 追踪已激活后，等形态转为 P1 才加（选项文字沿用旧版，保证已保存的参数能对上）
    #   不加仓
    ADD_ACT, ADD_BRK, ADD_TREND, ADD_OFF = "追踪激活即加", "突破前高才加", "转P1(空P4)才加", "不加仓"
    add_mode = {
        1: str(p.get("add_mode_p1", ADD_ACT)),
        2: str(p.get("add_mode_p2", ADD_ACT)),
        3: str(p.get("add_mode_p3", ADD_ACT)),
        4: str(p.get("add_mode_p4", ADD_ACT)),
        5: str(p.get("add_mode_p5", ADD_ACT)),
        6: str(p.get("add_mode_p6", ADD_ACT)),
    }
    # 加仓方案预设（对齐 Pine add_preset）：选了预设就覆盖上面逐形态设置；选「自定义」才用逐形态设置。
    # 2026-11-30 从头回测、4 种切分、含资金费：「只P1加」最适合 BTC，见 docs/2026-11-30加仓方式对比结论.md
    add_preset = str(p.get("add_preset", ADD_PRESET_P1))
    if add_preset in ADD_PRESETS:
        add_mode = dict(zip(range(1, 7), ADD_PRESETS[add_preset]))
    realtime_stop_pct    = float(p.get("realtime_stop_percent", 4.0))
    realtime_stop_pct_short = float(p.get("realtime_stop_percent_short", 4.0))   # 空单盘中硬止损比例（对齐 Pine）
    enable_rt_stop       = _bool_param(p.get("enable_realtime_stop"), True)
    # 加仓后全仓亏损封顶（对齐 Pine enable_add_cap / add_cap_r）：
    # 有加仓时盘中硬止损 = 均价 ∓ R × add_cap_r ÷ 总数量，与百分比止损取离均价更近者
    # 默认 2.25R：开着加仓重测时 1.5R~4R 结果几乎一样，属于保险
    enable_add_cap       = _bool_param(p.get("enable_add_cap"), True)
    add_cap_r            = float(p.get("add_cap_r", 2.25))
    # 底仓亏损封顶（对齐 Pine enable_base_cap / base_cap_r）：未加仓时底仓最坏亏损 ≤ base_cap_r × R。
    # 仓位按 2×ATR=1R 计算，低波动时 4% 止损会亏到 2.5R 以上，这条线兜在 2R
    enable_base_cap      = _bool_param(p.get("enable_base_cap"), True)
    base_cap_r           = float(p.get("base_cap_r", 2.0))
    # 入场/加仓当根预挂止损（对齐 Pine enable_pre_stop）：入场成交根按信号收盘价挂止损；
    # 加仓成交根按「预期新均价、新数量」计算全仓止损（预期均价用加仓信号K线收盘价）
    enable_pre_stop      = _bool_param(p.get("enable_pre_stop"), True)
    enable_p1_switch_exit= _bool_param(p.get("enable_p1_switch_exit"), True)
    enable_p4_switch_exit= _bool_param(p.get("enable_p4_switch_exit"), True)   # 持空到达 P4 后形态切换平空
    # 形态切换平仓的最短持仓天数（对齐 Pine switch_exit_min_days）：
    # 底仓入场未满该天数时形态切换不平仓；ATR止损/价格止损/通道平仓不受此限。0=关闭
    switch_exit_min_days = int(p.get("switch_exit_min_days", 1))
    # 通道反向突破平仓（对齐 Pine enable_channel_exit）
    enable_channel_exit  = _bool_param(p.get("enable_channel_exit"), True)
    # 固定数量模式（传入 fixed_qty=1 时跳过风险计算，每笔固定 1 单位，用于与 TV 对比）
    fixed_qty            = p.get("fixed_qty", None)
    if fixed_qty is not None:
        fixed_qty = float(fixed_qty)
    # start_date：只给网页「分年验证(walk-forward)」用——该日期之前的信号不入场。正常回测不传 = 从第一根K线开始。
    start_date           = p.get("start_date", None)
    # data_start_date = 数据起点裁剪（对齐 TV 图表第一根 K 线，使 RMA/hlv 等无限记忆指标预热路径一致）
    data_start_date      = p.get("data_start_date", None)
    # 与 TurtleClassicStrategy / TurtleAtrTrailStrategy 共享参数（Dual 不使用，仅接收）
    _max_units_ignored   = p.get("max_units", None)     # Dual 用 pyramid 代替海龟分批加仓
    _unit_add_atr_ignored= p.get("unit_add_atr", None)
    _use_long_ignored    = p.get("use_long", None)      # Dual 由形态/过滤器决定方向
    _use_short_ignored   = p.get("use_short", None)

    # 形态仓位倍数：做多 P1/P2/P3/P5/P6，做空 P4（加仓 P9 见 mult_p9）
    mult = {
        (1, True) : float(p.get("mult_p1_l", 1.0)),
        (2, True) : float(p.get("mult_p2_l", 1.0)),
        (3, True) : float(p.get("mult_p3_l", 1.0)),
        (4, False): float(p.get("mult_p4_s", 1.0)),
        (5, True) : float(p.get("mult_p5_l", 1.0)),
        (6, True) : float(p.get("mult_p6_l", 1.0)),
    }

    # ── 数据起点裁剪（对齐 TV 图表第一根 K 线）────────────────────────────────
    if data_start_date is not None:
        df = df[df.index >= pd.Timestamp(data_start_date)]
        if df.empty:
            raise ValueError(f"data_start_date={data_start_date} 之后没有数据。")

    start_ts = pd.Timestamp(start_date) if start_date is not None else None

    # ── 指标计算 ────────────────────────────────────────────────────────────────
    high   = df["high"]
    low    = df["low"]
    close  = df["close"]
    open_  = df["open"]
    volume = df["volume"]
    n      = len(df)

    # ATR
    tr = pd.concat([
        high - low,
        (high - close.shift(1)).abs(),
        (low  - close.shift(1)).abs(),
    ], axis=1).max(axis=1)
    atr = _rma(tr, atr_period)

    # SSL 通道
    hlv1, ssl_up1, ssl_down1, _ma1, _ma2 = _ssl_channel(high, low, close, ma1_length)
    hlv2, ssl_up2, ssl_down2, _ma3, _ma4 = _ssl_channel(high, low, close, ma3_length)

    # MACD
    macd_line, macd_sig = _macd(close, macd_fast, macd_slow, macd_signal_period)
    macd_golden = (macd_line > macd_sig) & (macd_line.shift(1) <= macd_sig.shift(1))

    # OBV 振荡器
    obv_osc = _obv_osc(close, volume, obv_length)

    # S2 唐奇安通道（偏移1，Pine 里 [1] 表示前一根）
    s2_high = high.rolling(system2_period).max().shift(1)
    s2_low  = low.rolling(system2_period).min().shift(1)

    # 通道大小关系（c1 vs c2）
    # 必须用原始 RMA 高/低通道比较，对齐 Pine:
    #   c1_gt_c2 = ma1 > ma3 and ma2 > ma4
    # 不能用 ssl_up/ssl_down —— 那两条已按 hlv 正负互换过，当 hlv1 与 hlv2 符号相反时
    # 比较的是 (ma2>ma3 and ma1>ma4) 这种错位组合，与 Pine 不等价。
    # _ma1~_ma4 由上方 _ssl_channel 一并返回，此处直接复用，不重复算 RMA。
    c1_gt_c2 = (_ma1 > _ma3) & (_ma2 > _ma4)
    c1_lt_c2 = (_ma1 < _ma3) & (_ma2 < _ma4)

    # ── 逐K线状态机 ─────────────────────────────────────────────────────────────
    order_times, order_prices, order_sizes, order_dirs = [], [], [], []

    _strategy_trades   = []
    # 当前持仓内所有未平仓"腿"（首入 + N 次加仓），平仓时每条独立结算 PnL
    # 每条 leg 结构：{'entry_ts', 'entry_px', 'qty', 'signal'}
    _open_legs         = []

    pos = 0.0
    pos_avg = 0.0
    cash = init_cash

    entry_system = None
    entry_pattern = 0
    entry_atr_val = 0.0
    entry_price_first = 0.0
    entry_mult_val = 1.0
    entry_time_ts = None        # 底仓信号K线时间戳（对齐 Pine entry_time_ms），用于形态切换平仓的最短持仓天数判定

    long_stop = np.nan
    long_trail = False
    long_trail_just = False
    short_stop = np.nan
    short_trail = False
    short_trail_just = False

    pyramid_count = 0

    dip_ready = False           # P2/P3/P4 已向下突破 S2 下轨，等 P2/P3 的 MACD 金叉反转做多
    has_p1 = False
    has_p4 = False              # 持空期间是否到达过 P4（对齐 Pine has_reached_p4）

    cur_pat = 0   # 0 = 形态未定：MA 预热期六个条件全不成立，初值为 1 会让开局凭空显示成 P1

    # 加仓 pending：避免当根K线用 next_open 更新 pos_avg 后立刻影响同根止损判断（未来函数漏洞）
    pending_add_qty  = 0.0
    pending_add_price   = 0.0
    pending_add_signal_price  = 0.0   # 加仓信号K线收盘价（对齐 Pine 预挂止损用 close 估算新均价）
    # Price SL 挂单基准：TV 的 strategy.exit 是上一根收盘提交的，盘中监控价位用
    # 上一根收盘时的均价；加仓当根盘中仍挂旧均价的止损单，下一根才换新均价
    prev_avg = 0.0
    # 进场成交根（fill bar）：TV 在该根收盘才提交 Price SL 挂单且不更新追踪止损
    entry_fill_i = -1

    # ── 资金费准备 ──
    _bar_hours = (df.index[1] - df.index[0]).total_seconds() / 3600 if len(df) > 1 else 4.0
    _fund_rate = None
    if funding_use_history:
        # 沙箱禁止策略读文件，历史费率由 dynamic_runner 注入为模块变量 FUNDING_HISTORY
        try:
            _fh = FUNDING_HISTORY
        except NameError:
            _fh = None
        if _fh is None:
            raise ValueError("funding_use_history=1 但读不到历史资金费率（backend/data/BTC_USDT_SWAP_funding_binance.csv）。"
                             "可改用固定费率 funding_rate_pct_8h。")
        _fund_rate = _fh.set_index("timestamp")["funding_rate"].astype(float).sort_index()
        _fund_px = close.reindex(_fund_rate.index, method="ffill")

    def _leg_funding(t0, t1, q):
        """一条腿在 [入场, 出场) 内付出的资金费（正数=多头付出）。"""
        t0 = pd.Timestamp(t0); t1 = pd.Timestamp(t1)
        if _fund_rate is not None:
            sel = (_fund_rate.index >= t0) & (_fund_rate.index < t1)
            return float((q * _fund_px[sel] * _fund_rate[sel]).fillna(0).sum())
        if funding_rate_pct_8h:
            sel = (close.index >= t0) & (close.index < t1)
            return float(q * close[sel].sum() * funding_rate_pct_8h / 100 * _bar_hours / 8)
        return 0.0

    def _calc_qty(atr_v, m, equity, stop_mult=None):
        """仓位计算。equity 对齐 TV strategy.equity（已实现 + 未实现浮盈），
        入场时无持仓 equity=cash，加仓时必须加上当前浮盈，否则加仓单偏小。"""
        if fixed_qty is not None:
            return fixed_qty
        account_equity = real_capital if use_real_capital else equity
        risk_amt = account_equity * base_risk_percent / 100 * m
        # stop_mult：空单传 atr_mult_init_short；不传 = 多单/加仓用 atr_mult_init
        stop_dist = max(atr_v * (atr_mult_init if stop_mult is None else stop_mult), 0.01)
        raw = risk_amt / stop_dist
        q = np.floor(raw / qty_step + 1e-9) * qty_step
        q = round(float(q), 6)
        return 0.0 if q < min_qty else q

    def _cap(q, held, eq):
        """最大仓位上限（对齐 Pine cap_qty）：按信号K线收盘价估算，整笔持仓名义价值 ≤ 本金 × max_notional_mult。"""
        if max_notional_mult <= 0:
            return q
        cap_base = real_capital if use_real_capital else eq
        room = max(max_notional_mult * cap_base / cl - held, 0.0)
        room = np.floor(room / qty_step + 1e-9) * qty_step
        return round(float(min(q, room)), 6)

    def _hard_stop(is_long, avg, qty, has_add, risk_unit):
        """盘中硬止损价（对齐 Pine hard_stop）：百分比止损与封顶线取离均价更近者。
        有加仓用加仓封顶 add_cap_r，未加仓用底仓封顶 base_cap_r。返回 (止损价, 出场信号名)。"""
        d = -1.0 if is_long else 1.0
        sl = avg * (1 + d * (realtime_stop_pct if is_long else realtime_stop_pct_short) / 100)
        kind = 'Price SL'
        cap_r = (add_cap_r if enable_add_cap else None) if has_add else (base_cap_r if enable_base_cap else None)
        if cap_r is not None and qty > 0:
            c = avg + d * risk_unit * cap_r / qty
            if (c > sl) if is_long else (c < sl):
                sl = c
                kind = 'Add Cap SL' if has_add else 'Base Cap SL'
        return sl, kind

    def _record(idx_val, px, size, direction, slip=True):
        """记录订单并返回含滑点成交价。TV 的 position_avg_price / 清单价格 /
        Price SL 成交价全部含滑点，后续均价、止损、PnL 都必须用返回的 fill 价。"""
        if not slip:
            s = 0.0
        elif slippage_pct is not None:
            s = abs(px) * slippage_pct / 100.0
        else:
            s = slippage_ticks * tick_size
        fill_px = px + s if direction == 1 else px - s
        if fill_px <= 0:
            raise ValueError(
                "滑点把成交价算成了非正数（基准价 %.6f，滑点 %.6f）。"
                "固定滑点 slippage_ticks×tick_size=%.6f 是按 OKX BTC 校准的，"
                "换到低价标的会失真。请改用百分比口径，例如 slippage_pct=0.0125。"
                % (px, s, slippage_ticks * tick_size))
        order_times.append(idx_val)
        order_prices.append(fill_px)
        order_sizes.append(abs(size))
        order_dirs.append(direction)
        return fill_px

    def _close_legs(direction_str, exit_ts, exit_px, exit_signal, status='Closed', charge_exit_fee=True):
        """平仓时遍历 _open_legs，每条腿独立结算 PnL 并 append 到 _strategy_trades。
        对齐 TV：每次入场+加仓都是独立 trade，出场共享同一 exit_ts/exit_px/exit_signal。
        entry_px/exit_px 均为含滑点成交价，PnL 口径与 TV 净损益一致。
        charge_exit_fee=False 用于回测末未平仓强平（TV 对敞口交易不计出场手续费）。
        返回总 PnL，用于更新 cash 和后续过滤器状态。
        """
        total_pnl = 0.0
        for leg in _open_legs:
            ep = float(leg['entry_px']); ex = float(exit_px); q = float(leg['qty'])
            if direction_str == 'Long':
                gross = (ex - ep) * q
                ret   = (ex - ep) / ep if ep else 0
            else:
                gross = (ep - ex) * q
                ret   = (ep - ex) / ep if ep else 0
            leg_fees = (ep * q * fees) + (ex * q * fees if charge_exit_fee else 0.0)
            # 资金费：多头付、空头收（正费率时）；默认 0 不计
            _funding = _leg_funding(leg['entry_ts'], exit_ts, q)
            pnl = gross - leg_fees - (_funding if direction_str == 'Long' else -_funding)
            total_pnl += pnl
            _strategy_trades.append({
                'Entry Timestamp': str(leg['entry_ts']),
                'Exit Timestamp':  str(exit_ts),
                'Avg Entry Price': round(float(ep), 2),
                'Avg Exit Price':  round(float(ex), 2),
                'Direction':       direction_str,
                'Size':            round(float(q), 6),
                'PnL':             round(float(pnl), 2),
                'Return':          round(float(ret), 6),
                'Status':          status,
                'Signal':          leg['signal'],
                'ExitSignal':      exit_signal,
            })
        return total_pnl

    idx = df.index

    # 循环到 n-2，保证 i+1 合法（入场/出场在下一根开盘成交）
    bankrupt = False  # 爆仓标志
    for i in range(1, n - 1):
        cl    = close.iloc[i]
        hi    = high.iloc[i]
        lo    = low.iloc[i]
        atr_v = atr.iloc[i]
        # 下一根开盘价和时间戳，模拟 TV strategy.entry 在下一根 bar 开盘成交
        next_open = open_.iloc[i + 1]
        next_ts   = idx[i + 1]

        if np.isnan(atr_v) or atr_v <= 0:
            continue

        # 爆仓检测：用本K线最坏浮亏计算实时净值，<=0 则强制平仓并终止
        if pos > 0:
            current_equity = cash + (lo - pos_avg) * pos   # 多头最坏：最低价
        elif pos < 0:
            current_equity = cash + (pos_avg - hi) * abs(pos)  # 空头最坏：最高价
        else:
            current_equity = cash
        if current_equity <= 0 and not bankrupt:
            bankrupt = True
            if pos > 0:
                fill = _record(idx[i], cl, pos, -1)
                cash += _close_legs('Long', idx[i], fill, 'Liquidation', status='Liquidated')
            elif pos < 0:
                fill = _record(idx[i], cl, abs(pos), 1)
                cash += _close_legs('Short', idx[i], fill, 'Liquidation', status='Liquidated')
            pos = 0.0; pos_avg = 0.0; cash = 0.0
            _open_legs = []
            entry_time_ts = None
            break

        h1 = hlv1.iloc[i]
        h2 = hlv2.iloc[i]
        gt = c1_gt_c2.iloc[i]
        lt = c1_lt_c2.iloc[i]

        # 更新形态
        if   h1 == 1  and h2 == 1  and gt: cur_pat = 1
        elif h1 == -1 and h2 == 1  and gt: cur_pat = 2
        elif h1 == -1 and h2 == -1 and gt: cur_pat = 3
        elif h1 == -1 and h2 == -1 and lt: cur_pat = 4
        elif h1 == 1  and h2 == -1 and lt: cur_pat = 5
        elif h1 == 1  and h2 == 1  and lt: cur_pat = 6

        # OBV 过滤
        obv_v = obv_osc.iloc[i]
        obv_long_ok  = (not enable_obv) or (obv_v > 0)
        obv_short_ok = (not enable_obv) or (obv_v < 0)

        # S2 突破
        s2h = s2_high.iloc[i]; s2l = s2_low.iloc[i]
        s2h_prev = s2_high.iloc[i - 1]; s2l_prev = s2_low.iloc[i - 1]
        cl_prev = close.iloc[i - 1]
        s2_bl = (not np.isnan(s2h)) and (not np.isnan(s2h_prev)) and cl > s2h and cl_prev <= s2h_prev
        s2_bs = (not np.isnan(s2l)) and (not np.isnan(s2l_prev)) and cl < s2l and cl_prev >= s2l_prev

        mg = macd_golden.iloc[i]

        # MACD 就绪更新
        # P2/P3/P4：收盘跌破 S2 下轨（向下突破）即就绪，等 P2/P3 金叉做多（P4 不做多）；三个形态之间跨形态接力，离开即清除（对齐 Pine）
        in_dip_zone = cur_pat in (2, 3, 4)
        if not in_dip_zone: dip_ready = False
        if in_dip_zone and (not np.isnan(s2l)) and cl < s2l:
            dip_ready = True

        # Price SL 挂单基准：先记录上一根收盘时的均价，再做加仓 pending 更新
        prev_avg = pos_avg
        # 加仓封顶止损也按上一根收盘时的状态计算（对齐 Pine：strategy.exit 在上一根收盘提交）：
        #   数量 = 上一根收盘时的持仓（尚未成交的加仓不算）；加仓次数 = 上一根已计入的次数
        prev_qty = abs(pos) - pending_add_qty
        prev_add_cnt = pyramid_count
        if use_real_capital:
            prev_risk_unit = real_capital * base_risk_percent / 100
        else:
            _prev_unreal = (cl_prev - prev_avg) * prev_qty * (1 if pos > 0 else -1) if pos != 0 else 0.0
            prev_risk_unit = (cash + _prev_unreal) * base_risk_percent / 100
        # 预挂（对齐 Pine enable_pre_stop）：上一根刚挂了加仓单，本根盘中止损按「预期新均价、新数量」
        _pq = pending_add_qty
        if enable_pre_stop and _pq > 0 and prev_qty > 0:
            _psig = pending_add_signal_price
            prev_avg = (prev_avg * prev_qty + _psig * _pq) / (prev_qty + _pq)
            prev_qty = prev_qty + _pq
        # 上一根K线 pending 的加仓，在本根K线开盘后正式更新均价（避免未来函数）
        if pending_add_qty > 0:
            total_qty = abs(pos)
            pos_avg = (pos_avg * (total_qty - pending_add_qty) + pending_add_price * pending_add_qty) / total_qty
            if use_breakeven:
                if pos > 0 and long_trail:
                    long_stop = max(long_stop, pos_avg)
                elif pos < 0 and short_trail:
                    short_stop = min(short_stop, pos_avg)
            pending_add_qty = 0.0
        # 注：旧版有 _trade_total_qty/_trade_entry_price 全局聚合，新版改为 _open_legs，
        # 每条腿在 _close_legs 内独立结算，无需全局更新

        # ── 当前持多 ──────────────────────────────────────────────────────
        if pos > 0:
            if cur_pat == 1: has_p1 = True
            # 最短持仓天数闸门（对齐 Pine switch_exit_aged）：底仓入场未满设定天数时
            # 形态切换不平仓；ATR止损、价格止损、通道平仓不受此限
            _switch_aged = (
                (entry_time_ts is not None)
                and ((idx[i] - entry_time_ts).total_seconds() >= switch_exit_min_days * 86400)
            )
            exit_pat = enable_p1_switch_exit and has_p1 and cur_pat != 1 and _switch_aged
            # 通道反向突破平多：收盘跌破最低价下轨（对齐 Pine exit_long_channel）
            _ce_low = s2l
            exit_chan = enable_channel_exit and (not np.isnan(_ce_low)) and cl < _ce_low
            is_fill_bar = (i == entry_fill_i)

            # Price SL：TV 的 strategy.exit 在上一根收盘提交，本根盘中按上一根的基准价位监控。
            # 进场成交根：开启预挂时按信号收盘价预挂（Pine 'Price SL Pre'），否则这一根没有盘中止损。
            # 盘中触发先于一切收盘判断（exit_pat/ATR 止损都是下根开盘才成交）。
            if is_fill_bar:
                rt_stop_long, rt_kind = _hard_stop(True, entry_price_first, abs(pos), False, prev_risk_unit)
            else:
                rt_stop_long, rt_kind = _hard_stop(True, prev_avg, prev_qty, prev_add_cnt > 0, prev_risk_unit)
            hit_rt_sl = enable_rt_stop and (enable_pre_stop or not is_fill_bar) and lo <= rt_stop_long
            if hit_rt_sl:
                # 开盘已低于止损价则按开盘价成交（gap），成交价再减滑点
                fill = _record(idx[i], min(open_.iloc[i], rt_stop_long), pos, -1)
                pnl = _close_legs('Long', idx[i], fill, rt_kind)
                cash += pnl
                pos = 0.0; pos_avg = 0.0
                long_stop = np.nan; long_trail = False; long_trail_just = False
                entry_pattern = 0; entry_system = None
                has_p1 = False
                # TV 的 position_closed 清就绪标志，且清理发生在就绪更新段之前——
                # 盘中出场当根若再次满足就绪条件要立即重新置位
                dip_ready = False
                if in_dip_zone and (not np.isnan(s2l)) and cl < s2l:
                    dip_ready = True
                pyramid_count = 0; pending_add_qty = 0.0
                _open_legs = []
                entry_time_ts = None
                # 不 continue：TV 中本根收盘已无持仓，可立即生成新入场信号
            else:
                # ATR 追踪止损更新（TV 在进场成交根只设初始止损，下一根才开始追踪）
                if not is_fill_bar:
                    profit_long = hi - pos_avg
                    if enable_trailing:
                        if not long_trail and profit_long >= atr_v * profit_atr_mult_long:
                            long_trail = True; long_trail_just = True
                            calc = hi - atr_v * atr_mult_long_trail
                            long_stop = max(pos_avg, calc) if use_breakeven else calc
                        if long_trail and not long_trail_just:
                            new_s = cl - atr_v * atr_mult_long_trail
                            long_stop = max(long_stop, new_s)

                    # 已加仓、非保本分支：止损常规上移，放在收盘止损判断与加仓之前（对齐 Pine 前移后的位置）
                    if pyramid_count > 0 and long_trail and not long_trail_just and not use_breakeven:
                        new_s = max(cl - atr_v * atr_mult_long_trail, entry_price_first)
                        long_stop = max(long_stop, new_s)

                # 收盘止损判断（TV 用 strategy.close_all()，在下一根开盘成交；追踪激活当根也判断）
                hit_init_sl  = (not long_trail) and (not np.isnan(long_stop)) and cl < long_stop
                hit_trail_sl = long_trail and (not np.isnan(long_stop)) and cl < long_stop
                if exit_pat or exit_chan or hit_init_sl or hit_trail_sl:
                    if exit_pat:
                        exit_signal = 'P1 Pattern Switch Exit Long'
                    elif exit_chan:
                        exit_signal = 'Channel Exit Long'
                    elif hit_trail_sl:
                        exit_signal = 'Trailing SL'
                    else:
                        exit_signal = 'ATR SL'
                    fill = _record(next_ts, next_open, pos, -1)
                    pnl = _close_legs('Long', next_ts, fill, exit_signal)
                    cash += pnl
                    pos = 0.0; pos_avg = 0.0
                    long_stop = np.nan; long_trail = False; long_trail_just = False
                    entry_pattern = 0; entry_system = None
                    has_p1 = False
                    # TV position_closed 清就绪标志；下根循环开头会按条件重演
                    dip_ready = False
                    pyramid_count = 0; pending_add_qty = 0.0
                    _open_legs = []
                    entry_time_ts = None
                    continue

        # ── 当前持空（P4 空单） ──────────────────────────────
        elif pos < 0:
            if cur_pat == 4: has_p4 = True
            _switch_aged = (
                (entry_time_ts is not None)
                and ((idx[i] - entry_time_ts).total_seconds() >= switch_exit_min_days * 86400)
            )
            exit_pat = enable_p4_switch_exit and has_p4 and cur_pat != 4 and _switch_aged
            # 通道反向突破平空：收盘升破最高价上轨（对齐 Pine exit_short_channel）
            _ce_high = s2h
            exit_chan = enable_channel_exit and (not np.isnan(_ce_high)) and cl > _ce_high
            is_fill_bar = (i == entry_fill_i)

            # Price SL：同多头（上一根基准、进场成交根按预挂、盘中优先）
            if is_fill_bar:
                rt_stop_short, rt_kind = _hard_stop(False, entry_price_first, abs(pos), False, prev_risk_unit)
            else:
                rt_stop_short, rt_kind = _hard_stop(False, prev_avg, prev_qty, prev_add_cnt > 0, prev_risk_unit)
            hit_rt_sl = enable_rt_stop and (enable_pre_stop or not is_fill_bar) and hi >= rt_stop_short
            if hit_rt_sl:
                # 开盘已高于止损价则按开盘价成交（gap），成交价再加滑点
                fill = _record(idx[i], max(open_.iloc[i], rt_stop_short), abs(pos), 1)
                cash += _close_legs('Short', idx[i], fill, rt_kind)
                pos = 0.0; pos_avg = 0.0
                short_stop = np.nan; short_trail = False; short_trail_just = False
                entry_pattern = 0; entry_system = None
                has_p4 = False
                # 同多头：TV position_closed 清就绪标志，并按本根条件重新置位
                dip_ready = False
                if in_dip_zone and (not np.isnan(s2l)) and cl < s2l:
                    dip_ready = True
                pyramid_count = 0; pending_add_qty = 0.0
                _open_legs = []
                entry_time_ts = None
                # 不 continue：本根收盘可立即生成新入场信号
            else:
                # ATR 追踪止损更新（进场成交根只设初始止损，下一根才开始追踪）
                if not is_fill_bar:
                    profit_short = pos_avg - lo
                    if enable_trailing:
                        if not short_trail and profit_short >= atr_v * profit_atr_mult_short:
                            short_trail = True; short_trail_just = True
                            calc = lo + atr_v * atr_mult_short_trail
                            short_stop = min(pos_avg, calc) if use_breakeven else calc
                        if short_trail and not short_trail_just:
                            new_s = cl + atr_v * atr_mult_short_trail
                            short_stop = min(short_stop, new_s)
                    if pyramid_count > 0 and short_trail and not short_trail_just and not use_breakeven:
                        short_stop = min(short_stop, cl + atr_v * atr_mult_short_trail, entry_price_first)

                # 收盘止损判断（下一根开盘成交；追踪激活当根也判断）
                hit_init_sl  = (not short_trail) and (not np.isnan(short_stop)) and cl > short_stop
                hit_trail_sl = short_trail and (not np.isnan(short_stop)) and cl > short_stop
                if exit_pat or exit_chan or hit_init_sl or hit_trail_sl:
                    if exit_pat:
                        exit_signal = 'P4 Pattern Switch Exit Short'
                    elif exit_chan:
                        exit_signal = 'Channel Exit Short'
                    elif hit_trail_sl:
                        exit_signal = 'Trailing SL'
                    else:
                        exit_signal = 'ATR SL'
                    fill = _record(next_ts, next_open, abs(pos), 1)
                    cash += _close_legs('Short', next_ts, fill, exit_signal)
                    pos = 0.0; pos_avg = 0.0
                    short_stop = np.nan; short_trail = False; short_trail_just = False
                    entry_pattern = 0; entry_system = None
                    has_p4 = False
                    # TV position_closed 清就绪标志；下根循环开头会按条件重演
                    dip_ready = False
                    pyramid_count = 0; pending_add_qty = 0.0
                    _open_legs = []
                    entry_time_ts = None
                    continue

        # 已触发平仓的分支不会进入这里加仓。多空共用仓位上限和加仓次数。
        if pos != 0 and not is_fill_bar and pyramid_enable and pyramid_count < pyramid_max_count:
            is_long = pos > 0
            mode = add_mode.get(entry_pattern, ADD_OFF)
            trail_active = long_trail if is_long else short_trail
            add_trigger = False
            if mode == ADD_ACT:
                add_trigger = long_trail_just if is_long else short_trail_just
            elif mode == ADD_BRK:
                add_trigger = trail_active and (cl > s2h if is_long else cl < s2l)
            elif mode == ADD_TREND:
                add_trigger = trail_active and cur_pat == (1 if is_long else 4)

            if add_trigger:
                equity_now = cash + (cl - pos_avg) * pos
                stop_mult = atr_mult_init if is_long else atr_mult_init_short
                add_qty = _cap(_calc_qty(atr_v, mult_p9, equity_now, stop_mult), abs(pos), equity_now)
                if add_qty >= min_qty:
                    direction = 1 if is_long else -1
                    fill = _record(next_ts, next_open, add_qty, direction)
                    pyramid_count += 1
                    pos += direction * add_qty
                    pending_add_qty = add_qty
                    pending_add_price = fill
                    pending_add_signal_price = cl
                    _open_legs.append({
                        'entry_ts': next_ts,
                        'entry_px': fill,
                        'qty':      add_qty,
                        'signal':   "Scale-in Long-P9" if is_long else "Scale-in Short-P9",
                    })

        long_trail_just = False
        short_trail_just = False
        # ── 入场信号（无持仓时） ───────────────────────────────────────────
        if pos == 0.0:
            signal_long = None
            signal_short = None

            # 1. 突破做多（P1/P5/P6）：收盘向上突破 S2 上轨
            if cur_pat in (1, 5, 6) and s2_bl:
                signal_long = 'S2'
            # 2. 突破反转做多（P2/P3）：先向下突破 S2 下轨，再 MACD 金叉确认反转（P4 不做多）
            if enable_reversal_long and cur_pat in (2, 3) and dip_ready:
                if mg and signal_long is None: signal_long = 'MACD'
            # 3. 向下突破做空（P4 只做空）：收盘向下突破 S2 下轨
            if enable_p4_short and cur_pat == 4 and s2_bs:
                signal_short = 'S2'

            # OBV 过滤（对齐 Pine）：只约束反转做多（MACD），突破单豁免
            if not obv_long_ok and not (obv_breakout_exempt and signal_long is not None and signal_long != "MACD"):
                signal_long = None
            if not obv_short_ok and not (obv_breakout_exempt and signal_short is not None and signal_short != "MACD"):
                signal_short = None
            # 分年验证用：start_date 之前不入场（正常回测 start_ts 为空，不起作用）
            if start_ts is not None and idx[i] < start_ts:
                signal_long = None
                signal_short = None

            # 做多入场（TV 在信号K线收盘确认，下一根开盘成交）
            if signal_long:
                # 对齐 Pine：出了入场信号就清反转就绪标志（倍数为 0、数量为 0 不下单时也清）
                dip_ready = False
                long_pat = cur_pat
                m = mult.get((long_pat, True), 1.0)
                qty = _cap(_calc_qty(atr_v, m, cash), 0.0, cash)
                if qty >= min_qty:
                    fill = _record(next_ts, next_open, qty, 1)
                    pos = qty; pos_avg = fill
                    entry_system = signal_long; entry_pattern = long_pat
                    entry_atr_val = atr_v; entry_mult_val = m
                    entry_fill_i = i + 1
                    long_stop = fill - atr_v * atr_mult_init
                    long_trail = False; long_trail_just = False
                    has_p1 = (long_pat == 1)
                    # TV 的 entry_price_first 用信号K线收盘价（仅 use_breakeven=False 时作止损下限）
                    pyramid_count = 0; entry_price_first = cl
                    _open_legs = [{
                        'entry_ts': next_ts,
                        'entry_px': fill,
                        'qty':      qty,
                        'signal':   f"{signal_long} Long-P{long_pat}",
                    }]
                    # 对齐 Pine entry_time_ms：记信号K线时间（成交在下一根），最短持仓天数从信号K线起算
                    entry_time_ts = idx[i]

            # 做空入场（只有 P4；TV 在信号K线收盘确认，下一根开盘成交）
            elif signal_short:
                m = mult.get((cur_pat, False), 1.0)
                qty = _cap(_calc_qty(atr_v, m, cash, atr_mult_init_short), 0.0, cash)
                if qty >= min_qty:
                    fill = _record(next_ts, next_open, qty, -1)
                    pos = -qty; pos_avg = fill
                    entry_system = signal_short; entry_pattern = cur_pat
                    entry_atr_val = atr_v; entry_mult_val = m
                    entry_fill_i = i + 1
                    short_stop = fill + atr_v * atr_mult_init_short
                    short_trail = False; short_trail_just = False
                    has_p4 = (cur_pat == 4)
                    pyramid_count = 0
                    entry_price_first = cl
                    _open_legs = [{
                        'entry_ts': next_ts,
                        'entry_px': fill,
                        'qty':      qty,
                        'signal':   f"{signal_short} Short-P{cur_pat}",
                    }]
                    entry_time_ts = idx[i]


    # 强制平仓（回测结束，用最后一根收盘价；对齐 TV 敞口交易：不加滑点、不扣出场手续费）
    if pos != 0.0 and _open_legs:
        last_i = n - 1
        last_cl = close.iloc[last_i]
        if pos > 0:
            fill = _record(idx[last_i], last_cl, pos, -1, slip=False)
            _close_legs('Long', idx[last_i], fill, 'End of Backtest', status='Open', charge_exit_fee=False)
        else:
            fill = _record(idx[last_i], last_cl, abs(pos), 1, slip=False)
            _close_legs('Short', idx[last_i], fill, 'End of Backtest', status='Open', charge_exit_fee=False)

    # ── 构建 VectorBT 组合 ───────────────────────────────────────────────────
    if not order_times:
        pf = vbt.Portfolio.from_signals(
            close,
            pd.Series(False, index=close.index),
            pd.Series(False, index=close.index),
            init_cash=init_cash, fees=fees,
        )
        return pf, {}

    order_df = pd.DataFrame({
        "timestamp": order_times,
        "price":     order_prices,
        "size":      order_sizes,
        "direction": order_dirs,
    }).set_index("timestamp").sort_index()

    order_size  = pd.Series(0.0, index=close.index)
    order_price = close.copy().astype(float)

    for ts, row in order_df.iterrows():
        signed_size = float(row["size"]) * (1 if int(row["direction"]) == 1 else -1)
        order_size.loc[ts]  += signed_size
        order_price.loc[ts]  = float(row["price"])

    # ── 关键修复 ────────────────────────────────────────────────────────────
    # 问题：策略按固定 real_capital=10000 计算仓位（模拟杠杆/合约账户），
    # 但 VBT 现货模式下现金不够时会触发 lock_cash 砍单，导致 25+ 个加仓单
    # 被砍成极小数量，VBT 重建净值远低于策略已实现 PnL（差额可达 7.6 万）。
    #
    # 修复：用海量 init_cash 让 VBT 不砍单，所有订单 100% 按策略意图成交；
    # 然后把 portfolio.value() 减去多余本金，校准回真实的 init_cash 起点。
    # 这样 VBT 计算的逐 K 线浮动净值才与策略 trades 列表完全对齐。
    _vbt_huge_cash = 1e10
    pf = vbt.Portfolio.from_orders(
        close,
        size=order_size,
        size_type="amount",
        direction="both",
        price=order_price,
        init_cash=_vbt_huge_cash,
        fees=fees,
        freq="4h",
    )
    # 校准：把 pf 的内部 init_cash 替换成真实值，使 value() 起点回到 init_cash
    # vbt 0.x/1.0 都允许通过 replace 修改 init_cash
    try:
        pf = pf.replace(init_cash=init_cash)
    except Exception:
        # 兜底：直接 monkey-patch wrapper 让 value() 减去 (huge - init_cash)
        _offset = _vbt_huge_cash - init_cash
        _orig_value = pf.value
        pf.value = lambda *a, _o=_offset, _v=_orig_value, **kw: _v(*a, **kw) - _o
        _orig_cash = pf.cash
        pf.cash = lambda *a, _o=_offset, _c=_orig_cash, **kw: _c(*a, **kw) - _o

    indicators = {
        "SSL1上轨":  ssl_up1,
        "SSL1下轨":  ssl_down1,
        "SSL2上轨":  ssl_up2,
        "SSL2下轨":  ssl_down2,
        "S2突破上轨": s2_high,
        "S2突破下轨": s2_low,
    }

    return pf, indicators, _strategy_trades
