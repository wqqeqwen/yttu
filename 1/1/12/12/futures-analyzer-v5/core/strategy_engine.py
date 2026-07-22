"""LLM 策略分析引擎（v5）"""
import json, time, requests
import numpy as np
from utils.logger import get_logger
from prompts.system_prompt import SYSTEM_PROMPT

logger = get_logger("futures.strategy")


class _NumpyEncoder(json.JSONEncoder):
    """处理 numpy 类型的 JSON 编码器"""
    def default(self, obj):
        if isinstance(obj, (np.bool_,)):
            return bool(obj)
        if isinstance(obj, (np.integer,)):
            return int(obj)
        if isinstance(obj, (np.floating,)):
            return float(obj)
        if isinstance(obj, np.ndarray):
            return obj.tolist()
        return super().default(obj)


class StrategyEngine:
    def __init__(self, llm_config):
        self.llm = llm_config
        self.api_url = f"{llm_config.base_url}/chat/completions"
        self.headers = {"Authorization": f"Bearer {llm_config.api_key}",
                        "Content-Type": "application/json"}
        self._json_mode = True  # 优先用 response_format 强制JSON，不支持时自动降级

    @staticmethod
    def _extract_json(raw):
        """从模型输出中提取JSON：剥离代码围栏及前后夹杂的文字"""
        if "```" in raw:
            raw = "\n".join(l for l in raw.split("\n") if not l.strip().startswith("```"))
        start, end = raw.find("{"), raw.rfind("}")
        if start != -1 and end > start:
            raw = raw[start:end + 1]
        return raw.strip()

    def analyze(self, state):
        msg = json.dumps(state, ensure_ascii=False, cls=_NumpyEncoder)
        for attempt in range(self.llm.max_retries):
            try:
                logger.info(f"LLM [{attempt+1}] {state.get('symbol_name')} {state.get('trigger')}")
                t0 = time.time()
                payload = {
                    "model": self.llm.model, "max_tokens": self.llm.max_tokens,
                    "temperature": self.llm.temperature,
                    "messages": [{"role": "system", "content": SYSTEM_PROMPT},
                                 {"role": "user", "content": msg}],
                }
                if self._json_mode:
                    payload["response_format"] = {"type": "json_object"}
                resp = requests.post(self.api_url, headers=self.headers,
                                     json=payload, timeout=self.llm.timeout)
                logger.info(f"LLM 耗时: {time.time()-t0:.1f}s status={resp.status_code}")

                if resp.status_code != 200:
                    logger.error(f"HTTP {resp.status_code}: {resp.text[:300]}")
                    if resp.status_code == 400 and self._json_mode and "response_format" in resp.text:
                        logger.warning("接口不支持 response_format，降级为普通模式重试")
                        self._json_mode = False; continue
                    if resp.status_code in (429, 500, 502, 503):
                        time.sleep(2 ** attempt); continue
                    raise RuntimeError(f"LLM {resp.status_code}")

                choice = resp.json()["choices"][0]
                if choice.get("finish_reason") == "length":
                    logger.warning(f"输出被 max_tokens={self.llm.max_tokens} 截断，"
                                   f"请调大 config.yaml 的 llm.max_tokens；本次重试大概率仍会截断")
                    continue

                raw = (choice["message"]["content"] or "").strip()
                try:
                    decision = json.loads(self._extract_json(raw))
                except json.JSONDecodeError as e:
                    logger.warning(f"非JSON: {e} | 原文片段: {raw[:200]!r}")
                    continue
                self._log(decision, state)
                return decision

            except json.JSONDecodeError as e:
                logger.warning(f"非JSON: {e}")
            except requests.Timeout:
                logger.error("超时"); time.sleep(5)
            except Exception as e:
                logger.error(f"异常: {e}"); time.sleep(2)

        return {"analysis": {"reasoning": "LLM失败"}, "recommendation": {"action": "观望", "lots": 0}}

    def _log(self, d, state):
        a = d.get("analysis", {})
        r = d.get("recommendation", {})
        stars = "⭐" * a.get("confidence", 0)
        inst = d.get("instrument", state.get("symbol_name", ""))

        logger.info("─" * 55)
        logger.info(f"📊 {inst} 策略分析")
        logger.info(f"  方向: {a.get('direction')}  信心: {a.get('confidence')} {stars}  行情: {a.get('market_type')}")
        logger.info(f"  共振: {'✅ '+a.get('resonance_direction','') if a.get('resonance') else '❌ 无'}"
                     f"  {a.get('resonance_detail', '')}")

        logger.info(f"  4H: {a.get('4h_status', '-')}")
        logger.info(f"  1H: {a.get('1h_status', '-')}")
        logger.info(f" 15M: {a.get('15m_status', '-')}")

        # v5: 新增字段日志
        v5_tags = []
        if a.get("trend_inertia"):
            v5_tags.append("🔄惯性期")
        if a.get("deviation_too_large"):
            v5_tags.append("📏乖离过大")
        if a.get("acceleration_detected"):
            v5_tags.append("🚀加速")
        if a.get("pressure_support_entry"):
            v5_tags.append("⬇️受压入场")
        if a.get("indicator_resonance"):
            v5_tags.append("🎯指标共振")
        if a.get("macd_divergence"):
            v5_tags.append("⚡MACD背离")
        if v5_tags:
            logger.info(f"  标记: {' '.join(v5_tags)}")

        if a.get("rsi_context") and a["rsi_context"] != "neutral":
            logger.info(f"  RSI: {a['rsi_context']}  MACD零轴: {a.get('macd_zero_axis', '-')}")

        if a.get("candle_pattern"):
            logger.info(f"  K线: {a['candle_pattern']}")
        if a.get("whale_activity"):
            logger.info(f"  庄家: {a['whale_activity']}")
        if a.get("position_assessment"):
            logger.info(f"  持仓评估: {a['position_assessment']}")

        kl = a.get("key_levels", {})
        if kl:
            logger.info(f"  压力: {kl.get('resistance_1','-')}/{kl.get('resistance_2','-')}  "
                        f"支撑: {kl.get('support_1','-')}/{kl.get('support_2','-')}")
        if a.get("reasoning"):
            logger.info(f"  逻辑: {a['reasoning']}")

        if r:
            logger.info(f"  建议: {r.get('action','-')} {r.get('lots_detail','')}  "
                        f"入场: {r.get('entry_price','-')}({r.get('entry_type','-')})  "
                        f"SL: {r.get('stop_loss','-')}({r.get('stop_loss_type','')})  "
                        f"TP: {r.get('take_profit_1','-')}/{r.get('take_profit_2','-')}")
            if r.get("stop_loss_total"):
                logger.info(f"  止损金额: {r['stop_loss_total']}元")
            if r.get("breakeven_trigger"):
                logger.info(f"  保本触发: {r['breakeven_trigger']}")
            if r.get("overnight_advice"):
                logger.info(f"  隔夜: {r['overnight_advice']}")
            if r.get("reason"):
                logger.info(f"  原因: {r['reason']}")

        flags = d.get("checklist_flags", {})
        flag_items = []
        if flags.get("near_close"): flag_items.append("临近收盘")
        if flags.get("near_delivery"): flag_items.append("临近交割")
        if flags.get("margin_warning"): flag_items.append("保证金警告")
        if flags.get("gap_risk"): flag_items.append("跳空风险")
        if flags.get("deviation_warning"): flag_items.append("乖离过大")
        if flags.get("inertia_phase"): flag_items.append("惯性阶段")
        if flag_items:
            logger.warning(f"  🚩 {', '.join(flag_items)}")

        for w in d.get("risk_warnings", []):
            logger.warning(f"  ⚠️ {w}")

        na = d.get("next_analysis", {})
        if na:
            m1h = na.get("monitor_1h")
            if m1h is not None:
                logger.info(f"  📡 1H监控: {'🟢开' if m1h else '🔴关'}  {na.get('reason','')}")
        logger.info("─" * 55)

    def ping(self):
        try:
            r = requests.post(self.api_url, headers=self.headers, json={
                "model": self.llm.model, "max_tokens": 10,
                "messages": [{"role": "user", "content": "ping"}]}, timeout=15)
            return r.status_code == 200
        except:
            return False
