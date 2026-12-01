# Dual-track data coverage

- Generated at (UTC): `2026-11-30T14:44:16Z`
- Generated at (Asia/Shanghai, UTC+8): `2026-11-30T22:44:16+08:00`
- Hyperliquid coins: `BTC, ETH, SOL, HYPE, BNB, XRP, DOGE, ADA, LINK, AVAX, AAVE, ZEC`
- Binance USDT-M map: BTC→BTCUSDT, ETH→ETHUSDT, SOL→SOLUSDT, HYPE→HYPEUSDT, BNB→BNBUSDT, XRP→XRPUSDT, DOGE→DOGEUSDT, ADA→ADAUSDT, LINK→LINKUSDT, AVAX→AVAXUSDT, AAVE→AAVEUSDT, ZEC→ZECUSDT

## Requested vs available

| Track | Requested | Notes |
| --- | --- | --- |
| HL candleSnapshot 15m | longest native 15m (~50d / 5000-bar cap) | API keeps only the most recent 5000 bars per market/interval |
| HL candleSnapshot 1h / 4h | 180 days | under the 5000-bar cap |
| HL fundingHistory | 180 days (hourly) | paginated, 500 rows/call |
| Binance klines 15m / 1h / 4h | 180 days | `/fapi/v1/klines`, paginated 1500/call |
| Binance openInterestHist | 180 days | official endpoint rejects `startTime` older than ~30 days (`code=-1130`) |
| Binance takerlongshortRatio + CVD | 180 days | same ~30-day official window; CVD = cumsum(buyVol-sellVol), resets at first available bar |

## File inventory

