# 量化过夜实验室 · 早报（交付）

**六套全部淘汰，无冠军可上。**

生成时区：Asia/Shanghai（UTC+8）  
依据审判产物（只读核对，未改原文）：

- `/workspace/quant_overnight_lab/04_graveyard_postmortem.md`
- `/workspace/quant_overnight_lab/04_audit_metrics.json`
- `/workspace/quant_overnight_lab/04_promoted.json`（`promoted: []`）
- 定型规格：`/workspace/quant_overnight_lab/02_strategy_specs_locked.json`
- 分界：训练 120 天 / 盲测约 60 天，红竖线 **2026-10-01 22:45 Asia/Shanghai**（`is_end_open_shanghai`，与文件一致）

**下一步实装指令：先不要挂载，等总控审图。** 不得挂 spider_desk，不得提交 laopan 开仓单，不得把任何策略包装成可一键上纸盘的成品。

---

## 一句话结论

今晚扒了 6 套体系做定型后盲测。活过盲测红线的：**0 套**。晋级名单为空。按盲测期望相对最好的是老恶魔（+0.132R），仍差 0.018R 未过 **>0.15R** 门槛，且样本不足、盈利因子不足——**禁止四舍五入放行**。

---

## 今晚扒了哪几套

| # | 策略 ID | 中文名 / 母本 |
| ---: | --- | --- |
| 1 | `mr_t_snr_reclaim` | Mr. T 收盘价 SnR 收回 |
| 2 | `kyle_williams_climax_short` | Kyle Williams 高潮空 |
| 3 | `patrick_till_pbd` | Patrick Till 价值区方框（PbD） |
| 4 | `bnf_25d_bias_mean_reversion` | BNF 25 日乖离均值回归 |
| 5 | `laoemo_midtrend_pyramid` | 老恶魔中线方向持仓与浮盈滚仓 |
| 6 | `umar_ashraf_session_reversal_short` | Umar Ashraf 时段反转空 |

活过盲测：**无。**

---

## 六套关键指标（对照 `04_audit_metrics.json`，盲测=OOS）

数字按文件精确值四舍五入展示到表内常用位数；**是否过关一律按文件 gates，不因展示圆整而改判。**

| 策略 | OOS 笔数 | 期望 R/笔 | PF | 最大回撤 R | 过关？ | 主要死因 |
| --- | ---: | ---: | ---: | ---: | --- | --- |
| mr_t_snr_reclaim | 139 | **-0.043** | **0.924** | **22.76** | 否 | 盲测期望、盈利因子、最大回撤未过 |
| kyle_williams_climax_short | 2 | **-0.019** | **0.429** | 0.07 | 否 | 总笔数/盲测笔数不足；期望、PF 未过；HL 0 笔无法交叉 |
| patrick_till_pbd | 235 | **+0.050** | **1.089** | **26.40** | 否 | 期望、PF、回撤、正收益币占比未过（虽小赚远低于红线） |
| bnf_25d_bias_mean_reversion | 3 | **-0.388** | **0.360** | 1.82 | 否 | 样本严重不足；期望/PF/正收益币未过；IS 几乎全亏 |
| laoemo_midtrend_pyramid | 9 | **+0.132** | **1.204** | 3.02 | 否 | 总笔数/盲测笔数不足；期望差 0.018R 未过；PF 未过；回撤过 |
| umar_ashraf_session_reversal_short | 4 | **-0.072** | **0.894** | 2.72 | 否 | 样本不足；期望、PF、正收益币未过；IS 好看但盲测翻负 |

红线提醒（墓地原文）：盲测期望须 **> +0.15R/笔**，PF≥1.35，最大连续回撤≤8R，盲测闭环≥18，总闭环≥50，正收益币占比≥50%。

精确核对摘录（文件原值，未改写）：

- 老恶魔 OOS expectancy_R = **0.13191096352222229**（展示常写 +0.132；距 0.15 差约 **0.018089**）
- 老恶魔 OOS PF = **1.2037898554468351**，max_dd_R = **3.0242947226**
- Patrick OOS expectancy_R = **0.04998426093702128**（展示常写 +0.050），PF = **1.0890167445175507**，max_dd_R = **26.403288267999997**

与总控派单摘要：**关键红线结论一致**。仅展示圆整层面：总控写「+0.132R / PF 1.204 / 回撤 3.02R」「Patrick +0.050 / PF 1.089 / 26.40R」，与文件浮点一致到三位小数量级，**无改判差异**。

---

## 各自怎么死的（大白话）

