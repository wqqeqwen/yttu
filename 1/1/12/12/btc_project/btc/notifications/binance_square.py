"""
币安广场（Binance Square）发帖推送 — BTC自动交易系统版
每轮分析/交易决策完成后，将结果格式化为帖子发布到用户的币安广场账号。

使用官方 Binance Square OpenAPI：
- 在创作者中心生成专用API Key: https://www.binance.com/square/creator-center/home
- 该Key只有发帖权限，无法访问账户资产或交易（与交易API完全隔离）
- 平台限制：每日100帖；有敏感词检测；帖子中的 #话题 和 $币种 由服务端解析
- Key通过环境变量 BINANCE_SQUARE_OPENAPI_KEY 或 config.yaml 提供
"""
import os
import time
import requests
from datetime import datetime, timezone
from utils.logger import get_logger

logger = get_logger("btc_trader.square")

API_URL = "https://www.binance.com/bapi/composite/v1/public/pgc/openApi/content/add"
POST_URL_TMPL = "https://www.binance.com/square/post/{}"

ACTION_CN = {
    "open_long": "开多", "open_short": "开空",
    "close_long": "平多", "close_short": "平空",
    "add_position": "加仓", "reduce_position": "减仓",
    "place_stop_loss": "挂止损", "place_take_profit": "挂止盈",
    "move_stop_loss": "移止损", "move_take_profit": "移止盈",
    "place_limit_entry": "限价挂单", "cancel_order": "撤单",
    "cancel_all": "全部撤单", "hold": "持有", "no_action": "观望",
}


def _mask_key(key: str) -> str:
    if not key or len(key) < 12:
        return "***"
    return f"{key[:5]}...{key[-4:]}"


