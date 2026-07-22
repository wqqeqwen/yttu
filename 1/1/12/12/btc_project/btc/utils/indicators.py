"""
技术指标计算模块 v4
新增：K线形态识别、MACD零轴判断、RSI上下文分析、支撑压力位计算
"""
import pandas as pd
import numpy as np
from models.schemas import EmaRelationship, EmaDirection


def _native(obj):
    """递归将numpy类型转为Python原生类型，防止JSON序列化问题"""
    if isinstance(obj, dict):
        return {k: _native(v) for k, v in obj.items()}
    elif isinstance(obj, (list, tuple)):
        return [_native(v) for v in obj]
    elif isinstance(obj, (np.integer,)):
        return int(obj)
    elif isinstance(obj, (np.floating,)):
        return float(obj)
    elif isinstance(obj, (np.bool_,)):
        return bool(obj)
    elif isinstance(obj, np.ndarray):
        return obj.tolist()
    return obj


def calculate_ema(series: pd.Series, period: int) -> pd.Series:
    """
    计算EMA - 使用SMA初始化，与Binance/TradingView一致
    自动跳过输入中的前导NaN值
    """
    values = series.values.astype(float)
    result = np.full(len(values), np.nan)

    # 找到第一个非NaN的位置
    first_valid = 0
    for i in range(len(values)):
        if not np.isnan(values[i]):
            first_valid = i
            break
    else:
        return pd.Series(result, index=series.index)  # 全是NaN

    valid_count = len(values) - first_valid
    if valid_count < period:
        # 有效数据不足，退化为ewm
        return series.ewm(span=period, min_periods=period).mean()

    # 第一个EMA值 = 从first_valid开始的period根SMA
    sma_end = first_valid + period
    sma = np.mean(values[first_valid:sma_end])
    result[sma_end - 1] = sma

    # 之后用标准EMA递推
    alpha = 2.0 / (period + 1)
    for i in range(sma_end, len(values)):
        result[i] = alpha * values[i] + (1 - alpha) * result[i - 1]

    return pd.Series(result, index=series.index)


def calculate_macd(close: pd.Series, fast: int = 12, slow: int = 26, signal: int = 9):
    ema_fast = calculate_ema(close, fast)
    ema_slow = calculate_ema(close, slow)
    diff = ema_fast - ema_slow
    dea = calculate_ema(diff, signal)
    hist = 2 * (diff - dea)
    return diff, dea, hist


def calculate_rsi(close: pd.Series, period: int = 14) -> pd.Series:
    delta = close.diff()
    gain = delta.where(delta > 0, 0.0)
    loss = (-delta).where(delta < 0, 0.0)
    avg_gain = gain.ewm(alpha=1/period, min_periods=period).mean()
    avg_loss = loss.ewm(alpha=1/period, min_periods=period).mean()
    rs = avg_gain / avg_loss.replace(0, np.nan)
    rsi = 100 - (100 / (1 + rs))
    return rsi.fillna(50)


def calculate_atr(df: pd.DataFrame, period: int = 14) -> pd.Series:
    """计算ATR（平均真实波幅）"""
    high = df["high"]
    low = df["low"]
    close = df["close"]
    tr1 = high - low
    tr2 = (high - close.shift(1)).abs()
    tr3 = (low - close.shift(1)).abs()
    tr = pd.concat([tr1, tr2, tr3], axis=1).max(axis=1)
    return tr.rolling(window=period, min_periods=1).mean()


def determine_direction(series: pd.Series, lookback: int = 3) -> EmaDirection:
    if len(series) < lookback + 1:
        return EmaDirection.FLAT
    recent = series.iloc[-lookback:]
    first = recent.iloc[0]
    last = recent.iloc[-1]
    diff_pct = (last - first) / abs(first) if first != 0 else 0
    if diff_pct > 0.0001:
        return EmaDirection.UP
    elif diff_pct < -0.0001:
        return EmaDirection.DOWN
    return EmaDirection.FLAT


def determine_ema_relationship(ema15: float, ema60: float, gap_threshold_pct: float = 0.001) -> EmaRelationship:
    if ema60 == 0:
        return EmaRelationship.TANGLED
    gap_pct = abs(ema15 - ema60) / ema60
    if gap_pct < gap_threshold_pct:
        return EmaRelationship.TANGLED
    if ema15 > ema60:
        return EmaRelationship.GOLDEN_CROSS
    return EmaRelationship.DEATH_CROSS


def calculate_all_indicators(
    df: pd.DataFrame,
    ema_fast: int = 15,
    ema_slow: int = 60,
    macd_fast: int = 12,
    macd_slow: int = 26,
    macd_signal: int = 9,
    rsi_period: int = 14
) -> pd.DataFrame:
    df = df.copy()

    # EMA
    df["ema15"] = calculate_ema(df["close"], ema_fast)
    df["ema60"] = calculate_ema(df["close"], ema_slow)

    # MACD（参数由config.strategy指定，yaml中已设为15/60与主图均线一致）
    # 注：此前额外计算的 macd_diff_15_60/macd_dea_15_60 与主MACD完全重复
    # （config已是15/60），重复字段会浪费token且可能让LLM困惑，已移除。
    diff, dea, hist = calculate_macd(df["close"], macd_fast, macd_slow, macd_signal)
    df["macd_diff"] = diff
    df["macd_dea"] = dea
    df["macd_hist"] = hist

    # RSI
    df["rsi"] = calculate_rsi(df["close"], rsi_period)

    # ATR
    df["atr"] = calculate_atr(df, 14)

    return df


