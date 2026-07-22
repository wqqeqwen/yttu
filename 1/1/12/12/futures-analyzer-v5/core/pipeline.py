"""分析流水线 — 含虚拟持仓跟踪 + 动态1H监控（v5）"""
import time, re
from utils.logger import get_logger
from utils.config import AppConfig
from core.data_collector import DataCollector
from core.state_builder import StateBuilder
from core.strategy_engine import StrategyEngine
from core.position_tracker import PositionTracker
from notifications.wechat import WechatNotifier

logger = get_logger("futures.pipeline")


class AnalysisPipeline:
    def __init__(self, config: AppConfig):
        self.config = config
        self.dc = DataCollector(config.strategy)
        self.pt = PositionTracker()
        self.sb = StateBuilder(self.dc, self.pt)
        self.engine = StrategyEngine(config.llm)
        self.notifier = WechatNotifier(config.wechat)
        self._monitor = {"1h": True}

    def run(self, trigger, symbol_filter=None):
        if trigger != "4h" and not self._should_run(trigger):
            logger.info(f"⏭️ 跳过 {trigger}（LLM建议暂停）")
            return

        for sym in self.config.symbols:
            if symbol_filter and sym.code != symbol_filter:
                continue
            self._analyze_symbol(sym, trigger)

    def _get_current_price(self, sym):
        """从缓存的15M数据中获取最新收盘价"""
        contract = self.dc.get_main_contract(sym.code)
        df = self.dc._cache.get(f"{contract}_15m")
        if df is not None and len(df) > 0:
            return df.iloc[-1]["close"]
        df = self.dc._cache.get(f"{contract}_1h")
        if df is not None and len(df) > 0:
            return df.iloc[-1]["close"]
        return 0

    def _analyze_symbol(self, sym, trigger):
        t0 = time.time()
        logger.info(f"{'='*50}")
        logger.info(f"分析: {sym.name}({sym.code}) trigger={trigger}")

        try:
            # 1. 主力合约
            contract = self.dc.get_main_contract(sym.code)

            # 2. 拉数据（v6.1: 周期为4h/1h/15m，不含日线）
            for tf in self.config.strategy.timeframes:
                df = self.dc.fetch_klines(contract, tf)
                if df is None or len(df) < 60:
                    logger.error(f"{tf} 数据不足"); return

            # 3. 检查止损/止盈是否被触发
            df_15m = self.dc._cache.get(f"{contract}_15m")
            if df_15m is not None and len(df_15m) > 0:
                latest = df_15m.iloc[-1]
                events = self.pt.check_triggers(
                    sym.code, latest["close"],
                    candle_high=latest["high"], candle_low=latest["low"])
                for ev in events:
                    logger.info(f"⚡ 触发: {ev['type']} @{ev['price']}")
                    self.notifier.send(
                        f"⚡ {sym.name} {ev['type']}",
                        f"触发价: {ev['price']}<br>请确认已手动执行")

            # 4. 组装状态（含保本止盈检查）
            state = self.sb.build(contract, sym.name, trigger)
            if not state:
                return

            # 5. LLM 分析
            decision = self.engine.analyze(state)

            # 6. 更新监控开关
            self._update_monitor(trigger, decision)

            # 7. 根据 LLM 建议更新虚拟持仓
            self._apply_decision(sym, decision)

            # 8. 微信推送
            self.notifier.send_analysis(sym.name, decision)

            logger.info(f"完成: {sym.name} 耗时={time.time()-t0:.1f}s\n")

        except Exception as e:
            logger.error(f"{sym.name} 异常: {e}", exc_info=True)
            self.notifier.send(f"❌ {sym.name} 异常", str(e))

    def _apply_decision(self, sym, decision):
        """根据 LLM 的 recommendation 更新虚拟持仓"""
        r = decision.get("recommendation", {})
        action = r.get("action", "观望")

        lots = r.get("lots", 0)
        entry_type = r.get("entry_type", "市价")
        sl = r.get("stop_loss", 0)
        tp1 = r.get("take_profit_1")
        tp2 = r.get("take_profit_2")
        reason = r.get("reason", "")

        current_price = self._get_current_price(sym)

        # ---------- 调整止损（不开平仓，仅更新止损位） ----------
        if action == "调整止损":
            if sl:
                positions = self.pt.get_positions(sym.code)
                if positions and positions[0].get("stop_loss") != sl:
                    self.pt.update_stop_loss(sym.code, sl)
            return

        # ---------- 观望 ----------
        if action == "观望":
            if sl and sl > 0:
                positions = self.pt.get_positions(sym.code)
                if positions and positions[0].get("stop_loss") != sl:
                    self.pt.update_stop_loss(sym.code, sl)

            # v5: 观望时也检查是否需要执行保本止盈移动
            self._check_breakeven_move(sym, decision)
            return

        # ---------- 等待型指令：不立即执行 ----------
        if entry_type in ("等待回调", "等待共振"):
            logger.info(f"📋 {action} 条件未满足 ({entry_type})，记录建议但不执行开仓")
            return

        # ---------- 确定入场价 ----------
        raw_price = r.get("entry_price")
        if action in ("做多", "做空", "加仓"):
            if entry_type == "市价" or raw_price is None or raw_price == 0:
                price = current_price
                if price <= 0:
                    logger.error("无法获取当前价格，跳过开仓")
                    return
                logger.info(f"市价入场: 使用当前价 {price}")
            else:
                price = raw_price
                if action == "做多" and current_price > price * 1.002:
                    logger.info(f"📋 限价做多 {price} 但当前价 {current_price} 偏高，不执行")
                    return
                if action == "做空" and current_price < price * 0.998:
                    logger.info(f"📋 限价做空 {price} 但当前价 {current_price} 偏低，不执行")
                    return
        else:
            price = raw_price or current_price

        # ---------- 执行操作 ----------
        if action == "做多" and lots > 0:
            self.pt.record_open(sym.code, sym.name, "long", lots, price, sl, tp1, tp2, reason)
        elif action == "做空" and lots > 0:
            self.pt.record_open(sym.code, sym.name, "short", lots, price, sl, tp1, tp2, reason)
        elif action == "加仓" and lots > 0:
            positions = self.pt.get_positions(sym.code)
            direction = positions[0]["direction"] if positions else "long"
            self.pt.record_add(sym.code, sym.name, direction, lots, price, sl, tp1, tp2, reason)
        elif action in ("平多", "平空"):
            positions = self.pt.get_positions(sym.code)
            if positions:
                close_lots = lots if lots > 0 else positions[0]["lots"]
                close_lots = min(close_lots, positions[0]["lots"])
                cp = current_price if current_price > 0 else price
                self.pt.record_close(sym.code, close_lots, cp, reason)
        elif action == "减仓":
            positions = self.pt.get_positions(sym.code)
            if positions:
                close_lots = min(lots or 1, positions[0]["lots"])
                cp = current_price if current_price > 0 else price
                self.pt.record_close(sym.code, close_lots, cp, reason)

        # 如果有新止损且不是开仓/加仓操作，更新止损
        if sl and action in ("平多", "平空", "减仓"):
            positions = self.pt.get_positions(sym.code)
            if positions and positions[0].get("stop_loss") != sl:
                self.pt.update_stop_loss(sym.code, sl)

    def _check_breakeven_move(self, sym, decision):
        """v5: 检查是否需要自动执行保本止盈移动"""
        positions = self.pt.get_positions(sym.code)
        if not positions:
            return

        pos = positions[0]
        entry = pos.get("entry_price", 0)
        sl = pos.get("stop_loss", 0)
        direction = pos.get("direction")

        if not sl or not entry:
            return

        # 已经在保本位或更好的位置，不需要移动
        if direction == "long" and sl >= entry:
            return
        if direction == "short" and sl <= entry:
            return

        # 检查 LLM 返回的 breakeven_trigger
        r = decision.get("recommendation", {})
        bt = r.get("breakeven_trigger")

        # 从 position 自身的计算字段检查
        a = decision.get("analysis", {})
        pos_assess = a.get("position_assessment", "")

        # 如果分析中提到保本止盈
        if bt or "保本" in pos_assess:
            current_price = self._get_current_price(sym)
            if current_price <= 0:
                return

            if direction == "long":
                sl_dist = entry - sl
                pnl_dist = current_price - entry
            else:
                sl_dist = sl - entry
                pnl_dist = entry - current_price

            # 浮盈 ≥ 2倍止损距离 → 移到入场价
            if sl_dist > 0 and pnl_dist >= 2 * sl_dist:
                self.pt.update_stop_loss(sym.code, entry)
                logger.info(f"🛡️ 自动保本: {sym.name} 止损移至入场价 {entry}")
                self.notifier.send(
                    f"🛡️ {sym.name} 保本止盈",
                    f"浮盈已达止损距离{pnl_dist/sl_dist:.1f}倍<br>"
                    f"止损已移至入场价 {entry}")

    def _should_run(self, trigger):
        if trigger == "4h":
            return True
        if self.pt.get_positions():
            return True
        return self._monitor.get(trigger, True)

    def _update_monitor(self, trigger, decision):
        na = decision.get("next_analysis", {})
        if not na: return
        old = self._monitor.get("1h", True)
        if trigger == "4h":
            self._monitor["1h"] = na.get("monitor_1h", True)
        if old != self._monitor["1h"]:
            logger.info(f"📡 1H: {'🟢开' if self._monitor['1h'] else '🔴关'}  {na.get('reason','')}")

    def startup(self):
        logger.info("启动...")
        if not self.engine.ping():
            raise RuntimeError("LLM连接失败")
        logger.info("LLM OK")
        logger.info(f"当前余额: {self.pt.data['account_balance']}元")
        logger.info(f"持仓: {len(self.pt.get_positions())}笔")
        logger.info("执行初始4H分析...")
        self.run("4h")
        logger.info("启动完成")
