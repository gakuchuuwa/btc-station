"""
通用 BTC 量化策略模板 — VectorBT 格式（AI 策略助手专用）。

包含常见公开技术组件：
- 方向：只做多 / 只做空 / 多空都做
- 入场（四选一）：均线交叉（SMA/EMA）、通道突破（N 根高低点）、RSI 超买超卖、布林带（突破或回归）
- 可选趋势过滤：收盘价高于长均线才做多、低于长均线才做空
- 出场：ATR 初始止损、ATR 追踪止损（可选）、R 倍数止盈（可选）、反向信号平仓（可选）
- 仓位：按单笔风险百分比计算仓位（当前已平仓权益 × 风险% ÷ 止损距离），并受最大杠杆上限约束；不做加仓；权益亏光后不再开仓

成交与引擎约定：
- 信号 K 线收盘确认，下一根 K 线开盘成交，不使用未来数据
- 手续费 0.1%，固定滑点
- 使用海量 init_cash 建仓后通过 replace 校准回真实本金，避免现货资金锁单导致仓位截断
"""
import numpy as np
import pandas as pd
import vectorbt as vbt

_TF_FREQ = {"15m": "15min", "1h": "1h", "4h": "4h", "1d": "1D"}


def _b(value):
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


def _ema(vals, length):
    return pd.Series(vals).ewm(span=length, adjust=False, min_periods=length).mean().values


def _sma(vals, length):
    return pd.Series(vals).rolling(length, min_periods=length).mean().values


def _rma(vals, length):
    n = len(vals)
    out = np.full(n, np.nan)
    start = length - 1
    while start < n and np.isnan(vals[start - length + 1:start + 1]).any():
        start += 1
    if start >= n:
        return out
    out[start] = float(np.mean(vals[start - length + 1:start + 1]))
    alpha = 1.0 / length
    for j in range(start + 1, n):
        v = vals[j]
        out[j] = np.nan if np.isnan(v) else alpha * v + (1.0 - alpha) * out[j - 1]
    return out


def _rsi(close, length):
    diff = np.diff(close, prepend=np.nan)
    gain = np.where(np.isnan(diff), np.nan, np.maximum(diff, 0.0))
    loss = np.where(np.isnan(diff), np.nan, np.maximum(-diff, 0.0))
    avg_gain = _rma(gain, length)
    avg_loss = _rma(loss, length)
    out = np.full(len(close), np.nan)
    valid = (~np.isnan(avg_gain)) & (~np.isnan(avg_loss))
    with np.errstate(divide="ignore", invalid="ignore"):
        rs = np.where(avg_loss == 0, np.inf, avg_gain / avg_loss)
        out[valid] = np.where(np.isinf(rs[valid]), 100.0, 100.0 - 100.0 / (1.0 + rs[valid]))
    return out