# ============================================================
# K线形态分析 (L9 课程)
# ============================================================

def analyze_candle_pattern(df: pd.DataFrame, n_recent: int = 5) -> dict:
    """
    分析最近K线的形态特征
    返回形态描述和关键信号
    """
    if len(df) < n_recent + 1:
        return {"pattern": "insufficient_data", "signals": []}

    recent = df.tail(n_recent)
    latest = df.iloc[-1]
    atr = float(df["atr"].iloc[-1]) if "atr" in df.columns else 0

    body = abs(float(latest["close"]) - float(latest["open"]))
    upper_wick = float(latest["high"]) - max(float(latest["close"]), float(latest["open"]))
    lower_wick = min(float(latest["close"]), float(latest["open"])) - float(latest["low"])
    total_range = float(latest["high"]) - float(latest["low"])
    is_bullish = float(latest["close"]) > float(latest["open"])

    signals = []
    pattern = "normal"

    if total_range > 0:
        body_ratio = body / total_range
        upper_ratio = upper_wick / total_range
        lower_ratio = lower_wick / total_range
    else:
        body_ratio = upper_ratio = lower_ratio = 0

    # 大阳线/大阴线判定（实体>ATR*1.5且实体占比>70%）
    if atr > 0 and body > atr * 1.5 and body_ratio > 0.7:
        if is_bullish:
            pattern = "big_bullish"
            signals.append("大阳线(可能庄家拉升)")
        else:
            pattern = "big_bearish"
            signals.append("大阴线(可能庄家砸盘)")

    # 长下影线（下影线>实体*2且>ATR*0.8）
    elif lower_wick > body * 2 and atr > 0 and lower_wick > atr * 0.8:
        pattern = "long_lower_wick"
        signals.append("长下影线(下方有强支撑)")

    # 长上影线
    elif upper_wick > body * 2 and atr > 0 and upper_wick > atr * 0.8:
        pattern = "long_upper_wick"
        signals.append("长上影线(上方有强压力)")

    # 十字星（实体很小，上下影线都较长）
    elif body_ratio < 0.1 and total_range > atr * 0.5:
        pattern = "doji"
        signals.append("十字星(方向不明,可能变盘)")

    # 检查连续大阳/大阴（庄家行为）
    big_bullish_count = 0
    big_bearish_count = 0
    for _, row in recent.iterrows():
        b = abs(float(row["close"]) - float(row["open"]))
        if atr > 0 and b > atr * 1.2:
            if float(row["close"]) > float(row["open"]):
                big_bullish_count += 1
            else:
                big_bearish_count += 1

    if big_bullish_count >= 3:
        signals.append("连续大阳线(庄家强力拉升)")
    if big_bearish_count >= 3:
        signals.append("连续大阴线(庄家砸盘出货)")

    # 检查是否为空头/多头陷阱（急速插针后回收）
    if n_recent >= 3 and len(df) >= 3:
        prev2 = df.iloc[-3]
        prev1 = df.iloc[-2]
        # 空头陷阱：prev1大跌，latest大涨回收
        if (atr > 0
            and float(prev1["close"]) < float(prev1["open"])  # 前K跌
            and float(prev1["open"]) - float(prev1["close"]) > atr * 1.5
            and float(latest["close"]) > float(latest["open"])  # 当前K涨
            and float(latest["close"]) - float(latest["open"]) > atr * 1.0
            and float(latest["close"]) > float(prev1["open"]) * 0.998):
            signals.append("疑似空头陷阱(急跌后快速拉回)")
        # 多头陷阱
        if (atr > 0
            and float(prev1["close"]) > float(prev1["open"])
            and float(prev1["close"]) - float(prev1["open"]) > atr * 1.5
            and float(latest["close"]) < float(latest["open"])
            and float(latest["open"]) - float(latest["close"]) > atr * 1.0
            and float(latest["close"]) < float(prev1["open"]) * 1.002):
            signals.append("疑似多头陷阱(急涨后快速回落)")

    return {
        "pattern": pattern,
        "body_ratio": round(body_ratio, 3),
        "upper_wick_ratio": round(upper_ratio, 3),
        "lower_wick_ratio": round(lower_ratio, 3),
        "is_bullish": is_bullish,
        "signals": signals,
    }


# ============================================================
# MACD深度分析 (L11-13 课程)
# ============================================================

