只读参考副本，来自 Mac mini（machineId `d1cddc5d-6a3b-44ea-b900-0e36301f9ef3`）仓库：

`/Users/niana/LocalProjects/spider-auto-paper`

拷贝时未修改原文件，也未拷贝 `.env`、数据库或 `data/`。请只在本目录阅读，不要把这里的副本写回用户机器。

主要文件：

- `hyperliquid.py` — `DEFAULT_MAJORS`、公开行情
- `majors_desk_bridge.py` — 12 币扫描、币安映射、分层
- `spider_paper_bot.py` — 纸盘 API 客户端（无规则）
- `scheduler.py` — 扫描周期、资金费率刷新
- `automatic_paper.py` — 自动纸盘排队、100/300 上限、进带成交
- `paper_desk.py` — 成交、滑点、手续费、资金费、先止损后止盈
- `risk_engine.py` — 定仓、同向/相关/净 R:R 闸门
- `models.py` — 开仓 schema 与风格风险帽
- `config.py` / `risk_limits.json` — 配置
- `DUAL-PAPER.md` / `laopan_hourly.md` — 文档与提示中的 100/300 表述
