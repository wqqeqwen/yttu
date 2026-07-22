"""技术指标计算（EMA/MACD/RSI/ATR）+ 增强分析（v5）"""
import pandas as pd
import numpy as np
import ta


def compute_indicators(df, ema_fast=15, ema_slow=60, macd_fast=12,
                       macd_slow=26, macd_signal=9, rsi_period=14, atr_period=14):
    df = df.copy()
    df["ema15"] = ta.trend.ema_indicator(df["close"], window=ema_fast)
    df["ema60"] = ta.trend.ema_indicator(df["close"], window=ema_slow)
    macd = ta.trend.MACD(df["close"], window_slow=macd_slow,
                         window_fast=macd_fast, window_sign=macd_signal)
    df["macd_diff"] = macd.macd()
    df["macd_dea"] = macd.macd_signal()
    df["macd_hist"] = macd.macd_diff()
    df["rsi"] = ta.momentum.rsi(df["close"], window=rsi_period)
    df["atr"] = ta.volatility.average_true_range(df["high"], df["low"], df["close"], window=atr_period)
    return df


def _detect_crossover_history(df):
    """检测EMA交叉历史：最近一次金叉/死叉发生在几根K线前，以及当前是第几次交叉"""
    if len(df) < 3:
        return {"bars_since_last_cross": None, "last_cross_type": None,
                "cross_count_recent": 0}

    diff = df["ema15"] - df["ema60"]
    signs = diff.apply(lambda x: 1 if x > 0 else (-1 if x < 0 else 0))

    bars_since = None
    last_type = None
    cross_count = 0

    for i in range(len(signs) - 1, 0, -1):
        if signs.iloc[i] != signs.iloc[i - 1] and signs.iloc[i] != 0 and signs.iloc[i - 1] != 0:
            if bars_since is None:
                bars_since = len(signs) - 1 - i
                last_type = "golden_cross" if signs.iloc[i] > 0 else "death_cross"
            cross_count += 1
            if cross_count >= 5:
                break

    return {
        "bars_since_last_cross": bars_since,
        "last_cross_type": last_type,
        "cross_count_recent_50bars": cross_count,
    }


def _volume_stats(df, window=30):
    """成交量统计：近N根K线的量能特征"""
    if "volume" not in df.columns or len(df) < window:
        return {}

    vol = df["volume"].iloc[-window:]
    avg_vol = vol.mean()
    if avg_vol == 0:
        return {}

    last_5 = df.tail(5)
    stats = {
        "avg_volume_30": int(avg_vol),
        "last_5_candles_detail": [],
    }

    for _, r in last_5.iterrows():
        body = r["close"] - r["open"]
        candle_type = "bullish" if body > 0 else ("bearish" if body < 0 else "doji")
        body_size = abs(body)
        vol_ratio = round(r["volume"] / avg_vol, 2) if avg_vol > 0 else 0
        stats["last_5_candles_detail"].append({
            "time": str(r.get("datetime", r.name)),
            "type": candle_type,
            "body_size": round(body_size, 2),
            "high_low_range": round(r["high"] - r["low"], 2),
            "volume": int(r.get("volume", 0)),
            "volume_ratio": vol_ratio,
        })

    return stats


def _deviation_analysis(df):
    """乖离值分析：价格偏离EMA15的程度"""
    if len(df) < 2:
        return {}
    latest = df.iloc[-1]
    price = latest["close"]
    ema15 = latest["ema15"]
    ema60 = latest["ema60"]

    if ema15 == 0:
        return {}

    dev_from_ema15 = round(float((price - ema15) / ema15 * 100), 3)
    dev_from_ema60 = round(float((price - ema60) / ema60 * 100), 3)

    # 判断乖离是否过大（超过1.5倍ATR）
    atr = latest.get("atr", 0)
    too_large = False
    if atr > 0:
        too_large = bool(abs(price - ema15) > 1.5 * atr)

    return {
        "deviation_from_ema15_pct": dev_from_ema15,
        "deviation_from_ema60_pct": dev_from_ema60,
        "deviation_too_large": too_large,
        "price_vs_ema15": "above" if float(price) > float(ema15) else ("below" if float(price) < float(ema15) else "at"),
        "price_vs_ema60": "above" if float(price) > float(ema60) else ("below" if float(price) < float(ema60) else "at"),
    }