def analyze_macd_context(df: pd.DataFrame) -> dict:
    """
    MACD深度分析：零轴位置、背离检测、动能变化
    """
    if len(df) < 30:
        return {"zero_axis": "unknown", "divergence": False, "momentum": "unknown"}

    latest = df.iloc[-1]
    macd_diff = float(latest["macd_diff"])
    macd_hist = float(latest["macd_hist"])
    macd_hist_prev = float(df.iloc[-2]["macd_hist"])

    # 零轴位置
    if macd_diff > 0:
        zero_axis = "above"
    elif macd_diff < 0:
        zero_axis = "below"
    else:
        zero_axis = "crossing"

    # 动能方向
    if abs(macd_hist) > abs(macd_hist_prev):
        momentum = "expanding"
    else:
        momentum = "contracting"

    # 动能柱连续缩短根数（prompt要求连续3根以上才减仓）
    consecutive_contracting = 0
    if len(df) >= 2:
        for i in range(1, min(len(df), 15)):  # 最多回看15根
            cur = abs(float(df.iloc[-(i)]["macd_hist"]))
            prev = abs(float(df.iloc[-(i+1)]["macd_hist"]))
            if cur < prev:
                consecutive_contracting += 1
            else:
                break

    # 背离检测（近20根K线）
    divergence = False
    divergence_type = "none"
    lookback = min(20, len(df) - 1)
    recent = df.tail(lookback)

    price_high = float(recent["high"].max())
    price_low = float(recent["low"].min())
    latest_price = float(latest["close"])

    # 简化的背离检测：比较价格新高/低与MACD柱高/低
    # 取前半段和后半段对比
    half = lookback // 2
    first_half = recent.iloc[:half]
    second_half = recent.iloc[half:]

    fh_price_high = float(first_half["high"].max())
    sh_price_high = float(second_half["high"].max())
    fh_macd_max = float(first_half["macd_hist"].max())
    sh_macd_max = float(second_half["macd_hist"].max())

    fh_price_low = float(first_half["low"].min())
    sh_price_low = float(second_half["low"].min())
    fh_macd_min = float(first_half["macd_hist"].min())
    sh_macd_min = float(second_half["macd_hist"].min())

    # 顶背离：价格创新高但MACD柱未创新高
    if sh_price_high > fh_price_high and sh_macd_max < fh_macd_max * 0.8:
        divergence = True
        divergence_type = "bearish"

    # 底背离：价格创新低但MACD柱未创新低
    if sh_price_low < fh_price_low and sh_macd_min > fh_macd_min * 0.8:
        divergence = True
        divergence_type = "bullish"

    # MACD再入场信号（通道内动能柱由收缩转扩张）
    reentry_signal = False
    if len(df) >= 5:
        last5_hist = [float(df.iloc[-(i+1)]["macd_hist"]) for i in range(5)]
        # 检测：收缩→扩张（同方向）
        if (last5_hist[0] > 0 and last5_hist[1] > 0  # 最近两根正
            and abs(last5_hist[0]) > abs(last5_hist[1])  # 在扩张
            and abs(last5_hist[2]) > abs(last5_hist[3])):  # 之前在收缩后现在重新扩张
            if last5_hist[2] < last5_hist[3] or abs(last5_hist[1]) < abs(last5_hist[2]):
                reentry_signal = True
        if (last5_hist[0] < 0 and last5_hist[1] < 0
            and abs(last5_hist[0]) > abs(last5_hist[1])
            and abs(last5_hist[2]) > abs(last5_hist[3])):
            if last5_hist[2] > last5_hist[3] or abs(last5_hist[1]) < abs(last5_hist[2]):
                reentry_signal = True

    return {
        "zero_axis": zero_axis,
        "divergence": divergence,
        "divergence_type": divergence_type,
        "momentum": momentum,
        "consecutive_contracting": consecutive_contracting,
        "reentry_signal": reentry_signal,
        "macd_diff_value": round(macd_diff, 2),
        "macd_hist_value": round(macd_hist, 2),
    }


# ============================================================
# RSI上下文分析 (L14-15 课程)
# ============================================================