| File | Source | Symbol | Interval | Start (UTC) | End (UTC) | Start (Asia/Shanghai) | End (Asia/Shanghai) | Rows | Missing bars | Gaps | Span days |
| --- | --- | --- | --- | --- | --- | --- | --- | ---: | ---: | ---: | ---: |
| `data/hyperliquid/candles/15m/BTC.parquet` | hyperliquid.info.candleSnapshot | BTC | 15m | 2026-10-09T12:45:00Z | 2026-11-30T14:15:00Z | 2026-10-09T20:45:00+08:00 | 2026-11-30T22:15:00+08:00 | 4999 | 0 | 0 | 52.0625 |
| `data/hyperliquid/candles/1h/BTC.parquet` | hyperliquid.info.candleSnapshot | BTC | 1h | 2026-06-03T14:00:00Z | 2026-11-30T13:00:00Z | 2026-06-03T22:00:00+08:00 | 2026-11-30T21:00:00+08:00 | 4320 | 0 | 0 | 179.9583 |
| `data/hyperliquid/candles/4h/BTC.parquet` | hyperliquid.info.candleSnapshot | BTC | 4h | 2026-06-03T12:00:00Z | 2026-11-30T08:00:00Z | 2026-06-03T20:00:00+08:00 | 2026-11-30T16:00:00+08:00 | 1080 | 0 | 0 | 179.8333 |
| `data/hyperliquid/funding/BTC.parquet` | hyperliquid.info.fundingHistory | BTC | 1h | 2026-06-03T15:00:00Z | 2026-11-30T14:00:00Z | 2026-06-03T23:00:00+08:00 | 2026-11-30T22:00:00+08:00 | 4320 | 0 | 0 | 179.9583 |
| `data/hyperliquid/candles/15m/ETH.parquet` | hyperliquid.info.candleSnapshot | ETH | 15m | 2026-10-09T12:45:00Z | 2026-11-30T14:15:00Z | 2026-10-09T20:45:00+08:00 | 2026-11-30T22:15:00+08:00 | 4999 | 0 | 0 | 52.0625 |
| `data/hyperliquid/candles/1h/ETH.parquet` | hyperliquid.info.candleSnapshot | ETH | 1h | 2026-06-03T14:00:00Z | 2026-11-30T13:00:00Z | 2026-06-03T22:00:00+08:00 | 2026-11-30T21:00:00+08:00 | 4320 | 0 | 0 | 179.9583 |
| `data/hyperliquid/candles/4h/ETH.parquet` | hyperliquid.info.candleSnapshot | ETH | 4h | 2026-06-03T12:00:00Z | 2026-11-30T08:00:00Z | 2026-06-03T20:00:00+08:00 | 2026-11-30T16:00:00+08:00 | 1080 | 0 | 0 | 179.8333 |
| `data/hyperliquid/funding/ETH.parquet` | hyperliquid.info.fundingHistory | ETH | 1h | 2026-06-03T15:00:00Z | 2026-11-30T14:00:00Z | 2026-06-03T23:00:00+08:00 | 2026-11-30T22:00:00+08:00 | 4320 | 0 | 0 | 179.9583 |
| `data/hyperliquid/candles/15m/SOL.parquet` | hyperliquid.info.candleSnapshot | SOL | 15m | 2026-10-09T12:45:00Z | 2026-11-30T14:15:00Z | 2026-10-09T20:45:00+08:00 | 2026-11-30T22:15:00+08:00 | 4999 | 0 | 0 | 52.0625 |
| `data/hyperliquid/candles/1h/SOL.parquet` | hyperliquid.info.candleSnapshot | SOL | 1h | 2026-06-03T14:00:00Z | 2026-11-30T13:00:00Z | 2026-06-03T22:00:00+08:00 | 2026-11-30T21:00:00+08:00 | 4320 | 0 | 0 | 179.9583 |
| `data/hyperliquid/candles/4h/SOL.parquet` | hyperliquid.info.candleSnapshot | SOL | 4h | 2026-06-03T12:00:00Z | 2026-11-30T08:00:00Z | 2026-06-03T20:00:00+08:00 | 2026-11-30T16:00:00+08:00 | 1080 | 0 | 0 | 179.8333 |
| `data/hyperliquid/funding/SOL.parquet` | hyperliquid.info.fundingHistory | SOL | 1h | 2026-06-03T15:00:00Z | 2026-11-30T14:00:00Z | 2026-06-03T23:00:00+08:00 | 2026-11-30T22:00:00+08:00 | 4320 | 0 | 0 | 179.9583 |
| `data/hyperliquid/candles/15m/HYPE.parquet` | hyperliquid.info.candleSnapshot | HYPE | 15m | 2026-10-09T12:45:00Z | 2026-11-30T14:15:00Z | 2026-10-09T20:45:00+08:00 | 2026-11-30T22:15:00+08:00 | 4999 | 0 | 0 | 52.0625 |
| `data/hyperliquid/candles/1h/HYPE.parquet` | hyperliquid.info.candleSnapshot | HYPE | 1h | 2026-06-03T14:00:00Z | 2026-11-30T13:00:00Z | 2026-06-03T22:00:00+08:00 | 2026-11-30T21:00:00+08:00 | 4320 | 0 | 0 | 179.9583 |
| `data/hyperliquid/candles/4h/HYPE.parquet` | hyperliquid.info.candleSnapshot | HYPE | 4h | 2026-06-03T12:00:00Z | 2026-11-30T08:00:00Z | 2026-06-03T20:00:00+08:00 | 2026-11-30T16:00:00+08:00 | 1080 | 0 | 0 | 179.8333 |
| `data/hyperliquid/funding/HYPE.parquet` | hyperliquid.info.fundingHistory | HYPE | 1h | 2026-06-03T15:00:00Z | 2026-11-30T14:00:00Z | 2026-06-03T23:00:00+08:00 | 2026-11-30T22:00:00+08:00 | 4320 | 0 | 0 | 179.9583 |
| `data/hyperliquid/candles/15m/BNB.parquet` | hyperliquid.info.candleSnapshot | BNB | 15m | 2026-10-09T12:45:00Z | 2026-11-30T14:15:00Z | 2026-10-09T20:45:00+08:00 | 2026-11-30T22:15:00+08:00 | 4999 | 0 | 0 | 52.0625 |
| `data/hyperliquid/candles/1h/BNB.parquet` | hyperliquid.info.candleSnapshot | BNB | 1h | 2026-06-03T14:00:00Z | 2026-11-30T13:00:00Z | 2026-06-03T22:00:00+08:00 | 2026-11-30T21:00:00+08:00 | 4320 | 0 | 0 | 179.9583 |
| `data/hyperliquid/candles/4h/BNB.parquet` | hyperliquid.info.candleSnapshot | BNB | 4h | 2026-06-03T12:00:00Z | 2026-11-30T08:00:00Z | 2026-06-03T20:00:00+08:00 | 2026-11-30T16:00:00+08:00 | 1080 | 0 | 0 | 179.8333 |
| `data/hyperliquid/funding/BNB.parquet` | hyperliquid.info.fundingHistory | BNB | 1h | 2026-06-03T15:00:00Z | 2026-11-30T14:00:00Z | 2026-06-03T23:00:00+08:00 | 2026-11-30T22:00:00+08:00 | 4320 | 0 | 0 | 179.9583 |
| `data/hyperliquid/candles/15m/XRP.parquet` | hyperliquid.info.candleSnapshot | XRP | 15m | 2026-10-09T12:45:00Z | 2026-11-30T14:15:00Z | 2026-10-09T20:45:00+08:00 | 2026-11-30T22:15:00+08:00 | 4999 | 0 | 0 | 52.0625 |
| `data/hyperliquid/candles/1h/XRP.parquet` | hyperliquid.info.candleSnapshot | XRP | 1h | 2026-06-03T14:00:00Z | 2026-11-30T13:00:00Z | 2026-06-03T22:00:00+08:00 | 2026-11-30T21:00:00+08:00 | 4320 | 0 | 0 | 179.9583 |
| `data/hyperliquid/candles/4h/XRP.parquet` | hyperliquid.info.candleSnapshot | XRP | 4h | 2026-06-03T12:00:00Z | 2026-11-30T08:00:00Z | 2026-06-03T20:00:00+08:00 | 2026-11-30T16:00:00+08:00 | 1080 | 0 | 0 | 179.8333 |
| `data/hyperliquid/funding/XRP.parquet` | hyperliquid.info.fundingHistory | XRP | 1h | 2026-06-03T15:00:00Z | 2026-11-30T14:00:00Z | 2026-06-03T23:00:00+08:00 | 2026-11-30T22:00:00+08:00 | 4320 | 0 | 0 | 179.9583 |
| `data/hyperliquid/candles/15m/DOGE.parquet` | hyperliquid.info.candleSnapshot | DOGE | 15m | 2026-10-09T12:45:00Z | 2026-11-30T14:15:00Z | 2026-10-09T20:45:00+08:00 | 2026-11-30T22:15:00+08:00 | 4999 | 0 | 0 | 52.0625 |
| `data/hyperliquid/candles/1h/DOGE.parquet` | hyperliquid.info.candleSnapshot | DOGE | 1h | 2026-06-03T14:00:00Z | 2026-11-30T13:00:00Z | 2026-06-03T22:00:00+08:00 | 2026-11-30T21:00:00+08:00 | 4320 | 0 | 0 | 179.9583 |
| `data/hyperliquid/candles/4h/DOGE.parquet` | hyperliquid.info.candleSnapshot | DOGE | 4h | 2026-06-03T12:00:00Z | 2026-11-30T08:00:00Z | 2026-06-03T20:00:00+08:00 | 2026-11-30T16:00:00+08:00 | 1080 | 0 | 0 | 179.8333 |
| `data/hyperliquid/funding/DOGE.parquet` | hyperliquid.info.fundingHistory | DOGE | 1h | 2026-06-03T15:00:00Z | 2026-11-30T14:00:00Z | 2026-06-03T23:00:00+08:00 | 2026-11-30T22:00:00+08:00 | 4320 | 0 | 0 | 179.9583 |
| `data/hyperliquid/candles/15m/ADA.parquet` | hyperliquid.info.candleSnapshot | ADA | 15m | 2026-10-09T12:45:00Z | 2026-11-30T14:15:00Z | 2026-10-09T20:45:00+08:00 | 2026-11-30T22:15:00+08:00 | 4999 | 0 | 0 | 52.0625 |
| `data/hyperliquid/candles/1h/ADA.parquet` | hyperliquid.info.candleSnapshot | ADA | 1h | 2026-06-03T14:00:00Z | 2026-11-30T13:00:00Z | 2026-06-03T22:00:00+08:00 | 2026-11-30T21:00:00+08:00 | 4320 | 0 | 0 | 179.9583 |
| `data/hyperliquid/candles/4h/ADA.parquet` | hyperliquid.info.candleSnapshot | ADA | 4h | 2026-06-03T12:00:00Z | 2026-11-30T08:00:00Z | 2026-06-03T20:00:00+08:00 | 2026-11-30T16:00:00+08:00 | 1080 | 0 | 0 | 179.8333 |
| `data/hyperliquid/funding/ADA.parquet` | hyperliquid.info.fundingHistory | ADA | 1h | 2026-06-03T15:00:00Z | 2026-11-30T14:00:00Z | 2026-06-03T23:00:00+08:00 | 2026-11-30T22:00:00+08:00 | 4320 | 0 | 0 | 179.9583 |
| `data/hyperliquid/candles/15m/LINK.parquet` | hyperliquid.info.candleSnapshot | LINK | 15m | 2026-10-09T12:45:00Z | 2026-11-30T14:15:00Z | 2026-10-09T20:45:00+08:00 | 2026-11-30T22:15:00+08:00 | 4999 | 0 | 0 | 52.0625 |
| `data/hyperliquid/candles/1h/LINK.parquet` | hyperliquid.info.candleSnapshot | LINK | 1h | 2026-06-03T14:00:00Z | 2026-11-30T13:00:00Z | 2026-06-03T22:00:00+08:00 | 2026-11-30T21:00:00+08:00 | 4320 | 0 | 0 | 179.9583 |
| `data/hyperliquid/candles/4h/LINK.parquet` | hyperliquid.info.candleSnapshot | LINK | 4h | 2026-06-03T12:00:00Z | 2026-11-30T08:00:00Z | 2026-06-03T20:00:00+08:00 | 2026-11-30T16:00:00+08:00 | 1080 | 0 | 0 | 179.8333 |
| `data/hyperliquid/funding/LINK.parquet` | hyperliquid.info.fundingHistory | LINK | 1h | 2026-06-03T15:00:00Z | 2026-11-30T14:00:00Z | 2026-06-03T23:00:00+08:00 | 2026-11-30T22:00:00+08:00 | 4320 | 0 | 0 | 179.9583 |
| `data/hyperliquid/candles/15m/AVAX.parquet` | hyperliquid.info.candleSnapshot | AVAX | 15m | 2026-10-09T12:45:00Z | 2026-11-30T14:15:00Z | 2026-10-09T20:45:00+08:00 | 2026-11-30T22:15:00+08:00 | 4999 | 0 | 0 | 52.0625 |
| `data/hyperliquid/candles/1h/AVAX.parquet` | hyperliquid.info.candleSnapshot | AVAX | 1h | 2026-06-03T14:00:00Z | 2026-11-30T13:00:00Z | 2026-06-03T22:00:00+08:00 | 2026-11-30T21:00:00+08:00 | 4320 | 0 | 0 | 179.9583 |
| `data/hyperliquid/candles/4h/AVAX.parquet` | hyperliquid.info.candleSnapshot | AVAX | 4h | 2026-06-03T12:00:00Z | 2026-11-30T08:00:00Z | 2026-06-03T20:00:00+08:00 | 2026-11-30T16:00:00+08:00 | 1080 | 0 | 0 | 179.8333 |
| `data/hyperliquid/funding/AVAX.parquet` | hyperliquid.info.fundingHistory | AVAX | 1h | 2026-06-03T15:00:00Z | 2026-11-30T14:00:00Z | 2026-06-03T23:00:00+08:00 | 2026-11-30T22:00:00+08:00 | 4320 | 0 | 0 | 179.9583 |
| `data/hyperliquid/candles/15m/AAVE.parquet` | hyperliquid.info.candleSnapshot | AAVE | 15m | 2026-10-09T12:45:00Z | 2026-11-30T14:15:00Z | 2026-10-09T20:45:00+08:00 | 2026-11-30T22:15:00+08:00 | 4999 | 0 | 0 | 52.0625 |
| `data/hyperliquid/candles/1h/AAVE.parquet` | hyperliquid.info.candleSnapshot | AAVE | 1h | 2026-06-03T14:00:00Z | 2026-11-30T13:00:00Z | 2026-06-03T22:00:00+08:00 | 2026-11-30T21:00:00+08:00 | 4320 | 0 | 0 | 179.9583 |
| `data/hyperliquid/candles/4h/AAVE.parquet` | hyperliquid.info.candleSnapshot | AAVE | 4h | 2026-06-03T12:00:00Z | 2026-11-30T08:00:00Z | 2026-06-03T20:00:00+08:00 | 2026-11-30T16:00:00+08:00 | 1080 | 0 | 0 | 179.8333 |
| `data/hyperliquid/funding/AAVE.parquet` | hyperliquid.info.fundingHistory | AAVE | 1h | 2026-06-03T15:00:00Z | 2026-11-30T14:00:00Z | 2026-06-03T23:00:00+08:00 | 2026-11-30T22:00:00+08:00 | 4320 | 0 | 0 | 179.9583 |
| `data/hyperliquid/candles/15m/ZEC.parquet` | hyperliquid.info.candleSnapshot | ZEC | 15m | 2026-10-09T12:45:00Z | 2026-11-30T14:15:00Z | 2026-10-09T20:45:00+08:00 | 2026-11-30T22:15:00+08:00 | 4999 | 0 | 0 | 52.0625 |
| `data/hyperliquid/candles/1h/ZEC.parquet` | hyperliquid.info.candleSnapshot | ZEC | 1h | 2026-06-03T14:00:00Z | 2026-11-30T13:00:00Z | 2026-06-03T22:00:00+08:00 | 2026-11-30T21:00:00+08:00 | 4320 | 0 | 0 | 179.9583 |
| `data/hyperliquid/candles/4h/ZEC.parquet` | hyperliquid.info.candleSnapshot | ZEC | 4h | 2026-06-03T12:00:00Z | 2026-11-30T08:00:00Z | 2026-06-03T20:00:00+08:00 | 2026-11-30T16:00:00+08:00 | 1080 | 0 | 0 | 179.8333 |
| `data/hyperliquid/funding/ZEC.parquet` | hyperliquid.info.fundingHistory | ZEC | 1h | 2026-06-03T15:00:00Z | 2026-11-30T14:00:00Z | 2026-06-03T23:00:00+08:00 | 2026-11-30T22:00:00+08:00 | 4320 | 0 | 0 | 179.9583 |
| `data/binance/klines/15m/BTCUSDT.parquet` | binance.fapi.v1.klines | BTCUSDT | 15m | 2026-06-03T14:45:00Z | 2026-11-30T14:15:00Z | 2026-06-03T22:45:00+08:00 | 2026-11-30T22:15:00+08:00 | 17279 | 0 | 0 | 179.9792 |
| `data/binance/open_interest/15m/BTCUSDT.parquet` | binance.futures.data.openInterestHist | BTCUSDT | 15m | 2026-10-31T15:00:00Z | 2026-11-30T14:30:00Z | 2026-10-31T23:00:00+08:00 | 2026-11-30T22:30:00+08:00 | 2879 | 0 | 0 | 29.9792 |
| `data/binance/taker_ls/15m/BTCUSDT.parquet` | binance.futures.data.takerlongshortRatio | BTCUSDT | 15m | 2026-10-31T14:30:00Z | 2026-11-30T14:15:00Z | 2026-10-31T22:30:00+08:00 | 2026-11-30T22:15:00+08:00 | 2880 | 0 | 0 | 29.9896 |
| `data/binance/cvd/15m/BTCUSDT.parquet` | derived.from.takerlongshortRatio.cumsum(buyVol-sellVol) | BTCUSDT | 15m | 2026-10-31T14:30:00Z | 2026-11-30T14:15:00Z | 2026-10-31T22:30:00+08:00 | 2026-11-30T22:15:00+08:00 | 2880 | 0 | 0 | 29.9896 |
| `data/binance/klines/1h/BTCUSDT.parquet` | binance.fapi.v1.klines | BTCUSDT | 1h | 2026-06-03T15:00:00Z | 2026-11-30T13:00:00Z | 2026-06-03T23:00:00+08:00 | 2026-11-30T21:00:00+08:00 | 4319 | 0 | 0 | 179.9167 |
| `data/binance/open_interest/1h/BTCUSDT.parquet` | binance.futures.data.openInterestHist | BTCUSDT | 1h | 2026-10-31T15:00:00Z | 2026-11-30T14:00:00Z | 2026-10-31T23:00:00+08:00 | 2026-11-30T22:00:00+08:00 | 720 | 0 | 0 | 29.9583 |
| `data/binance/taker_ls/1h/BTCUSDT.parquet` | binance.futures.data.takerlongshortRatio | BTCUSDT | 1h | 2026-10-31T14:00:00Z | 2026-11-30T13:00:00Z | 2026-10-31T22:00:00+08:00 | 2026-11-30T21:00:00+08:00 | 720 | 0 | 0 | 29.9583 |
| `data/binance/cvd/1h/BTCUSDT.parquet` | derived.from.takerlongshortRatio.cumsum(buyVol-sellVol) | BTCUSDT | 1h | 2026-10-31T14:00:00Z | 2026-11-30T13:00:00Z | 2026-10-31T22:00:00+08:00 | 2026-11-30T21:00:00+08:00 | 720 | 0 | 0 | 29.9583 |
| `data/binance/klines/4h/BTCUSDT.parquet` | binance.fapi.v1.klines | BTCUSDT | 4h | 2026-06-03T16:00:00Z | 2026-11-30T08:00:00Z | 2026-06-04T00:00:00+08:00 | 2026-11-30T16:00:00+08:00 | 1079 | 0 | 0 | 179.6667 |
| `data/binance/open_interest/4h/BTCUSDT.parquet` | binance.futures.data.openInterestHist | BTCUSDT | 4h | 2026-10-31T16:00:00Z | 2026-11-30T12:00:00Z | 2026-11-01T00:00:00+08:00 | 2026-11-30T20:00:00+08:00 | 180 | 0 | 0 | 29.8333 |
| `data/binance/taker_ls/4h/BTCUSDT.parquet` | binance.futures.data.takerlongshortRatio | BTCUSDT | 4h | 2026-10-31T12:00:00Z | 2026-11-30T08:00:00Z | 2026-10-31T20:00:00+08:00 | 2026-11-30T16:00:00+08:00 | 180 | 0 | 0 | 29.8333 |
| `data/binance/cvd/4h/BTCUSDT.parquet` | derived.from.takerlongshortRatio.cumsum(buyVol-sellVol) | BTCUSDT | 4h | 2026-10-31T12:00:00Z | 2026-11-30T08:00:00Z | 2026-10-31T20:00:00+08:00 | 2026-11-30T16:00:00+08:00 | 180 | 0 | 0 | 29.8333 |
| `data/binance/klines/15m/ETHUSDT.parquet` | binance.fapi.v1.klines | ETHUSDT | 15m | 2026-06-03T14:45:00Z | 2026-11-30T14:15:00Z | 2026-06-03T22:45:00+08:00 | 2026-11-30T22:15:00+08:00 | 17279 | 0 | 0 | 179.9792 |
| `data/binance/open_interest/15m/ETHUSDT.parquet` | binance.futures.data.openInterestHist | ETHUSDT | 15m | 2026-10-31T15:00:00Z | 2026-11-30T14:30:00Z | 2026-10-31T23:00:00+08:00 | 2026-11-30T22:30:00+08:00 | 2879 | 0 | 0 | 29.9792 |
| `data/binance/taker_ls/15m/ETHUSDT.parquet` | binance.futures.data.takerlongshortRatio | ETHUSDT | 15m | 2026-10-31T14:30:00Z | 2026-11-30T14:15:00Z | 2026-10-31T22:30:00+08:00 | 2026-11-30T22:15:00+08:00 | 2880 | 0 | 0 | 29.9896 |
| `data/binance/cvd/15m/ETHUSDT.parquet` | derived.from.takerlongshortRatio.cumsum(buyVol-sellVol) | ETHUSDT | 15m | 2026-10-31T14:30:00Z | 2026-11-30T14:15:00Z | 2026-10-31T22:30:00+08:00 | 2026-11-30T22:15:00+08:00 | 2880 | 0 | 0 | 29.9896 |
| `data/binance/klines/1h/ETHUSDT.parquet` | binance.fapi.v1.klines | ETHUSDT | 1h | 2026-06-03T15:00:00Z | 2026-11-30T13:00:00Z | 2026-06-03T23:00:00+08:00 | 2026-11-30T21:00:00+08:00 | 4319 | 0 | 0 | 179.9167 |
| `data/binance/open_interest/1h/ETHUSDT.parquet` | binance.futures.data.openInterestHist | ETHUSDT | 1h | 2026-10-31T15:00:00Z | 2026-11-30T14:00:00Z | 2026-10-31T23:00:00+08:00 | 2026-11-30T22:00:00+08:00 | 720 | 0 | 0 | 29.9583 |
| `data/binance/taker_ls/1h/ETHUSDT.parquet` | binance.futures.data.takerlongshortRatio | ETHUSDT | 1h | 2026-10-31T14:00:00Z | 2026-11-30T13:00:00Z | 2026-10-31T22:00:00+08:00 | 2026-11-30T21:00:00+08:00 | 720 | 0 | 0 | 29.9583 |
| `data/binance/cvd/1h/ETHUSDT.parquet` | derived.from.takerlongshortRatio.cumsum(buyVol-sellVol) | ETHUSDT | 1h | 2026-10-31T14:00:00Z | 2026-11-30T13:00:00Z | 2026-10-31T22:00:00+08:00 | 2026-11-30T21:00:00+08:00 | 720 | 0 | 0 | 29.9583 |
| `data/binance/klines/4h/ETHUSDT.parquet` | binance.fapi.v1.klines | ETHUSDT | 4h | 2026-06-03T16:00:00Z | 2026-11-30T08:00:00Z | 2026-06-04T00:00:00+08:00 | 2026-11-30T16:00:00+08:00 | 1079 | 0 | 0 | 179.6667 |
| `data/binance/open_interest/4h/ETHUSDT.parquet` | binance.futures.data.openInterestHist | ETHUSDT | 4h | 2026-10-31T16:00:00Z | 2026-11-30T12:00:00Z | 2026-11-01T00:00:00+08:00 | 2026-11-30T20:00:00+08:00 | 180 | 0 | 0 | 29.8333 |
| `data/binance/taker_ls/4h/ETHUSDT.parquet` | binance.futures.data.takerlongshortRatio | ETHUSDT | 4h | 2026-10-31T12:00:00Z | 2026-11-30T08:00:00Z | 2026-10-31T20:00:00+08:00 | 2026-11-30T16:00:00+08:00 | 180 | 0 | 0 | 29.8333 |
| `data/binance/cvd/4h/ETHUSDT.parquet` | derived.from.takerlongshortRatio.cumsum(buyVol-sellVol) | ETHUSDT | 4h | 2026-10-31T12:00:00Z | 2026-11-30T08:00:00Z | 2026-10-31T20:00:00+08:00 | 2026-11-30T16:00:00+08:00 | 180 | 0 | 0 | 29.8333 |
| `data/binance/klines/15m/SOLUSDT.parquet` | binance.fapi.v1.klines | SOLUSDT | 15m | 2026-06-03T14:45:00Z | 2026-11-30T14:15:00Z | 2026-06-03T22:45:00+08:00 | 2026-11-30T22:15:00+08:00 | 17279 | 0 | 0 | 179.9792 |
| `data/binance/open_interest/15m/SOLUSDT.parquet` | binance.futures.data.openInterestHist | SOLUSDT | 15m | 2026-10-31T15:00:00Z | 2026-11-30T14:30:00Z | 2026-10-31T23:00:00+08:00 | 2026-11-30T22:30:00+08:00 | 2879 | 0 | 0 | 29.9792 |
| `data/binance/taker_ls/15m/SOLUSDT.parquet` | binance.futures.data.takerlongshortRatio | SOLUSDT | 15m | 2026-10-31T14:30:00Z | 2026-11-30T14:15:00Z | 2026-10-31T22:30:00+08:00 | 2026-11-30T22:15:00+08:00 | 2880 | 0 | 0 | 29.9896 |
| `data/binance/cvd/15m/SOLUSDT.parquet` | derived.from.takerlongshortRatio.cumsum(buyVol-sellVol) | SOLUSDT | 15m | 2026-10-31T14:30:00Z | 2026-11-30T14:15:00Z | 2026-10-31T22:30:00+08:00 | 2026-11-30T22:15:00+08:00 | 2880 | 0 | 0 | 29.9896 |
| `data/binance/klines/1h/SOLUSDT.parquet` | binance.fapi.v1.klines | SOLUSDT | 1h | 2026-06-03T15:00:00Z | 2026-11-30T13:00:00Z | 2026-06-03T23:00:00+08:00 | 2026-11-30T21:00:00+08:00 | 4319 | 0 | 0 | 179.9167 |
| `data/binance/open_interest/1h/SOLUSDT.parquet` | binance.futures.data.openInterestHist | SOLUSDT | 1h | 2026-10-31T15:00:00Z | 2026-11-30T14:00:00Z | 2026-10-31T23:00:00+08:00 | 2026-11-30T22:00:00+08:00 | 720 | 0 | 0 | 29.9583 |
| `data/binance/taker_ls/1h/SOLUSDT.parquet` | binance.futures.data.takerlongshortRatio | SOLUSDT | 1h | 2026-10-31T14:00:00Z | 2026-11-30T13:00:00Z | 2026-10-31T22:00:00+08:00 | 2026-11-30T21:00:00+08:00 | 720 | 0 | 0 | 29.9583 |
| `data/binance/cvd/1h/SOLUSDT.parquet` | derived.from.takerlongshortRatio.cumsum(buyVol-sellVol) | SOLUSDT | 1h | 2026-10-31T14:00:00Z | 2026-11-30T13:00:00Z | 2026-10-31T22:00:00+08:00 | 2026-11-30T21:00:00+08:00 | 720 | 0 | 0 | 29.9583 |
| `data/binance/klines/4h/SOLUSDT.parquet` | binance.fapi.v1.klines | SOLUSDT | 4h | 2026-06-03T16:00:00Z | 2026-11-30T08:00:00Z | 2026-06-04T00:00:00+08:00 | 2026-11-30T16:00:00+08:00 | 1079 | 0 | 0 | 179.6667 |
| `data/binance/open_interest/4h/SOLUSDT.parquet` | binance.futures.data.openInterestHist | SOLUSDT | 4h | 2026-10-31T16:00:00Z | 2026-11-30T12:00:00Z | 2026-11-01T00:00:00+08:00 | 2026-11-30T20:00:00+08:00 | 180 | 0 | 0 | 29.8333 |
| `data/binance/taker_ls/4h/SOLUSDT.parquet` | binance.futures.data.takerlongshortRatio | SOLUSDT | 4h | 2026-10-31T12:00:00Z | 2026-11-30T08:00:00Z | 2026-10-31T20:00:00+08:00 | 2026-11-30T16:00:00+08:00 | 180 | 0 | 0 | 29.8333 |
| `data/binance/cvd/4h/SOLUSDT.parquet` | derived.from.takerlongshortRatio.cumsum(buyVol-sellVol) | SOLUSDT | 4h | 2026-10-31T12:00:00Z | 2026-11-30T08:00:00Z | 2026-10-31T20:00:00+08:00 | 2026-11-30T16:00:00+08:00 | 180 | 0 | 0 | 29.8333 |
| `data/binance/klines/15m/HYPEUSDT.parquet` | binance.fapi.v1.klines | HYPEUSDT | 15m | 2026-06-03T14:45:00Z | 2026-11-30T14:15:00Z | 2026-06-03T22:45:00+08:00 | 2026-11-30T22:15:00+08:00 | 17279 | 0 | 0 | 179.9792 |
| `data/binance/open_interest/15m/HYPEUSDT.parquet` | binance.futures.data.openInterestHist | HYPEUSDT | 15m | 2026-10-31T15:00:00Z | 2026-11-30T14:30:00Z | 2026-10-31T23:00:00+08:00 | 2026-11-30T22:30:00+08:00 | 2879 | 0 | 0 | 29.9792 |
| `data/binance/taker_ls/15m/HYPEUSDT.parquet` | binance.futures.data.takerlongshortRatio | HYPEUSDT | 15m | 2026-10-31T14:30:00Z | 2026-11-30T14:15:00Z | 2026-10-31T22:30:00+08:00 | 2026-11-30T22:15:00+08:00 | 2880 | 0 | 0 | 29.9896 |
| `data/binance/cvd/15m/HYPEUSDT.parquet` | derived.from.takerlongshortRatio.cumsum(buyVol-sellVol) | HYPEUSDT | 15m | 2026-10-31T14:30:00Z | 2026-11-30T14:15:00Z | 2026-10-31T22:30:00+08:00 | 2026-11-30T22:15:00+08:00 | 2880 | 0 | 0 | 29.9896 |
| `data/binance/klines/1h/HYPEUSDT.parquet` | binance.fapi.v1.klines | HYPEUSDT | 1h | 2026-06-03T15:00:00Z | 2026-11-30T13:00:00Z | 2026-06-03T23:00:00+08:00 | 2026-11-30T21:00:00+08:00 | 4319 | 0 | 0 | 179.9167 |
| `data/binance/open_interest/1h/HYPEUSDT.parquet` | binance.futures.data.openInterestHist | HYPEUSDT | 1h | 2026-10-31T15:00:00Z | 2026-11-30T14:00:00Z | 2026-10-31T23:00:00+08:00 | 2026-11-30T22:00:00+08:00 | 720 | 0 | 0 | 29.9583 |
| `data/binance/taker_ls/1h/HYPEUSDT.parquet` | binance.futures.data.takerlongshortRatio | HYPEUSDT | 1h | 2026-10-31T14:00:00Z | 2026-11-30T13:00:00Z | 2026-10-31T22:00:00+08:00 | 2026-11-30T21:00:00+08:00 | 720 | 0 | 0 | 29.9583 |
| `data/binance/cvd/1h/HYPEUSDT.parquet` | derived.from.takerlongshortRatio.cumsum(buyVol-sellVol) | HYPEUSDT | 1h | 2026-10-31T14:00:00Z | 2026-11-30T13:00:00Z | 2026-10-31T22:00:00+08:00 | 2026-11-30T21:00:00+08:00 | 720 | 0 | 0 | 29.9583 |
| `data/binance/klines/4h/HYPEUSDT.parquet` | binance.fapi.v1.klines | HYPEUSDT | 4h | 2026-06-03T16:00:00Z | 2026-11-30T08:00:00Z | 2026-06-04T00:00:00+08:00 | 2026-11-30T16:00:00+08:00 | 1079 | 0 | 0 | 179.6667 |
| `data/binance/open_interest/4h/HYPEUSDT.parquet` | binance.futures.data.openInterestHist | HYPEUSDT | 4h | 2026-10-31T16:00:00Z | 2026-11-30T12:00:00Z | 2026-11-01T00:00:00+08:00 | 2026-11-30T20:00:00+08:00 | 180 | 0 | 0 | 29.8333 |
| `data/binance/taker_ls/4h/HYPEUSDT.parquet` | binance.futures.data.takerlongshortRatio | HYPEUSDT | 4h | 2026-10-31T12:00:00Z | 2026-11-30T08:00:00Z | 2026-10-31T20:00:00+08:00 | 2026-11-30T16:00:00+08:00 | 180 | 0 | 0 | 29.8333 |
| `data/binance/cvd/4h/HYPEUSDT.parquet` | derived.from.takerlongshortRatio.cumsum(buyVol-sellVol) | HYPEUSDT | 4h | 2026-10-31T12:00:00Z | 2026-11-30T08:00:00Z | 2026-10-31T20:00:00+08:00 | 2026-11-30T16:00:00+08:00 | 180 | 0 | 0 | 29.8333 |
| `data/binance/klines/15m/BNBUSDT.parquet` | binance.fapi.v1.klines | BNBUSDT | 15m | 2026-06-03T14:45:00Z | 2026-11-30T14:15:00Z | 2026-06-03T22:45:00+08:00 | 2026-11-30T22:15:00+08:00 | 17279 | 0 | 0 | 179.9792 |
| `data/binance/open_interest/15m/BNBUSDT.parquet` | binance.futures.data.openInterestHist | BNBUSDT | 15m | 2026-10-31T15:00:00Z | 2026-11-30T14:30:00Z | 2026-10-31T23:00:00+08:00 | 2026-11-30T22:30:00+08:00 | 2879 | 0 | 0 | 29.9792 |
| `data/binance/taker_ls/15m/BNBUSDT.parquet` | binance.futures.data.takerlongshortRatio | BNBUSDT | 15m | 2026-10-31T14:30:00Z | 2026-11-30T14:15:00Z | 2026-10-31T22:30:00+08:00 | 2026-11-30T22:15:00+08:00 | 2880 | 0 | 0 | 29.9896 |
| `data/binance/cvd/15m/BNBUSDT.parquet` | derived.from.takerlongshortRatio.cumsum(buyVol-sellVol) | BNBUSDT | 15m | 2026-10-31T14:30:00Z | 2026-11-30T14:15:00Z | 2026-10-31T22:30:00+08:00 | 2026-11-30T22:15:00+08:00 | 2880 | 0 | 0 | 29.9896 |
| `data/binance/klines/1h/BNBUSDT.parquet` | binance.fapi.v1.klines | BNBUSDT | 1h | 2026-06-03T15:00:00Z | 2026-11-30T13:00:00Z | 2026-06-03T23:00:00+08:00 | 2026-11-30T21:00:00+08:00 | 4319 | 0 | 0 | 179.9167 |
| `data/binance/open_interest/1h/BNBUSDT.parquet` | binance.futures.data.openInterestHist | BNBUSDT | 1h | 2026-10-31T15:00:00Z | 2026-11-30T14:00:00Z | 2026-10-31T23:00:00+08:00 | 2026-11-30T22:00:00+08:00 | 720 | 0 | 0 | 29.9583 |
| `data/binance/taker_ls/1h/BNBUSDT.parquet` | binance.futures.data.takerlongshortRatio | BNBUSDT | 1h | 2026-10-31T14:00:00Z | 2026-11-30T13:00:00Z | 2026-10-31T22:00:00+08:00 | 2026-11-30T21:00:00+08:00 | 720 | 0 | 0 | 29.9583 |
| `data/binance/cvd/1h/BNBUSDT.parquet` | derived.from.takerlongshortRatio.cumsum(buyVol-sellVol) | BNBUSDT | 1h | 2026-10-31T14:00:00Z | 2026-11-30T13:00:00Z | 2026-10-31T22:00:00+08:00 | 2026-11-30T21:00:00+08:00 | 720 | 0 | 0 | 29.9583 |
| `data/binance/klines/4h/BNBUSDT.parquet` | binance.fapi.v1.klines | BNBUSDT | 4h | 2026-06-03T16:00:00Z | 2026-11-30T08:00:00Z | 2026-06-04T00:00:00+08:00 | 2026-11-30T16:00:00+08:00 | 1079 | 0 | 0 | 179.6667 |
| `data/binance/open_interest/4h/BNBUSDT.parquet` | binance.futures.data.openInterestHist | BNBUSDT | 4h | 2026-10-31T16:00:00Z | 2026-11-30T12:00:00Z | 2026-11-01T00:00:00+08:00 | 2026-11-30T20:00:00+08:00 | 180 | 0 | 0 | 29.8333 |
| `data/binance/taker_ls/4h/BNBUSDT.parquet` | binance.futures.data.takerlongshortRatio | BNBUSDT | 4h | 2026-10-31T12:00:00Z | 2026-11-30T08:00:00Z | 2026-10-31T20:00:00+08:00 | 2026-11-30T16:00:00+08:00 | 180 | 0 | 0 | 29.8333 |
| `data/binance/cvd/4h/BNBUSDT.parquet` | derived.from.takerlongshortRatio.cumsum(buyVol-sellVol) | BNBUSDT | 4h | 2026-10-31T12:00:00Z | 2026-11-30T08:00:00Z | 2026-10-31T20:00:00+08:00 | 2026-11-30T16:00:00+08:00 | 180 | 0 | 0 | 29.8333 |
| `data/binance/klines/15m/XRPUSDT.parquet` | binance.fapi.v1.klines | XRPUSDT | 15m | 2026-06-03T14:45:00Z | 2026-11-30T14:15:00Z | 2026-06-03T22:45:00+08:00 | 2026-11-30T22:15:00+08:00 | 17279 | 0 | 0 | 179.9792 |
| `data/binance/open_interest/15m/XRPUSDT.parquet` | binance.futures.data.openInterestHist | XRPUSDT | 15m | 2026-10-31T15:00:00Z | 2026-11-30T14:30:00Z | 2026-10-31T23:00:00+08:00 | 2026-11-30T22:30:00+08:00 | 2879 | 0 | 0 | 29.9792 |
| `data/binance/taker_ls/15m/XRPUSDT.parquet` | binance.futures.data.takerlongshortRatio | XRPUSDT | 15m | 2026-10-31T14:30:00Z | 2026-11-30T14:15:00Z | 2026-10-31T22:30:00+08:00 | 2026-11-30T22:15:00+08:00 | 2880 | 0 | 0 | 29.9896 |
| `data/binance/cvd/15m/XRPUSDT.parquet` | derived.from.takerlongshortRatio.cumsum(buyVol-sellVol) | XRPUSDT | 15m | 2026-10-31T14:30:00Z | 2026-11-30T14:15:00Z | 2026-10-31T22:30:00+08:00 | 2026-11-30T22:15:00+08:00 | 2880 | 0 | 0 | 29.9896 |
| `data/binance/klines/1h/XRPUSDT.parquet` | binance.fapi.v1.klines | XRPUSDT | 1h | 2026-06-03T15:00:00Z | 2026-11-30T13:00:00Z | 2026-06-03T23:00:00+08:00 | 2026-11-30T21:00:00+08:00 | 4319 | 0 | 0 | 179.9167 |
| `data/binance/open_interest/1h/XRPUSDT.parquet` | binance.futures.data.openInterestHist | XRPUSDT | 1h | 2026-10-31T15:00:00Z | 2026-11-30T14:00:00Z | 2026-10-31T23:00:00+08:00 | 2026-11-30T22:00:00+08:00 | 720 | 0 | 0 | 29.9583 |
| `data/binance/taker_ls/1h/XRPUSDT.parquet` | binance.futures.data.takerlongshortRatio | XRPUSDT | 1h | 2026-10-31T14:00:00Z | 2026-11-30T13:00:00Z | 2026-10-31T22:00:00+08:00 | 2026-11-30T21:00:00+08:00 | 720 | 0 | 0 | 29.9583 |
| `data/binance/cvd/1h/XRPUSDT.parquet` | derived.from.takerlongshortRatio.cumsum(buyVol-sellVol) | XRPUSDT | 1h | 2026-10-31T14:00:00Z | 2026-11-30T13:00:00Z | 2026-10-31T22:00:00+08:00 | 2026-11-30T21:00:00+08:00 | 720 | 0 | 0 | 29.9583 |
| `data/binance/klines/4h/XRPUSDT.parquet` | binance.fapi.v1.klines | XRPUSDT | 4h | 2026-06-03T16:00:00Z | 2026-11-30T08:00:00Z | 2026-06-04T00:00:00+08:00 | 2026-11-30T16:00:00+08:00 | 1079 | 0 | 0 | 179.6667 |
| `data/binance/open_interest/4h/XRPUSDT.parquet` | binance.futures.data.openInterestHist | XRPUSDT | 4h | 2026-10-31T16:00:00Z | 2026-11-30T12:00:00Z | 2026-11-01T00:00:00+08:00 | 2026-11-30T20:00:00+08:00 | 180 | 0 | 0 | 29.8333 |
| `data/binance/taker_ls/4h/XRPUSDT.parquet` | binance.futures.data.takerlongshortRatio | XRPUSDT | 4h | 2026-10-31T12:00:00Z | 2026-11-30T08:00:00Z | 2026-10-31T20:00:00+08:00 | 2026-11-30T16:00:00+08:00 | 180 | 0 | 0 | 29.8333 |
| `data/binance/cvd/4h/XRPUSDT.parquet` | derived.from.takerlongshortRatio.cumsum(buyVol-sellVol) | XRPUSDT | 4h | 2026-10-31T12:00:00Z | 2026-11-30T08:00:00Z | 2026-10-31T20:00:00+08:00 | 2026-11-30T16:00:00+08:00 | 180 | 0 | 0 | 29.8333 |
| `data/binance/klines/15m/DOGEUSDT.parquet` | binance.fapi.v1.klines | DOGEUSDT | 15m | 2026-06-03T14:45:00Z | 2026-11-30T14:15:00Z | 2026-06-03T22:45:00+08:00 | 2026-11-30T22:15:00+08:00 | 17279 | 0 | 0 | 179.9792 |
| `data/binance/open_interest/15m/DOGEUSDT.parquet` | binance.futures.data.openInterestHist | DOGEUSDT | 15m | 2026-10-31T15:00:00Z | 2026-11-30T14:30:00Z | 2026-10-31T23:00:00+08:00 | 2026-11-30T22:30:00+08:00 | 2879 | 0 | 0 | 29.9792 |
| `data/binance/taker_ls/15m/DOGEUSDT.parquet` | binance.futures.data.takerlongshortRatio | DOGEUSDT | 15m | 2026-10-31T14:30:00Z | 2026-11-30T14:15:00Z | 2026-10-31T22:30:00+08:00 | 2026-11-30T22:15:00+08:00 | 2880 | 0 | 0 | 29.9896 |
| `data/binance/cvd/15m/DOGEUSDT.parquet` | derived.from.takerlongshortRatio.cumsum(buyVol-sellVol) | DOGEUSDT | 15m | 2026-10-31T14:30:00Z | 2026-11-30T14:15:00Z | 2026-10-31T22:30:00+08:00 | 2026-11-30T22:15:00+08:00 | 2880 | 0 | 0 | 29.9896 |
| `data/binance/klines/1h/DOGEUSDT.parquet` | binance.fapi.v1.klines | DOGEUSDT | 1h | 2026-06-03T15:00:00Z | 2026-11-30T13:00:00Z | 2026-06-03T23:00:00+08:00 | 2026-11-30T21:00:00+08:00 | 4319 | 0 | 0 | 179.9167 |
| `data/binance/open_interest/1h/DOGEUSDT.parquet` | binance.futures.data.openInterestHist | DOGEUSDT | 1h | 2026-10-31T15:00:00Z | 2026-11-30T14:00:00Z | 2026-10-31T23:00:00+08:00 | 2026-11-30T22:00:00+08:00 | 720 | 0 | 0 | 29.9583 |
| `data/binance/taker_ls/1h/DOGEUSDT.parquet` | binance.futures.data.takerlongshortRatio | DOGEUSDT | 1h | 2026-10-31T14:00:00Z | 2026-11-30T13:00:00Z | 2026-10-31T22:00:00+08:00 | 2026-11-30T21:00:00+08:00 | 720 | 0 | 0 | 29.9583 |
| `data/binance/cvd/1h/DOGEUSDT.parquet` | derived.from.takerlongshortRatio.cumsum(buyVol-sellVol) | DOGEUSDT | 1h | 2026-10-31T14:00:00Z | 2026-11-30T13:00:00Z | 2026-10-31T22:00:00+08:00 | 2026-11-30T21:00:00+08:00 | 720 | 0 | 0 | 29.9583 |
| `data/binance/klines/4h/DOGEUSDT.parquet` | binance.fapi.v1.klines | DOGEUSDT | 4h | 2026-06-03T16:00:00Z | 2026-11-30T08:00:00Z | 2026-06-04T00:00:00+08:00 | 2026-11-30T16:00:00+08:00 | 1079 | 0 | 0 | 179.6667 |
| `data/binance/open_interest/4h/DOGEUSDT.parquet` | binance.futures.data.openInterestHist | DOGEUSDT | 4h | 2026-10-31T16:00:00Z | 2026-11-30T12:00:00Z | 2026-11-01T00:00:00+08:00 | 2026-11-30T20:00:00+08:00 | 180 | 0 | 0 | 29.8333 |
| `data/binance/taker_ls/4h/DOGEUSDT.parquet` | binance.futures.data.takerlongshortRatio | DOGEUSDT | 4h | 2026-10-31T12:00:00Z | 2026-11-30T08:00:00Z | 2026-10-31T20:00:00+08:00 | 2026-11-30T16:00:00+08:00 | 180 | 0 | 0 | 29.8333 |
| `data/binance/cvd/4h/DOGEUSDT.parquet` | derived.from.takerlongshortRatio.cumsum(buyVol-sellVol) | DOGEUSDT | 4h | 2026-10-31T12:00:00Z | 2026-11-30T08:00:00Z | 2026-10-31T20:00:00+08:00 | 2026-11-30T16:00:00+08:00 | 180 | 0 | 0 | 29.8333 |
| `data/binance/klines/15m/ADAUSDT.parquet` | binance.fapi.v1.klines | ADAUSDT | 15m | 2026-06-03T14:45:00Z | 2026-11-30T14:15:00Z | 2026-06-03T22:45:00+08:00 | 2026-11-30T22:15:00+08:00 | 17279 | 0 | 0 | 179.9792 |
| `data/binance/open_interest/15m/ADAUSDT.parquet` | binance.futures.data.openInterestHist | ADAUSDT | 15m | 2026-10-31T15:00:00Z | 2026-11-30T14:30:00Z | 2026-10-31T23:00:00+08:00 | 2026-11-30T22:30:00+08:00 | 2879 | 0 | 0 | 29.9792 |
| `data/binance/taker_ls/15m/ADAUSDT.parquet` | binance.futures.data.takerlongshortRatio | ADAUSDT | 15m | 2026-10-31T14:30:00Z | 2026-11-30T14:15:00Z | 2026-10-31T22:30:00+08:00 | 2026-11-30T22:15:00+08:00 | 2880 | 0 | 0 | 29.9896 |
| `data/binance/cvd/15m/ADAUSDT.parquet` | derived.from.takerlongshortRatio.cumsum(buyVol-sellVol) | ADAUSDT | 15m | 2026-10-31T14:30:00Z | 2026-11-30T14:15:00Z | 2026-10-31T22:30:00+08:00 | 2026-11-30T22:15:00+08:00 | 2880 | 0 | 0 | 29.9896 |
| `data/binance/klines/1h/ADAUSDT.parquet` | binance.fapi.v1.klines | ADAUSDT | 1h | 2026-06-03T15:00:00Z | 2026-11-30T13:00:00Z | 2026-06-03T23:00:00+08:00 | 2026-11-30T21:00:00+08:00 | 4319 | 0 | 0 | 179.9167 |
| `data/binance/open_interest/1h/ADAUSDT.parquet` | binance.futures.data.openInterestHist | ADAUSDT | 1h | 2026-10-31T15:00:00Z | 2026-11-30T14:00:00Z | 2026-10-31T23:00:00+08:00 | 2026-11-30T22:00:00+08:00 | 720 | 0 | 0 | 29.9583 |
| `data/binance/taker_ls/1h/ADAUSDT.parquet` | binance.futures.data.takerlongshortRatio | ADAUSDT | 1h | 2026-10-31T14:00:00Z | 2026-11-30T13:00:00Z | 2026-10-31T22:00:00+08:00 | 2026-11-30T21:00:00+08:00 | 720 | 0 | 0 | 29.9583 |
| `data/binance/cvd/1h/ADAUSDT.parquet` | derived.from.takerlongshortRatio.cumsum(buyVol-sellVol) | ADAUSDT | 1h | 2026-10-31T14:00:00Z | 2026-11-30T13:00:00Z | 2026-10-31T22:00:00+08:00 | 2026-11-30T21:00:00+08:00 | 720 | 0 | 0 | 29.9583 |
| `data/binance/klines/4h/ADAUSDT.parquet` | binance.fapi.v1.klines | ADAUSDT | 4h | 2026-06-03T16:00:00Z | 2026-11-30T08:00:00Z | 2026-06-04T00:00:00+08:00 | 2026-11-30T16:00:00+08:00 | 1079 | 0 | 0 | 179.6667 |
| `data/binance/open_interest/4h/ADAUSDT.parquet` | binance.futures.data.openInterestHist | ADAUSDT | 4h | 2026-10-31T16:00:00Z | 2026-11-30T12:00:00Z | 2026-11-01T00:00:00+08:00 | 2026-11-30T20:00:00+08:00 | 180 | 0 | 0 | 29.8333 |
| `data/binance/taker_ls/4h/ADAUSDT.parquet` | binance.futures.data.takerlongshortRatio | ADAUSDT | 4h | 2026-10-31T12:00:00Z | 2026-11-30T08:00:00Z | 2026-10-31T20:00:00+08:00 | 2026-11-30T16:00:00+08:00 | 180 | 0 | 0 | 29.8333 |
| `data/binance/cvd/4h/ADAUSDT.parquet` | derived.from.takerlongshortRatio.cumsum(buyVol-sellVol) | ADAUSDT | 4h | 2026-10-31T12:00:00Z | 2026-11-30T08:00:00Z | 2026-10-31T20:00:00+08:00 | 2026-11-30T16:00:00+08:00 | 180 | 0 | 0 | 29.8333 |
| `data/binance/klines/15m/LINKUSDT.parquet` | binance.fapi.v1.klines | LINKUSDT | 15m | 2026-06-03T14:45:00Z | 2026-11-30T14:15:00Z | 2026-06-03T22:45:00+08:00 | 2026-11-30T22:15:00+08:00 | 17279 | 0 | 0 | 179.9792 |
| `data/binance/open_interest/15m/LINKUSDT.parquet` | binance.futures.data.openInterestHist | LINKUSDT | 15m | 2026-10-31T15:00:00Z | 2026-11-30T14:30:00Z | 2026-10-31T23:00:00+08:00 | 2026-11-30T22:30:00+08:00 | 2879 | 0 | 0 | 29.9792 |
| `data/binance/taker_ls/15m/LINKUSDT.parquet` | binance.futures.data.takerlongshortRatio | LINKUSDT | 15m | 2026-10-31T14:30:00Z | 2026-11-30T14:15:00Z | 2026-10-31T22:30:00+08:00 | 2026-11-30T22:15:00+08:00 | 2880 | 0 | 0 | 29.9896 |
| `data/binance/cvd/15m/LINKUSDT.parquet` | derived.from.takerlongshortRatio.cumsum(buyVol-sellVol) | LINKUSDT | 15m | 2026-10-31T14:30:00Z | 2026-11-30T14:15:00Z | 2026-10-31T22:30:00+08:00 | 2026-11-30T22:15:00+08:00 | 2880 | 0 | 0 | 29.9896 |
| `data/binance/klines/1h/LINKUSDT.parquet` | binance.fapi.v1.klines | LINKUSDT | 1h | 2026-06-03T15:00:00Z | 2026-11-30T13:00:00Z | 2026-06-03T23:00:00+08:00 | 2026-11-30T21:00:00+08:00 | 4319 | 0 | 0 | 179.9167 |
| `data/binance/open_interest/1h/LINKUSDT.parquet` | binance.futures.data.openInterestHist | LINKUSDT | 1h | 2026-10-31T15:00:00Z | 2026-11-30T14:00:00Z | 2026-10-31T23:00:00+08:00 | 2026-11-30T22:00:00+08:00 | 720 | 0 | 0 | 29.9583 |
| `data/binance/taker_ls/1h/LINKUSDT.parquet` | binance.futures.data.takerlongshortRatio | LINKUSDT | 1h | 2026-10-31T14:00:00Z | 2026-11-30T13:00:00Z | 2026-10-31T22:00:00+08:00 | 2026-11-30T21:00:00+08:00 | 720 | 0 | 0 | 29.9583 |
| `data/binance/cvd/1h/LINKUSDT.parquet` | derived.from.takerlongshortRatio.cumsum(buyVol-sellVol) | LINKUSDT | 1h | 2026-10-31T14:00:00Z | 2026-11-30T13:00:00Z | 2026-10-31T22:00:00+08:00 | 2026-11-30T21:00:00+08:00 | 720 | 0 | 0 | 29.9583 |
| `data/binance/klines/4h/LINKUSDT.parquet` | binance.fapi.v1.klines | LINKUSDT | 4h | 2026-06-03T16:00:00Z | 2026-11-30T08:00:00Z | 2026-06-04T00:00:00+08:00 | 2026-11-30T16:00:00+08:00 | 1079 | 0 | 0 | 179.6667 |
| `data/binance/open_interest/4h/LINKUSDT.parquet` | binance.futures.data.openInterestHist | LINKUSDT | 4h | 2026-10-31T16:00:00Z | 2026-11-30T12:00:00Z | 2026-11-01T00:00:00+08:00 | 2026-11-30T20:00:00+08:00 | 180 | 0 | 0 | 29.8333 |
| `data/binance/taker_ls/4h/LINKUSDT.parquet` | binance.futures.data.takerlongshortRatio | LINKUSDT | 4h | 2026-10-31T12:00:00Z | 2026-11-30T08:00:00Z | 2026-10-31T20:00:00+08:00 | 2026-11-30T16:00:00+08:00 | 180 | 0 | 0 | 29.8333 |
| `data/binance/cvd/4h/LINKUSDT.parquet` | derived.from.takerlongshortRatio.cumsum(buyVol-sellVol) | LINKUSDT | 4h | 2026-10-31T12:00:00Z | 2026-11-30T08:00:00Z | 2026-10-31T20:00:00+08:00 | 2026-11-30T16:00:00+08:00 | 180 | 0 | 0 | 29.8333 |
| `data/binance/klines/15m/AVAXUSDT.parquet` | binance.fapi.v1.klines | AVAXUSDT | 15m | 2026-06-03T14:45:00Z | 2026-11-30T14:15:00Z | 2026-06-03T22:45:00+08:00 | 2026-11-30T22:15:00+08:00 | 17279 | 0 | 0 | 179.9792 |
| `data/binance/open_interest/15m/AVAXUSDT.parquet` | binance.futures.data.openInterestHist | AVAXUSDT | 15m | 2026-10-31T15:00:00Z | 2026-11-30T14:30:00Z | 2026-10-31T23:00:00+08:00 | 2026-11-30T22:30:00+08:00 | 2879 | 0 | 0 | 29.9792 |
| `data/binance/taker_ls/15m/AVAXUSDT.parquet` | binance.futures.data.takerlongshortRatio | AVAXUSDT | 15m | 2026-10-31T14:30:00Z | 2026-11-30T14:15:00Z | 2026-10-31T22:30:00+08:00 | 2026-11-30T22:15:00+08:00 | 2880 | 0 | 0 | 29.9896 |
| `data/binance/cvd/15m/AVAXUSDT.parquet` | derived.from.takerlongshortRatio.cumsum(buyVol-sellVol) | AVAXUSDT | 15m | 2026-10-31T14:30:00Z | 2026-11-30T14:15:00Z | 2026-10-31T22:30:00+08:00 | 2026-11-30T22:15:00+08:00 | 2880 | 0 | 0 | 29.9896 |
| `data/binance/klines/1h/AVAXUSDT.parquet` | binance.fapi.v1.klines | AVAXUSDT | 1h | 2026-06-03T15:00:00Z | 2026-11-30T13:00:00Z | 2026-06-03T23:00:00+08:00 | 2026-11-30T21:00:00+08:00 | 4319 | 0 | 0 | 179.9167 |
| `data/binance/open_interest/1h/AVAXUSDT.parquet` | binance.futures.data.openInterestHist | AVAXUSDT | 1h | 2026-10-31T15:00:00Z | 2026-11-30T14:00:00Z | 2026-10-31T23:00:00+08:00 | 2026-11-30T22:00:00+08:00 | 720 | 0 | 0 | 29.9583 |
| `data/binance/taker_ls/1h/AVAXUSDT.parquet` | binance.futures.data.takerlongshortRatio | AVAXUSDT | 1h | 2026-10-31T14:00:00Z | 2026-11-30T13:00:00Z | 2026-10-31T22:00:00+08:00 | 2026-11-30T21:00:00+08:00 | 720 | 0 | 0 | 29.9583 |
| `data/binance/cvd/1h/AVAXUSDT.parquet` | derived.from.takerlongshortRatio.cumsum(buyVol-sellVol) | AVAXUSDT | 1h | 2026-10-31T14:00:00Z | 2026-11-30T13:00:00Z | 2026-10-31T22:00:00+08:00 | 2026-11-30T21:00:00+08:00 | 720 | 0 | 0 | 29.9583 |
| `data/binance/klines/4h/AVAXUSDT.parquet` | binance.fapi.v1.klines | AVAXUSDT | 4h | 2026-06-03T16:00:00Z | 2026-11-30T08:00:00Z | 2026-06-04T00:00:00+08:00 | 2026-11-30T16:00:00+08:00 | 1079 | 0 | 0 | 179.6667 |
| `data/binance/open_interest/4h/AVAXUSDT.parquet` | binance.futures.data.openInterestHist | AVAXUSDT | 4h | 2026-10-31T16:00:00Z | 2026-11-30T12:00:00Z | 2026-11-01T00:00:00+08:00 | 2026-11-30T20:00:00+08:00 | 180 | 0 | 0 | 29.8333 |
| `data/binance/taker_ls/4h/AVAXUSDT.parquet` | binance.futures.data.takerlongshortRatio | AVAXUSDT | 4h | 2026-10-31T12:00:00Z | 2026-11-30T08:00:00Z | 2026-10-31T20:00:00+08:00 | 2026-11-30T16:00:00+08:00 | 180 | 0 | 0 | 29.8333 |
| `data/binance/cvd/4h/AVAXUSDT.parquet` | derived.from.takerlongshortRatio.cumsum(buyVol-sellVol) | AVAXUSDT | 4h | 2026-10-31T12:00:00Z | 2026-11-30T08:00:00Z | 2026-10-31T20:00:00+08:00 | 2026-11-30T16:00:00+08:00 | 180 | 0 | 0 | 29.8333 |
| `data/binance/klines/15m/AAVEUSDT.parquet` | binance.fapi.v1.klines | AAVEUSDT | 15m | 2026-06-03T14:45:00Z | 2026-11-30T14:15:00Z | 2026-06-03T22:45:00+08:00 | 2026-11-30T22:15:00+08:00 | 17279 | 0 | 0 | 179.9792 |
| `data/binance/open_interest/15m/AAVEUSDT.parquet` | binance.futures.data.openInterestHist | AAVEUSDT | 15m | 2026-10-31T15:00:00Z | 2026-11-30T14:30:00Z | 2026-10-31T23:00:00+08:00 | 2026-11-30T22:30:00+08:00 | 2879 | 0 | 0 | 29.9792 |
| `data/binance/taker_ls/15m/AAVEUSDT.parquet` | binance.futures.data.takerlongshortRatio | AAVEUSDT | 15m | 2026-10-31T14:30:00Z | 2026-11-30T14:15:00Z | 2026-10-31T22:30:00+08:00 | 2026-11-30T22:15:00+08:00 | 2880 | 0 | 0 | 29.9896 |
| `data/binance/cvd/15m/AAVEUSDT.parquet` | derived.from.takerlongshortRatio.cumsum(buyVol-sellVol) | AAVEUSDT | 15m | 2026-10-31T14:30:00Z | 2026-11-30T14:15:00Z | 2026-10-31T22:30:00+08:00 | 2026-11-30T22:15:00+08:00 | 2880 | 0 | 0 | 29.9896 |
| `data/binance/klines/1h/AAVEUSDT.parquet` | binance.fapi.v1.klines | AAVEUSDT | 1h | 2026-06-03T15:00:00Z | 2026-11-30T13:00:00Z | 2026-06-03T23:00:00+08:00 | 2026-11-30T21:00:00+08:00 | 4319 | 0 | 0 | 179.9167 |
| `data/binance/open_interest/1h/AAVEUSDT.parquet` | binance.futures.data.openInterestHist | AAVEUSDT | 1h | 2026-10-31T15:00:00Z | 2026-11-30T14:00:00Z | 2026-10-31T23:00:00+08:00 | 2026-11-30T22:00:00+08:00 | 720 | 0 | 0 | 29.9583 |
| `data/binance/taker_ls/1h/AAVEUSDT.parquet` | binance.futures.data.takerlongshortRatio | AAVEUSDT | 1h | 2026-10-31T14:00:00Z | 2026-11-30T13:00:00Z | 2026-10-31T22:00:00+08:00 | 2026-11-30T21:00:00+08:00 | 720 | 0 | 0 | 29.9583 |
| `data/binance/cvd/1h/AAVEUSDT.parquet` | derived.from.takerlongshortRatio.cumsum(buyVol-sellVol) | AAVEUSDT | 1h | 2026-10-31T14:00:00Z | 2026-11-30T13:00:00Z | 2026-10-31T22:00:00+08:00 | 2026-11-30T21:00:00+08:00 | 720 | 0 | 0 | 29.9583 |
| `data/binance/klines/4h/AAVEUSDT.parquet` | binance.fapi.v1.klines | AAVEUSDT | 4h | 2026-06-03T16:00:00Z | 2026-11-30T08:00:00Z | 2026-06-04T00:00:00+08:00 | 2026-11-30T16:00:00+08:00 | 1079 | 0 | 0 | 179.6667 |
| `data/binance/open_interest/4h/AAVEUSDT.parquet` | binance.futures.data.openInterestHist | AAVEUSDT | 4h | 2026-10-31T16:00:00Z | 2026-11-30T12:00:00Z | 2026-11-01T00:00:00+08:00 | 2026-11-30T20:00:00+08:00 | 180 | 0 | 0 | 29.8333 |
| `data/binance/taker_ls/4h/AAVEUSDT.parquet` | binance.futures.data.takerlongshortRatio | AAVEUSDT | 4h | 2026-10-31T12:00:00Z | 2026-11-30T08:00:00Z | 2026-10-31T20:00:00+08:00 | 2026-11-30T16:00:00+08:00 | 180 | 0 | 0 | 29.8333 |
| `data/binance/cvd/4h/AAVEUSDT.parquet` | derived.from.takerlongshortRatio.cumsum(buyVol-sellVol) | AAVEUSDT | 4h | 2026-10-31T12:00:00Z | 2026-11-30T08:00:00Z | 2026-10-31T20:00:00+08:00 | 2026-11-30T16:00:00+08:00 | 180 | 0 | 0 | 29.8333 |
| `data/binance/klines/15m/ZECUSDT.parquet` | binance.fapi.v1.klines | ZECUSDT | 15m | 2026-06-03T14:45:00Z | 2026-11-30T14:15:00Z | 2026-06-03T22:45:00+08:00 | 2026-11-30T22:15:00+08:00 | 17279 | 0 | 0 | 179.9792 |
| `data/binance/open_interest/15m/ZECUSDT.parquet` | binance.futures.data.openInterestHist | ZECUSDT | 15m | 2026-10-31T15:00:00Z | 2026-11-30T14:30:00Z | 2026-10-31T23:00:00+08:00 | 2026-11-30T22:30:00+08:00 | 2879 | 0 | 0 | 29.9792 |
| `data/binance/taker_ls/15m/ZECUSDT.parquet` | binance.futures.data.takerlongshortRatio | ZECUSDT | 15m | 2026-10-31T14:30:00Z | 2026-11-30T14:15:00Z | 2026-10-31T22:30:00+08:00 | 2026-11-30T22:15:00+08:00 | 2880 | 0 | 0 | 29.9896 |
| `data/binance/cvd/15m/ZECUSDT.parquet` | derived.from.takerlongshortRatio.cumsum(buyVol-sellVol) | ZECUSDT | 15m | 2026-10-31T14:30:00Z | 2026-11-30T14:15:00Z | 2026-10-31T22:30:00+08:00 | 2026-11-30T22:15:00+08:00 | 2880 | 0 | 0 | 29.9896 |
| `data/binance/klines/1h/ZECUSDT.parquet` | binance.fapi.v1.klines | ZECUSDT | 1h | 2026-06-03T15:00:00Z | 2026-11-30T13:00:00Z | 2026-06-03T23:00:00+08:00 | 2026-11-30T21:00:00+08:00 | 4319 | 0 | 0 | 179.9167 |
| `data/binance/open_interest/1h/ZECUSDT.parquet` | binance.futures.data.openInterestHist | ZECUSDT | 1h | 2026-10-31T15:00:00Z | 2026-11-30T14:00:00Z | 2026-10-31T23:00:00+08:00 | 2026-11-30T22:00:00+08:00 | 720 | 0 | 0 | 29.9583 |
| `data/binance/taker_ls/1h/ZECUSDT.parquet` | binance.futures.data.takerlongshortRatio | ZECUSDT | 1h | 2026-10-31T14:00:00Z | 2026-11-30T13:00:00Z | 2026-10-31T22:00:00+08:00 | 2026-11-30T21:00:00+08:00 | 720 | 0 | 0 | 29.9583 |
| `data/binance/cvd/1h/ZECUSDT.parquet` | derived.from.takerlongshortRatio.cumsum(buyVol-sellVol) | ZECUSDT | 1h | 2026-10-31T14:00:00Z | 2026-11-30T13:00:00Z | 2026-10-31T22:00:00+08:00 | 2026-11-30T21:00:00+08:00 | 720 | 0 | 0 | 29.9583 |
| `data/binance/klines/4h/ZECUSDT.parquet` | binance.fapi.v1.klines | ZECUSDT | 4h | 2026-06-03T16:00:00Z | 2026-11-30T08:00:00Z | 2026-06-04T00:00:00+08:00 | 2026-11-30T16:00:00+08:00 | 1079 | 0 | 0 | 179.6667 |
| `data/binance/open_interest/4h/ZECUSDT.parquet` | binance.futures.data.openInterestHist | ZECUSDT | 4h | 2026-10-31T16:00:00Z | 2026-11-30T12:00:00Z | 2026-11-01T00:00:00+08:00 | 2026-11-30T20:00:00+08:00 | 180 | 0 | 0 | 29.8333 |
| `data/binance/taker_ls/4h/ZECUSDT.parquet` | binance.futures.data.takerlongshortRatio | ZECUSDT | 4h | 2026-10-31T12:00:00Z | 2026-11-30T08:00:00Z | 2026-10-31T20:00:00+08:00 | 2026-11-30T16:00:00+08:00 | 180 | 0 | 0 | 29.8333 |
| `data/binance/cvd/4h/ZECUSDT.parquet` | derived.from.takerlongshortRatio.cumsum(buyVol-sellVol) | ZECUSDT | 4h | 2026-10-31T12:00:00Z | 2026-11-30T08:00:00Z | 2026-10-31T20:00:00+08:00 | 2026-11-30T16:00:00+08:00 | 180 | 0 | 0 | 29.8333 |

## Gaps and anomalies

No intra-series gaps detected on a regular grid for the files that were written.

## Fetch errors

None.

## Provenance

- 12-coin list: Mac mini `/Users/niana/LocalProjects/spider-auto-paper/spider_trading/connectors/hyperliquid.py` `DEFAULT_MAJORS`.
- Binance symbol map: `majors_desk_bridge._fetch_binance_perp_prices` treats USDT-M `SYMBOL` as `{coin}USDT`.
- Incomplete (still-open) candles are dropped (`time_close_ms < fetch time`).
- No gaps were filled; missing hours in funding or bars in klines remain gaps.
- Re-run: `/workspace/quant_overnight_lab/.venv/bin/python /workspace/quant_overnight_lab/fetch_dual_track_data.py`
