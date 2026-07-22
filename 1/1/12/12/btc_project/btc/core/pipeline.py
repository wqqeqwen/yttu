"""
主流水线 - 编排完整的分析→决策→风控→执行流程
"""
import json
import time
import threading
from utils.logger import get_logger
from utils.config import AppConfig
from core.data_collector import DataCollector
from core.state_builder import StateBuilder
from core.strategy_engine import StrategyEngine
from core.risk_manager import RiskManager
from core.order_executor import OrderExecutor
from storage.database import Database
from notifications.telegram_notifier import TelegramNotifier
from notifications.binance_square import BinanceSquarePoster

logger = get_logger("btc_trader.pipeline")


class TradingPipeline:

    def __init__(self, config: AppConfig):
        self.config = config
        self.lock = threading.Lock()

        self.data_collector = DataCollector(config)
        self.state_builder = StateBuilder(self.data_collector)
        self.strategy_engine = StrategyEngine(config)
        self.risk_manager = RiskManager(config.risk)
        self.order_executor = OrderExecutor(config, self.data_collector.client)
        self.db = Database(config.db_path)
        self.notifier = TelegramNotifier(config.telegram)
        self.square = BinanceSquarePoster(config.binance_square)

        # 动态监控开关（LLM 通过 next_analysis 控制）
        # 15m 默认关闭：空仓且无挂单时不做15M分析（省成本）；
        # 持仓/有限价挂单时 _should_run 会强制放行，或由LLM显式开启
        self._monitor = {"1h": True, "15m": True}

        logger.info("TradingPipeline初始化完成")

    def run(self, trigger: str):
        if not self.lock.acquire(blocking=False):
            logger.warning(f"上一次分析尚未完成，跳过 trigger={trigger}")
            return

        try:
            start = time.time()

            # 动态监控：非 4H 时检查是否跳过
            if trigger != "4h" and not self._should_run(trigger):
                logger.info(f"⏭️  跳过 {trigger} 分析（LLM建议暂停监控）")
                return

            logger.info(f"========== 流水线启动 trigger={trigger} ==========")

            # Step 2: 数据采集
            logger.info("Step 2: 数据采集")
            if not self._collect_data(trigger):
                logger.error("数据采集失败")
                return

            # Step 3: 检查限价入场单是否已成交（成交后自动补挂止损止盈）
            self.order_executor.check_pending_fills()

            # Step 4: 状态组装
            logger.info("Step 4: 状态同步与组装")

            # 同步真实风控状态（此前StateBuilder的risk_state永远是初始化时的
            # "normal"，LLM看到的是假状态，会浪费轮次生成注定被风控拦截的开仓）
            self.risk_manager.check_cooldown_expired()
            self.state_builder.risk_state = self.risk_manager.state.value

            # 读取上一轮行情类型判定，用于双轮迟滞确认
            try:
                last_mt_info = self.db.get_last_market_type_info()
            except Exception:
                last_mt_info = {}

            state = self.state_builder.build(trigger, last_mt_info=last_mt_info)
            if not state:
                logger.error("状态组装失败")
                return

            # Step 4.4: 仓位生命周期跟踪（解决"底仓被重新挂止盈"问题）
            # TP1/TP2成交后剩余的30%底仓，此前在下一轮state里与新开仓无法
            # 区分，LLM会按分批止盈规则再给它挂固定TP，底仓在行情回落时被
            # 平在止盈位，"核心仓吃完整段趋势"的设计失效。
            # 现在用DB持久化每段持仓的峰值数量，按 当前量/峰值量 推断阶段，
            # core_trailing阶段由校验层硬性剥离一切固定止盈动作。
            self._track_position_stage(state)

            # Step 4.5: 注入风控限制参数，让LLM知道仓位约束
            leverage = self.config.binance.leverage
            max_single_loss = self.config.risk.max_single_loss_pct
            max_pos = self.config.risk.max_position_pct
            total_bal = state.get("account", {}).get("total_balance", 0)
            cur_price = state.get("current_price", 0)
            current_pos_pct = state.get("position_summary", {}).get("position_pct", 0) / 100

            # 预算不同止损距离下的最大可开仓位
            max_qty_table = {}
            for sl_dist in [0.005, 0.01, 0.015, 0.02, 0.025, 0.03]:
                max_q = max_single_loss / (sl_dist * leverage)
                remaining = max(max_pos - current_pos_pct, 0)
                capped = min(max_q, remaining)
                label = f"{sl_dist*100:.1f}%"
                max_qty_table[label] = round(capped * 100, 1)

            state["risk_limits"] = {
                "max_single_loss_pct": max_single_loss,
                "max_position_pct": max_pos,
                "leverage": leverage,
                "current_position_pct": round(current_pos_pct * 100, 1),
                "remaining_capacity_pct": round(max(max_pos - current_pos_pct, 0) * 100, 1),
                "max_qty_by_sl_distance": max_qty_table,
                "formula": "max_qty_pct = max_single_loss_pct / (sl_distance_pct × leverage)",
                "example": f"止损距离2%时: {max_single_loss}/{0.02}×{leverage} = {max_single_loss/(0.02*leverage)*100:.1f}%",
            }

            # Step 5: 调用LLM决策
            logger.info("Step 5: 调用LLM策略分析")
            state_dict = state if isinstance(state, dict) else state.dict()

            # 注入最近决策历史，让LLM知道近期做了什么操作
            try:
                recent_decisions = self.db.get_recent_decisions_summary(limit=3)
                state_dict["recent_decisions"] = recent_decisions
            except Exception:
                state_dict["recent_decisions"] = []

            # 注入上轮决策上下文（market_type等），让LLM能感知行情类型切换
            try:
                last_ctx = self.db.get_last_decision_context()
                state_dict["last_decision_context"] = last_ctx
            except Exception:
                state_dict["last_decision_context"] = {}

            decision = self.strategy_engine.analyze(state_dict)

            # Step 5.5: 更新监控开关
            self._update_monitor(trigger, decision, state_dict)

            # Step 5.6: 注入最近决策历史（供下次分析参考）
            # 注: 当前这轮的决策会在Step 7记录到DB

            # Step 6: 风控校验 + 执行
            logger.info("Step 6: 风控校验与执行")
            account_raw = state_dict.get("account", {})
            positions = state_dict.get("positions", [])
            orders = state_dict.get("open_orders", [])
            current_price = state_dict.get("current_price", 0)

            safe_decision = self.risk_manager.validate_decision(
                decision, account_raw, positions, orders, current_price,
                trigger=trigger, state=state_dict,
            )
            actions = safe_decision.get("actions", [])
            results = self.order_executor.execute_actions(actions, account_raw)

            # Step 7: 记录 & 通知
            self._record_decision(trigger, state_dict, decision, safe_decision, results)
            self._send_notifications(trigger, safe_decision, results)
            # 币安广场发帖（异常内部消化，不影响交易主流程）
            self.square.post_analysis(trigger, safe_decision, results, current_price)
            self._post_execution_check(results)

            elapsed = time.time() - start
            logger.info(
                f"========== 流水线完成 trigger={trigger} "
                f"耗时={elapsed:.2f}s actions={len(results)} ==========\n"
            )

        except Exception as e:
            logger.error(f"流水线异常: {e}", exc_info=True)
            self.notifier.send_sync(f"🚨 流水线异常: {e}")
        finally:
            self.lock.release()

    # ============================================================
    # 数据采集
    # ============================================================

    def _collect_data(self, trigger: str) -> bool:
        """每轮全量刷新所有周期的K线数据。

        此前只强制刷新触发周期，其余靠缓存过期兜底，导致：
        - 5m 走过期兜底路径刷新（行为正确但路径隐晦）
        - 1d 无对应调度任务，长驻模式下可能缺最新收盘日线达一天以上，
          影响"日线与4H方向冲突→confidence降级"规则的准确性
        现改为无条件全量拉取。API成本：5个周期×每轮，Binance期货K线
        权重约10/次(limit=1000)，每轮约50权重，远低于2400/分钟限额。
        """
        try:
            for tf in self.config.strategy.timeframes:
                df = self.data_collector.fetch_klines(tf)

                if df is None or len(df) < 60:
                    logger.warning(f"{tf} 数据不足，重试一次")
                    df = self.data_collector.fetch_klines(tf)
                    if df is None or len(df) < 60:
                        logger.error(f"{tf} 数据采集失败")
                        return False
            return True
        except Exception as e:
            logger.error(f"数据采集异常: {e}")
            return False

    # ============================================================
    # 动态监控
    # ============================================================

    def _should_run(self, trigger: str) -> bool:
        if trigger == "4h":
            return True
        try:
            positions = self.data_collector.get_positions()
            if positions:
                return True
            orders = self.data_collector.get_open_orders()
            if any(o.get("type") == "LIMIT" for o in orders):
                return True
        except Exception:
            return True
        return self._monitor.get(trigger, True)

    def _track_position_stage(self, state: dict):
        """
        跟踪持仓生命周期阶段，并注入 state.position_summary。

        阶段定义（ratio = 当前数量 / 本段持仓峰值数量）：
        - initial          ratio > 0.85   刚开仓/加仓后，分批止盈结构适用
        - partial_tp_taken 0.45 < ratio ≤ 0.85   TP1已成交（或背离减仓过）
        - core_trailing    ratio ≤ 0.45   TP1+TP2均已成交，仅剩~30%底仓
                           → 禁止再挂固定止盈，只能移动止损追踪或信号平仓

        episode切换规则：空仓→关闭episode；方向变化→关旧开新；
        加仓使当前量超过峰值→峰值上移（视为投入新资金，阶段回到initial，
        可重新建立分批止盈结构，这与"通道内MACD空转实再入场"逻辑一致）。
        """
        try:
            summary = state.get("position_summary", {})
            positions = state.get("positions", [])
            episode = self.db.get_open_episode()

            if not summary.get("has_position") or not positions:
                if episode:
                    self.db.close_episode(episode["id"])
                    logger.info(f"持仓episode #{episode['id']} 已关闭（空仓）")
                summary["position_stage"] = "none"
                return

            side = positions[0].get("side", "")
            qty = abs(float(summary.get("total_quantity", 0) or 0))

            if not episode or episode.get("side") != side:
                if episode:
                    self.db.close_episode(episode["id"])
                    logger.info(f"持仓episode #{episode['id']} 已关闭（方向切换）")
                ep_id = self.db.open_episode(side, qty)
                peak = qty
                logger.info(f"新持仓episode #{ep_id}: side={side}, qty={qty}")
            else:
                ep_id = episode["id"]
                peak = max(float(episode.get("peak_qty", 0) or 0), qty)
                if peak > float(episode.get("peak_qty", 0) or 0):
                    self.db.update_episode_peak(ep_id, peak)
                    logger.info(f"episode #{ep_id} 峰值上移至 {peak}（加仓）")

            ratio = qty / peak if peak > 0 else 1.0
            if ratio > 0.85:
                stage = "initial"
            elif ratio > 0.45:
                stage = "partial_tp_taken"
            else:
                stage = "core_trailing"

            summary["position_stage"] = stage
            summary["episode_peak_qty"] = round(peak, 6)
            summary["remaining_ratio"] = round(ratio, 3)
            if stage == "core_trailing":
                summary["stage_note"] = (
                    "当前为底仓/核心仓阶段(TP1+TP2已成交)：禁止再设置固定止盈，"
                    "只能用move_stop_loss沿EMA15/EMA60追踪，或按信号"
                    "(均线反向交叉/RSI老二老三/主动止盈)整体平仓"
                )
            logger.info(
                f"仓位阶段: {stage} (当前{qty}/峰值{peak}, ratio={ratio:.2f})"
            )
        except Exception as e:
            logger.error(f"仓位阶段跟踪失败: {e}")
            state.setdefault("position_summary", {})["position_stage"] = "unknown"

    def _update_monitor(self, trigger: str, decision: dict, state: dict):
        na = decision.get("next_analysis", {})
        if not na:
            return
        old = dict(self._monitor)
        if trigger == "4h":
            self._monitor["1h"] = na.get("monitor_1h", True)
        # 15m 开关任何触发周期都可调整（4H/1H分析后决定是否需要15M高频跟踪）
        if "monitor_15m" in na:
            requested = bool(na.get("monitor_15m"))
            # ★ 程序级仓位门控：15M高频监控只在持仓时开启。
            # 即使LLM违规输出true（空仓时），也在此强制关闭 —— 与提示词规则34对应。
            has_position = bool(state.get("positions")) or \
                state.get("position_summary", {}).get("position_pct", 0) > 0
            if requested and not has_position:
                logger.info("📡 监控门控: 空仓状态，LLM请求的15M监控被强制关闭（规则34）")
                requested = True
            self._monitor["15m"] = requested
        reason = na.get("reason", "")
        changed = [
            f"{tf.upper()}={'🟢开' if self._monitor[tf] else '🔴关'}"
            for tf in self._monitor if old.get(tf) != self._monitor[tf]
        ]
        if changed:
            logger.info(f"📡 监控调整: {' '.join(changed)}  {reason}")

    # ============================================================
    # 记录 / 通知
    # ============================================================

    def _record_decision(self, trigger, state_dict, raw_decision, safe_decision, results):
        try:
            raw_actions = set(a.get("action", "") for a in raw_decision.get("actions", []))
            safe_actions = set(a.get("action", "") for a in safe_decision.get("actions", []))
            self.db.insert_decision(
                trigger=trigger,
                input_json=json.dumps(state_dict, ensure_ascii=False, default=str),
                output_json=json.dumps(raw_decision, ensure_ascii=False, default=str),
                actions_executed=json.dumps(
                    [r for r in results if r.get("status") == "success"],
                    ensure_ascii=False, default=str),
                risk_filtered=json.dumps(list(raw_actions - safe_actions), ensure_ascii=False),
            )
            for result in results:
                if result.get("status") == "success" and result.get("action") in (
                    "open_long", "open_short", "close_long", "close_short",
                    "add_position", "reduce_position",
                ):
                    self.db.insert_trade(
                        symbol=self.config.binance.symbol,
                        side=result.get("action", ""),
                        action=result.get("action", ""),
                        price=result.get("price", 0),
                        quantity=result.get("quantity", 0),
                        reason=next(
                            (a.get("reason", "") for a in safe_decision.get("actions", [])
                             if a.get("action") == result.get("action")), ""),
                        confidence=safe_decision.get("analysis", {}).get("confidence", 0),
                    )
        except Exception as e:
            logger.error(f"记录决策失败: {e}")

    def _send_notifications(self, trigger, decision, results):
        try:
            executed = [r for r in results
                        if r.get("status") == "success"
                        and r.get("action") not in ("hold", "no_action")]
            if not executed:
                return
            analysis = decision.get("analysis", {})
            msg = [
                f"📊 {trigger.upper()} 分析完成",
                f"方向: {analysis.get('direction')}  信心: {'⭐' * analysis.get('confidence', 0)}",
                f"逻辑: {analysis.get('reasoning', '')}",
            ]
            for r in executed:
                msg.append(f"✅ {r.get('action')}: qty={r.get('quantity', '')} price={r.get('price', '')}")
            for w in decision.get("risk_warnings", []):
                msg.append(f"⚠️ {w}")
            self.notifier.send_sync("\n".join(msg))
        except Exception as e:
            logger.error(f"通知失败: {e}")

    def _post_execution_check(self, results):
        for result in results:
            if result.get("action") == "add_position" and result.get("status") == "success":
                self.risk_manager.record_add()
            if result.get("action") in ("close_long", "close_short") and result.get("status") == "success":
                pnl = result.get("pnl")
                if pnl is not None:
                    if pnl < 0:
                        self.risk_manager.record_stop_loss(pnl)
                    else:
                        self.risk_manager.record_profit(pnl)

    # ============================================================
    # 对外接口
    # ============================================================

    def startup(self):
        logger.info("系统启动中...")
        logger.info("测试Binance连接...")
        try:
            self.data_collector.client.futures_ping()
            logger.info("Binance连接正常")
        except Exception as e:
            raise RuntimeError(f"Binance连接失败: {e}")

        logger.info("测试LLM API连接...")
        if not self.strategy_engine.ping():
            raise RuntimeError("LLM API连接失败")
        logger.info("LLM API连接正常")

        try:
            self.data_collector.client.futures_change_leverage(
                symbol=self.config.binance.symbol,
                leverage=self.config.binance.leverage)
            logger.info(f"杠杆: {self.config.binance.leverage}x")
            self.data_collector.client.futures_change_margin_type(
                symbol=self.config.binance.symbol,
                marginType=self.config.binance.margin_type)
        except Exception as e:
            logger.warning(f"设置杠杆/保证金: {e}")

        self.db.initialize()
        logger.info("执行初始4H分析...")
        self.run("4h")
        self.notifier.send_sync(
            f"✅ 启动成功 | {self.config.binance.symbol} "
            f"{self.config.binance.leverage}x "
            f"{'测试网' if self.config.binance.testnet else '主网'}")
        logger.info("系统启动完成")
    def startup_light(self):
        """轻量启动：只测连接和初始化数据库，不做初始分析（给单次运行模式用）"""
        logger.info("轻量启动...")
        try:
            self.data_collector.client.futures_ping()
            logger.info("Binance连接正常")
        except Exception as e:
            raise RuntimeError(f"Binance连接失败: {e}")
        if not self.strategy_engine.ping():
            raise RuntimeError("LLM API连接失败")
        logger.info("LLM API连接正常")
        self.db.initialize()
    def shutdown(self, reason="manual"):
        logger.info(f"系统关闭: {reason}")
        self.notifier.send_sync(f"⏸️ 关闭: {reason}")

    def emergency_stop(self, reason):
        logger.critical(f"紧急停止: {reason}")
        self.risk_manager.trigger_emergency(reason)
        self.order_executor.emergency_cancel_all()
        self.notifier.send_sync(f"🚨 紧急停止: {reason}")