def analyze_rsi_context(rsi: float, market_type: str, rsi_series: pd.Series = None,
                        macd_divergence: bool = False) -> dict:
    """
    RSI上下文分析：根据行情类型返回不同的交易信号
    market_type: "trending_up" / "trending_down" / "ranging*" / "transitioning"
    macd_divergence: 是否检测到MACD背离（用于判断老三+背离=最强平仓）
    """
    result = {
        "rsi_value": round(rsi, 2),
        "signal": "neutral",
        "description": "",
    }

    # ---- 检测RSI distinct touch事件（老大/老二/老三计数）----
    touches_80_count = 0  # 触及80区域的独立事件次数
    touches_20_count = 0  # 触及20区域的独立事件次数
    if rsi_series is not None and len(rsi_series) >= 20:
        # 使用更长的回看窗口以捕捉老大/老二/老三
        lookback = min(len(rsi_series), 60)
        recent_rsi = rsi_series.tail(lookback).values

        # 计算distinct touch: RSI进入极值区→离开=1次touch
        in_zone_80 = False
        in_zone_20 = False
        for val in recent_rsi:
            if val >= 78:
                if not in_zone_80:
                    touches_80_count += 1
                    in_zone_80 = True
            else:
                in_zone_80 = False

            if val <= 22:
                if not in_zone_20:
                    touches_20_count += 1
                    in_zone_20 = True
            else:
                in_zone_20 = False

    # 兼容所有ranging子类型
    is_ranging = "ranging" in market_type

    if is_ranging:
        # 震荡行情：标准80/20用法
        if rsi >= 80:
            result["signal"] = "ranging_sell"
            result["description"] = "震荡超买区,做空信号"
        elif rsi <= 20:
            result["signal"] = "ranging_buy"
            result["description"] = "震荡超卖区,做多信号"
        elif 45 <= rsi <= 55 and market_type in ("ranging_bullish", "ranging_bearish"):
            result["signal"] = "ranging_midline"
            result["description"] = "饱和/低迷期震荡,RSI接近50中轴线"
        else:
            result["signal"] = "ranging_neutral"
            result["description"] = "震荡中间区域,不操作"

    elif market_type == "trending_up":
        # 上涨趋势：完全不同的用法
        if rsi <= 25:
            result["signal"] = "trend_buy_dip"
            result["description"] = "上涨趋势中RSI超卖,回调买入信号"
        elif rsi >= 78 and touches_80_count >= 3 and macd_divergence:
            result["signal"] = "trend_third_top_divergence"
            result["description"] = f"RSI第{touches_80_count}次触顶+MACD背离=最强平仓信号"
        elif rsi >= 78 and touches_80_count >= 2:
            result["signal"] = "trend_second_top"
            result["description"] = f"上涨趋势中RSI第{touches_80_count}次触顶,考虑减仓"
        elif rsi >= 78 and touches_80_count == 1:
            result["signal"] = "trend_first_top"
            result["description"] = "RSI首次触及80(老大),观察不平仓"
        elif rsi > 50:
            result["signal"] = "trend_confirm"
            result["description"] = "RSI>50确认多头"
        else:
            result["signal"] = "neutral"
            result["description"] = "RSI偏低但趋势仍在"

    elif market_type == "trending_down":
        if rsi >= 75:
            result["signal"] = "trend_sell_rally"
            result["description"] = "下跌趋势中RSI超买,反弹做空信号"
        elif rsi <= 22 and touches_20_count >= 3 and macd_divergence:
            result["signal"] = "trend_third_bottom_divergence"
            result["description"] = f"RSI第{touches_20_count}次触底+MACD背离=最强平仓信号"
        elif rsi <= 22 and touches_20_count >= 2:
            result["signal"] = "trend_second_bottom"
            result["description"] = f"下跌趋势中RSI第{touches_20_count}次触底,考虑减仓"
        elif rsi <= 22 and touches_20_count == 1:
            result["signal"] = "trend_first_bottom"
            result["description"] = "RSI首次触及20(老大),观察不平仓"
        elif rsi < 50:
            result["signal"] = "trend_confirm_short"
            result["description"] = "RSI<50确认空头"
        else:
            result["signal"] = "neutral"
            result["description"] = "RSI偏高但下跌趋势仍在"

    else:  # transitioning
        result["signal"] = "neutral"
        result["description"] = "转换期,RSI不作为主要参考"

    result["touches_80_count"] = touches_80_count
    result["touches_20_count"] = touches_20_count
    # 保持向后兼容
    result["second_touch_80"] = touches_80_count >= 2
    result["second_touch_20"] = touches_20_count >= 2

    return _native(result)
# ============================================================
# 支撑压力位计算 (L7 课程)
# ============================================================

def calculate_support_resistance(df: pd.DataFrame, ema60: float) -> dict:
    """
    计算支撑和压力位
    基于：前高前低 + EMA60（生命线）
    """
    if len(df) < 30:
        return {}

    recent = df.tail(30)
    price = float(df.iloc[-1]["close"])

    highs = recent["high"].values
    lows = recent["low"].values

    # 找到近期的显著高点和低点
    resistance_levels = []
    support_levels = []

    for h in sorted(set(highs), reverse=True):
        h = float(h)
        if h > price and h not in resistance_levels:
            resistance_levels.append(h)
        if len(resistance_levels) >= 3:
            break

    for l in sorted(set(lows)):
        l = float(l)
        if l < price and l not in support_levels:
            support_levels.append(l)
        if len(support_levels) >= 3:
            break

    # EMA60作为关键支撑/压力
    if ema60 > price:
        resistance_levels.insert(0, round(ema60, 2))
    elif ema60 < price:
        support_levels.insert(0, round(ema60, 2))

    resistance_levels = sorted(set(round(r, 2) for r in resistance_levels))
    support_levels = sorted(set(round(s, 2) for s in support_levels), reverse=True)

    return {
        "resistance_levels": resistance_levels[:3],
        "support_levels": support_levels[:3],
        "ema60_as": "support" if ema60 < price else "resistance" if ema60 > price else "at_price",
        "near_resistance": len(resistance_levels) > 0 and abs(price - resistance_levels[0]) / price < 0.005,
        "near_support": len(support_levels) > 0 and abs(price - support_levels[0]) / price < 0.005,
    }


# 以下函数需要添加到 indicators.py 末尾（extract之前）