def _macd_histogram_trend(df, lookback=5):
    """MACD动能柱趋势分析：检测连续缩短/扩张"""
    if len(df) < lookback + 1:
        return {}

    hists = df["macd_hist"].iloc[-lookback:].values
    abs_hists = [abs(h) for h in hists]

    # 连续缩短计数（从最新往回数）
    contracting_count = 0
    for i in range(len(abs_hists) - 1, 0, -1):
        if abs_hists[i] < abs_hists[i - 1]:
            contracting_count += 1
        else:
            break

    # 连续扩张计数
    expanding_count = 0
    for i in range(len(abs_hists) - 1, 0, -1):
        if abs_hists[i] > abs_hists[i - 1]:
            expanding_count += 1
        else:
            break

    # 零轴位置
    latest_diff = df.iloc[-1]["macd_diff"]
    if latest_diff > 0.01:
        zero_axis = "above"
    elif latest_diff < -0.01:
        zero_axis = "below"
    else:
        zero_axis = "crossing"

    # 空转实 / 实转空 检测（动能柱颜色翻转）
    transition = None
    if len(hists) >= 2:
        curr = hists[-1]
        prev = hists[-2]
        if prev <= 0 < curr:
            transition = "bear_to_bull"   # 空转实（做多准备信号）
        elif prev >= 0 > curr:
            transition = "bull_to_bear"   # 实转空（做空准备信号）

    return {
        "consecutive_contracting": contracting_count,
        "consecutive_expanding": expanding_count,
        "macd_zero_axis": zero_axis,
        "macd_transition": transition,
        "last_5_hist": [round(float(h), 4) for h in hists],
    }


def _rsi_context(df, ema_rel, lookback=50):
    """RSI上下文分析：根据行情类型提供不同的RSI解读"""
    if len(df) < 5:
        return {}

    rsi = df["rsi"].iloc[-1]
    rsi_values = df["rsi"].iloc[-lookback:] if len(df) >= lookback else df["rsi"]

    # RSI触及80/20的次数（用于老大老二老三判定）
    rsi_80_touches = 0
    rsi_20_touches = 0
    in_80_zone = False
    in_20_zone = False

    for v in rsi_values:
        if v >= 78:
            if not in_80_zone:
                rsi_80_touches += 1
                in_80_zone = True
        else:
            in_80_zone = False
        if v <= 22:
            if not in_20_zone:
                rsi_20_touches += 1
                in_20_zone = True
        else:
            in_20_zone = False

    # 根据EMA关系判断RSI上下文
    context = "neutral"
    if ema_rel == "golden_cross":
        # 上涨趋势
        if rsi <= 22:
            context = "trend_buy_dip"
        elif rsi >= 78 and rsi_80_touches >= 3:
            context = "trend_third_top_divergence"
        elif rsi >= 78 and rsi_80_touches >= 2:
            context = "trend_second_top"
        elif rsi >= 78:
            context = "trend_first_top"
        elif rsi >= 48:
            context = "trend_confirm"
        else:
            context = "neutral"
    elif ema_rel == "death_cross":
        # 下跌趋势
        if rsi >= 78:
            context = "trend_sell_rally"
        elif rsi <= 22 and rsi_20_touches >= 3:
            context = "trend_third_bottom_divergence"
        elif rsi <= 22 and rsi_20_touches >= 2:
            context = "trend_second_bottom"
        elif rsi <= 22:
            context = "trend_first_bottom"
        elif rsi <= 52:
            context = "trend_confirm"
        else:
            context = "neutral"
    else:
        # 震荡
        if rsi >= 80:
            context = "ranging_sell"
        elif rsi <= 20:
            context = "ranging_buy"
        else:
            context = "ranging_neutral"

    return {
        "rsi_context": context,
        "rsi_80_touches": rsi_80_touches,
        "rsi_20_touches": rsi_20_touches,
    }


def _detect_divergence(df, lookback=30):
    """检测MACD背离（简化版：比较近期高低点与MACD）"""
    if len(df) < lookback:
        return {"macd_divergence": False, "divergence_type": None}

    recent = df.iloc[-lookback:]
    prices = recent["close"].values
    hists = recent["macd_hist"].values

    # 找最近两个高点（价格）
    highs_idx = []
    for i in range(2, len(prices) - 1):
        if prices[i] > prices[i-1] and prices[i] > prices[i+1] if i+1 < len(prices) else True:
            if prices[i] > prices[i-2]:
                highs_idx.append(i)

    # 找最近两个低点
    lows_idx = []
    for i in range(2, len(prices) - 1):
        if prices[i] < prices[i-1] and prices[i] < prices[i+1] if i+1 < len(prices) else True:
            if prices[i] < prices[i-2]:
                lows_idx.append(i)

    # 顶背离：价格创新高但MACD未创新高
    top_div = False
    if len(highs_idx) >= 2:
        h1, h2 = highs_idx[-2], highs_idx[-1]
        if prices[h2] > prices[h1] and hists[h2] < hists[h1]:
            top_div = True

    # 底背离：价格创新低但MACD未创新低
    bottom_div = False
    if len(lows_idx) >= 2:
        l1, l2 = lows_idx[-2], lows_idx[-1]
        if prices[l2] < prices[l1] and hists[l2] > hists[l1]:
            bottom_div = True

    if top_div:
        return {"macd_divergence": True, "divergence_type": "top"}
    elif bottom_div:
        return {"macd_divergence": True, "divergence_type": "bottom"}
    return {"macd_divergence": False, "divergence_type": None}