class BinanceSquarePoster:
    def __init__(self, cfg):
        self.enabled = getattr(cfg, "enabled", False)
        self.api_key = os.environ.get("BINANCE_SQUARE_OPENAPI_KEY",
                                      getattr(cfg, "api_key", "") or "")
        self.post_mode = getattr(cfg, "post_mode", "signal_only")
        self.hashtags = getattr(cfg, "hashtags", "") or ""
        self.max_posts_per_day = int(getattr(cfg, "max_posts_per_day", 20))
        self.max_chars = int(getattr(cfg, "max_chars", 1500))

        self._post_date = None
        self._post_count = 0

        if self.enabled and not self.api_key:
            logger.warning("币安广场推送已启用但未配置API Key "
                           "(BINANCE_SQUARE_OPENAPI_KEY)，将跳过发帖。"
                           "生成入口: https://www.binance.com/square/creator-center/home")

    # ---------- 对外入口 ----------

    def post_analysis(self, trigger: str, decision: dict, results: list,
                      current_price: float = 0):
        """将一轮决策发布到币安广场。所有异常内部消化，绝不影响交易主流程。"""
        try:
            if not self.enabled or not self.api_key:
                return
            executed = [r for r in (results or [])
                        if r.get("status") == "success"
                        and r.get("action") not in ("hold", "no_action")]
            if self.post_mode == "signal_only" and not executed:
                logger.info(f"广场发帖跳过: 本轮无实际操作 (trigger={trigger})")
                return
            if not self._check_daily_quota():
                return

            text = self.format_post(trigger, decision, executed, current_price)
            self._post(text, trigger)
        except Exception as e:
            logger.error(f"广场发帖异常(不影响主流程): {e}")

    def _check_daily_quota(self) -> bool:
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if self._post_date != today:
            self._post_date = today
            self._post_count = 0
        if self._post_count >= self.max_posts_per_day:
            logger.warning(f"广场发帖已达本地日限({self.max_posts_per_day})，跳过")
            return False
        return True

    # ---------- 内容格式化（BTC决策schema: analysis + actions） ----------

    def format_post(self, trigger: str, decision: dict,
                    executed: list, current_price: float = 0) -> str:
        a = decision.get("analysis", {})

        direction = a.get("direction", "neutral")
        emoji = "🟢" if direction == "long" else ("🔴" if direction == "short" else "⚪")
        dir_cn = {"long": "看多", "short": "看空", "neutral": "中性"}.get(direction, direction)
        stars = "★" * int(a.get("confidence", 0) or 0)

        head = f"{emoji}【BTC永续 {trigger.upper()}】{dir_cn} {stars}"
        if current_price:
            head += f"  现价 {current_price}"
        lines = [head]

        # 多周期状态
        tf_parts = []
        for label, key in [("4H", "4h_status"), ("1H", "1h_status"), ("15M", "15m_status")]:
            s = a.get(key)
            if s:
                tf_parts.append(f"{label}: {self._trunc(s, 55)}")
        if tf_parts:
            lines.append("📊 " + "｜".join(tf_parts))

        mt = a.get("market_type", "-")
        res = (f"共振{a.get('resonance_direction', '')}" if a.get("resonance") else "无共振")
        lines.append(f"🧭 行情: {mt}｜{res}")

        tags = []
        if a.get("macd_divergence"): tags.append("MACD背离")
        if a.get("trend_inertia"): tags.append("趋势惯性期")
        if a.get("deviation_too_large"): tags.append("乖离过大")
        if a.get("acceleration_detected"): tags.append("受压/受撑加速")
        if a.get("indicator_resonance"): tags.append("指标共振")
        if tags:
            lines.append("🏷 " + " / ".join(tags))

        # 本轮已执行操作
        if executed:
            ops = []
            for r in executed:
                act = ACTION_CN.get(r.get("action", ""), r.get("action", ""))
                seg = act
                if r.get("side"):
                    seg += {"buy": "(买)", "sell": "(卖)"}.get(r["side"], "")
                if r.get("price"):
                    seg += f" @{r['price']}"
                ops.append(seg)
            lines.append("⚙️ 本轮操作: " + "、".join(ops[:6]))
        else:
            lines.append("⚙️ 本轮操作: 观望/持有")

        kl = a.get("key_levels", {}) or {}
        kl_parts = []
        if kl.get("resistance_1"):
            kl_parts.append(f"压力 {kl['resistance_1']}"
                            + (f"/{kl['resistance_2']}" if kl.get("resistance_2") else ""))
        if kl.get("support_1"):
            kl_parts.append(f"支撑 {kl['support_1']}"
                            + (f"/{kl['support_2']}" if kl.get("support_2") else ""))
        if kl_parts:
            lines.append("📍 " + "｜".join(kl_parts))

        if a.get("reasoning"):
            lines.append(f"📝 {self._trunc(a['reasoning'], 220)}")

        for w in (decision.get("risk_warnings") or [])[:2]:
            lines.append(f"⚠️ {self._trunc(w, 80)}")

        lines.append("以上为策略引擎自动分析，仅供参考，不构成投资建议。合约有风险，交易需谨慎。")

        if self.hashtags:
            lines.append(self.hashtags)

        text = "\n".join(lines)
        if len(text) > self.max_chars:
            text = text[: self.max_chars - 1] + "…"
        return text

    @staticmethod
    def _trunc(s: str, n: int) -> str:
        s = str(s)
        return s if len(s) <= n else s[: n - 1] + "…"

    # ---------- API调用 ----------

    def _post(self, text: str, tag: str, retries: int = 2):
        headers = {
            "X-Square-OpenAPI-Key": self.api_key,
            "Content-Type": "application/json",
            "clienttype": "binanceSkill",
        }
        payload = {"bodyTextOnly": text}

        for attempt in range(1, retries + 1):
            try:
                resp = requests.post(API_URL, headers=headers, json=payload, timeout=20)

                # 官方说明: /content/add 偶尔在提交成功后返回504，视为可能成功，不重试
                if resp.status_code == 504:
                    self._post_count += 1
                    logger.warning(f"广场发帖返回504（提交后超时，视为可能成功）: {tag}")
                    return

                data = resp.json() if resp.content else {}
                code = str(data.get("code", ""))

                if resp.status_code == 200 and code == "000000":
                    self._post_count += 1
                    post_id = (data.get("data") or {}).get("id")
                    url = POST_URL_TMPL.format(post_id) if post_id else "(ID未返回，请到广场页面确认)"
                    logger.info(f"✅ 广场发帖成功: {tag} → {url} (今日第{self._post_count}帖)")
                    return

                msg = data.get("message") or resp.text[:200]
                logger.error(f"广场发帖失败[{attempt}/{retries}]: HTTP {resp.status_code} "
                             f"code={code} msg={msg} key={_mask_key(self.api_key)}")
                # 内容类错误（敏感词/日限/账号限制）重试无意义
                if code and code != "000000":
                    return
            except requests.exceptions.RequestException as e:
                logger.error(f"广场发帖网络异常[{attempt}/{retries}]: {e}")

            if attempt < retries:
                time.sleep(2 * attempt)