def detect_swing_points(df, lookback=5):
    """检测摆动高低点序列 → 判断高点抬高/低点抬高（趋势结构）"""
    if len(df) < lookback * 3:
        return {"trend_structure": "unknown", "swing_highs": [], "swing_lows": []}
    
    highs = df["high"].values.astype(float)
    lows = df["low"].values.astype(float)
    swing_highs = []
    swing_lows = []
    
    for i in range(lookback, len(df) - lookback):
        if highs[i] == max(highs[i-lookback:i+lookback+1]):
            swing_highs.append({"index": i, "price": round(highs[i], 2)})
        if lows[i] == min(lows[i-lookback:i+lookback+1]):
            swing_lows.append({"index": i, "price": round(lows[i], 2)})
    
    # 判断趋势结构
    structure = "unknown"
    if len(swing_highs) >= 2 and len(swing_lows) >= 2:
        hh = swing_highs[-1]["price"] > swing_highs[-2]["price"]  # higher high
        hl = swing_lows[-1]["price"] > swing_lows[-2]["price"]    # higher low
        lh = swing_highs[-1]["price"] < swing_highs[-2]["price"]  # lower high
        ll = swing_lows[-1]["price"] < swing_lows[-2]["price"]    # lower low
        
        if hh and hl:
            structure = "uptrend"  # 高点抬高+低点抬高
        elif lh and ll:
            structure = "downtrend"  # 高点降低+低点降低
        elif not hh and not ll:
            structure = "ranging"  # 不创新高也不创新低
        else:
            structure = "transitioning"
    
    return {
        "trend_structure": structure,
        "swing_highs": [h["price"] for h in swing_highs[-3:]],
        "swing_lows": [l["price"] for l in swing_lows[-3:]],
    }


def detect_ema_cross_info(df):
    """检测最近的金叉/死叉发生的时间和价位（本周期基础信息）"""
    if len(df) < 10:
        return {"cross_type": "unknown", "bars_since_cross": 0, "cross_price": 0,
                "cross_count_same_dir": 0}
    
    ema15 = df["ema15"].values.astype(float)
    ema60 = df["ema60"].values.astype(float)
    closes = df["close"].values.astype(float)
    
    # 从最近往前找交叉点
    cross_type = "none"
    bars_since = 0
    cross_price = 0.0
    
    for i in range(len(df) - 2, 0, -1):
        prev_above = ema15[i-1] > ema60[i-1]
        curr_above = ema15[i] > ema60[i]
        if prev_above != curr_above:
            cross_type = "golden_cross" if curr_above else "death_cross"
            bars_since = len(df) - 1 - i
            cross_price = round(closes[i], 2)
            break
    
    # cross_count_same_dir 将由 count_crosses_in_higher_tf_regime 覆盖
    # 这里先给一个默认值 99（表示未计算），避免被误用
    return {
        "cross_type": cross_type,
        "bars_since_cross": bars_since,
        "cross_price": cross_price,
        "cross_count_same_dir": 99,  # 占位，由跨周期计算覆盖
    }


def count_crosses_in_higher_tf_regime(lower_df, higher_df):
    """
    计算在高一级周期当前交叉状态期间，低一级周期出现了多少次反向交叉。
    
    核心逻辑：
    - 4H 死叉期间，1H 出现了几次金叉 → "大跌后第N个1H金叉"
    - 4H 金叉期间，1H 出现了几次死叉 → "大涨后第N个1H死叉"
    - 1H 死叉期间，15M 出现了几次金叉 → 同理
    
    Returns:
        {
            "higher_cross_type": str,       # 高级别当前状态
            "cross_count_in_regime": int,   # 低级别在此期间的反向交叉次数
            "higher_cross_bars": int,       # 高级别当前交叉持续了几根K线
        }
    """
    if (higher_df is None or lower_df is None
            or len(higher_df) < 10 or len(lower_df) < 10):
        return {"higher_cross_type": "unknown", "cross_count_in_regime": 99,
                "higher_cross_bars": 0}
    
    if "ema15" not in higher_df.columns or "ema15" not in lower_df.columns:
        return {"higher_cross_type": "unknown", "cross_count_in_regime": 99,
                "higher_cross_bars": 0}
    
    h_ema15 = higher_df["ema15"].values.astype(float)
    h_ema60 = higher_df["ema60"].values.astype(float)
    
    # 1. 判断高级别当前交叉状态 & 找到该交叉的起始位置
    current_h_above = h_ema15[-1] > h_ema60[-1]
    higher_cross_type = "golden_cross" if current_h_above else "death_cross"
    higher_cross_start_idx = 0
    
    for i in range(len(higher_df) - 2, 0, -1):
        prev_above = h_ema15[i-1] > h_ema60[i-1]
        curr_above = h_ema15[i] > h_ema60[i]
        if prev_above != curr_above and curr_above == current_h_above:
            higher_cross_start_idx = i
            break
    
    higher_cross_bars = len(higher_df) - 1 - higher_cross_start_idx
    
    # 2. 获取高级别交叉开始时的时间戳
    higher_cross_time = higher_df.index[higher_cross_start_idx]
    
    # 3. 在低级别中，从该时间点开始，计算反向交叉的次数
    #    高级别死叉期间 → 数低级别金叉次数（反弹次数）
    #    高级别金叉期间 → 数低级别死叉次数（回调次数）
    target_direction = not current_h_above  # 要计数的方向与高级别相反
    
    l_ema15 = lower_df["ema15"].values.astype(float)
    l_ema60 = lower_df["ema60"].values.astype(float)
    
    # 找到低级别中 >= higher_cross_time 的起始位置
    lower_start = 0
    for i, idx in enumerate(lower_df.index):
        if idx >= higher_cross_time:
            lower_start = i
            break
    
    # 从 lower_start 开始遍历，计算指定方向的交叉次数
    cross_count = 0
    for i in range(max(lower_start, 1), len(lower_df)):
        prev_above = l_ema15[i-1] > l_ema60[i-1]
        curr_above = l_ema15[i] > l_ema60[i]
        if prev_above != curr_above and curr_above == target_direction:
            cross_count += 1
    
    return {
        "higher_cross_type": higher_cross_type,
        "cross_count_in_regime": cross_count,
        "higher_cross_bars": higher_cross_bars,
    }