def _price_vs_ema_without_cross(df):
    """破均线但未交叉检测：价格穿越EMA60但EMA15未穿越EMA60"""
    if len(df) < 2:
        return {}
    latest = df.iloc[-1]
    price = latest["close"]
    ema15 = latest["ema15"]
    ema60 = latest["ema60"]

    # EMA15在EMA60上方（金叉通道）但价格在EMA60下方
    price_broke_below_without_cross = bool((ema15 > ema60) and (price < ema60))
    # EMA15在EMA60下方（死叉通道）但价格在EMA60上方
    price_broke_above_without_cross = bool((ema15 < ema60) and (price > ema60))

    return {
        "price_broke_ema60_without_cross": bool(price_broke_below_without_cross or price_broke_above_without_cross),
        "broke_direction": "below" if price_broke_below_without_cross else (
            "above" if price_broke_above_without_cross else None),
        "original_direction_still_valid": bool(price_broke_below_without_cross or price_broke_above_without_cross),
    }


def extract_analysis(df, timeframe, n_candles=10):
    if df is None or len(df) < 15:
        return {}
    latest = df.iloc[-1]
    prev = df.iloc[-2] if len(df) >= 2 else latest
    prev2 = df.iloc[-3] if len(df) >= 3 else latest

    ema15, ema60 = round(latest["ema15"], 2), round(latest["ema60"], 2)
    e15p, e60p = round(prev2["ema15"], 2), round(prev2["ema60"], 2)
    ema15_dir = "up" if ema15 > e15p else ("down" if ema15 < e15p else "flat")
    ema60_dir = "up" if ema60 > e60p else ("down" if ema60 < e60p else "flat")

    if ema15 > ema60 * 1.0005:
        ema_rel = "golden_cross"
    elif ema15 < ema60 * 0.9995:
        ema_rel = "death_cross"
    else:
        ema_rel = "tangled"

    window = min(30, len(df))
    candles = []
    for _, r in df.tail(n_candles).iterrows():
        candles.append({
            "time": str(r.get("datetime", r.name)),
            "open": round(r["open"], 2), "high": round(r["high"], 2),
            "low": round(r["low"], 2), "close": round(r["close"], 2),
            "volume": int(r.get("volume", 0)),
        })

    # EMA交叉历史
    cross_info = _detect_crossover_history(df)

    # 成交量统计
    vol_stats = _volume_stats(df, window=30)

    # v5 新增分析
    deviation = _deviation_analysis(df)
    macd_trend = _macd_histogram_trend(df)
    rsi_ctx = _rsi_context(df, ema_rel)
    divergence = _detect_divergence(df)
    ema_break = _price_vs_ema_without_cross(df)

    result = {
        "timeframe": timeframe,
        "ema15": ema15, "ema60": ema60,
        "ema15_direction": ema15_dir, "ema60_direction": ema60_dir,
        "ema_relationship": ema_rel, "ema_gap": round(ema15 - ema60, 2),
        "crossover_history": cross_info,
        "macd_diff": round(latest["macd_diff"], 4),
        "macd_dea": round(latest["macd_dea"], 4),
        "macd_hist": round(latest["macd_hist"], 4),
        "macd_hist_prev": round(prev["macd_hist"], 4),
        "macd_hist_direction": "expanding" if abs(latest["macd_hist"]) > abs(prev["macd_hist"]) else "contracting",
        "rsi": round(latest["rsi"], 2),
        "atr": round(latest["atr"], 2),
        "current_price": round(latest["close"], 2),
        "recent_high": round(df["high"].iloc[-window:].max(), 2),
        "recent_low": round(df["low"].iloc[-window:].min(), 2),
        "last_candles": candles,
        "volume_stats": vol_stats,
        # v5 新增
        **deviation,
        **macd_trend,
        **rsi_ctx,
        **divergence,
        **ema_break,
    }
    return result
