"""
虚拟持仓管理 — JSON 文件记账
LLM 建议 → 记录为虚拟持仓 → 根据价格自动判断止损/止盈触发
v2: 增加最大浮盈追踪、回撤计算、止损距离
"""
import os, json
from datetime import datetime, timezone, timedelta
from utils.logger import get_logger

logger = get_logger("futures.positions")
BJ = timezone(timedelta(hours=8))
MULTIPLIER = 10  # 每手合约乘数（玉米和热卷都是10吨/手）

def _now():
    return datetime.now(BJ).strftime("%Y-%m-%d %H:%M")


class PositionTracker:
    def __init__(self, state_dir="state"):
        self.state_file = os.path.join(state_dir, "positions.json")
        os.makedirs(state_dir, exist_ok=True)
        self.data = self._load()

    def _load(self):
        if os.path.exists(self.state_file):
            try:
                with open(self.state_file) as f:
                    return json.load(f)
            except Exception as e:
                logger.error(f"读取持仓失败: {e}")
        return {"positions": [], "closed_trades": [],
                "account_balance": 13000, "daily_pnl": 0, "daily_trades": 0}

    def _save(self):
        with open(self.state_file, "w") as f:
            json.dump(self.data, f, ensure_ascii=False, indent=2)

    # ---- 查询 ----

    def get_positions(self, symbol_code=None):
        ps = self.data["positions"]
        return [p for p in ps if p["symbol"] == symbol_code] if symbol_code else ps

    def update_pnl(self, symbol_code, current_price):
        """根据当前价格更新持仓的浮盈、最大浮盈、回撤等"""
        for pos in self.data["positions"]:
            if pos["symbol"] != symbol_code:
                continue

            if pos["direction"] == "long":
                pnl_per_lot = round((current_price - pos["entry_price"]) * MULTIPLIER, 2)
            else:
                pnl_per_lot = round((pos["entry_price"] - current_price) * MULTIPLIER, 2)

            pos["unrealized_pnl_per_lot"] = pnl_per_lot
            pos["unrealized_pnl_total"] = round(pnl_per_lot * pos["lots"], 2)

            # 追踪最大浮盈
            max_pnl = pos.get("max_unrealized_pnl_per_lot", 0)
            if pnl_per_lot > max_pnl:
                pos["max_unrealized_pnl_per_lot"] = pnl_per_lot
            max_pnl = pos.get("max_unrealized_pnl_per_lot", 0)

            # 从峰值回撤
            if max_pnl > 0:
                pos["drawdown_from_peak_per_lot"] = round(max_pnl - pnl_per_lot, 2)
                pos["drawdown_from_peak_pct"] = round(
                    (max_pnl - pnl_per_lot) / max_pnl * 100, 1) if max_pnl > 0 else 0
            else:
                pos["drawdown_from_peak_per_lot"] = 0
                pos["drawdown_from_peak_pct"] = 0

            # 距止损距离
            sl = pos.get("stop_loss")
            if sl:
                if pos["direction"] == "long":
                    sl_points = round(current_price - sl, 2)
                else:
                    sl_points = round(sl - current_price, 2)
                pos["distance_to_sl_points"] = sl_points
                pos["distance_to_sl_amount"] = round(sl_points * MULTIPLIER * pos["lots"], 2)
            else:
                pos["distance_to_sl_points"] = None
                pos["distance_to_sl_amount"] = None

        self._save()

    def get_summary_for_llm(self, symbol_code=None):
        """生成发给 LLM 的持仓摘要（含浮盈回撤、止损距离、保本止盈状态）"""
        positions = self.get_positions(symbol_code)

        # 计算连续亏损
        recent_closed = self.data["closed_trades"][-5:]
        consecutive_losses = 0
        for t in reversed(recent_closed):
            if t.get("pnl", 0) < 0:
                consecutive_losses += 1
            else:
                break

        return {
            "has_position": bool(positions),
            "positions": [{
                "symbol": p["symbol"],
                "symbol_name": p["symbol_name"],
                "direction": p["direction"],
                "lots": p["lots"],
                "entry_price": p["entry_price"],
                "entry_time": p["entry_time"],
                "stop_loss": p["stop_loss"],
                "take_profit_1": p.get("take_profit_1"),
                "take_profit_2": p.get("take_profit_2"),
                # 实时浮盈（由 update_pnl 更新）
                "unrealized_pnl_per_lot": p.get("unrealized_pnl_per_lot", 0),
                "unrealized_pnl_total": p.get("unrealized_pnl_total", 0),
                # 最大浮盈与回撤
                "max_unrealized_pnl_per_lot": p.get("max_unrealized_pnl_per_lot", 0),
                "drawdown_from_peak_per_lot": p.get("drawdown_from_peak_per_lot", 0),
                "drawdown_from_peak_pct": p.get("drawdown_from_peak_pct", 0),
                # 距止损距离
                "distance_to_sl_points": p.get("distance_to_sl_points"),
                "distance_to_sl_amount": p.get("distance_to_sl_amount"),
                # v5: 保本止盈状态
                "stop_at_breakeven": p.get("stop_at_breakeven", False),
            } for p in positions],
            "account_balance": self.data["account_balance"],
            "daily_pnl": self.data["daily_pnl"],
            "consecutive_losses": consecutive_losses,
            "recent_trades": self.data["closed_trades"][-5:],
        }

    # ---- 写入 ----

    def record_open(self, symbol, symbol_name, direction, lots, entry_price,
                    stop_loss, tp1, tp2=None, reason=""):
        self.data["positions"].append({
            "symbol": symbol, "symbol_name": symbol_name,
            "direction": direction, "lots": lots,
            "entry_price": entry_price, "entry_time": _now(),
            "stop_loss": stop_loss, "take_profit_1": tp1, "take_profit_2": tp2,
            "reason": reason,
            "unrealized_pnl_per_lot": 0, "unrealized_pnl_total": 0,
            "max_unrealized_pnl_per_lot": 0,
            "drawdown_from_peak_per_lot": 0, "drawdown_from_peak_pct": 0,
            "distance_to_sl_points": None, "distance_to_sl_amount": None,
            "stop_at_breakeven": False,
        })
        self._save()
        logger.info(f"📝 开仓: {symbol_name} {direction} {lots}手 @{entry_price} SL={stop_loss} TP={tp1}/{tp2}")

    def record_close(self, symbol, lots_to_close, close_price, reason=""):
        positions = [p for p in self.data["positions"] if p["symbol"] == symbol]
        if not positions:
            return
        pos = positions[0]
        pnl_per = (close_price - pos["entry_price"]) * MULTIPLIER if pos["direction"] == "long" \
                  else (pos["entry_price"] - close_price) * MULTIPLIER
        total_pnl = round(pnl_per * lots_to_close, 2)

        self.data["closed_trades"].append({
            "symbol": pos["symbol"], "symbol_name": pos["symbol_name"],
            "direction": pos["direction"], "lots": lots_to_close,
            "entry_price": pos["entry_price"], "close_price": close_price,
            "pnl": total_pnl, "close_time": _now(), "reason": reason,
        })
        self.data["account_balance"] = round(self.data["account_balance"] + total_pnl, 2)
        self.data["daily_pnl"] = round(self.data["daily_pnl"] + total_pnl, 2)
        self.data["daily_trades"] += 1

        remaining = pos["lots"] - lots_to_close
        if remaining <= 0:
            self.data["positions"] = [p for p in self.data["positions"] if p["symbol"] != symbol]
        else:
            pos["lots"] = remaining
        self._save()
        e = "🟢" if total_pnl >= 0 else "🔴"
        logger.info(f"{e} 平仓: {pos['symbol_name']} {lots_to_close}手 @{close_price} "
                     f"盈亏={total_pnl:.0f}元 余额={self.data['account_balance']:.0f}")

    def record_add(self, symbol, symbol_name, direction, lots, price, stop_loss, tp1, tp2=None, reason=""):
        positions = [p for p in self.data["positions"] if p["symbol"] == symbol]
        if positions:
            pos = positions[0]
            old_total = pos["entry_price"] * pos["lots"]
            pos["entry_price"] = round((old_total + price * lots) / (pos["lots"] + lots), 2)
            pos["lots"] += lots
            pos["stop_loss"] = stop_loss
            if tp1: pos["take_profit_1"] = tp1
            if tp2: pos["take_profit_2"] = tp2
            self._save()
            logger.info(f"📝 加仓: {symbol_name} +{lots}手 @{price} 总{pos['lots']}手 均价{pos['entry_price']}")
        else:
            self.record_open(symbol, symbol_name, direction, lots, price, stop_loss, tp1, tp2, reason)

    def update_stop_loss(self, symbol, new_sl):
        for p in self.data["positions"]:
            if p["symbol"] == symbol:
                old = p["stop_loss"]
                p["stop_loss"] = new_sl
                # v5: 标记是否已移至保本位
                if abs(new_sl - p["entry_price"]) < 1:  # 容差1点
                    p["stop_at_breakeven"] = True
                self._save()
                logger.info(f"移止损: {p['symbol_name']} {old} → {new_sl}"
                           f"{' (保本)' if p.get('stop_at_breakeven') else ''}")
                return

    # ---- 自动检测止损/止盈 ----

    def check_triggers(self, symbol, current_price, candle_high=None, candle_low=None):
        """根据价格检查止损/止盈是否触发，返回事件列表"""
        hi = candle_high or current_price
        lo = candle_low or current_price
        events = []

        for pos in list(self.data["positions"]):
            if pos["symbol"] != symbol:
                continue

            # 先更新浮盈（通过 update_pnl 统一处理，这里只做触发检测）
            sl = pos.get("stop_loss")
            # 止损
            if sl:
                hit = (pos["direction"] == "long" and lo <= sl) or \
                      (pos["direction"] == "short" and hi >= sl)
                if hit:
                    events.append({"type": "stop_loss", "price": sl})
                    self.record_close(symbol, pos["lots"], sl, "止损触发")
                    continue

            # 止盈1（2手时平1手）
            tp1 = pos.get("take_profit_1")
            if tp1 and pos["lots"] >= 2:
                hit = (pos["direction"] == "long" and hi >= tp1) or \
                      (pos["direction"] == "short" and lo <= tp1)
                if hit:
                    events.append({"type": "tp1", "price": tp1})
                    self.record_close(symbol, 1, tp1, "止盈1触发（平1手）")
                    self.update_stop_loss(symbol, pos["entry_price"])
                    continue

            # 止盈2（全平）
            tp2 = pos.get("take_profit_2")
            if tp2:
                hit = (pos["direction"] == "long" and hi >= tp2) or \
                      (pos["direction"] == "short" and lo <= tp2)
                if hit:
                    events.append({"type": "tp2", "price": tp2})
                    self.record_close(symbol, pos["lots"], tp2, "止盈2触发（全平）")

        self._save()
        return events

    def reset_daily(self):
        self.data["daily_pnl"] = 0
        self.data["daily_trades"] = 0
        self._save()