def detect_pullback_test(df):
    """检测金叉后是否经过回踩EMA60验证"""
    if len(df) < 10:
        return {"pullback_tested": False, "pullback_held": False}
    
    ema15 = df["ema15"].values.astype(float)
    ema60 = df["ema60"].values.astype(float)
    lows = df["low"].values.astype(float)
    highs = df["high"].values.astype(float)
    
    is_golden = ema15[-1] > ema60[-1]
    
    # 找最近交叉点
    cross_idx = -1
    for i in range(len(df) - 2, 0, -1):
        prev_above = ema15[i-1] > ema60[i-1]
        curr_above = ema15[i] > ema60[i]
        if prev_above != curr_above:
            cross_idx = i
            break
    
    if cross_idx < 0:
        return {"pullback_tested": False, "pullback_held": False}
    
    # 交叉后的K线中，是否有回踩EMA60
    tested = False
    held = False
    
    for i in range(cross_idx + 1, len(df)):
        if is_golden:
            # 金叉：低点是否接近EMA60
            if lows[i] <= ema60[i] * 1.003:  # 接近EMA60（0.3%容差）
                tested = True
                if lows[i] >= ema60[i] * 0.995:  # 没有有效跌破
                    held = True
                else:
                    held = False
                break
        else:
            # 死叉：高点是否接近EMA60
            if highs[i] >= ema60[i] * 0.997:
                tested = True
                if highs[i] <= ema60[i] * 1.005:
                    held = True
                else:
                    held = False
                break
    
    return {
        "pullback_tested": tested,
        "pullback_held": held,
    }


def calc_ema_convergence_rate(df, lookback=5):
    """计算EMA收敛/发散速率 → 判断趋势惯性"""
    if len(df) < lookback + 1:
        return {"convergence_rate": 0, "state": "unknown"}
    
    gaps = (df["ema15"] - df["ema60"]).tail(lookback + 1).values.astype(float)
    
    current_gap = abs(gaps[-1])
    prev_gap = abs(gaps[0])
    
    if prev_gap == 0:
        rate = 0
    else:
        rate = (current_gap - prev_gap) / prev_gap
    
    if rate > 0.05:
        state = "diverging"   # 发散中（趋势加速）
    elif rate < -0.05:
        state = "converging"  # 收敛中（趋势减弱/磨合）
    else:
        state = "stable"
    
    return {
        "convergence_rate": round(rate, 4),
        "state": state,  # diverging/converging/stable
    }


def calc_price_vs_ema60(df):
    """计算当前价格相对EMA60的位置（受压/受撑判断）"""
    latest = df.iloc[-1]
    price = float(latest["close"])
    ema60 = float(latest["ema60"])
    
    if ema60 == 0:
        return {"position": "unknown", "distance_pct": 0}
    
    distance_pct = (price - ema60) / ema60 * 100
    
    if distance_pct > 0.3:
        position = "above"  # 在EMA60上方运行（受撑）
    elif distance_pct < -0.3:
        position = "below"  # 在EMA60下方运行（受压）
    else:
        position = "at"     # 在EMA60附近
    
    return {
        "position": position,
        "distance_pct": round(distance_pct, 3),
    }


def calc_volume_trend(df, lookback=10):
    """计算成交量趋势"""
    if len(df) < lookback * 2:
        return {"volume_trend": "unknown", "volume_ratio": 1.0}
    
    recent_vol = df["volume"].tail(lookback).mean()
    prev_vol = df["volume"].iloc[-(lookback*2):-lookback].mean()
    
    if prev_vol == 0:
        return {"volume_trend": "unknown", "volume_ratio": 1.0}
    
    ratio = recent_vol / prev_vol
    
    if ratio > 1.5:
        trend = "surging"      # 放量
    elif ratio > 1.1:
        trend = "increasing"   # 温和放量
    elif ratio < 0.6:
        trend = "shrinking"    # 缩量
    elif ratio < 0.9:
        trend = "decreasing"   # 温和缩量
    else:
        trend = "stable"
    
    return {"volume_trend": trend, "volume_ratio": round(ratio, 2)}