def execute(df, parameters):
    p = parameters or {}

    # ── 方向与入场方式 ──
    direction = str(p.get("direction", "both"))
    entry_type = str(p.get("entry_type", "ma_cross"))

    # ── 均线交叉 ──
    ma_type = str(p.get("ma_type", "EMA"))
    fast_period = int(p.get("fast_period", 20))
    slow_period = int(p.get("slow_period", 60))

    # ── 通道突破 ──
    channel_period = int(p.get("channel_period", 55))

    # ── RSI 超买超卖 ──
    rsi_period = int(p.get("rsi_period", 14))
    rsi_lower = float(p.get("rsi_lower", 30.0))
    rsi_upper = float(p.get("rsi_upper", 70.0))

    # ── 布林带 ──
    bb_period = int(p.get("bb_period", 20))
    bb_std = float(p.get("bb_std", 2.0))
    bb_mode = str(p.get("bb_mode", "breakout"))

    # ── 可选趋势过滤 ──
    use_trend_filter = _b(p.get("use_trend_filter", False))
    trend_ma_period = int(p.get("trend_ma_period", 200))

    # ── 出场与风控 ──
    atr_period = int(p.get("atr_period", 14))
    atr_sl_mult = float(p.get("atr_sl_mult", 2.0))
    use_trailing_stop = _b(p.get("use_trailing_stop", True))
    atr_trail_mult = float(p.get("atr_trail_mult", 2.5))
    use_tp_r = _b(p.get("use_tp_r", False))
    tp_r_mult = float(p.get("tp_r_mult", 3.0))
    exit_on_reverse = _b(p.get("exit_on_reverse", True))

    # ── 仓位管理 ──
    risk_percent = float(p.get("risk_percent", 2.0))
    max_leverage = float(p.get("max_leverage", 3.0))
    init_cash = float(p.get("initial_capital", 10000.0))

    # ── 固定引擎参数（非 AI 槽位）──
    fees = float(p.get("fees", 0.001))
    slippage_ticks = float(p.get("slippage_ticks", 50.0))
    tick_size = float(p.get("tick_size", 0.1))
    qty_step = float(p.get("qty_step", 0.001))
    min_qty = float(p.get("min_qty", 0.001))
    timeframe = str(p.get("_timeframe", "4h"))
    slip = slippage_ticks * tick_size

    idx = df.index
    o = df["open"].values.astype(float)
    h = df["high"].values.astype(float)
    l = df["low"].values.astype(float)
    c = df["close"].values.astype(float)
    n = len(c)

    # ── 计算 ATR ──
    prev_c = np.concatenate(([np.nan], c[:-1]))
    tr = np.nanmax(np.vstack([h - l, np.abs(h - prev_c), np.abs(l - prev_c)]), axis=0)
    atr = _rma(tr, atr_period)

    # ── 趋势过滤均线 ──
    trend_ma = _ema(c, trend_ma_period) if use_trend_filter else np.full(n, np.nan)

    # ── 计算入场原始信号（在收盘 i 确认，下一根 i+1 开盘成交）──
    long_raw = np.zeros(n, dtype=bool)
    short_raw = np.zeros(n, dtype=bool)
    indicators = {}

    if entry_type == "ma_cross":
        ma_fn = _ema if ma_type == "EMA" else _sma
        fast_ma = ma_fn(c, fast_period)
        slow_ma = ma_fn(c, slow_period)
        long_raw[1:] = (fast_ma[1:] > slow_ma[1:]) & (fast_ma[:-1] <= slow_ma[:-1])
        short_raw[1:] = (fast_ma[1:] < slow_ma[1:]) & (fast_ma[:-1] >= slow_ma[:-1])
        indicators[f"{ma_type}{fast_period}"] = pd.Series(fast_ma, index=idx)
        indicators[f"{ma_type}{slow_period}"] = pd.Series(slow_ma, index=idx)
    elif entry_type == "channel_breakout":
        ch_hi = pd.Series(h).rolling(channel_period, min_periods=channel_period).max().shift(1).values
        ch_lo = pd.Series(l).rolling(channel_period, min_periods=channel_period).min().shift(1).values
        long_raw[1:] = (c[1:] > ch_hi[1:]) & (~np.isnan(ch_hi[1:]))
        short_raw[1:] = (c[1:] < ch_lo[1:]) & (~np.isnan(ch_lo[1:]))
        indicators[f"通道上轨({channel_period})"] = pd.Series(ch_hi, index=idx)
        indicators[f"通道下轨({channel_period})"] = pd.Series(ch_lo, index=idx)
    elif entry_type == "rsi":
        rsi_vals = _rsi(c, rsi_period)
        long_raw[1:] = (rsi_vals[1:] < rsi_lower) & (rsi_vals[:-1] >= rsi_lower)
        short_raw[1:] = (rsi_vals[1:] > rsi_upper) & (rsi_vals[:-1] <= rsi_upper)
    elif entry_type == "bollinger":
        bb_mid = _sma(c, bb_period)
        bb_dev = pd.Series(c).rolling(bb_period, min_periods=bb_period).std(ddof=0).values
        bb_up = bb_mid + bb_std * bb_dev
        bb_lo = bb_mid - bb_std * bb_dev
        if bb_mode == "reversion":
            long_raw[1:] = (c[1:] < bb_lo[1:]) & (c[:-1] >= bb_lo[:-1])
            short_raw[1:] = (c[1:] > bb_up[1:]) & (c[:-1] <= bb_up[:-1])
        else:
            long_raw[1:] = (c[1:] > bb_up[1:]) & (c[:-1] <= bb_up[:-1])
            short_raw[1:] = (c[1:] < bb_lo[1:]) & (c[:-1] >= bb_lo[:-1])
        indicators[f"布林上轨({bb_period})"] = pd.Series(bb_up, index=idx)
        indicators[f"布林中轨({bb_period})"] = pd.Series(bb_mid, index=idx)
        indicators[f"布林下轨({bb_period})"] = pd.Series(bb_lo, index=idx)
    else:
        raise ValueError(f"不支持的入场方式：{entry_type}")

    if use_trend_filter:
        indicators[f"趋势过滤EMA({trend_ma_period})"] = pd.Series(trend_ma, index=idx)

    allow_long = direction in ("long_only", "both")
    allow_short = direction in ("short_only", "both")

    # ── 逐根状态机（收盘确认信号，次根开盘成交，盘中触发止损/止盈）──
    order_size = np.zeros(n, dtype=float)
    order_price = c.copy()

    pos = 0.0  # >0 多仓数量，<0 空仓数量
    entry_px = 0.0
    entry_bar = -1
    stop_px = np.nan
    tp_px = np.nan
    high_water = 0.0
    low_water = 0.0
    equity = init_cash  # 已平仓权益：仓位按当前权益的风险%计算，亏损后仓位随之缩小

    def _calc_qty(fill_px, atr_val):
        stop_dist = atr_val * atr_sl_mult
        if equity <= 0 or not np.isfinite(stop_dist) or stop_dist <= 0 or fill_px <= 0:
            return 0.0
        raw_qty = equity * (risk_percent / 100.0) / stop_dist
        max_qty = (equity * max_leverage) / fill_px
        q = min(raw_qty, max_qty)
        q = np.floor(q / qty_step) * qty_step
        return q if q >= min_qty else 0.0

    def _exit(bar, px):
        nonlocal pos, stop_px, tp_px, equity
        # 入场那根已经有一笔入场单，同一根再下平仓单会被 VBT 合并抵消（亏损凭空消失），改到下一根开盘离场
        if bar == entry_bar:
            bar = bar + 1
            px = max(tick_size, o[bar] - slip) if pos > 0 else o[bar] + slip
        order_size[bar] -= pos
        order_price[bar] = px
        equity += (px - entry_px) * pos - fees * (entry_px + px) * abs(pos)
        pos = 0.0
        stop_px = np.nan
        tp_px = np.nan

    for i in range(1, n - 1):
        atr_v = atr[i]
        if np.isnan(atr_v) or atr_v <= 0:
            continue

        # 1) 持仓期间：先检查当根盘中止损 / 止盈，再看反向信号
        if pos > 0.0:
            high_water = max(high_water, h[i])
            if use_trailing_stop:
                cand = high_water - atr_v * atr_trail_mult
                if np.isnan(stop_px) or cand > stop_px:
                    stop_px = cand

            if (not np.isnan(stop_px)) and (l[i] <= stop_px):
                _exit(i, max(tick_size, min(o[i], stop_px) - slip))
                continue
            if use_tp_r and (not np.isnan(tp_px)) and (h[i] >= tp_px):
                _exit(i, max(tick_size, max(o[i], tp_px) - slip))
                continue
            # 反向信号平仓（收盘确认，次根开盘成交）
            if exit_on_reverse and short_raw[i]:
                _exit(i + 1, max(tick_size, o[i + 1] - slip))
                continue

        elif pos < 0.0:
            low_water = min(low_water, l[i])
            if use_trailing_stop:
                cand = low_water + atr_v * atr_trail_mult
                if np.isnan(stop_px) or cand < stop_px:
                    stop_px = cand

            if (not np.isnan(stop_px)) and (h[i] >= stop_px):
                _exit(i, max(o[i], stop_px) + slip)
                continue
            if use_tp_r and (not np.isnan(tp_px)) and (l[i] <= tp_px):
                _exit(i, min(o[i], tp_px) + slip)
                continue
            if exit_on_reverse and long_raw[i]:
                _exit(i + 1, o[i + 1] + slip)
                continue

        # 2) 空仓状态：检查收盘入场信号（次根开盘成交，不做加仓；权益亏光后不再开仓）
        if pos == 0.0 and i + 2 < n:
            trend_ok_long = (not use_trend_filter) or ((not np.isnan(trend_ma[i])) and (c[i] > trend_ma[i]))
            trend_ok_short = (not use_trend_filter) or ((not np.isnan(trend_ma[i])) and (c[i] < trend_ma[i]))

            if allow_long and long_raw[i] and trend_ok_long and order_size[i + 1] == 0.0:
                fill_px = o[i + 1] + slip
                q = _calc_qty(fill_px, atr_v)
                if q >= min_qty:
                    order_size[i + 1] += q
                    order_price[i + 1] = fill_px
                    pos = q
                    entry_px = fill_px
                    entry_bar = i + 1
                    stop_dist = atr_v * atr_sl_mult
                    stop_px = entry_px - stop_dist
                    tp_px = (entry_px + stop_dist * tp_r_mult) if use_tp_r else np.nan
                    high_water = h[i + 1]
            elif allow_short and short_raw[i] and trend_ok_short and order_size[i + 1] == 0.0:
                fill_px = max(tick_size, o[i + 1] - slip)
                q = _calc_qty(fill_px, atr_v)
                if q >= min_qty:
                    order_size[i + 1] -= q
                    order_price[i + 1] = fill_px
                    pos = -q
                    entry_px = fill_px
                    entry_bar = i + 1
                    stop_dist = atr_v * atr_sl_mult
                    stop_px = entry_px + stop_dist
                    tp_px = (entry_px - stop_dist * tp_r_mult) if use_tp_r else np.nan
                    low_water = l[i + 1]

    close_s = df["close"].astype(float)
    freq = _TF_FREQ.get(timeframe, "4h")

    if not np.any(order_size != 0.0):
        pf = vbt.Portfolio.from_signals(
            close_s,
            pd.Series(False, index=idx),
            pd.Series(False, index=idx),
            init_cash=init_cash,
            fees=fees,
            freq=freq,
        )
        return pf, indicators

    size_s = pd.Series(order_size, index=idx)
    price_s = pd.Series(order_price, index=idx)

    # 海量 init_cash 建仓后再校准回真实本金，防止现货资金锁单导致仓位截断
    pf = vbt.Portfolio.from_orders(
        close_s,
        size=size_s,
        size_type="amount",
        direction="both",
        price=price_s,
        init_cash=1e10,
        fees=fees,
        freq=freq,
    )
    pf = pf.replace(init_cash=init_cash)
    return pf, indicators
