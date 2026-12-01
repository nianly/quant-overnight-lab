# 纸盘规则对齐（仅记录源码中真实存在的规则）

来源机器：Mac mini `d1cddc5d-6a3b-44ea-b900-0e36301f9ef3`，仓库 `/Users/niana/LocalProjects/spider-auto-paper`（只读拷贝在 `ref/`）。未改原文件、未写数据库、未调用任何 Hyperliquid 交易写入接口。

以下行号以本次拷贝的 `ref/` 文件为准。

## 1. 12 主流币

- `ref/hyperliquid.py` 第 16 行 `DEFAULT_MAJORS = ["BTC", "ETH", "SOL", "HYPE", "BNB", "XRP", "DOGE", "ADA", "LINK", "AVAX", "AAVE", "ZEC"]`
- `ref/majors_desk_bridge.py` 第 18–19 行分层：`TIER1_MAJORS` 9 个；`DEMOTED_MAJORS = {DOGE, ZEC}`；余下 `BNB` 归 WATCH。
- `ref/automatic_paper.py` 第 708–709 行：只有 `strategy_leg=radar` 且 `symbol in DEFAULT_MAJORS` 才允许直接提交开仓计划。
- 币安 USDT-M 映射：`ref/majors_desk_bridge.py` `_fetch_binance_perp_prices`（约第 24–38 行）把 `fapi` ticker 末尾 `USDT` 去掉得到 coin，因此 HL 代币 `C` 对应 `CUSDT`。本次用 `fapi/v1/exchangeInfo` 核实 12 个合约均为 `TRADING`；Hyperliquid mainnet `meta.universe` 12 个名称均存在。
- `ref/risk_limits.json` 的 `allowed_markets` 另含 `SUI`（13 个），**不是** 12 主流扫描池。`ref/risk_engine.py` 的 `CORRELATED_MAJORS` 也含 `SUI`，但不含 ADA/AVAX/BNB/ZEC。

## 2. 仓位风险与风控锁

自动纸盘 `automatic_paper._limits`（约 1804–1810 行）：

- `max_risk_per_trade_usd_cap = min(100, 配置值)` → 单笔 / 单逻辑上限 **100U**。
- 非 tag 模式 `port_cap = 300`；tag 模式 600。再与配置取 `min`。当前 `risk_limits.json` 的 `max_portfolio_open_risk_usd` 为 620，因此自动纸盘生效组合上限为 **300U**（非 tag）。
- `README.md` / `DUAL-PAPER.md` / `prompts/laopan_hourly.md` 同样写「单逻辑 100U、组合同时在险 300U」。
- 风格默认风险（`models.PaperBotOpen` 与 `automatic_paper` 约 719 行、`DUAL-PAPER.md`）：
  - `left_trial`：最多 40U，默认 40
  - `eve`：最多 100U，默认 100
  - `macro`：60–100U，未指定时默认 60
- 动作有效期必须在接下来 24 小时内（`automatic_paper` 约 700 行）。
- `risk_engine.py` 仓位公式（约 221–280 行）：止损侧按 `default_stop_slippage_bps=10` 做压力滑点，再加双边 taker 费率得到 `stressed_distance`，`size = risk_budget / stressed_distance`。这是**定仓**用的 10bps，不是成交滑点。
- 同币同向、止损距离在 2% 桶内的仓位，合计风险不得超过单逻辑上限（`same_logic_stop_bucket_pct=0.02`）。
- 相关性：`CORRELATED_MAJORS` 同向已有仓位数 `>= max_correlated_same_side`（配置为 2）则拒绝。计数**不含**当前标的，因此同向相关主流最多 2 笔。
- radar 开仓必须有 TP1，且扣费滑点后净 R:R `>= radar_min_net_rr`（2.0）。计算公式在 `risk_engine.py` 约 332–349 行。
- 日停损：`daily_loss_stop_pct=0.02`（账户当日已实现）。
- **同向美元硬顶**：`risk_limits.json` 中 `max_same_side_risk_usd_hard_cap = 0.0`。`risk_engine.py` 约 300 行注释写明「仅当配置 > 0 时」才核验。测试 `test_v10_p0_p1_p2_fixes.py` 写明「同向非 Meme 在险硬顶默认已解除」。**源码中没有 200U 同向锁。** 详见 `uncertainties.md`。
- 雷达账户初始权益：`strategy_accounts.radar.initial_equity_usd = 50000`。在此权益下 1% 单笔比例与 6.2% 组合比例均宽于 100U/300U 美元帽，美元帽是紧约束。

## 3. 手续费与滑点

永续（非 meme）成交路径，`ref/paper_desk.py`：

- 入场滑点：`paper_entry_price` 第 35–37 行，`slippage = 0.00025`（2.5bps），多头买高、空头卖低。
- 入场手续费：第 459 行 `fee_rate = 0.00045`（taker 0.045%），`entry_fee = size * fill_px * fee_rate`，立即从现金和已实现盈亏扣除。
- 出场：第 2121–2153 行，滑点 2.5bps，费率 0.00045，`net_leg_pnl = gross_pnl - exit_fee`。
- 报价模式字符串：`hl_perp_2.5bps_est`。
- 因此双边成本约为 `2 * (0.045% + 2.5bps) = 0.14%`，与任务表述一致。滑点打在成交价上，费率另扣。
- `risk_limits.json`：`taker_fee_bps=4.5`，`maker_fee_bps=1.5`（纸盘成交路径按 taker 计，未见 maker 成交分支）。
- 扫描器用的净 R:R 近似与成交路径略有差别：`majors_desk_bridge.py` 第 177–178 行 `stressed_dist = (entry-stop) + entry*0.00195`，`tp_fees_slip = entry*0.00145 + tp1*0.00045`。这只用于候选评分，不用于实际扣费。引擎成交扣费对齐 `paper_desk`，不定对齐这条扫描近似。

