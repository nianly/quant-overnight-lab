# 样本内迭代记录（审判 · 盲测淘汰官）

- 时区：Asia/Shanghai（UTC+8）
- 样本内（IS）：币安 15m 序列第 1–120 天。起点 `2026-06-03 22:45 +08`（UTC 14:45），切分点 `2026-10-01 22:45 +08`（UTC 14:45）。IS 最后一根 15m 开盘 `2026-10-01 22:30 +08`。
- 样本外（OOS）与 HL 原生集在定型前**未读取、未统计、未用于决策**。
- 执行 15m（180 天轨）：币安 USDT-M K 线（HL 原生 15m 只有约 52 天，无法覆盖 IS）。
- 1H/4H/日线与资金费：Hyperliquid 官方。日线由已收盘 HL 1H 合成；不完整日已丢弃。
- 引擎默认：200U 同向硬顶 + 300U 组合上限，未改成纸盘源码中的 0。
- 原文 `02_strategy_specs.json` 未改。迭代另存 `02_strategy_specs_iter1.json` / `iter2` / `iter3`，定型 `02_strategy_specs_locked.json`。
- 超参始终不超过 4 个。生成器里「同一关键位 / 同一高潮标签 / 同一方框只发一次」是执行约定，不计入第 5 个超参。
- 指标：闭环笔数 = 引擎 `positions_closed`；期望与盈利因子、最大回撤按已实现净盈亏（已扣手续费与资金费），R=100U。最大回撤是按平仓时间排序的累计 R 峰值回撤。

## 数据事故与修正（在正式 IS0 之前）

第一轮试跑发现合成日线时间戳被写成 1970 年（pandas 3 将时区时间存成 `datetime64[us]`，按纳秒换算会错把微秒当成毫秒）。后果是 `asof` 会看到「最后一根日线」，等同偷看包括样本外在内的未来日线。已改为用 `timestamp()*1000` 换算，IS 日线被正确切到 `2026-06-04`–`2026-09-30`（119 根完整 UTC 日）。**下面所有 IS 数字都来自修正之后的重跑**，1970 年那次作废，未用于调参。

## 资金流降级（IS 全程）

币安 OI 只从 `2026-10-31` 开始，整个 IS 没有 OI。CVD 按规格用币安 K 线 `cvd_bar=2*taker_buy_base-volume`，180 天可用，没有用 30 天官方 taker 接口去填假数据。资金费 180 天可用。因此 IS 流过滤器是：**跳过 OI 象限条款，保留资金费拥挤与 CVD 条款**。不是「三项全缺」的 inconclusive，也不是 fail-open。详见 `04_flow_degradation.md`。

---

## IS0（默认超参，未改规格）

| 策略 | 闭环 | 期望 R/笔 | 盈利因子 | 最大回撤 | 净盈亏 U | 正收益币 | 要点 |
| --- | ---: | ---: | ---: | ---: | ---: | --- | --- |
| mr_t_snr_reclaim | 246 | -0.220 | 0.654 | 62.58R / 6258U | -5420 | 0/12 | 胜率 30%，172 笔约 -0.91R 止损；扫荡外 0.1×ATR 缓冲不够 |
| kyle_williams_climax_short | 0 | — | — | — | 0 | — | `climax_min_return=0.80` 在 IS 内一次高潮都没有（IS 最大窗口涨幅 0.677） |
| patrick_till_pbd | 572 | -0.117 | 0.807 | 76.94R / 7694U | -6698 | 2/12（ADA、SOL 微正） | 大量「收盘出框即追」，与规格「走太快不追」不符 |
| bnf_25d_bias_mean_reversion | 6 | -0.905 | 0 | 5.43R / 543U | -543 | 0/2 | IS 内无任何币日线 bias≤-0.20，更到不了默认 -0.35；6 笔全是牛市滞涨，全部止损 |
| laoemo_midtrend_pyramid | 22（另 5 笔未平） | **+0.288** | **1.510** | **4.98R / 498U** | **+633** | **5/9** | 唯一样本内质量达标的一套；持仓中位约 9 天，300U 帽限制周转 |
| umar_ashraf_session_reversal_short | 8 | **+0.330** | **1.590** | **2.69R / 269U** | **+264** | 3/7（43%） | 质量尚可，样本太小；瓶颈是「量能衰竭」而不是跳空阈值 |

