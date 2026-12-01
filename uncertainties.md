# 对齐不确定项、拉数限制与未猜测事项

只记录源码或 API 中不明确、相互冲突、或本次无法完整取得的事实。没有在这里补猜规则。

## U1. 「同向锁 200U」在当前纸盘源码中不存在

任务要求引擎「真实模拟 200U 同向锁」。在 Mac mini 当前 `spider-auto-paper` 中：

- `config/risk_limits.json`：`max_same_side_risk_usd_hard_cap = 0.0`
- `risk_engine.py`：仅当该配置 `> 0` 才启用同向美元硬顶
- `tests/test_v10_p0_p1_p2_fixes.py` 注释：默认硬顶已解除；测试里若显式写成 300.0 才会触发

全库检索「同向锁 / 200U 同向 / same_side ... 200」没有把 200 写成该硬顶的代码或配置。相近但不同的规则是：

- 组合总风险 300U（自动纸盘生效）
- 相关主流同向仓位数量上限 2
- 单笔/单逻辑 100U

引擎参数 `EngineConfig.max_same_side_risk_usd` **默认 200**（按任务要求可测），并在结果 `notes` 里声明这与现网配置不一致。设为 `0` 可与当前纸盘配置对齐（单元测试覆盖两种）。不要把 200U 写成「纸盘正在执行的规则」。

## U2. tag 模式会放宽组合上限

`automatic_paper._limits`：`paper_tag_not_block` 为真时 `port_cap=600`，且部分拒绝改警告。现网 `risk_limits.json` 里 `paper_tag_not_block=true`，但组合美元帽仍被 `min(600, 620)=600` 与文档/摘要中的 300 并存。`_limits` 在 tag 模式下走 600，非 tag 走 300。引擎默认按文档与 `_limits` 非 tag 路径的 **300U**。若要对齐 tag 模式，需把 `max_portfolio_open_risk_usd` 改为 600。这是配置分叉，不是数据错误。

## U3. 资金费标记价代理

纸盘用当时 mark `cur_px` 计提；Hyperliquid 实际结算用 oracle。回测没有历史 oracle，使用该 UTC 整点 15m **开盘价**（连续合约上约等于上一根已收盘 15m 的收盘）。这是代理，不是观测到的结算现金流。缺小时费率时**不补 0**，记 `funding_gap`。

## U4. 同一根 15m 的路径未知

纸盘看的是实时 mark 序列。回测只有 OHLC：同时触及 SL 与 TP 时 100% 先止损（已测试）。同根 K 线先入场再出场时，若入场是盘中触带，仍用**整根**高低判断 SL/TP，可能略偏悲观。开盘已穿越止损时用开盘价。

## U5. 扫描净 R:R 常数与风控公式不完全相同

`majors_desk_bridge` 用 `entry*0.00195` / `entry*0.00145 + tp*0.00045`。`risk_engine` 用 10bps 止损压力滑点 + taker 费率。引擎定仓与净 R:R 门对齐 `risk_engine`，因为那是实际开仓闸门。

## U6. 币安 openInterestHist / takerlongshortRatio 官方窗口约 30 天

任务要求 180 天。实测：

- 不带 `startTime`、`limit=500`：15m 约 5.2 天，1h 约 20.8 天，4h 约 30.8 天且只有 186 根
- `startTime` 为 30 天前（1 日窗口）返回数据；31 天前及更早返回 HTTP 400，`code=-1130`，`parameter 'startTime' is invalid.`

因此这两类序列只能落到官方允许的约 30 天，**不能**从该公开接口补出 180 天。未改用非指定数据源填补。CVD 由 `cumsum(buyVol-sellVol)` 从本段第一根记 0，不是交易所全历史 CVD。

K 线 `/fapi/v1/klines` 不受此 30 天限制，按 180 天拉取。

## U7. Hyperliquid 15m 最长约 52 天（5000 根上限）

官方 `candleSnapshot` 每个市场每个周期只保留最近 5000 根。15m × 5000 ≈ 52.08 天。未完成的当前 K 线已丢弃，实得约 4999 根。无法从该接口取得更早的原生 15m。1h/4h 的 180 天低于 5000 根上限，可完整取得。

## U8. 纸盘没有「t+1 开盘成交」的回放引擎

纸盘是守护进程 + 实时报价带内成交。t 收盘确认、t+1 开盘起可成交，是本回测为消除未来函数设定的执行约定，并与「大级别只用已收盘 K 线」一起强制。这与实盘「队列等到报价进带」精神一致，但时间粒度不同。

## U9. 调度器扫描用的 K 线是否严格丢弃未收盘棒

`fetch_candles_and_levels` 的实现需在 `ref/hyperliquid.py` 中阅读。扫描每 900s 运行，4H 未收盘棒是否被纳入指标，源码若未明确丢弃，则实盘扫描可能短暂看到正在形成的 4H。回测策略若使用本引擎的 `last_closed_bar`，会比这种实盘扫描更严。未在未完全跟读的分支上断言。

## U10. `scripts/spider_paper_bot.py` 不含交易规则

该脚本只是向纸盘 API 提交/读取动作的客户端，规则不在此文件中。

## U11. 外部 `majors-paper-desk` 仓库未挂载

`config.py` `get_majors_desk_repo()` 默认 `ROOT_DIR.parent / "majors-paper-desk" / "majors-paper-desk"`。Mac mini 上 `/Users/niana/LocalProjects/majors-paper-desk` 不存在。主流扫描已由 Spider 内置 `majors_desk_bridge` 接管（桥接器在未配置 `MAJORS_DESK_RUNTIME_ROOT` 时的说明）。未从外部 desk 再提取另一套规则。

## U12. 资金费时间戳有毫秒抖动，但没有缺小时

`fundingHistory` 的 `time` 并不精确落在 `3600000` 毫秒网格上，相邻记录相差约 3599.8ms–3600.1ms。按小时桶对齐后，12 币各 4320 条，**0 个缺失小时**。覆盖清单已用 ±5 秒容差，避免把抖动记成缺口。

## U13. 币安 15m OI 与 taker 起止各差一根

同一官方约 30 天窗口内：taker 15m 从 `2026-10-31T14:30:00Z` 起共 2880 根、无内部缺口；OI 15m 从 `2026-10-31T15:00:00Z` 起共 2879 根、无内部缺口，右端到 `14:30Z`（taker 右端为 `14:15Z`）。是网格对齐后的边界差一根，不是序列中段空洞。