## 4. 资金费率

`ref/paper_desk.py` 约 1562–1639 行（`update`/`mark` 路径）：

- 仅永续、按**整小时**幂等计提。
- 费率来自调度器快照里的 `funding_hourly_pct`（`hyperliquid.py` 把 API 小时小数 `funding` 乘了 100）。计提时再 `/100` 还原为小数。
- `funding_delta = (-1 if long else +1) * notional_now * rate * elapsed_hours`。正费率：多头付、空头收。
- 名义用**当前标记价** `cur_px * remaining_size`，不是官方文档中的 oracle（历史回测也没有逐小时 oracle）。首次无状态时 `elapsed_hours` 封顶 24。
- 计入 `realized_pnl` 与现金。
- 调度器 `majors_eve_scan_sec=900`（`thresholds.json` daemon），资金费率随 mark 循环从 `metaAndAssetCtxs` 刷新，不是回测用的 `fundingHistory`。回测改用官方 `fundingHistory` 小时序列，规则与纸盘「整小时、多付正费率」一致，价格代理见 uncertainties。

## 5. 止损 / 止盈优先级

`ref/paper_desk.py` 约 1794–1878 行，对每个持仓：

1. **最先检查保护止损**（源码注释原文）。多头 `cur_px <= stop`，空头 `cur_px >= stop`，全平。
2. 然后才检查止盈：`multi_tp` 时先 TP2 全平，否则未完成的 TP1 减半并推保本；`single_tp` 用 `take_profit_price` 全平。
3. 再往后才是链上规则#3 等（主流永续不走这些）。

纸盘是实时标记价循环，不是 K 线回放。同一根 15m 同时触碰 SL 与 TP 的处理，是回测引擎按上述「先止损」顺序做的零作弊约束，并在单元测试中钉死。

`move_be` 把止损设为入场价；若止损已在保本一侧，`risk_budget_usd` 置 0（约 741–757 行）。只允许收紧、不允许放宽。

缺口跌破止损：纸盘用当时 mark 作为 `exit_price` 再加 2.5bps。回测在开盘已穿越止损时用开盘价再滑点，否则用止损价再滑点。

## 6. 信号确认与成交时点

- 扫描：`scheduler` + `majors_desk_bridge.scan_majors_*` 拉 **已返回的** 4H（60 根）与 1H（48 根）K 线算 BBW、低点抬高、放量突破等。本引擎**不内置**这些策略触发，只执行外来 `Signal`。
- 自动开仓：动作先入队 `queued`，在报价落入 `[entry_min, entry_max]` 后成交（`automatic_paper` 约 1982–2050 行）。默认前夜自动入队带宽是建议入场价的 ±0.6%（约 2411–2412 行）。
- 漂移：永续非 tag 模式向上/向下追价超过 60bps 拒单；已破计划止损则取消（约 422–454 行）。
- 回测零未来函数约定（任务强制，纸盘本身是实时 mark，没有「下一根开盘」这条）：
  - 大级别指标只能用 `time_close_ms <= 当前确认收盘` 的 K 线（`last_closed_bar`）。
  - 信号在 bar t 收盘确认后，最早在 t+1 开盘或之后的入场带窗口成交。
  - 入场：若 t+1 开盘已在带内，按开盘价+2.5bps；否则若该根高低点触及入场带，按先碰到的边界成交。

## 7. 仓位与订单结构（雷达开仓）

`models.PaperBotOpen`：`symbol, side, entry_min, entry_max, stop_price, tp1_price, tp2_price?, leverage(1–10), entry_style, risk_usd?, reason, expires_at, action_id`。

多头必须 `stop < entry_min <= entry_max < tp1`（`tp2` 若有则大于 tp1）；空头相反。

自动纸盘把 `entry_price=entry_min` 交给风控定仓，真正成交价是带内滑点后的 fill。

排队处理顺序：先 `manage` 再其他，再按 `created_at_utc`（`automatic_paper._pending`）。回测每个 15m 也是先处理已有仓的 SL/TP，再处理等待入场的信号。

## 8. 周期对齐

- 主流扫描默认 900 秒（15 分钟），见 `config/thresholds.json` `daemon.majors_eve_scan_sec` 与 `scheduler.py` 文件头注释。
- 指标用 4H / 1H K 线（`fetch_candles_and_levels`）。
- BTC 24h Recovery 等（`DUAL-PAPER.md`）要求使用**已收盘**小时线；4h 备选要求完整闭合的 4h。
- 资金费按 UTC 整点。
- 回测主时间轴是 12 币对齐的 15m 开盘时间。

## 9. 本引擎刻意不实现的部分

电报跟单、链上 Meme、Elysium/Robinhood 报价模拟、规则#3 翻倍出本、日停损的日历实现、统一环境系数 `regime_multiplier`、宏观 risk-on 解锁等，均属其他腿或策略层，不写入执行内核。策略层若要启用，应通过 `Signal` 字段传入已经过那些门的计划。
