"""配置加载"""
import os, yaml
from dataclasses import dataclass, field
from typing import List

@dataclass
class SymbolConfig:
    name: str = ""; code: str = ""; exchange: str = ""
    multiplier: int = 10; margin_rate: float = 0.10; tick_size: float = 1

@dataclass
class StrategyConfig:
    ema_fast: int = 15; ema_slow: int = 60
    macd_fast: int = 12; macd_slow: int = 26; macd_signal: int = 9
    rsi_period: int = 14; atr_period: int = 14
    timeframes: List[str] = field(default_factory=lambda: ["1d", "4h", "1h", "15m"])
    kline_limit: int = 100

@dataclass
class LLMConfig:
    api_key: str = ""; model: str = "anthropic/claude-sonnet-4-20250514"
    max_tokens: int = 8000; temperature: float = 0
    max_retries: int = 3; timeout: int = 90
    base_url: str = "https://openrouter.ai/api/v1"

@dataclass
class WechatConfig:
    enabled: bool = True; token: str = ""; topic: str = ""

@dataclass
class AppConfig:
    symbols: List[SymbolConfig] = field(default_factory=list)
    strategy: StrategyConfig = field(default_factory=StrategyConfig)
    llm: LLMConfig = field(default_factory=LLMConfig)
    wechat: WechatConfig = field(default_factory=WechatConfig)
    log_level: str = "INFO"; log_file: str = "logs/analyzer.log"

def _pick(cls, d):
    import dataclasses
    valid = {f.name for f in dataclasses.fields(cls)}
    return {k: v for k, v in d.items() if k in valid}

def load_config(path="config.yaml"):
    if not os.path.exists(path):
        raise FileNotFoundError(path)
    with open(path) as f:
        raw = yaml.safe_load(f)
    cfg = AppConfig(
        symbols=[SymbolConfig(**_pick(SymbolConfig, s)) for s in raw.get("symbols", [])],
        strategy=StrategyConfig(**_pick(StrategyConfig, raw.get("strategy", {}))),
        llm=LLMConfig(**_pick(LLMConfig, raw.get("llm", {}))),
        wechat=WechatConfig(**_pick(WechatConfig, raw.get("wechat", {}))),
        log_level=raw.get("logging", {}).get("level", "INFO"),
        log_file=raw.get("logging", {}).get("file", "logs/analyzer.log"),
    )
    cfg.llm.api_key = os.environ.get("OPENROUTER_API_KEY", cfg.llm.api_key)
    cfg.wechat.token = os.environ.get("PUSHPLUS_TOKEN", cfg.wechat.token)
    return cfg