Kyle 在 IS 内各阈值下的高潮事件（修正日后、仅 IS）：`ret≥0.20 & vol≥2.0` 共 8 次（BTC/XRP/ADA/LINK/AVAX/AAVE）；`ret≥0.30` 共 5 次；`ret≥0.80` 为 0。规格明确要求主流币必须把泡沫阈值当超参在样本内另寻，不得把 80% 伪装成已适用。

---

## 第 1 轮

改动（另存 `02_strategy_specs_iter1.json`）及原因：

- **Mr T**：`stop_buffer_atr_mult` 0.1→0.5（给扫荡极值更多空间），`swing_pivot_len` 2→4（降低 4H 方向抖动）。
- **Kyle**：`climax_min_return` 0.80→0.20（IS 内唯一能出现高潮事件的可执行区，仍在 [0.15,1.5]）。
- **Patrick**：`impulse_min_atr_mult` 1.0→1.5，`approach_clearance_hours` 72→96；生成器改为「先收盘出框、再回踩失败才进」，不再追突破棒。
- **BNF**：`bear_bias_threshold` 0.35→0.20（域下限，仍 0 笔熊市单），`tp_mean_reversion_frac` 0.8→0.9。
- **老恶魔**：`stop_lookback_days` 5→3，试图提高周转以凑样本。
- **Umar**：`min_gap_pct` 0.001→0.0005，`supply_lookback_days` 5→7。

结果：

| 策略 | 闭环 | 期望 R/笔 | 盈利因子 | 最大回撤 | 相对 IS0 |
| --- | ---: | ---: | ---: | ---: | --- |
| Mr T | 393 | -0.116 | 0.805 | 60.06R | 略好，但仍大幅亏损，交易更多 |
| Kyle | 989 | -0.044 | 0.375 | 43.91R | 8 次高潮被拆成近千笔 15m 信号（中位持仓 0.25 小时），属生成器过密，不是可用边 |
| Patrick | 508 | -0.063 | 0.893 | 42.60R | 略好，回撤仍远超 8R |
| BNF | 7 | -0.914 | 0 | 6.40R | 仍全亏，阈值降到 0.20 也变不出熊市样本 |
| 老恶魔 | 39 | -0.147 | 0.768 | 12.25R | **变差**。缩短止损破坏了 IS0 的正期望 |
| Umar | 8 | +0.330 | 1.590 | 2.69R | 与 IS0 完全相同，跳空/供给不是瓶颈 |

结论：老恶魔必须改回 5 日止损。Kyle 必须加「每一高潮每一类扳机只发一次」。Patrick / Mr T 仍需降频。

---

## 第 2 轮

改动（`02_strategy_specs_iter2.json`）+ 生成器执行约定：

- 所有相关策略加上一次性过滤：Mr T 同一关键位只收回一次；Kyle 同一高潮的 left / 防守线 / 恐慌线各一次；Patrick 同一方框同一方向同一标签一次。
- Patrick：`impulse_min_atr_mult` 2.0，`approach_clearance_hours` 120。
- 老恶魔：**改回** `stop_lookback_days=5`。
- BNF：改回默认 0.35 / 0.8。
- Umar：改试 `session_mode=utc_00`，希望增加加密日切会话的样本。

结果（此轮 Mr T / Kyle / Patrick / 老恶魔 / BNF 即后来的定型表现）：

