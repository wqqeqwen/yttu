"""
状态组装模块 - 将K线数据+持仓+挂单组装成发给Claude的完整状态
"""
from datetime import datetime, timezone
from utils.logger import get_logger
from utils.indicators import (
    count_crosses_in_higher_tf_regime,
    classify_market_type,
    apply_market_type_hysteresis,
)

logger = get_logger("btc_trader.state")


class StateBuilder:
    """
    每次调用Claude之前，组装完整的输入状态
    """

    def __init__(self, data_collector, risk_state: str = "normal"):
        self.dc = data_collector
        self.risk_state = risk_state

    def build(self, trigger: str, last_mt_info: dict = None) -> dict:
        """
        构建完整状态JSON

        Args:
            trigger: 触发周期 "15m" / "1h" / "4h"
            last_mt_info: 上一轮的market_type_info（{"raw","confirmed"}），
                          用于行情类型的双轮迟滞确认。None=首轮。

        Returns:
            发给Claude的完整状态dict
        """
        logger.info(f"开始组装状态 [trigger={trigger}]")

        # 1. 市场数据
        # pipeline._collect_data 已在本轮无条件全量刷新所有周期的缓存，
        # 这里统一用120秒过期阈值做兜底校验：正常情况下缓存都是刚刷新的，
        # 若某周期超过120秒（说明刷新环节异常遗漏），自动补拉一次。
        market_data = {}
        for tf in ["1d", "4h", "1h", "15m", "5m"]:
            n_candles = {"1d": 3, "4h": 5, "1h": 8, "15m": 10, "5m": 10}[tf]
            indicators = self.dc.get_cached_indicators(tf, n_candles, max_age_seconds=120)

            if indicators:
                market_data[tf] = indicators
            else:
                logger.warning(f"无法获取 [{tf}] 数据")

        # 1.5 跨周期交叉计数：用高一级周期的交叉状态来计算"大跌/大涨后第几个金叉/死叉"
        tf_hierarchy = {
            "5m": "15m",
            "15m": "1h",
            "1h": "4h",
            "4h": "1d",
        }
        for lower_tf, higher_tf in tf_hierarchy.items():
            if lower_tf not in market_data:
                continue
            lower_df = self.dc._cache.get(lower_tf)
            higher_df = self.dc._cache.get(higher_tf)
            if lower_df is None or higher_df is None:
                continue
            regime_info = count_crosses_in_higher_tf_regime(lower_df, higher_df)
            # 将计算结果写入该周期的 cross_info
            cross_info = market_data[lower_tf].get("cross_info", {})
            cross_info["cross_count_same_dir"] = regime_info["cross_count_in_regime"]
            cross_info["higher_tf_cross_type"] = regime_info["higher_cross_type"]
            cross_info["higher_tf_cross_bars"] = regime_info["higher_cross_bars"]
            market_data[lower_tf]["cross_info"] = cross_info
            if regime_info["cross_count_in_regime"] < 99:
                logger.info(
                    f"[{lower_tf}] 在 {higher_tf} {regime_info['higher_cross_type']} "
                    f"期间({regime_info['higher_cross_bars']}根K线)，"
                    f"出现了 {regime_info['cross_count_in_regime']} 次反向交叉"
                )

        # 2. 当前价格
        current_price = self.dc.get_current_price()

        # 3. 持仓
        positions = self.dc.get_positions()

        # 4. 挂单
        open_orders = self.dc.get_open_orders()

        # 5. 账户
        account = self.dc.get_account_info()

        # 6. 最近交易
        recent_trades = self.dc.get_recent_trades(limit=5)

        # 7. 资金费率
        funding_rate = self.dc.get_funding_rate()

        # 8. 一致性检查
        issues = self._check_consistency(positions, open_orders, account)
        if issues:
            for issue in issues:
                logger.warning(f"状态一致性: {issue}")

        # 9. 预计算仓位百分比（避免 LLM 自己算出错）
        total_balance = account.get("total_balance", 0)
        position_summary = self._calc_position_summary(positions, total_balance, current_price)

        # 10. 权威行情类型判定（确定性规则 + 双轮迟滞确认）
        # LLM 不再自行裁决 trending/ranging 边界，消除相邻轮次改判抖动
        mt_raw_result = classify_market_type(market_data)
        last_mt_info = last_mt_info or {}
        market_type_info = apply_market_type_hysteresis(
            raw=mt_raw_result["raw"],
            last_raw=last_mt_info.get("raw", ""),
            last_confirmed=last_mt_info.get("confirmed", ""),
        )
        market_type_info["detail"] = mt_raw_result["detail"]
        logger.info(
            f"行情类型判定: raw={market_type_info['raw']}, "
            f"confirmed={market_type_info['confirmed']}, "
            f"changed={market_type_info['changed']}, "
            f"pending={market_type_info['pending']}"
        )

        state = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "trigger": trigger,
            "symbol": self.dc.symbol,
            "current_price": round(current_price, 2),
            "market_data": market_data,
            "market_type_info": market_type_info,
            "positions": positions,
            "position_summary": position_summary,
            "open_orders": open_orders,
            "account": account,
            "recent_trades": recent_trades,
            "funding_rate": round(funding_rate, 6),
            "risk_state": self.risk_state,
            "state_issues": issues,
        }
        logger.info(
            f"状态组装完成: price={current_price:.2f}, "
            f"positions={len(positions)}, orders={len(open_orders)}, "
            f"balance={account.get('total_balance', 0):.2f}"
        )
        return state

    def _check_consistency(self, positions: list, orders: list, account: dict) -> list[str]:
        """持仓/挂单/账户一致性检查"""
        issues = []

        # 有持仓但无止损
        if positions:
            stop_types = {"STOP_MARKET", "STOP", "STOP_LIMIT"}
            pos_side = positions[0].get("side", "")  # "long" or "short"
            # 止损单的平仓方向：多仓止损用sell/buy，空仓止损用buy/sell
            expected_sl_side = "sell" if pos_side == "long" else "buy"
            has_stop = any(
                o.get("purpose") == "stop_loss"
                or o.get("order_type") in stop_types
                # 防御性回退：如果purpose和order_type都未正确识别，
                # 通过stop_price + side组合推断（有stop_price且方向匹配=大概率是止损）
                or (o.get("stop_price") and o.get("side") == expected_sl_side
                    and o.get("purpose") in ("unknown", ""))
                for o in orders
            )
            if not has_stop:
                issues.append("CRITICAL: 有持仓但无止损单，需要立即补挂")

        # 无持仓但有非入场挂单
        if not positions:
            orphan_orders = [
                o for o in orders
                if o.get("purpose") not in ("limit_entry_or_tp", "entry", "unknown")
                and o.get("order_type") in ("STOP_MARKET", "TAKE_PROFIT_MARKET")
            ]
            if orphan_orders:
                issues.append(f"WARNING: 无持仓但有{len(orphan_orders)}个孤儿止损/止盈单")

        # 止损数量 vs 持仓数量
        if positions:
            pos_qty = sum(p["quantity"] for p in positions)
            stop_qty = sum(
                o["quantity"] for o in orders
                if o.get("order_type") in stop_types or o.get("purpose") == "stop_loss"
            )
            if stop_qty > 0 and abs(stop_qty - pos_qty) / pos_qty > 0.05:
                issues.append(
                    f"WARNING: 止损数量({stop_qty:.6f})与持仓({pos_qty:.6f})不匹配"
                )

        # 保证金率
        margin_ratio = account.get("margin_ratio", 0)
        if margin_ratio > 0.8:
            issues.append(f"CRITICAL: 保证金率过高 {margin_ratio:.2%}，接近爆仓")
        elif margin_ratio > 0.5:
            issues.append(f"WARNING: 保证金率偏高 {margin_ratio:.2%}")

        return issues

    def _calc_position_summary(self, positions: list, total_balance: float,
                                current_price: float) -> dict:
        """
        预计算仓位摘要，避免 LLM 自己算错百分比。
        position_pct = 仓位保证金 / 总资金 * 100
        """
        if not positions or total_balance <= 0:
            return {
                "has_position": False,
                "total_quantity": 0,
                "total_margin": 0,
                "position_pct": 0,
                "position_pct_label": "空仓",
                "avg_entry_price": 0,
                "unrealized_pnl_total": 0,
            }

        total_qty = sum(p["quantity"] for p in positions)
        total_margin = sum(p.get("margin", 0) for p in positions)
        total_pnl = sum(p.get("unrealized_pnl", 0) for p in positions)

        # 如果 margin 字段缺失，手动计算
        if total_margin <= 0:
            leverage = positions[0].get("leverage", 10)
            avg_entry = sum(p["entry_price"] * p["quantity"] for p in positions) / total_qty
            total_margin = total_qty * avg_entry / leverage
        else:
            avg_entry = sum(p["entry_price"] * p["quantity"] for p in positions) / total_qty

        position_pct = round(total_margin / total_balance * 100, 1)

        # 给出直观标签
        if position_pct <= 0:
            label = "空仓"
        elif position_pct <= 12:
            label = "排头兵(≤12%)"
        elif position_pct <= 22:
            label = "正常仓位(12-22%)"
        elif position_pct <= 35:
            label = "重仓(22-35%)"
        else:
            label = f"超重仓(>{35}%)⚠️"

        return {
            "has_position": True,
            "side": positions[0].get("side", "unknown"),
            "total_quantity": total_qty,
            "total_margin": round(total_margin, 2),
            "position_pct": position_pct,
            "position_pct_label": label,
            "avg_entry_price": round(avg_entry, 2),
            "unrealized_pnl_total": round(total_pnl, 2),
            "position_profitable": total_pnl > 0,
            "max_allowed_pct": 30,
            "remaining_capacity_pct": round(max(30 - position_pct, 0), 1),
        }