1. **Mr. T**：笔数够，但盲测仍小亏，回撤二十多 R，边是负的。  
2. **Kyle**：主流币几乎撞不出「高潮泡沫」；凑出来的几笔也烂，HL 交叉 0 笔。  
3. **Patrick**：盲测小赚但只有约 +0.05R，离 0.15R 很远；回撤 26R 爆掉；正收益币不到一半。  
4. **BNF**：这段行情根本没有母本要的系统性超卖，样本个位数，几乎全亏。  
5. **老恶魔**：IS 明显赚钱，盲测仍正期望且回撤可控，但是样本太少（9 笔），期望 +0.132 没过 0.15，PF 1.20 没过 1.35。**最接近，仍淘汰。**  
6. **Umar**：IS 小样本好看，盲测翻负，笔数也不够。

---

## 老恶魔为何最接近仍不能放行

- 盲测 9 笔，期望 **+0.132R**，红线要 **>0.15R**，差 **0.018R**。  
- **不得四舍五入放行。**  
- PF **1.204 < 1.35**。  
- 总笔数 31 < 50，盲测 9 < 18。  
- HL 原生 6 笔期望约 +0.43R、方向一致，但样本同样不够，**不能当已过关**。  
- 1.5x 摩擦后盲测期望降到约 +0.125R，离门槛更远。

---

## 冠军策略说明书

**无冠军。**  
晋级名单为空，不存在可挂载说明书，不存在可启用插件。

---

## 图表路径索引

### 总榜

| 文件 | 含义 |
| --- | --- |
| `/workspace/quant_overnight_lab/charts/00_leaderboard_cumR_underwater.png` | 六套累计净值（R）+ 水下回撤；红竖线=训练/盲测分界 |
| `/workspace/quant_overnight_lab/charts/00_leaderboard_cumU_underwater.png` | 六套累计净值（U）+ 水下回撤；同上分界 |
| `/workspace/quant_overnight_lab/charts/00_leaderboard_four_panel.png` | R/U 净值与回撤四面板总览 |

### 老恶魔实景（各 5 盈 + 5 亏 × 15m/1H）

盲测仅 9 笔，盈亏不够 5+5 时从定型后 **IS+OOS+HL** 闭环单按平仓时间从新到旧抽；HL 样本用 Hyperliquid 本轨 K 线，OOS/IS 用币安 K 线。文件名含策略、盈亏、周期、单号后缀、样本标签。

**盈利：**

- `/workspace/quant_overnight_lab/charts/laoemo_midtrend_pyramid_win_15m_AVAX_1040_HL.png`（及对应 `_1h_`）
- `..._win_15m_LINK_1180_OOS.png` / `_1h_`
- `..._win_15m_SOL_145_HL.png` / `_1h_`
- `..._win_15m_AVAX_1269_OOS.png` / `_1h_`
- `..._win_15m_SOL_80_OOS.png` / `_1h_`

**止损：**

- `..._loss_15m_ZEC_1488_OOS.png` / `_1h_`
- `..._loss_15m_AAVE_1342_OOS.png` / `_1h_`
- `..._loss_15m_ZEC_1368_HL.png` / `_1h_`
- `..._loss_15m_AVAX_1202_HL.png` / `_1h_`
- `..._loss_15m_AAVE_1354_OOS.png` / `_1h_`

### Patrick 实景（盲测 OOS 最近 5 盈 + 5 亏 × 15m/1H）

**盈利：** HYPE_160、ZEC_508、XRP_215、AVAX_389、SOL_112（均 `_OOS`，各有 15m/1h）  
**止损：** AAVE_448、DOGE_254、BTC_32、BNB_180、AAVE_445（均 `_OOS`，各有 15m/1h）

完整绝对路径见目录 `/workspace/quant_overnight_lab/charts/`（共 43 张 PNG：3 总榜 + 40 实景）。选单明细见 `/workspace/quant_overnight_lab/charts/_build_meta/scene_index.json`。

### 图注已知限制（如实，不编造）

- 成交明细只有平仓快照价位：若已保本，初始硬止损按宪法 TP1=1.5R 从 `tp1_price` 反推，并在图注标明。  
- Patrick 成交未存方框坐标：图画上一 UTC 周价值区（按规格 VP 70% 复算），不编造方框边。  
- 老恶魔 1H 伏击区为入场前反向 1H 回撤的近似定位。  
- 币安 OI 官方约 30 天窗口：更早的 OOS/中线单窗口可能无 OI，图注已写明。  
- HL 样本沙盒无 HL OI，副图不借用币安 OI 冒充。  
- 超长持仓的 15m 图为开仓邻域+平仓邻域拼接，中间省略（图注标明）。

---

## 未授权挂载

详见：`/workspace/quant_overnight_lab/ready_to_deploy/未授权挂载说明.md`  

**明早不得挂载。** 无实装插件。

---

## 给总控的下一步

1. 审总榜与前二名实景图。  
2. **先不要挂载** spider_desk。  
3. 若要复盘，只基于墓地与图表；任何「接近过关」都不能变成授权。
