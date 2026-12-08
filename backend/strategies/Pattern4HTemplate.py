"""
Pattern 4H ATR 动态仓位策略模板 — VectorBT 格式（AI 填空专用模板）
逻辑来源：项目根目录 20261111BTC4HPINE.md（Pine v6，'20261111.Pattern 4H ATR Dynamic Position Strategy'）。
引擎约定参照 strategies/TurtleSslDualStrategy.py：信号K线收盘确认、下一根开盘成交、手续费 0.1%、
滑点 50 ticks × 0.1、固定本金算仓位、VBT 用海量 init_cash 建仓后 replace 回真实本金（防 lock_cash 砍单）。

AI 只能修改下方 p.get("参数名", 默认值) 里的默认值（由 backend/strategy_template.py 的 schema 严格校验后渲染），
不能改动任何交易逻辑代码。

形态（两条 SSL 通道 + 通道大小关系）：
  P1 多头排列   → 收盘突破 S2 上轨做多
  P2/P3 回调    → 先收盘跌破 S2 下轨就绪，再 MACD 金叉做多（受非对称 OBV 过滤）
  P4 空头排列   → 收盘跌破 S2 下轨做空
  P5 反弹       → 在 P5/P6 突破上轨就绪后，P5 出现 MACD 死叉做空（受 OBV 过滤；亏损后锁定直到回到 P4）
  P6            → 收盘突破 S2 上轨做多
  P7            → 加仓（统一倍数 mult_p7）
出场：ATR 初始/追踪止损、盘中百分比止损与 R 封顶、形态切换平仓（满最短持仓天数）、通道反向突破平仓。

与 Pine 的已知差异：
  - 起算时间过滤默认关闭（项目规则：回测一律从第一根K线跑到底）；
  - 资金费只在 Pine 图表上估算显示，这里同样不计入回测结果。
"""
import pandas as pd
import numpy as np
import vectorbt as vbt


ADD_ACT = "追踪激活即加"
ADD_BRK = "突破前高才加"
ADD_TREND = "转P1(空P4)才加"
ADD_OFF = "不加仓"

_TF_FREQ = {"15m": "15min", "1h": "1h", "4h": "4h", "1d": "1D"}


# ── 指标（对齐 Pine 口径，全部用 numpy 数组，15 分钟级数据也够快）────────────────

def _seed_smooth(vals, length, alpha):
    """Pine ta.rma / ta.ema：前 length-1 根为 NaN，第 length 根取 SMA 作锚点，之后指数平滑。"""
    n = len(vals)
    out = np.full(n, np.nan)
    start = length - 1
    while start < n and np.isnan(vals[start - length + 1:start + 1]).any():
        start += 1
    if start >= n:
        return out
    out[start] = np.mean(vals[start - length + 1:start + 1])
    for j in range(start + 1, n):
        v = vals[j]
        out[j] = np.nan if np.isnan(v) else alpha * v + (1 - alpha) * out[j - 1]
    return out


def _rma(vals, length):
    return _seed_smooth(vals, length, 1.0 / length)


def _ema(vals, length):
    return _seed_smooth(vals, length, 2.0 / (length + 1.0))


def _ma(src, vol, length, kind):
    s = pd.Series(src)
    if kind == "RMA":
        return _rma(src, length)
    if kind == "EMA":
        return _ema(src, length)
    if kind == "SMA":
        return s.rolling(length).mean().values
    if kind == "WMA":
        w = np.arange(1, length + 1, dtype=float)
        return s.rolling(length).apply(lambda x: np.dot(x, w) / w.sum(), raw=True).values
    if kind == "VWMA":
        v = pd.Series(vol)
        return ((s * v).rolling(length).sum() / v.rolling(length).sum()).values
    raise ValueError("不支持的均线类型：%s" % kind)


def _hlv(close, ma_hi, ma_lo):
    """SSL 方向：收盘在上轨上方 = 1，下轨下方 = -1，否则沿用上一根。"""
    n = len(close)
    out = np.full(n, np.nan)
    cur = np.nan
    for i in range(n):
        if close[i] > ma_hi[i]:
            cur = 1.0
        elif close[i] < ma_lo[i]:
            cur = -1.0
        out[i] = cur
    return out


