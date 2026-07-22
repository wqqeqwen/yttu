# 程序改动日志：v4 → v5 适配

## 概述

配合 System Prompt v5 的 16 项策略升级，对程序做了以下改动。所有改动向后兼容，现有持仓数据（positions.json）无需手动迁移。

---

## 文件改动清单

### 1. `prompts/system_prompt.py` — 完整替换
- 替换为 v5 版本 prompt（详见 improvement_comparison.md）
- 删除了 `PATCH_INSTRUCTIONS.md`（v3→v4 补丁说明已无用）

### 2. `config.yaml` — 新增日线周期
```yaml
# v4
timeframes: ["4h", "1h", "15m"]
# v5
timeframes: ["1d", "4h", "1h", "15m"]
```

### 3. `utils/config.py` — 默认时间框架同步
- `StrategyConfig.timeframes` 默认值加入 `"1d"`

### 4. `core/data_collector.py` — 支持日线数据
新增功能：
- `_fetch_daily()`: 用 `ak.futures_zh_daily_sina()` 拉取日线数据
- `_synthesize_daily()`: 备用方案，用1H数据合成日线（当日线接口不可用时）
- `PERIOD_MAP` 新增 `"1d": "daily"` 映射
- 日线数据不足时降级处理（≥15根即可使用），不阻塞其他周期

### 5. `utils/indicators.py` — 5 个新分析函数
新增函数（全部在 `extract_analysis()` 中自动调用，输出合并到返回字典）：

| 函数 | 作用 | 对应 prompt 规则 |
|------|------|-----------------|
| `_deviation_analysis()` | 乖离值计算：价格偏离EMA15/EMA60百分比，是否超过1.5倍ATR | 第八节：乖离值规则 |
| `_macd_histogram_trend()` | 动能柱趋势：连续缩短/扩张计数、零轴位置、空转实/实转空检测 | 第十二节：MACD动能柱减仓时机 |
| `_rsi_context()` | RSI上下文：根据EMA关系自动切换震荡/趋势规则，统计80/20触及次数（老大老二老三） | 第十三节：RSI趋势vs震荡差异化 |
| `_detect_divergence()` | MACD背离检测：比较近期高低点与MACD方向是否一致 | 第十二节：MACD背离规则 |
| `_price_vs_ema_without_cross()` | 破均线未交叉检测：价格穿越EMA60但EMA15未交叉 | 第四节：破均线但未交叉规则 |

`extract_analysis()` 返回值新增字段：
```
deviation_from_ema15_pct, deviation_from_ema60_pct, deviation_too_large,
price_vs_ema15, price_vs_ema60,
consecutive_contracting, consecutive_expanding, macd_zero_axis, macd_transition, last_5_hist,
rsi_context, rsi_80_touches, rsi_20_touches,
macd_divergence, divergence_type,
price_broke_ema60_without_cross, broke_direction, original_direction_still_valid
```

### 6. `core/state_builder.py` — 日线数据 + 保本止盈计算
改动：
- `all_timeframes` 加入 `"1d"`，日线取最近5根K线
- 日线最低要求15根（不像分钟级要求60根）
- 新增 `_compute_breakeven_trigger()`: 计算保本止盈触发价位（浮盈≥2倍止损距离时的价格）
- 新增 `_compute_position_checks()`: 计算持仓检查字段（是否已触发保本条件、浮盈/止损倍数）
- 持仓摘要中新增 `breakeven_trigger_price`, `breakeven_triggered`, `pnl_vs_sl_ratio`

### 7. `core/strategy_engine.py` — 日志适配新字段
新增日志项：
- 日线状态（`daily_status`）
- v5 标记行：惯性期/乖离过大/加速/受压入场/指标共振/MACD背离
- RSI上下文 + MACD零轴位置
- K线形态
- 保本触发价
- checklist_flags 新增：跳空风险/乖离过大/惯性阶段

### 8. `core/pipeline.py` — 保本止盈自动执行
改动：
- 日线数据拉取失败不阻塞（`tf != "1d"` 条件守卫）
- 新增 `_check_breakeven_move()`: 在「观望」动作时自动检查是否满足保本止盈条件
  - 浮盈 ≥ 2倍止损距离 → 自动移动止损到入场价
  - 自动发送微信通知
- 观望时调用 `_check_breakeven_move()`

### 9. `notifications/wechat.py` — 推送内容增强
新增推送内容：
- v5 标记行（惯性期/乖离过大/加速/受压入场/指标共振/MACD背离）
- 日线状态
- RSI上下文中文标签（老大/老二/老三+背离 等）
- 保本触发价
- checklist_flags 新增3项：跳空风险/乖离过大/惯性阶段

### 10. `core/position_tracker.py` — 保本状态追踪
改动：
- `record_open()`: 新增 `stop_at_breakeven: False` 初始字段
- `update_stop_loss()`: 当新止损价≈入场价时，自动标记 `stop_at_breakeven = True`
- `get_summary_for_llm()`:
  - 新增 `stop_at_breakeven` 字段
  - 新增 `consecutive_losses` 计算（连续亏损笔数，从最近平仓记录倒推）

### 11. `main.py` — 修复缩进 + 版本标识
- 修复了 v4 中调度器代码块的缩进错误
- 版本标识更新为 v5

---

## 数据流变化

```
v4 数据流:
  4H/1H/15M K线 → 基础指标 → state → LLM → decision → 持仓/推送

v5 数据流（新增部分用 * 标记）:
  *日线/4H/1H/15M K线
    → 基础指标
    → *乖离值/*MACD动能柱趋势/*RSI上下文/*背离检测/*破均线检测
    → state (*含日线数据 + *保本止盈检查)
    → LLM (v5 prompt)
    → decision (*含新字段)
    → 持仓/推送 (*含保本自动执行 + *增强推送)
```

## 向后兼容性

- 现有 `positions.json` 格式兼容，新字段缺失时取默认值
- 日线数据拉取失败时自动降级（用1H合成或跳过），不影响正常分析
- GitHub Actions workflow 无需修改，日线数据在每次触发时自动拉取
