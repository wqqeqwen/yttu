"""PushPlus 微信推送（v5）"""
import requests
from utils.logger import get_logger

logger = get_logger("futures.wechat")


class WechatNotifier:
    def __init__(self, config):
        self.enabled = config.enabled and bool(config.token)
        self.token = config.token
        self.topic = config.topic

    def send(self, title, content):
        if not self.enabled: return
        try:
            payload = {"token": self.token, "title": title,
                       "content": content, "template": "html"}
            if self.topic: payload["topic"] = self.topic
            r = requests.post("http://www.pushplus.plus/send", json=payload, timeout=10)
            d = r.json()
            if d.get("code") == 200:
                logger.info(f"微信推送成功: {title}")
            else:
                logger.warning(f"推送失败: {d}")
        except Exception as e:
            logger.error(f"推送异常: {e}")

    def send_analysis(self, symbol_name, decision):
        a = decision.get("analysis", {})
        r = decision.get("recommendation", {})
        flags = decision.get("checklist_flags", {})

        direction = a.get("direction", "?")
        emoji = "🟢" if direction == "long" else ("🔴" if direction == "short" else "⚪")
        stars = "⭐" * a.get("confidence", 0)
        inst = decision.get("instrument", symbol_name)

        lines = [
            f"<h3>{emoji} {inst}</h3>",
            f"<b>方向:</b> {direction} {stars} | <b>行情:</b> {a.get('market_type','-')}",
            f"<b>共振:</b> {'✅'+a.get('resonance_direction','') if a.get('resonance') else '❌无'}",
        ]

        # v5: 新增标记行
        tags = []
        if a.get("trend_inertia"): tags.append("🔄惯性期")
        if a.get("deviation_too_large"): tags.append("📏乖离过大")
        if a.get("acceleration_detected"): tags.append("🚀加速")
        if a.get("pressure_support_entry"): tags.append("⬇️受压入场")
        if a.get("indicator_resonance"): tags.append("🎯指标共振")
        if a.get("macd_divergence"): tags.append("⚡MACD背离")
        if tags:
            lines.append(f"<b>标记:</b> {' '.join(tags)}")

        if a.get("whale_activity"):
            lines.append(f"<b>庄家:</b> {a['whale_activity']}")
        if a.get("position_assessment"):
            lines.append(f"<b>📊 持仓评估:</b> {a['position_assessment']}")

        lines.append("<hr>")

        # v5: 日线状态
        if a.get("daily_status"):
            lines.append(f"<b>日线:</b> {a['daily_status']}")
        lines.append(f"<b>4H:</b> {a.get('4h_status','-')}")
        lines.append(f"<b>1H:</b> {a.get('1h_status','-')}")
        lines.append(f"<b>15M:</b> {a.get('15m_status','-')}")

        # v5: RSI上下文和MACD零轴
        rsi_ctx = a.get("rsi_context", "")
        if rsi_ctx and rsi_ctx != "neutral":
            rsi_labels = {
                "ranging_buy": "震荡买入区",
                "ranging_sell": "震荡卖出区",
                "ranging_neutral": "震荡中间区",
                "trend_buy_dip": "趋势回调买点",
                "trend_sell_rally": "趋势反弹空点",
                "trend_second_top": "RSI老二⚠️",
                "trend_third_top_divergence": "RSI老三+背离🔴",
                "trend_second_bottom": "RSI老二⚠️",
                "trend_third_bottom_divergence": "RSI老三+背离🔴",
                "trend_first_top": "RSI老大",
                "trend_first_bottom": "RSI老大",
                "trend_confirm": "趋势确认",
            }
            lines.append(f"<b>RSI:</b> {rsi_labels.get(rsi_ctx, rsi_ctx)} | "
                        f"<b>MACD零轴:</b> {a.get('macd_zero_axis', '-')}")

        if a.get("candle_pattern"):
            lines.append(f"<b>K线:</b> {a['candle_pattern']}")

        kl = a.get("key_levels", {})
        if kl:
            lines.append(f"<b>压力:</b> {kl.get('resistance_1','-')}/{kl.get('resistance_2','-')}")
            lines.append(f"<b>支撑:</b> {kl.get('support_1','-')}/{kl.get('support_2','-')}")
        if a.get("reasoning"):
            lines.append(f"<hr><b>逻辑:</b> {a['reasoning']}")

        if r and r.get("action") != "观望":
            lines.append("<hr><h4>📋 操作建议</h4>")
            lines.append(f"<b>{r.get('action','-')}</b> {r.get('lots_detail','')}")
            if r.get("entry_price"):
                lines.append(f"入场: {r['entry_price']} ({r.get('entry_type','')})")
            lines.append(f"止损: {r.get('stop_loss','-')} ({r.get('stop_loss_type','')}) "
                         f"<b>{r.get('stop_loss_total','')}元</b>")
            tp = str(r.get("take_profit_1", "-"))
            if r.get("take_profit_2"):
                tp += f" / {r['take_profit_2']}"
            lines.append(f"止盈: {tp}")

            # v5: 保本触发价
            if r.get("breakeven_trigger"):
                lines.append(f"🛡️ 保本触发: {r['breakeven_trigger']}")

            if r.get("overnight_advice"):
                lines.append(f"🌙 {r['overnight_advice']}")
            if r.get("reason"):
                lines.append(f"<b>原因:</b> {r['reason']}")

        # flags (v5: 新增 gap_risk, deviation_warning, inertia_phase)
        flag_msgs = []
        if flags.get("near_close"): flag_msgs.append("⏰临近收盘")
        if flags.get("near_delivery"): flag_msgs.append("📆临近交割")
        if flags.get("margin_warning"): flag_msgs.append("💰保证金警告")
        if flags.get("gap_risk"): flag_msgs.append("📉跳空风险")
        if flags.get("deviation_warning"): flag_msgs.append("📏乖离过大")
        if flags.get("inertia_phase"): flag_msgs.append("🔄惯性阶段")
        if flag_msgs:
            lines.append(f"<hr><b>🚩 {' | '.join(flag_msgs)}</b>")

        warnings = decision.get("risk_warnings", [])
        if warnings:
            lines.append("<hr>")
            for w in warnings:
                lines.append(f"⚠️ {w}")

        title = f"{inst} | {r.get('action','观望')} {stars}"
        self.send(title, "<br>".join(lines))
