"""组装发送给 LLM 的完整市场状态（v5）"""
from datetime import datetime, timezone, timedelta
from utils.logger import get_logger
from utils.indicators import extract_analysis
import re

logger = get_logger("futures.state")
BJ = timezone(timedelta(hours=8))


def _get_session_info():
    """获取当前交易时段信息"""
    now = datetime.now(BJ)
    h, m = now.hour, now.minute
    t = h * 60 + m

    is_night = (21 * 60 <= t < 23 * 60)
    is_day = ((9 * 60 <= t < 10 * 60 + 15) or
              (10 * 60 + 30 <= t < 11 * 60 + 30) or
              (13 * 60 + 30 <= t < 15 * 60))
    is_trading = is_day or is_night

    near_close = False
    if 14 * 60 + 45 <= t < 15 * 60:
        near_close = True
    if 22 * 60 + 45 <= t < 23 * 60:
        near_close = True

    return {
        "beijing_time": now.strftime("%Y-%m-%d %H:%M"),
        "is_trading_hours": is_trading,
        "is_night_session": is_night,
        "near_close": near_close,
        "weekday": now.isoweekday(),
    }


def _check_near_delivery(contract_symbol):
    """检查合约是否临近交割月"""
    m = re.search(r'(\d{4})$', contract_symbol)
    if not m:
        return False
    yymm = m.group(1)
    try:
        year = 2000 + int(yymm[:2])
        month = int(yymm[2:])
        delivery = datetime(year, month, 1)
        now = datetime.now()
        days_to_delivery = (delivery - now).days
        return days_to_delivery < 30
    except Exception:
        return False


def _compute_breakeven_trigger(position, current_price):
    """计算保本止盈触发价位（浮盈≥2倍止损距离时的价格）"""
    sl = position.get("stop_loss")
    entry = position.get("entry_price")
    direction = position.get("direction")

    if not sl or not entry:
        return None

    if direction == "long":
        sl_distance = entry - sl
        if sl_distance <= 0:
            return None
        trigger_price = entry + 2 * sl_distance
    else:
        sl_distance = sl - entry
        if sl_distance <= 0:
            return None
        trigger_price = entry - 2 * sl_distance

    return round(trigger_price, 2)


def _compute_position_checks(position, current_price):
    """计算持仓相关的检查字段"""
    checks = {}
    entry = position.get("entry_price", 0)
    sl = position.get("stop_loss")
    direction = position.get("direction")

    # 保本止盈触发价位
    checks["breakeven_trigger_price"] = _compute_breakeven_trigger(position, current_price)

    # 是否已触发保本条件
    if checks["breakeven_trigger_price"]:
        if direction == "long":
            checks["breakeven_triggered"] = bool(current_price >= checks["breakeven_trigger_price"])
        else:
            checks["breakeven_triggered"] = bool(current_price <= checks["breakeven_trigger_price"])
    else:
        checks["breakeven_triggered"] = False

    # 浮盈倍数（相对止损距离）
    if sl and entry:
        if direction == "long":
            sl_dist = entry - sl
            pnl_dist = current_price - entry
        else:
            sl_dist = sl - entry
            pnl_dist = entry - current_price
        if sl_dist > 0:
            checks["pnl_vs_sl_ratio"] = round(float(pnl_dist / sl_dist), 2)
        else:
            checks["pnl_vs_sl_ratio"] = 0
    else:
        checks["pnl_vs_sl_ratio"] = 0

    return checks


class StateBuilder:
    def __init__(self, data_collector, position_tracker=None):
        self.dc = data_collector
        self.pt = position_tracker

    def build(self, symbol, symbol_name, trigger):
        logger.info(f"组装状态 [{symbol_name} {trigger}]")

        market_data = {}
        # v6.1: 移除日线，4H为最高级别周期
        all_timeframes = ["4h", "1h", "15m"]
        min_bars = {"4h": 15, "1h": 15, "15m": 15}

        for tf in all_timeframes:
            df = self.dc._cache.get(f"{symbol}_{tf}")
            if df is not None and len(df) >= min_bars.get(tf, 15):
                n = {"4h": 8, "1h": 12, "15m": 15}.get(tf, 10)
                data = extract_analysis(df, tf, n_candles=n)
                if data:
                    market_data[tf] = data

        if not market_data:
            logger.error("无有效数据")
            return None

        price = 0
        for tf in ["15m", "1h", "4h"]:
            if tf in market_data:
                price = market_data[tf]["current_price"]
                break

        session = _get_session_info()

        # 持仓信息
        position_data = {}
        if self.pt:
            code = re.sub(r'\d+$', '', symbol)
            if price > 0:
                self.pt.update_pnl(code, price)
            position_data = self.pt.get_summary_for_llm(code)

            # v5: 为每个持仓添加保本止盈检查
            for pos_summary in position_data.get("positions", []):
                # 从 tracker 获取原始持仓数据用于计算
                positions = self.pt.get_positions(code)
                if positions:
                    checks = _compute_position_checks(positions[0], price)
                    pos_summary.update(checks)

        state = {
            "timestamp": datetime.now(BJ).isoformat(),
            "trigger": trigger,
            "symbol": symbol,
            "symbol_name": symbol_name,
            "current_price": price,
            "market_data": market_data,
            "session": session,
            "near_delivery": _check_near_delivery(symbol),
            "position": position_data,
        }

        pos_str = (f"持仓={len(position_data.get('positions',[]))}笔"
                   if position_data.get("has_position") else "无持仓")
        logger.info(f"状态完成: {symbol_name} price={price} {pos_str} "
                     f"余额={position_data.get('account_balance', '?')}")
        return state