| 策略 | 闭环 | 期望 R/笔 | 盈利因子 | 最大回撤 | 净盈亏 U | 正收益币 |
| --- | ---: | ---: | ---: | ---: | ---: | --- |
| Mr T | 303 | -0.133 | 0.780 | 54.00R / 5400U | -4025 | 4/12 |
| Kyle | 18 | -0.085 | 0.132 | 1.68R / 168U | -154 | 1/6 |
| Patrick | 498 | -0.065 | 0.890 | 64.24R / 6424U | -3234 | 5/12 |
| BNF | 6 | -0.905 | 0 | 5.43R / 543U | -543 | 0/2 |
| 老恶魔 | 22（5 未平） | **+0.288** | **1.510** | **4.98R / 498U** | **+633** | **5/9** |
| Umar | 0 | — | — | — | 0 | — | utc_00 下 1400 次因跳空不足被拒，0 笔 |

Umar 的 UTC 日切没有美股开盘那种隔夜跳空，`utc_00` 被否定，第 3 轮改回 `us_equity_open`。

---

## 第 3 轮（最后一轮）

最后尝试：

- Mr T：`swing_pivot_len` 4→5（其余锁定第 2 轮）。
- Kyle：`climax_min_return` 0.20→0.30。
- Patrick：只保留 D 区间与假突破（`sandbox_filters.only_tags`，不是第 5 超参）。
- Umar：改回 `us_equity_open`，保留 `min_gap_pct=0.0005`、`supply_lookback_days=7`。
- 老恶魔 / BNF：不再改。

结果：

| 策略 | 闭环 | 期望 R/笔 | 盈利因子 | 最大回撤 | 相对第 2 轮 |
| --- | ---: | ---: | ---: | ---: | --- |
| Mr T | 302 | -0.137 | 0.773 | 53.20R | 几乎无改善，略差 |
| Kyle | 12 | -0.182 | 0.042 | 2.18R | 更差 |
| Patrick | 97 | -0.210 | 0.649 | 24.04R | 降频后期望和盈利因子都变差 |
| BNF | 6 | -0.905 | 0 | 5.43R | 不变 |
| 老恶魔 | 22 | +0.288 | 1.510 | 4.98R | 维持第 2 轮（锁定） |
| Umar | 8 | +0.330 | 1.590 | 2.69R | 恢复 IS0 质量 |

第 3 轮没有找到比第 2 轮更好的可部署形态（Umar 只是回到能交易的会话定义）。

---

## 定型

定型文件：`/workspace/quant_overnight_lab/02_strategy_specs_locked.json`

| 策略 | 锁定超参 | 依据 |
| --- | --- | --- |
| mr_t_snr_reclaim | `swing_pivot_len=4`，`stop_buffer_atr_mult=0.5`，`remainder_target_R=4`，`key_engulf_timeframe=1H`；每关键位一次 | 第 2 轮是亏损形态里回撤/正收益币稍好的一版；第 3 轮枢轴 5 没有更好 |
| kyle_williams_climax_short | `climax_min_return=0.20`，`volume_climax_ratio=2.0`（其余默认）；每一高潮每类扳机一次 | 0.80 无事件；0.30 更差；0.20 + 一次性过滤是最少伤害的可执行点 |
| patrick_till_pbd | `impulse_min_atr_mult=2.0`，`approach_clearance_hours=120`，`va_window=previous_completed_utc_week`，`session_hours=8`；回踩确认 + 每框一次；**不**限制为只要 D/假突破 | 第 3 轮只做 D/假突破更差 |
| bnf_25d_bias_mean_reversion | 默认 `bear_bias_threshold=0.35`，`tp_mean_reversion_frac=0.8` | IS 没有 -20% 以上系统性超卖，调阈值改变不了这个事实 |
| laoemo_midtrend_pyramid | `stop_lookback_days=5`（原文 3–5 日区间的默认），其余默认 | 第 1 轮改成 3 日明显变差，改回后恢复正期望 |
| umar_ashraf_session_reversal_short | `session_mode=us_equity_open`，`min_gap_pct=0.0005`，`supply_lookback_days=7`，`remainder_target_R=2.5` | utc_00 为 0 笔；放宽跳空没有增加成交，会话定义决定能否交易 |

定型后一次性进入盲测、HL 原生交叉核验与 1.5 倍摩擦，**没有**再用这些结果回改超参。