def _obv_osc(close, volume, length):
    """非对称 OBV 振荡器（与 Pine obv_last_nonup 分支逐根等价）。"""
    n = len(close)
    delta = np.zeros(n)
    last_nonup = np.nan
    for i in range(n):
        ch = close[i] - close[i - 1] if i > 0 else np.nan
        if ch > 0:
            delta[i] = volume[i]
        else:
            delta[i] = -volume[i] if (not np.isnan(last_nonup) and close[i] < last_nonup) else 0.0
            last_nonup = close[i]
    obv = np.cumsum(delta)
    return obv - _ema(obv, length)


def _b(value):
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


# ── 主策略函数 ────────────────────────────────────────────────────────────────

def execute(df, parameters):
    p = parameters or {}

    # ── 形态开关（AI 槽位）──
    enable_p1_long = _b(p.get("enable_p1_long", True))
    enable_p2_long = _b(p.get("enable_p2_long", True))
    enable_p3_long = _b(p.get("enable_p3_long", True))
    enable_p4_short = _b(p.get("enable_p4_short", True))
    enable_p5_short = _b(p.get("enable_p5_short", True))
    enable_p6_long = _b(p.get("enable_p6_long", True))

    # ── 形态切换平仓 / 通道反向突破平仓 ──
    enable_p1_switch_exit = _b(p.get("enable_p1_switch_exit", True))
    enable_p4_switch_exit = _b(p.get("enable_p4_switch_exit", True))
    switch_exit_min_days = int(p.get("switch_exit_min_days", 1))
    enable_channel_exit = _b(p.get("enable_channel_exit", True))
    channel_exit_long = _b(p.get("channel_exit_long", True))
    channel_exit_short = _b(p.get("channel_exit_short", True))

    # ── MACD / OBV / 突破通道 ──
    macd_fast = int(p.get("macd_fast", 13))
    macd_slow = int(p.get("macd_slow", 21))
    macd_signal = int(p.get("macd_signal", 8))
    enable_obv_filter = _b(p.get("enable_obv_filter", True))
    obv_length = int(p.get("obv_length", 13))
    enable_obv_breakout_exempt = _b(p.get("enable_obv_breakout_exempt", True))
    system2_period = int(p.get("system2_period", 144))

    # ── 资金管理 ──
    base_risk_percent = float(p.get("base_risk_percent", 5.0))
    use_real_capital = _b(p.get("use_real_capital", True))
    real_capital = float(p.get("real_capital", 20000))
    init_cash = float(p.get("initial_capital", real_capital))
    mult_p1_l = float(p.get("mult_p1_l", 1.0))
    mult_p2_l = float(p.get("mult_p2_l", 1.0))
    mult_p3_l = float(p.get("mult_p3_l", 1.0))
    mult_p4_s = float(p.get("mult_p4_s", 1.0))
    mult_p5_s = float(p.get("mult_p5_s", 1.0))
    mult_p6_l = float(p.get("mult_p6_l", 1.0))

    # ── 加仓（P7）──
    pyramid_enable = _b(p.get("pyramid_enable", True))
    pyramid_max_count_long = int(p.get("pyramid_max_count_long", 1))
    pyramid_max_count_short = int(p.get("pyramid_max_count_short", 0))
    add_mode_p1 = str(p.get("add_mode_p1", "追踪激活即加"))
    add_mode_p2 = str(p.get("add_mode_p2", "转P1(空P4)才加"))
    add_mode_p3 = str(p.get("add_mode_p3", "追踪激活即加"))
    add_mode_p4 = str(p.get("add_mode_p4", "突破前高才加"))
    add_mode_p5 = str(p.get("add_mode_p5", "不加仓"))
    add_mode_p6 = str(p.get("add_mode_p6", "追踪激活即加"))
    mult_p7 = float(p.get("mult_p7", 1.7))

    # ── 价格止损（盘中硬止损）──
    enable_realtime_stop = _b(p.get("enable_realtime_stop", True))
    realtime_stop_percent = float(p.get("realtime_stop_percent", 4.0))
    enable_add_cap = _b(p.get("enable_add_cap", True))
    add_cap_r = float(p.get("add_cap_r", 2.25))
    enable_base_cap = _b(p.get("enable_base_cap", True))
    base_cap_r = float(p.get("base_cap_r", 2.0))
    enable_pre_stop = _b(p.get("enable_pre_stop", True))

    # ── ATR 止损 / 追踪止损 ──
    atr_period = int(p.get("atr_period", 55))
    atr_mult_init = float(p.get("atr_mult_init", 2.0))
    atr_mult_long_trail = float(p.get("atr_mult_long_trail", 11.0))
    atr_mult_short_trail = float(p.get("atr_mult_short_trail", 3.0))
    enable_trailing_stop = _b(p.get("enable_trailing_stop", True))
    profit_atr_mult_long = float(p.get("profit_atr_mult_long", 4.0))
    profit_atr_mult_short = float(p.get("profit_atr_mult_short", 5.0))
    use_breakeven = _b(p.get("use_breakeven", True))

    # ── SSL 通道 ──
    ma1_length = int(p.get("ma1_length", 144))
    ma1_type = str(p.get("ma1_type", "RMA"))
    ma3_length = int(p.get("ma3_length", 576))
    ma3_type = str(p.get("ma3_type", "RMA"))

    # ── 引擎口径（非 AI 槽位）──
    fees = float(p.get("fees", 0.001))
    slippage_ticks = float(p.get("slippage_ticks", 50))
    tick_size = float(p.get("tick_size", 0.1))
    qty_step = float(p.get("qty_step", 0.001))
    min_qty = float(p.get("min_qty", 0.001))
    enable_time_filter = _b(p.get("enable_time_filter", False))
    start_time = p.get("start_time", "2022-01-01")
    timeframe = str(p.get("_timeframe", "4h"))

    add_mode = {1: add_mode_p1, 2: add_mode_p2, 3: add_mode_p3, 4: add_mode_p4, 5: add_mode_p5, 6: add_mode_p6}
    mult = {1: mult_p1_l, 2: mult_p2_l, 3: mult_p3_l, 4: mult_p4_s, 5: mult_p5_s, 6: mult_p6_l}
    pattern_on = {1: enable_p1_long, 2: enable_p2_long, 3: enable_p3_long,
                  4: enable_p4_short, 5: enable_p5_short, 6: enable_p6_long}
    start_ts = pd.Timestamp(start_time) if enable_time_filter else None

    # ── 指标 ──
    idx = df.index
    o = df["open"].values.astype(float)
    h = df["high"].values.astype(float)
    l = df["low"].values.astype(float)
    c = df["close"].values.astype(float)
    v = df["volume"].values.astype(float)
    n = len(c)

    prev_c = np.concatenate(([np.nan], c[:-1]))
    tr = np.nanmax(np.vstack([h - l, np.abs(h - prev_c), np.abs(l - prev_c)]), axis=0)
    atr = _rma(tr, atr_period)

    ma1 = _ma(h, v, ma1_length, ma1_type)
    ma2 = _ma(l, v, ma1_length, ma1_type)
    ma3 = _ma(h, v, ma3_length, ma3_type)
    ma4 = _ma(l, v, ma3_length, ma3_type)
    hlv1 = _hlv(c, ma1, ma2)
    hlv2 = _hlv(c, ma3, ma4)
    c1_gt_c2 = (ma1 > ma3) & (ma2 > ma4)
    c1_lt_c2 = (ma1 < ma3) & (ma2 < ma4)

    macd_line = _ema(c, macd_fast) - _ema(c, macd_slow)
    macd_sig = _ema(macd_line, macd_signal)
    macd_golden = np.zeros(n, dtype=bool)
    macd_death = np.zeros(n, dtype=bool)
    macd_golden[1:] = (macd_line[1:] > macd_sig[1:]) & (macd_line[:-1] <= macd_sig[:-1])
    macd_death[1:] = (macd_line[1:] < macd_sig[1:]) & (macd_line[:-1] >= macd_sig[:-1])

    obv_osc = _obv_osc(c, v, obv_length)

    s2_high = pd.Series(h).rolling(system2_period).max().shift(1).values
    s2_low = pd.Series(l).rolling(system2_period).min().shift(1).values

    # ── 状态机 ──
    order_times, order_prices, order_sizes, order_dirs = [], [], [], []
    trades_out = []
    legs = []

    pos = 0.0
    pos_avg = 0.0
    cash = init_cash
    cur_pat = 0
    entry_pattern = 0
    entry_price_first = 0.0
    entry_time_ts = None
    entry_fill_i = -1

    long_stop = np.nan
    long_trail = False
    long_trail_just = False
    short_stop = np.nan
    short_trail = False
    short_trail_just = False
    has_p1 = False
    has_p4 = False
    dip_ready = False
    p5_ready = False
    p5_locked = False
    pending_p5_lock = None
    pyr_long = 0
    pyr_short = 0
    pending_add_qty = 0.0
    pending_add_price = 0.0
    pending_add_signal_price = 0.0

    def _record(ts, px, size, direction, slip=True):
        fill_px = px + (slippage_ticks * tick_size if slip else 0.0) * (1 if direction == 1 else -1)
        if fill_px <= 0:
            raise ValueError("滑点把成交价算成了非正数，请检查 slippage_ticks / tick_size。")
        order_times.append(ts)
        order_prices.append(fill_px)
        order_sizes.append(abs(size))
        order_dirs.append(direction)
        return fill_px

    def _close_legs(direction_str, exit_ts, exit_px, exit_signal, status="Closed", charge_exit_fee=True):
        total = 0.0
        for leg in legs:
            ep = float(leg["entry_px"])
            q = float(leg["qty"])
            gross = (exit_px - ep) * q if direction_str == "Long" else (ep - exit_px) * q
            ret = (exit_px - ep) / ep if direction_str == "Long" else (ep - exit_px) / ep
            pnl = gross - ep * q * fees - (exit_px * q * fees if charge_exit_fee else 0.0)
            total += pnl
            trades_out.append({
                "Entry Timestamp": str(leg["entry_ts"]),
                "Exit Timestamp": str(exit_ts),
                "Avg Entry Price": round(ep, 2),
                "Avg Exit Price": round(float(exit_px), 2),
                "Direction": direction_str,
                "Size": round(q, 6),
                "PnL": round(float(pnl), 2),
                "Return": round(float(ret), 6),
                "Status": status,
                "Signal": leg["signal"],
                "ExitSignal": exit_signal,
            })
        return total

    def _qty(atr_v, m, equity):
        acct = real_capital if use_real_capital else equity
        raw = acct * base_risk_percent * m / 100 / max(atr_v * atr_mult_init, 0.01)
        q = round(float(np.floor(raw / qty_step + 1e-9) * qty_step), 6)
        return 0.0 if q < min_qty else q

    def _hard_stop(is_long, avg, qty, has_add, risk_unit):
        d = -1.0 if is_long else 1.0
        sl = avg * (1 + d * realtime_stop_percent / 100)
        kind = "Price SL"
        cap_r = (add_cap_r if enable_add_cap else None) if has_add else (base_cap_r if enable_base_cap else None)
        if cap_r is not None and qty > 0:
            cap = avg + d * risk_unit * cap_r / qty
            if (cap > sl) if is_long else (cap < sl):
                sl = cap
                kind = "Add Cap SL" if has_add else "Base Cap SL"
        return sl, kind

    for i in range(1, n - 1):
        cl, hi, lo, atr_v = c[i], h[i], l[i], atr[i]
        next_open = o[i + 1]
        next_ts = idx[i + 1]
        if np.isnan(atr_v) or atr_v <= 0:
            continue

        # 爆仓检测
        if pos > 0:
            worst = cash + (lo - pos_avg) * pos
        elif pos < 0:
            worst = cash + (pos_avg - hi) * abs(pos)
        else:
            worst = cash
        if worst <= 0:
            if pos != 0:
                d = -1 if pos > 0 else 1
                fill = _record(idx[i], cl, abs(pos), d)
                cash += _close_legs("Long" if pos > 0 else "Short", idx[i], fill, "Liquidation", status="Liquidated")
            pos = 0.0
            legs = []
            break

        # 形态
        h1, h2 = hlv1[i], hlv2[i]
        gt, lt = c1_gt_c2[i], c1_lt_c2[i]
        if h1 == 1 and h2 == 1 and gt:
            cur_pat = 1
        elif h1 == -1 and h2 == 1 and gt:
            cur_pat = 2
        elif h1 == -1 and h2 == -1 and gt:
            cur_pat = 3
        elif h1 == -1 and h2 == -1 and lt:
            cur_pat = 4
        elif h1 == 1 and h2 == -1 and lt:
            cur_pat = 5
        elif h1 == 1 and h2 == 1 and lt:
            cur_pat = 6
        if p5_locked and cur_pat == 4:
            p5_locked = False
        if pending_p5_lock is not None:
            # 上一根决定、本根开盘平掉的 P5 空单：Pine 在本根先解锁判断，再按盈亏加锁
            p5_locked = pending_p5_lock
            pending_p5_lock = None

        obv_v = obv_osc[i]
        obv_long_ok = (not enable_obv_filter) or (obv_v > 0)
        obv_short_ok = (not enable_obv_filter) or (obv_v < 0)
        s2h, s2l = s2_high[i], s2_low[i]
        s2_bl = (not np.isnan(s2h)) and (not np.isnan(s2_high[i - 1])) and cl > s2h and c[i - 1] <= s2_high[i - 1]
        s2_bs = (not np.isnan(s2l)) and (not np.isnan(s2_low[i - 1])) and cl < s2l and c[i - 1] >= s2_low[i - 1]

        # MACD 就绪（P2/P3 跌破下轨；P5/P6 突破上轨）
        if cur_pat not in (2, 3):
            dip_ready = False
        elif (not np.isnan(s2l)) and cl < s2l:
            dip_ready = True
        if cur_pat not in (5, 6):
            p5_ready = False
        elif s2_bl:
            p5_ready = True

        # 上一根收盘时的盘中止损基准
        prev_avg = pos_avg
        prev_qty = abs(pos) - pending_add_qty
        prev_add_cnt = pyr_long if pos > 0 else pyr_short
        risk_unit = (real_capital if use_real_capital else cash) * base_risk_percent / 100
        if enable_pre_stop and pending_add_qty > 0 and prev_qty > 0:
            prev_avg = (prev_avg * prev_qty + pending_add_signal_price * pending_add_qty) / (prev_qty + pending_add_qty)
            prev_qty = prev_qty + pending_add_qty
        if pending_add_qty > 0:
            tot = abs(pos)
            pos_avg = (pos_avg * (tot - pending_add_qty) + pending_add_price * pending_add_qty) / tot
            if use_breakeven:
                if pos > 0 and long_trail:
                    long_stop = max(long_stop, pos_avg)
                elif pos < 0 and short_trail:
                    short_stop = min(short_stop, pos_avg)
            pending_add_qty = 0.0

        closing = False
        is_fill_bar = (i == entry_fill_i)

        if pos != 0:
            is_long = pos > 0
            if is_long and cur_pat == 1:
                has_p1 = True
            if (not is_long) and cur_pat == 4:
                has_p4 = True
            aged = entry_time_ts is not None and (idx[i] - entry_time_ts).total_seconds() >= switch_exit_min_days * 86400
            if is_long:
                exit_pat = enable_p1_switch_exit and has_p1 and cur_pat != 1 and aged
                exit_chan = enable_channel_exit and channel_exit_long and (not np.isnan(s2l)) and cl < s2l
            else:
                exit_pat = enable_p4_switch_exit and has_p4 and cur_pat != 4 and aged
                exit_chan = enable_channel_exit and channel_exit_short and (not np.isnan(s2h)) and cl > s2h

            if is_fill_bar:
                rt_sl, rt_kind = _hard_stop(is_long, entry_price_first, abs(pos), False, risk_unit)
            else:
                rt_sl, rt_kind = _hard_stop(is_long, prev_avg, prev_qty, prev_add_cnt > 0, risk_unit)
            hit_rt = enable_realtime_stop and (enable_pre_stop or not is_fill_bar) and (lo <= rt_sl if is_long else hi >= rt_sl)

            exit_now_signal = None
            exit_at_next = False
            if hit_rt:
                exit_now_signal = rt_kind
            else:
                if not is_fill_bar and enable_trailing_stop:
                    if is_long:
                        if not long_trail and hi - pos_avg >= atr_v * profit_atr_mult_long:
                            long_trail = True
                            long_trail_just = True
                            calc = hi - atr_v * atr_mult_long_trail
                            long_stop = max(pos_avg, calc) if use_breakeven else calc
                        if long_trail and not long_trail_just:
                            long_stop = max(long_stop, cl - atr_v * atr_mult_long_trail)
                        if pyr_long > 0 and long_trail and not long_trail_just and not use_breakeven:
                            long_stop = max(long_stop, max(cl - atr_v * atr_mult_long_trail, entry_price_first))
                    else:
                        if not short_trail and pos_avg - lo >= atr_v * profit_atr_mult_short:
                            short_trail = True
                            short_trail_just = True
                            calc = lo + atr_v * atr_mult_short_trail
                            short_stop = min(pos_avg, calc) if use_breakeven else calc
                        if short_trail and not short_trail_just:
                            short_stop = min(short_stop, cl + atr_v * atr_mult_short_trail)
                        if pyr_short > 0 and short_trail and not short_trail_just and not use_breakeven:
                            short_stop = min(short_stop, min(cl + atr_v * atr_mult_short_trail, entry_price_first))
                stop = long_stop if is_long else short_stop
                trail = long_trail if is_long else short_trail
                hit_sl = (not np.isnan(stop)) and (cl < stop if is_long else cl > stop)
                if exit_pat or exit_chan or hit_sl:
                    exit_at_next = True
                    if exit_pat:
                        exit_now_signal = "P1 Pattern Switch Exit Long" if is_long else "P4 Pattern Switch Exit Short"
                    elif exit_chan:
                        exit_now_signal = "Channel Exit Long" if is_long else "Channel Exit Short"
                    else:
                        exit_now_signal = "Trailing SL" if trail else "ATR SL"

            if exit_now_signal is not None:
                d = -1 if is_long else 1
                if exit_at_next:
                    fill = _record(next_ts, next_open, abs(pos), d)
                    pnl = _close_legs("Long" if is_long else "Short", next_ts, fill, exit_now_signal)
                else:
                    # 盘中止损：开盘已越过止损价按开盘价成交（跳空）
                    px = min(o[i], rt_sl) if is_long else max(o[i], rt_sl)
                    fill = _record(idx[i], px, abs(pos), d)
                    pnl = _close_legs("Long" if is_long else "Short", idx[i], fill, exit_now_signal)
                cash += pnl
                if entry_pattern == 5 and not is_long:
                    if exit_at_next:
                        pending_p5_lock = pnl <= 0
                    else:
                        p5_locked = pnl <= 0
                pos = 0.0
                pos_avg = 0.0
                legs = []
                long_stop = np.nan
                long_trail = long_trail_just = False
                short_stop = np.nan
                short_trail = short_trail_just = False
                entry_pattern = 0
                entry_time_ts = None
                has_p1 = has_p4 = False
                pyr_long = pyr_short = 0
                pending_add_qty = 0.0
                closing = True
                if exit_at_next:
                    # 下一根开盘才平：Pine 在下一根才清就绪标志并重新判定
                    dip_ready = False
                    p5_ready = False
                    continue
                # 盘中出场：本根收盘已空仓，就绪标志清零后按本根条件重演，可立即出新信号
                dip_ready = cur_pat in (2, 3) and (not np.isnan(s2l)) and cl < s2l
                p5_ready = cur_pat in (5, 6) and s2_bl

        # 加仓（P7）
        if pos != 0 and not closing and not is_fill_bar and pyramid_enable:
            is_long = pos > 0
            cnt = pyr_long if is_long else pyr_short
            cnt_max = pyramid_max_count_long if is_long else pyramid_max_count_short
            if cnt_max > 0 and cnt < cnt_max:
                mode = add_mode.get(entry_pattern, ADD_OFF)
                trail_active = long_trail if is_long else short_trail
                trail_just = long_trail_just if is_long else short_trail_just
                trig = False
                if mode == ADD_ACT:
                    trig = trail_just
                elif mode == ADD_BRK:
                    trig = trail_active and ((not np.isnan(s2h) and cl > s2h) if is_long else (not np.isnan(s2l) and cl < s2l))
                elif mode == ADD_TREND:
                    trig = trail_active and cur_pat == (1 if is_long else 4)
                if trig:
                    eq = cash + (cl - pos_avg) * pos
                    add_qty = _qty(atr_v, mult_p7, eq)
                    if add_qty >= min_qty:
                        d = 1 if is_long else -1
                        fill = _record(next_ts, next_open, add_qty, d)
                        if is_long:
                            pyr_long += 1
                        else:
                            pyr_short += 1
                        pos += d * add_qty
                        pending_add_qty = add_qty
                        pending_add_price = fill
                        pending_add_signal_price = cl
                        legs.append({"entry_ts": next_ts, "entry_px": fill, "qty": add_qty,
                                     "signal": "Scale-in Long-P7" if is_long else "Scale-in Short-P7"})

        long_trail_just = False
        short_trail_just = False

        # 入场（空仓时）
        if pos == 0.0:
            signal_long = None
            signal_short = None
            if cur_pat in (1, 6) and s2_bl:
                signal_long = "S2"
            elif ((cur_pat == 2 or cur_pat == 3) and dip_ready) and macd_golden[i]:
                signal_long = "MACD"
            elif cur_pat == 4 and s2_bs:
                signal_short = "S2"
            elif cur_pat == 5 and p5_ready and macd_death[i] and not p5_locked:
                signal_short = "MACD"

            if not pattern_on.get(cur_pat, False):
                signal_long = None
                signal_short = None
            if not obv_long_ok and not (enable_obv_breakout_exempt and signal_long is not None and signal_long != "MACD"):
                signal_long = None
            if not obv_short_ok and not (enable_obv_breakout_exempt and signal_short is not None and signal_short != "MACD"):
                signal_short = None
            if start_ts is not None and idx[i] < start_ts:
                signal_long = None
                signal_short = None

            if signal_long or signal_short:
                is_long = signal_long is not None
                if is_long:
                    dip_ready = False
                else:
                    p5_ready = False
                q = _qty(atr_v, mult.get(cur_pat, 1.0), cash)
                if q >= min_qty:
                    d = 1 if is_long else -1
                    fill = _record(next_ts, next_open, q, d)
                    pos = d * q
                    pos_avg = fill
                    entry_pattern = cur_pat
                    entry_fill_i = i + 1
                    entry_price_first = cl
                    entry_time_ts = idx[i]
                    if is_long:
                        long_stop = fill - atr_v * atr_mult_init
                        long_trail = long_trail_just = False
                        has_p1 = (cur_pat == 1)
                        pyr_long = 0
                    else:
                        short_stop = fill + atr_v * atr_mult_init
                        short_trail = short_trail_just = False
                        has_p4 = (cur_pat == 4)
                        pyr_short = 0
                    sig = signal_long if is_long else signal_short
                    legs = [{"entry_ts": next_ts, "entry_px": fill, "qty": q,
                             "signal": "%s %s-P%d" % (sig, "Long" if is_long else "Short", cur_pat)}]

    # 回测结束仍持仓：按最后收盘价记为未平仓（不加滑点、不扣出场手续费，对齐 TV）
    if pos != 0.0 and legs:
        d = -1 if pos > 0 else 1
        fill = _record(idx[n - 1], c[n - 1], abs(pos), d, slip=False)
        _close_legs("Long" if pos > 0 else "Short", idx[n - 1], fill, "End of Backtest", status="Open", charge_exit_fee=False)

    close_s = df["close"].astype(float)
    freq = _TF_FREQ.get(timeframe, "4h")
    if not order_times:
        pf = vbt.Portfolio.from_signals(close_s, pd.Series(False, index=idx), pd.Series(False, index=idx),
                                        init_cash=init_cash, fees=fees, freq=freq)
        return pf, {}

    order_size = pd.Series(0.0, index=idx)
    order_price = close_s.copy()
    for ts, px, sz, d in zip(order_times, order_prices, order_sizes, order_dirs):
        order_size.loc[ts] += sz * (1 if d == 1 else -1)
        order_price.loc[ts] = px

    # 防 lock_cash 砍单：海量现金建仓后校准回真实本金（见 AGENTS.md）
    pf = vbt.Portfolio.from_orders(close_s, size=order_size, size_type="amount", direction="both",
                                   price=order_price, init_cash=1e10, fees=fees, freq=freq)
    pf = pf.replace(init_cash=init_cash)

    ssl_up1 = np.where(hlv1 < 0, ma2, ma1)
    ssl_dn1 = np.where(hlv1 < 0, ma1, ma2)
    ssl_up2 = np.where(hlv2 < 0, ma4, ma3)
    ssl_dn2 = np.where(hlv2 < 0, ma3, ma4)
    indicators = {
        "SSL1上轨": pd.Series(ssl_up1, index=idx),
        "SSL1下轨": pd.Series(ssl_dn1, index=idx),
        "SSL2上轨": pd.Series(ssl_up2, index=idx),
        "SSL2下轨": pd.Series(ssl_dn2, index=idx),
        "S2突破上轨": pd.Series(s2_high, index=idx),
        "S2突破下轨": pd.Series(s2_low, index=idx),
    }
    return pf, indicators, trades_out