def calc_fibonacci_levels(df):
    """计算斐波那契回撤位"""
    if len(df) < 30:
        return {}
    
    recent = df.tail(60) if len(df) >= 60 else df
    high = float(recent["high"].max())
    low = float(recent["low"].min())
    diff = high - low
    
    if diff <= 0:
        return {}
    
    price = float(df.iloc[-1]["close"])
    is_uptrend = price > (high + low) / 2
    
    levels = {
        "fib_0": round(low, 2),        # 0%
        "fib_236": round(low + diff * 0.236, 2),
        "fib_382": round(low + diff * 0.382, 2),
        "fib_500": round(low + diff * 0.5, 2),
        "fib_618": round(low + diff * 0.618, 2),
        "fib_786": round(low + diff * 0.786, 2),
        "fib_1000": round(high, 2),     # 100%
    }
    
    return levels



# ============================================================
# 全局行情类型分类（确定性规则，替代LLM主观裁决）
# ============================================================

def classify_market_type(market_data: dict) -> dict:
    """
    基于预计算指标，确定性地判定全局行情类型。

    背景：实测150轮决策中，LLM在EMA状态完全相同的相邻轮次里对
    trending_down ↔ ranging_bearish 改判了11次（边界主观裁决 +
    thinking模式下temperature失效导致的随机性），连锁触发TP/SL
    反复撤挂。此函数把该裁决收回代码，保证同样输入→同样输出。

    分类规则（基于4H定大方向 + 1H定强弱）：
    - 4H与1H交叉方向冲突 → transitioning
    - 4H tangled + 1H tangled → ranging_box
    - 4H金叉：1H强 → trending_up；1H弱/tangled → ranging_bullish（饱和期）
    - 4H死叉：1H强 → trending_down；1H弱/tangled → ranging_bearish（低迷期）
    - 4H tangled + 1H有方向 → 按1H方向归入 ranging_bullish/bearish

    "弱通道"的量化定义（任一满足即为弱）：
    - |ema_gap| < 0.5 × ATR（两线间距不足半个波动单位）
    - EMA正在收敛(converging) 且 |ema_gap| < 1.0 × ATR
    - 摆动结构(swing_points)判定为 ranging（不创新高也不创新低）

    Returns:
        {"raw": str, "detail": {...}}  raw ∈ MarketType枚举值
    """
    h4 = market_data.get("4h") or {}
    h1 = market_data.get("1h") or {}

    def tf_state(d: dict) -> tuple[str, bool, dict]:
        rel = d.get("ema_relationship", "tangled")
        atr = float(d.get("atr") or 0)
        gap = abs(float(d.get("ema_gap") or 0))
        conv = (d.get("ema_convergence") or {}).get("state", "stable")
        swing = (d.get("swing_points") or {}).get("trend_structure", "unknown")

        weak = False
        reasons = []
        if atr > 0:
            if gap < atr * 0.5:
                weak = True
                reasons.append(f"gap({gap:.0f})<0.5*ATR({atr:.0f})")
            elif conv == "converging" and gap < atr * 1.0:
                weak = True
                reasons.append(f"收敛中且gap({gap:.0f})<1*ATR({atr:.0f})")
        if swing == "ranging":
            weak = True
            reasons.append("摆动结构=ranging")

        return rel, weak, {"gap": round(gap, 2), "atr": round(atr, 2),
                           "convergence": conv, "swing": swing,
                           "weak": weak, "weak_reasons": reasons}

    rel4, weak4, det4 = tf_state(h4)
    rel1, weak1, det1 = tf_state(h1)

    if (rel4 == "golden_cross" and rel1 == "death_cross") or \
       (rel4 == "death_cross" and rel1 == "golden_cross"):
        raw = "transitioning"
    elif rel4 == "tangled" and rel1 == "tangled":
        raw = "ranging_box"
    elif rel4 == "golden_cross":
        raw = "ranging_bullish" if (rel1 == "tangled" or weak1) else "trending_up"
    elif rel4 == "death_cross":
        raw = "ranging_bearish" if (rel1 == "tangled" or weak1) else "trending_down"
    else:  # 4H tangled，1H有明确方向
        if rel1 == "golden_cross":
            raw = "ranging_bullish"
        elif rel1 == "death_cross":
            raw = "ranging_bearish"
        else:
            raw = "ranging_box"

    return _native({
        "raw": raw,
        "detail": {"4h": det4, "1h": det1,
                   "4h_relationship": rel4, "1h_relationship": rel1},
    })


def apply_market_type_hysteresis(raw: str, last_raw: str,
                                 last_confirmed: str) -> dict:
    """
    行情类型双轮迟滞确认：需要连续两轮raw判定一致才正式切换confirmed，
    避免边界抖动引发TP/SL反复重构。

    Args:
        raw: 本轮确定性判定结果
        last_raw: 上一轮的raw判定
        last_confirmed: 上一轮的confirmed（权威）值

    Returns:
        {"raw", "confirmed", "changed", "pending"}
        - confirmed: 本轮权威行情类型（LLM必须使用此值）
        - changed:   confirmed相比上轮是否切换（TP/SL重估的唯一触发条件）
        - pending:   raw≠confirmed，表示类型可能正在切换、等待下轮确认
    """
    if not last_confirmed:
        # 首轮：直接采用
        return {"raw": raw, "confirmed": raw, "changed": False, "pending": False}

    if raw == last_confirmed:
        return {"raw": raw, "confirmed": raw, "changed": False, "pending": False}

    if raw == last_raw:
        # 连续两轮一致 → 确认切换
        return {"raw": raw, "confirmed": raw, "changed": True, "pending": False}

    # 单轮改判 → 维持上轮confirmed，等待确认
    return {"raw": raw, "confirmed": last_confirmed,
            "changed": False, "pending": True}


