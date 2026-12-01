审阅请用 [`slim-review`](https://github.com/nianly/quant-overnight-lab/tree/slim-review) 分支（已去掉行情与图表二进制）；完整数据在 [`full-backup`](https://github.com/nianly/quant-overnight-lab/tree/full-backup)。先读 `给反重力.md` 和 `00_MORNING_REPORT.md`。

实验结论与给反重力的阅读入口见 [给反重力.md](给反重力.md) 和 [00_MORNING_REPORT.md](00_MORNING_REPORT.md)。

# quant_overnight_lab

沙盒内的双轨历史数据与零作弊组合级回测引擎。只写本目录。纸盘 / 现网仓库与 `spider_desk.sqlite3` 未被修改，也没有向 Hyperliquid 发送任何交易指令。

参考源码只读拷贝自 Mac mini 仓库 `/Users/niana/LocalProjects/spider-auto-paper`，见 `ref/`。

## 12 主流币

来自 `ref/hyperliquid.py` 的 `DEFAULT_MAJORS`：

`BTC, ETH, SOL, HYPE, BNB, XRP, DOGE, ADA, LINK, AVAX, AAVE, ZEC`

币安 USDT-M 映射（`majors_desk_bridge._fetch_binance_perp_prices`）：`{COIN}USDT`。详情见 `universe.json`。

## 目录

```
quant_overnight_lab/
  fetch_dual_track_data.py   # 可重跑拉数
  strict_backtester.py       # 执行/成本/风控/事件顺序写死的引擎
  tests/test_strict_backtester.py
  universe.json
  RULES.md                   # 与纸盘 1:1 对齐的规则摘录（含源码位置）
  uncertainties.md           # 不确定项与接口缺口，未猜测
  requirements.txt
  ref/                       # 只读参考副本
  data/
    hyperliquid/candles/{15m,1h,4h}/{COIN}.parquet
    hyperliquid/funding/{COIN}.parquet
    binance/klines/{15m,1h,4h}/{COIN}USDT.parquet
    binance/open_interest/{15m,1h,4h}/{COIN}USDT.parquet
    binance/taker_ls/{15m,1h,4h}/{COIN}USDT.parquet
    binance/cvd/{15m,1h,4h}/{COIN}USDT.parquet
    manifest.json
    COVERAGE.md              # 每个文件的起止时间（UTC 与 Asia/Shanghai）、根数、缺口
```

## 拉数

```bash
/workspace/quant_overnight_lab/.venv/bin/python /workspace/quant_overnight_lab/fetch_dual_track_data.py
# 强制重拉：加 --force
# 子集：加 --coins BTC ETH
```

- Hyperliquid `POST https://api.hyperliquid.xyz/info`：`candleSnapshot`、`fundingHistory`（只读）。
- 币安公开 `fapi` / `futures/data`：`klines`、`openInterestHist`、`takerlongshortRatio`。
- 15m HL 受官方 5000 根上限约束（约 52 天）；币安 OI / 主动买卖比官方约 30 天窗口（更早的 `startTime` 返回 -1130）。见 `data/COVERAGE.md` 与 `uncertainties.md`。

## 回测引擎调用

引擎**不内置策略**。由「规格·规则建模师」或调用方构造 `Signal`，引擎只负责成交、费用、资金费、止损止盈顺序和组合风控。

```python
from strict_backtester import (
    Signal, StrictBacktester, EngineConfig,
    load_hl_candles, load_hl_funding, last_closed_bar,
)

candles = load_hl_candles("15m")
funding = load_hl_funding()
htf_4h = load_hl_candles("4h")

# 策略侧：确认时刻只能看已收盘的大级别 K 线
closed_4h = last_closed_bar(htf_4h["BTC"], asof_close_ms=confirm_close_ms)

signals = [
    Signal(
        signal_id="eve-BTC-1",
        symbol="BTC",
        side="long",
        confirm_time_ms=confirm_close_ms,  # 某根 15m（或与 4h 重合的）收盘时刻
        entry_min=..., entry_max=...,
        stop_price=..., tp1_price=...,
        risk_usd=100,
        entry_style="eve",                # left_trial<=40, eve<=100, macro 60–100
        tp_mode="single_tp",              # 或 multi_tp（TP1 减半推保本，TP2 全平）
    )
]

# 默认：组合 300U；同向美元硬顶 200U（任务要求，与现网配置 0.0 不同，见 uncertainties.md U1）
cfg = EngineConfig()
# 若要对齐当前纸盘配置（同向硬顶关闭）：
# cfg = EngineConfig(max_same_side_risk_usd=0.0)

result = StrictBacktester(cfg).run(candles, signals, funding=funding)
print(result.summary())
```

自检数据是否已落盘：

```bash
/workspace/quant_overnight_lab/.venv/bin/python /workspace/quant_overnight_lab/strict_backtester.py --self-check
```

单元测试：

```bash
/workspace/quant_overnight_lab/.venv/bin/python -m pytest /workspace/quant_overnight_lab/tests/test_strict_backtester.py -v
```

已覆盖：同棒 SL+TP 先止损、确认棒不得成交（无未来函数）、HTF 未收盘不可见、手续费与 2.5bps 滑点公式、整点资金费且缺数据不补 0、300U 组合锁、200U 同向锁、纸盘配置 0 关闭同向锁、压力止损定仓公式、跳空止损用开盘价。

## 写死的执行规则（与纸盘对齐点）

| 项目 | 实现 | 纸盘出处 |
| --- | --- | --- |
| Taker 0.045% | 开平仓按成交名义另扣 | `paper_desk.py` fee_rate=0.00045 |
| 滑点 2.5bps | 买入加、卖出减，打在成交价上 | `paper_entry_price` / 平仓 `hl_perp_2.5bps_est` |
| 双边约 0.14% | `2*(0.00045+0.00025)=0.0014` | 由上两项导出 |
| 资金费 | UTC 整点，正费率多付空收；缺小时不补 0 | `paper_desk` 整小时幂等计提 |
| 同棒先止损 | 先 SL 后 TP；跳空用开盘价 | `paper_desk`「最先检查保护止损」 |
| 入场时点 | 确认在 t 收盘，成交从 t+1 开盘或之后入场带 | 零未来函数约定 + 纸盘排队进带 |
| 定仓 | 止损侧 10bps 压力滑点 + 双边 taker 得 stressed distance | `risk_engine.py` |
| 单笔 100U / 风格 40·100·60–100 | 开仓前截断 | `models.PaperBotOpen` + `_limits` |
| 组合 300U | 新增后 open risk 超限则拒单 | `automatic_paper._limits` port_cap=300 |
| 同向 200U | 引擎默认开启，可关 | 任务要求；现网配置为 0，见 U1 |
| 相关主流同向最多 2 笔 | `CORRELATED_MAJORS`（含 SUI，不含 ADA/AVAX/BNB/ZEC） | `risk_engine.py` |
| 同逻辑 2% 止损桶 | 合计不得超过 100U | `same_logic_stop_bucket_pct` |
| radar 净 R:R ≥ 2.0 | 可关 `enforce_radar_min_net_rr` | `radar_min_net_rr` |
| 12 币同一 15m 时间轴 | 先资金费，再已有仓出场，再入场 | 组合回放 |

完整摘录与行号见 `RULES.md`。不要把扫描器里的 BBW / 低点抬高等策略规则当成引擎的一部分——那些应由规格方生成 `Signal`。

## 零作弊保证

1. `last_closed_bar(df, asof_close_ms)` 只返回 `time_close_ms <= asof` 的 K 线。策略必须用它读 1h/4h。
2. `confirm_time_ms` 落在 bar t 的收盘；`run()` 把该信号最早放到 t+1 的开盘去匹配入场带。确认棒即使走出入场带也不会成交。
3. 同一根 15m 高低点同时覆盖止损和止盈时，只走止损。
4. 费用、滑点、资金费从官方或纸盘常数计算，不把缺失资金费率当成 0。
5. 12 个币共享时间轴与 300U /（可选）200U 风险池，不会在单币回测里躲开组合锁。
6. 不填补 K 线或资金费缺口，不发明未在源码出现的策略入场规则。
