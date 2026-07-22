"""
风控校验模块 - Claude决策执行前的最后一道防线
所有硬性规则都在这里，即使Claude"发疯"也能拦住
"""
import time
from datetime import datetime, timezone
from utils.logger import get_logger
from utils.config import RiskConfig
from models.schemas import RiskState

logger = get_logger("btc_trader.risk")


class RiskManager:
    def __init__(self, config: RiskConfig):
        self.config = config
        self.state = RiskState.NORMAL

        # 运行时追踪
        self.last_stop_loss_time: float = 0           # 上次止损时间戳
        self.consecutive_losses: int = 0              # 连续止损次数
        self.daily_realized_pnl: float = 0            # 今日已实现盈亏
        self.daily_reset_date: str = ""               # 日期（UTC），用于重置
        self.trade_count_today: int = 0               # 今日交易次数
        self.last_add_time: float = 0                 # 上次加仓成功时间戳（防连续轮次加仓）

    def validate_decision(self, decision: dict, account: dict,
                          positions: list, orders: list,
                          current_price: float,
                          trigger: str = "",
                          state: dict = None) -> dict:
        """
        校验Claude的决策，过滤不合规的action

        Args:
            trigger: 本轮触发周期（"4h"/"1h"/"15m"...），用于限制加仓/开仓只在整点轮执行
            state:   完整状态字典（含 position_summary / market_data），用于浮盈覆盖与
                     回踩位校验。为 None 时相关检查自动跳过（向后兼容）。

        Returns:
            过滤后的安全决策
        """
        self._check_daily_reset()

        safe_actions = []
        filtered_reasons = []
        confidence = int(decision.get("analysis", {}).get("confidence", 0) or 0)

        for action in decision.get("actions", []):
            act_type = action.get("action", "")

            # 无操作类直接通过
            if act_type in ("hold", "no_action"):
                safe_actions.append(action)
                continue

            # ===== 加仓专属硬门槛（v4.2）=====
            # 事故背景：LLM曾在15m轮以confidence=3加仓，且在reasoning里口头认定
            # "浮盈充足"（实际浮盈2.4 < 新仓止损风险7.7）。以下门槛全部程序化，
            # 不再依赖LLM自律。
            if act_type == "add_position":
                passed, reason = self._check_add_gates(
                    action, trigger, confidence, state,
                    account, positions, current_price
                )
                if not passed:
                    filtered_reasons.append(f"{act_type}: {reason}")
                    logger.warning(f"风控拦截: {act_type} - {reason}")
                    continue

            # ===== 触发周期限制：15m/5m 轮为仓位管理轮，禁止一切开仓类动作 =====
            if act_type in ("open_long", "open_short", "place_limit_entry"):
                mgmt_only = getattr(self.config, "mgmt_only_triggers", ("15m", "5m"))
                if trigger in mgmt_only:
                    reason = (
                        f"{trigger}轮为仓位管理轮（移止损/减仓/平仓/撤单），"
                        f"开仓请等待1H整点轮用已收盘K线确认"
                    )
                    filtered_reasons.append(f"{act_type}: {reason}")
                    logger.warning(f"风控拦截: {act_type} - {reason}")
                    continue

            # ===== 过期信号硬门控（v4.2.1 signal freshness）=====
            # 依据 state.signal_freshness（由 signal_freshness 模块计算）拦截
            # 以已过期信号为理由的平仓/减仓。字段缺失时自动放行（向后兼容）。
            if state and getattr(self.config, "enforce_signal_freshness", False):
                blocked, reason = self._check_stale_signal(act_type, action, state)
                if blocked:
                    filtered_reasons.append(f"{act_type}: {reason}")
                    logger.warning(f"风控拦截: {act_type} - {reason}")
                    continue

            # 逐项检查
            passed, reason = self._check_action(
                action, act_type, account, positions, orders, current_price
            )

            if passed:
                safe_actions.append(action)
            else:
                filtered_reasons.append(f"{act_type}: {reason}")
                logger.warning(f"风控拦截: {act_type} - {reason}")

        if filtered_reasons:
            decision.setdefault("risk_warnings", []).extend(
                [f"[风控拦截] {r}" for r in filtered_reasons]
            )

        decision["actions"] = safe_actions
        return decision

    def _check_action(self, action: dict, act_type: str,
                      account: dict, positions: list,
                      orders: list, current_price: float) -> tuple[bool, str]:
        """检查单个action"""

        # ===== 系统状态检查 =====
        if self.state == RiskState.EMERGENCY:
            if act_type not in ("cancel_order", "cancel_all", "close_long", "close_short"):
                return False, "紧急停止状态，仅允许平仓和撤单"

        if self.state == RiskState.DAILY_LIMIT:
            if act_type in ("open_long", "open_short", "add_position", "place_limit_entry"):
                return False, "日亏损达限，暂停开仓"

        if self.state == RiskState.CONSECUTIVE_LOSS:
            if act_type in ("open_long", "open_short", "add_position", "place_limit_entry"):
                return False, f"连续止损{self.consecutive_losses}次，需人工重启"

        # ===== 开仓类检查 =====
        if act_type in ("open_long", "open_short", "add_position", "place_limit_entry"):
            return self._check_opening(action, act_type, account, positions, current_price)

        # ===== 移动止损检查 =====
        if act_type == "move_stop_loss":
            return self._check_move_stop(action, positions, current_price, account)

        # ===== 撤单/平仓类 - 通常放行 =====
        return True, ""

    def _check_add_gates(self, action: dict, trigger: str, confidence: int,
                         state: dict, account: dict, positions: list,
                         current_price: float) -> tuple[bool, str]:
        """
        加仓（一买→二买）专属硬门槛 — 提示词规则的程序化落地。
        全部通过后，action 仍会继续走 _check_opening 的通用开仓检查。

        五道门：
        ① 触发周期：只允许 1h/4h 整点轮加仓（15m高频轮只做仓位管理）
        ② 信心：confidence ≥ 4（提示词阻止条件d：≤3禁止加仓）
        ③ 浮盈覆盖：现有浮盈 ≥ 新加仓位的止损风险金额（"用一买的利润做二买的止损"）
        ④ 回踩位：加仓价须贴近1H EMA15/EMA60（≤0.5%），禁止反弹后追局部高点
        ⑤ 加仓间隔：距上次加仓 ≥ min_add_interval_seconds（规则15：连续轮次加仓几乎必错）
        """
        # ① 触发周期
        mgmt_only = getattr(self.config, "mgmt_only_triggers", ("5m"))
        if trigger in mgmt_only:
            return True, (
                f"{trigger}轮禁止加仓（管理轮只做移止损/减仓/平仓），"
                f"加仓决策仅限1H整点轮基于已收盘K线做出"
            )

        # ② 信心门槛
        min_conf = getattr(self.config, "add_min_confidence", 4)
        if confidence < min_conf:
            return False, f"加仓要求confidence≥{min_conf}，当前={confidence}（二买必须4星以上）"

        # ③ 浮盈覆盖新仓止损风险
        if getattr(self.config, "add_require_profit_cover", True):
            if not positions:
                return False, "无持仓不存在加仓（应使用open_long/open_short）"

            pos_summary = (state or {}).get("position_summary", {})
            unrealized = pos_summary.get("unrealized_pnl_total")
            if unrealized is None:
                unrealized = sum(p.get("unrealized_pnl", 0) for p in positions)

            if unrealized <= 0:
                return False, f"当前浮盈{unrealized:.2f}≤0，亏损中禁止加仓（铁律：永不摊平）"

            total_balance = account.get("total_balance", 0)
            qty_pct = action.get("quantity_pct", 0)
            if qty_pct > 1.0:
                qty_pct = qty_pct / 100  # 与_check_opening同款格式防御
            sl_price = action.get("stop_loss_price")
            entry_price = action.get("price") or current_price
            leverage = positions[0].get("leverage", 10)

            if not sl_price or entry_price <= 0:
                return False, "加仓缺少止损价，无法计算风险覆盖"

            sl_pct = abs(entry_price - sl_price) / entry_price
            new_risk = qty_pct * total_balance * sl_pct * leverage  # 新仓打止损的亏损额
            if unrealized < new_risk:
                return False, (
                    f"浮盈覆盖不足: 现有浮盈{unrealized:.2f} USDT < "
                    f"新仓止损风险{new_risk:.2f} USDT"
                    f"（qty={qty_pct:.1%}×余额{total_balance:.0f}×止损距{sl_pct:.2%}×{leverage}x）。"
                    f"提示词条件2要求浮盈≥新仓止损额，LLM的'浮盈充足'认定无效"
                )

        # ④ 回踩位校验：加仓必须发生在回踩均线附近，不允许反弹后追高
        max_dist = getattr(self.config, "add_max_dist_to_ma_pct", 0.005)
        market_data = (state or {}).get("market_data", {})
        h1 = market_data.get("1h", {})
        ema15, ema60 = h1.get("ema15"), h1.get("ema60")
        if ema15 and ema60 and current_price > 0:
            dist = min(
                abs(current_price - ema15) / current_price,
                abs(current_price - ema60) / current_price,
            )
            if dist > max_dist:
                return False, (
                    f"价格{current_price:.0f}距1H EMA15({ema15:.0f})/EMA60({ema60:.0f})"
                    f"最近{dist:.2%}>{max_dist:.2%}，非回踩确认位，禁止追高加仓"
                )

        # ⑤ 加仓最小间隔
        min_interval = getattr(self.config, "min_add_interval_seconds", 3600)
        if self.last_add_time > 0:
            elapsed = time.time() - self.last_add_time
            if elapsed < min_interval:
                return False, (
                    f"距上次加仓仅{int(elapsed)}秒<{min_interval}秒，"
                    f"连续轮次加仓禁止（规则15）"
                )

        return True, ""

    def _check_opening(self, action: dict, act_type: str,
                       account: dict, positions: list,
                       current_price: float) -> tuple[bool, str]:
        """开仓类风控检查"""

        total_balance = account.get("total_balance", 0)
        if total_balance <= 0:
            return False, "账户余额为0"

        qty_pct = action.get("quantity_pct", 0)
        # 防御性检查：LLM可能把5%写成5而不是0.05
        if qty_pct > 1.0:
            logger.warning(f"风控检测: quantity_pct={qty_pct} > 1.0，疑似LLM格式错误，"
                           f"自动修正: {qty_pct} → {qty_pct / 100}")
            qty_pct = qty_pct / 100
            action["quantity_pct"] = qty_pct  # 修正原始action，传递给后续执行器
        if qty_pct <= 0:
            return False, (f"quantity_pct={qty_pct} ≤ 0（可能被confidence降级清零），"
                           f"下单数量将为0，拦截该开仓")
        sl_price = action.get("stop_loss_price")
        tp_price = action.get("take_profit_price")
        entry_price = action.get("price") or current_price
        leverage = positions[0].get("leverage", 10) if positions else 10

        # 1. 必须有止损和止盈
        if not sl_price:
            return False, "开仓必须设置止损价"
        if not tp_price:
            return False, "开仓必须设置止盈价"

        # 2. 冷静期检查
        if self.last_stop_loss_time > 0:
            elapsed = time.time() - self.last_stop_loss_time
            if elapsed < self.config.cooldown_seconds:
                remaining = int(self.config.cooldown_seconds - elapsed)
                return False, f"止损冷静期，还需等待{remaining}秒"

        # 3. 最大持仓检查（用保证金占比，不是名义价值）
        effective_max_pct = self.config.max_position_pct
        current_margin = sum(
            p["quantity"] * p["entry_price"] / p.get("leverage", leverage)
            for p in positions
        )
        new_margin = qty_pct * total_balance
        total_margin = current_margin + new_margin
        max_margin = total_balance * effective_max_pct
        if total_margin > max_margin:
            return False, (
                f"总仓位保证金({total_margin:.1f})将超过上限"
                f"({max_margin:.1f})，"
                f"当前仓位{current_margin:.1f}"
            )

        # 4. 单笔止损金额检查（必须乘杠杆，因为 new_margin 是保证金不是名义价值）
        sl_distance = abs(entry_price - sl_price)
        sl_pct = sl_distance / entry_price if entry_price > 0 else 0
        estimated_loss = new_margin * sl_pct * leverage
        max_loss = total_balance * self.config.max_single_loss_pct
        if estimated_loss > max_loss:
            # ★ 自动缩减仓位到安全上限，而非硬拦截
            if sl_pct * leverage > 0:
                safe_qty_pct = self.config.max_single_loss_pct / (sl_pct * leverage)
                # 还需考虑总仓位上限
                safe_margin = safe_qty_pct * total_balance
                if current_margin + safe_margin > max_margin:
                    safe_qty_pct = max(0, (max_margin - current_margin) / total_balance)
                safe_qty_pct = round(safe_qty_pct, 4)
                if safe_qty_pct >= 0.005:  # 最低0.5%才值得开
                    logger.warning(
                        f"风控自动缩减: {act_type} 仓位从 {qty_pct*100:.1f}% → {safe_qty_pct*100:.1f}% "
                        f"(止损距离{sl_pct:.2%}, 原预估亏损{estimated_loss:.2f} > 上限{max_loss:.2f})"
                    )
                    action["quantity_pct"] = safe_qty_pct
                    # 重新计算验证
                    new_margin = safe_qty_pct * total_balance
                    estimated_loss = new_margin * sl_pct * leverage
                else:
                    return False, (
                        f"止损金额({estimated_loss:.2f})超过上限({max_loss:.2f})，"
                        f"自动缩减后仓位过小({safe_qty_pct*100:.1f}%)，放弃开仓"
                    )
            else:
                return False, (
                    f"止损金额({estimated_loss:.2f})超过上限({max_loss:.2f})，"
                    f"请缩小仓位或收窄止损距离"
                )

        # 5. 最小止损距离
        if sl_pct < self.config.min_stop_distance_pct:
            return False, (
                f"止损距离({sl_pct:.4%})小于最小值({self.config.min_stop_distance_pct:.4%})"
            )

        # 6. 日亏损检查
        if self.daily_realized_pnl < -(total_balance * self.config.max_daily_loss_pct):
            self.state = RiskState.DAILY_LIMIT
            return False, "今日亏损已达上限"

        # 7. 止损方向合理性（add_position 通过 side 字段判断方向）
        is_long = (
            act_type == "open_long"
            or (act_type == "add_position" and action.get("side") == "buy")
            or (act_type == "place_limit_entry" and action.get("side") == "buy")
        )
        is_short = (
            act_type == "open_short"
            or (act_type == "add_position" and action.get("side") == "sell")
            or (act_type == "place_limit_entry" and action.get("side") == "sell")
        )

        if is_long:
            if sl_price >= entry_price:
                return False, f"做多止损({sl_price})必须低于入场价({entry_price})"
            if tp_price <= entry_price:
                return False, f"做多止盈({tp_price})必须高于入场价({entry_price})"
        elif is_short:
            if sl_price <= entry_price:
                return False, f"做空止损({sl_price})必须高于入场价({entry_price})"
            if tp_price >= entry_price:
                return False, f"做空止盈({tp_price})必须低于入场价({entry_price})"

        return True, ""

    def _check_move_stop(self, action: dict, positions: list,
                         current_price: float, account: dict) -> tuple[bool, str]:
        """移动止损检查"""
        new_price = action.get("new_stop_price")
        if not new_price:
            return False, "缺少new_stop_price"

        if not positions:
            return False, "无持仓，无法移动止损"

        pos = positions[0]
        entry = pos["entry_price"]
        total_balance = account.get("total_balance", 0)

        # 方向合理性：新止损必须在当前价的正确一侧，
        # 否则挂出即刻触发，等于意外市价平仓
        side = pos.get("side", "")
        if side == "long" and new_price >= current_price:
            return False, (
                f"多仓止损({new_price})不能高于当前价({current_price})，"
                f"否则挂出立即触发"
            )
        if side == "short" and new_price <= current_price:
            return False, (
                f"空仓止损({new_price})不能低于当前价({current_price})，"
                f"否则挂出立即触发"
            )

        # 检查移动后的止损金额是否超限
        sl_distance = abs(entry - new_price)
        sl_pct = sl_distance / entry if entry > 0 else 0
        pos_value = pos["quantity"] * entry
        estimated_loss = pos_value * sl_pct
        max_loss = total_balance * self.config.max_single_loss_pct

        if estimated_loss > max_loss * 1.5:  # 移动止损允许比开仓宽50%
            return False, f"移动后止损金额({estimated_loss:.2f})过大"

        return True, ""

    # ============================================================
    # 状态更新方法
    # ============================================================

    def record_stop_loss(self, loss_amount: float):
        """记录一次止损"""
        self.last_stop_loss_time = time.time()
        self.consecutive_losses += 1
        self.daily_realized_pnl += loss_amount  # loss_amount是负数
        self.trade_count_today += 1

        logger.info(
            f"止损记录: loss={loss_amount:.2f}, "
            f"consecutive={self.consecutive_losses}, "
            f"daily_pnl={self.daily_realized_pnl:.2f}"
        )

        if self.consecutive_losses >= self.config.max_consecutive_losses:
            self.state = RiskState.CONSECUTIVE_LOSS
            logger.critical(f"连续止损{self.consecutive_losses}次，系统暂停")

        self.state = RiskState.COOLDOWN

    def record_add(self):
        """记录一次成功加仓（用于⑤加仓最小间隔门槛）"""
        self.last_add_time = time.time()
        logger.info("加仓时间已记录，最小间隔门槛生效")

    def record_profit(self, profit_amount: float):
        """记录一次盈利"""
        self.consecutive_losses = 0  # 重置连续亏损
        self.daily_realized_pnl += profit_amount
        self.trade_count_today += 1

    def check_cooldown_expired(self):
        """检查冷静期是否结束"""
        if self.state == RiskState.COOLDOWN:
            if time.time() - self.last_stop_loss_time >= self.config.cooldown_seconds:
                self.state = RiskState.NORMAL
                logger.info("冷静期结束，恢复正常交易")

    def trigger_emergency(self, reason: str):
        """触发紧急停止"""
        self.state = RiskState.EMERGENCY
        logger.critical(f"紧急停止: {reason}")

    def resume_normal(self):
        """恢复正常状态"""
        self.state = RiskState.NORMAL
        self.consecutive_losses = 0
        logger.info("系统恢复正常交易状态")

    # ===== 过期信号硬门控（v4.2.1）=====
    _RSI_EXIT_KEYWORDS = ("老二", "老三", "第二次触碰", "第三次触碰",
                          "second touch", "third touch",
                          "RSI 80", "RSI80", "RSI 20", "RSI20")
    _DIVERGENCE_KEYWORDS = ("背离", "divergence")

    def _check_stale_signal(self, act_type: str, action: dict, state: dict):
        """拦截以过期信号为依据的动作。

        判定来源是程序计算的 state.signal_freshness（signal_live/active），
        动作归因靠 reason 文本关键词匹配——这有局限（LLM 换措辞可绕过），
        因此提示词层的时效规则仍是第一道防线，本门控是兜底。
        state 中无 signal_freshness 时整体放行（向后兼容）。
        """
        fresh = state.get("signal_freshness") or {}
        if not fresh or fresh.get("error"):
            return False, ""
        reason_text = str(action.get("reason", ""))

        # ① RSI 老二/老三平仓：信号必须存活
        if act_type in ("close_long", "close_short"):
            info = fresh.get("rsi_touch_info") or {}
            if info and not info.get("signal_live", True) and \
                    any(k in reason_text for k in self._RSI_EXIT_KEYWORDS):
                return True, (
                    f"RSI触碰信号已过期(距最近触碰{info.get('bars_since_last_touch')}"
                    f"根K线, 当前RSI={info.get('rsi_current')}), "
                    f"禁止据此平仓——改用移动止损管理"
                )

        # ② 背离减仓：背离必须仍然活跃（未兑现/未失效）
        if act_type == "reduce_position":
            info = fresh.get("divergence_info") or {}
            if info and not info.get("active", True) and \
                    any(k in reason_text for k in self._DIVERGENCE_KEYWORDS):
                return True, (
                    f"MACD背离已兑现或失效(距背离极值{info.get('bars_since_pivot')}"
                    f"根K线), 禁止据此减仓——改用移动止损"
                )
        return False, ""

    def _check_daily_reset(self):
        """检查是否需要重置每日计数器"""
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if today != self.daily_reset_date:
            self.daily_realized_pnl = 0
            self.trade_count_today = 0
            self.daily_reset_date = today
            if self.state == RiskState.DAILY_LIMIT:
                self.state = RiskState.NORMAL
                logger.info("新的交易日，日亏损限制重置")