# ============================================================
# 提取函数（升级版）
# ============================================================

def extract_timeframe_indicators(df: pd.DataFrame, timeframe: str, n_candles: int = 10) -> dict:
    """
    从计算好的DataFrame中提取最新指标值 + v4新增分析
    """
    if df is None or len(df) < 60:
        return None

    latest = df.iloc[-1]
    prev = df.iloc[-2] if len(df) > 1 else latest

    ema15 = float(latest["ema15"])
    ema60 = float(latest["ema60"])
    ema_gap = ema15 - ema60

    ema15_dir = determine_direction(df["ema15"])
    ema60_dir = determine_direction(df["ema60"])
    ema_rel = determine_ema_relationship(ema15, ema60)

    hist = float(latest["macd_hist"])
    hist_prev = float(prev["macd_hist"])

    recent_30 = df.tail(30)
    recent_high = float(recent_30["high"].max())
    recent_low = float(recent_30["low"].min())

    # 基础K线
    last_candles = []
    for _, row in df.tail(n_candles).iterrows():
        last_candles.append({
            "open": round(float(row["open"]), 2),
            "high": round(float(row["high"]), 2),
            "low": round(float(row["low"]), 2),
            "close": round(float(row["close"]), 2),
            "volume": round(float(row["volume"]), 2),
        })

    # ---- v4 新增分析 ----

    # 判定行情类型（简化版，供RSI上下文使用）
    if ema_rel == EmaRelationship.GOLDEN_CROSS:
        _market_type = "trending_up"
    elif ema_rel == EmaRelationship.DEATH_CROSS:
        _market_type = "trending_down"
    elif ema_rel == EmaRelationship.TANGLED:
        _market_type = "ranging"
    else:
        _market_type = "transitioning"

    # K线形态
    candle_analysis = analyze_candle_pattern(df, n_recent=5)

    # MACD深度
    macd_context = analyze_macd_context(df)

    # RSI上下文（需要macd_divergence判断老三+背离）
    rsi_value = float(latest["rsi"])
    rsi_context = analyze_rsi_context(
        rsi_value, _market_type, df["rsi"],
        macd_divergence=macd_context.get("divergence", False)
    )

    # 支撑压力位
    sr_levels = calculate_support_resistance(df, ema60)

    # ATR
    atr_value = float(latest["atr"]) if "atr" in df.columns else 0

    # v4.1 补齐缺失数据
    # 摆动高低点序列（趋势结构）
    swing_points = detect_swing_points(df, lookback=5)

    # 金叉/死叉形成信息
    cross_info = detect_ema_cross_info(df)

    # 回踩验证状态
    pullback_test = detect_pullback_test(df)

    # EMA收敛/发散速率
    ema_convergence = calc_ema_convergence_rate(df, lookback=5)

    # 价格vs EMA60位置
    price_vs_ema60 = calc_price_vs_ema60(df)

    # 成交量趋势
    volume_trend = calc_volume_trend(df, lookback=10)

    # 斐波那契回撤位
    fib_levels = calc_fibonacci_levels(df)

    result = {
        "timeframe": timeframe,
        "ema15": round(ema15, 2),
        "ema60": round(ema60, 2),
        "ema15_direction": ema15_dir.value,
        "ema60_direction": ema60_dir.value,
        "ema_relationship": ema_rel.value,
        "ema_gap": round(ema_gap, 2),
        "macd_diff": round(float(latest["macd_diff"]), 2),
        "macd_dea": round(float(latest["macd_dea"]), 2),
        "macd_hist": round(hist, 2),
        "macd_hist_prev": round(hist_prev, 2),
        "macd_hist_direction": "expanding" if abs(hist) > abs(hist_prev) else "contracting",
        "rsi": round(rsi_value, 2),
        "current_price": round(float(latest["close"]), 2),
        "recent_high": round(recent_high, 2),
        "recent_low": round(recent_low, 2),
        "atr": round(atr_value, 2),
        "last_candles": last_candles,
        # v4 分析
        "candle_pattern": candle_analysis,
        "macd_context": macd_context,
        "rsi_context": rsi_context,
        "support_resistance": sr_levels,
        # v4.1 补齐缺失数据
        "swing_points": swing_points,        # 摆动高低点（趋势结构）
        "cross_info": cross_info,            # 金叉/死叉形成时间+价位+第几次
        "pullback_test": pullback_test,      # 回踩验证状态
        "ema_convergence": ema_convergence,  # EMA收敛/发散速率（惯性判断）
        "price_vs_ema60": price_vs_ema60,    # 价格vs EMA60位置（受压/受撑）
        "volume_trend": volume_trend,        # 成交量趋势
        "fibonacci_levels": fib_levels,      # 斐波那契回撤位
    }

    return _native(result)
