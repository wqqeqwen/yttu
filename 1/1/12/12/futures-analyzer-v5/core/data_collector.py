"""期货 K 线数据采集 — AKShare"""
import akshare as ak
import pandas as pd
from datetime import datetime
from utils.logger import get_logger
from utils.indicators import compute_indicators

logger = get_logger("futures.data")
PERIOD_MAP = {"15m": "15", "1h": "60", "4h": "60", "1d": "daily"}


class DataCollector:
    def __init__(self, strategy_config):
        self.cfg = strategy_config
        self._cache = {}

    def get_main_contract(self, code):
        """获取主力合约代码"""
        try:
            display = ak.futures_display_main_sina()
            # 精确匹配"品种字母+数字"，忽略大小写：
            # 避免 l 误匹配 LH(生猪)/LU(低硫燃料油)，c 误匹配 CF(棉花)/CU(铜) 等
            pattern = rf"^{code}\d+$"
            row = display[display["symbol"].str.match(pattern, case=False, na=False)]
            if not row.empty:
                sym = row.iloc[0]["symbol"]
                logger.info(f"主力合约: {code} → {sym}")
                return sym
        except Exception as e:
            logger.warning(f"查询主力合约失败: {code}, {e}")
        return f"{code.upper()}0"

    def fetch_klines(self, symbol, timeframe):
        cache_key = f"{symbol}_{timeframe}"

        # 日线数据走单独路径
        if timeframe == "1d":
            return self._fetch_daily(symbol, cache_key)

        period = PERIOD_MAP.get(timeframe, "60")
        try:
            df = ak.futures_zh_minute_sina(symbol=symbol, period=period)
            if df is None or df.empty:
                logger.error(f"K线为空: {symbol} {timeframe}")
                return self._cache.get(cache_key)

            df.columns = [c.lower() for c in df.columns]
            if "day" in df.columns:
                df = df.rename(columns={"day": "datetime"})
            for col in ["open", "high", "low", "close", "volume"]:
                if col in df.columns:
                    df[col] = pd.to_numeric(df[col], errors="coerce")

            if timeframe == "4h":
                df = self._aggregate_4h(df)

            df = compute_indicators(df,
                ema_fast=self.cfg.ema_fast, ema_slow=self.cfg.ema_slow,
                macd_fast=self.cfg.macd_fast, macd_slow=self.cfg.macd_slow,
                macd_signal=self.cfg.macd_signal, rsi_period=self.cfg.rsi_period,
                atr_period=self.cfg.atr_period)
            df = df.dropna(subset=["ema15", "ema60", "rsi"])

            self._cache[cache_key] = df
            logger.info(f"K线 [{symbol} {timeframe}]: {len(df)}根, 最新={df.iloc[-1]['close']:.2f}")
            return df
        except Exception as e:
            logger.error(f"K线失败: {symbol} {timeframe}, {e}")
            return self._cache.get(cache_key)

    def _fetch_daily(self, symbol, cache_key):
        """拉取日线数据"""
        try:
            # 尝试用 akshare 的日线接口
            df = ak.futures_zh_daily_sina(symbol=symbol)
            if df is None or df.empty:
                logger.warning(f"日线为空: {symbol}, 尝试用1H合成")
                return self._synthesize_daily(symbol, cache_key)

            df.columns = [c.lower() for c in df.columns]
            if "date" in df.columns:
                df = df.rename(columns={"date": "datetime"})
            for col in ["open", "high", "low", "close", "volume"]:
                if col in df.columns:
                    df[col] = pd.to_numeric(df[col], errors="coerce")

            df = compute_indicators(df,
                ema_fast=self.cfg.ema_fast, ema_slow=self.cfg.ema_slow,
                macd_fast=self.cfg.macd_fast, macd_slow=self.cfg.macd_slow,
                macd_signal=self.cfg.macd_signal, rsi_period=self.cfg.rsi_period,
                atr_period=self.cfg.atr_period)
            df = df.dropna(subset=["ema15", "ema60", "rsi"])

            self._cache[cache_key] = df
            logger.info(f"日线 [{symbol}]: {len(df)}根, 最新={df.iloc[-1]['close']:.2f}")
            return df
        except Exception as e:
            logger.warning(f"日线拉取失败: {symbol}, {e}, 尝试用1H合成")
            return self._synthesize_daily(symbol, cache_key)

    def _synthesize_daily(self, symbol, cache_key):
        """用1H数据合成日线（备用方案）"""
        h1_key = f"{symbol}_1h"
        df = self._cache.get(h1_key)
        if df is None:
            try:
                df = ak.futures_zh_minute_sina(symbol=symbol, period="60")
                if df is not None and not df.empty:
                    df.columns = [c.lower() for c in df.columns]
                    if "day" in df.columns:
                        df = df.rename(columns={"day": "datetime"})
                    for col in ["open", "high", "low", "close", "volume"]:
                        if col in df.columns:
                            df[col] = pd.to_numeric(df[col], errors="coerce")
            except Exception:
                logger.error(f"合成日线失败: {symbol}")
                return self._cache.get(cache_key)

        if df is None or df.empty:
            return self._cache.get(cache_key)

        if "datetime" in df.columns:
            df["datetime"] = pd.to_datetime(df["datetime"])
            df = df.set_index("datetime")

        daily = df.resample("1D").agg({
            "open": "first", "high": "max", "low": "min",
            "close": "last", "volume": "sum"
        }).dropna().reset_index()

        if len(daily) < 60:
            logger.warning(f"合成日线数据不足: {symbol} 仅{len(daily)}根")
            # 不够60根也保存，让 state_builder 的检查来决定是否使用
            if len(daily) < 15:
                return self._cache.get(cache_key)

        daily = compute_indicators(daily,
            ema_fast=self.cfg.ema_fast, ema_slow=self.cfg.ema_slow,
            macd_fast=self.cfg.macd_fast, macd_slow=self.cfg.macd_slow,
            macd_signal=self.cfg.macd_signal, rsi_period=self.cfg.rsi_period,
            atr_period=self.cfg.atr_period)
        daily = daily.dropna(subset=["ema15", "ema60"])

        self._cache[cache_key] = daily
        logger.info(f"合成日线 [{symbol}]: {len(daily)}根")
        return daily

    def _aggregate_4h(self, df):
        if "datetime" in df.columns:
            df["datetime"] = pd.to_datetime(df["datetime"])
            df = df.set_index("datetime")
        agg = df.resample("4h").agg(
            {"open": "first", "high": "max", "low": "min",
             "close": "last", "volume": "sum"}).dropna()
        return agg.reset_index()
