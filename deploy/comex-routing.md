# COMEX 小时行情自动切换

基线为 34bf09b。仅影响模拟系统的 COMEX 整点刷新与退出保护。国内期货、股票、AI、交割月配置和预检条件保持原样。未使用 TradingView MCP。

## 启用条件

正常轮询无需人工操作。主源沿用 Yahoo。Yahoo 失败后使用新浪免费小时线（`https://gu.sina.cn/ft/api/jsonp.php/var _x=/GlobalService.getMink?symbol=GC&type=60`，白银把 `GC` 换成 `SI`）。不需要密钥，也不会因此打开 Databento。

本地连续序列 `MGC.c` / `SIL.c` 来自 `GC=F` / `SI=F`（`config/paper.toml`）。新浪自己的 `MGC` 小时线停在 2019 年，`SIL` 是空的，所以备用源不请求这两个代码，而是把 `MGC=F` 和 `SIL=F` 映射到 `GC` 和 `SI`。具体交割月仍然不走这条免费源。

新浪的时间是北京时间，表示这根 K 线的收盘时刻。最后一根常常还没收盘，会丢掉。成交量字段全部是 0，按原样保存，不编造成交量。撮合器仍然把 `volume <= 0` 当成不能成交并拒绝委托，这条规则不改。因此新浪备用源能恢复报价和信号用的小时线，模拟盘开仓和平仓在成交量仍为 0 时继续被拒绝。日志会写 `source=sina volume=0; paper fills stay blocked`。

付费备用源仍是 Databento Historical API。仅在有 GLBX.MDP3 授权、预算和可用时效验证后，通过现有密钥管理系统向 fanren-runner 注入 DATABENTO_API_KEY 和 FANREN_COMEX_DATABENTO=1。缺少任一个条件时不发送付费请求。不要把密钥写入仓库、报告或命令行。更改服务环境需在维护窗口重启 runner。

## 自动运行

- 每轮先用 Yahoo，再试新浪免费小时线。只有两个环境变量都在时才把 Databento 加到最后。429、403、401 触发整个来源两小时冷却，其他取数错误使该标的在该来源冷却一小时。冷却状态仅保存在进程内，下次到期的整点周期重新尝试。不会等待操作员输入。Yahoo 和新浪都失败、且 Databento 未启用时，仍按原来的方式失败：不构造价格、不放宽预检。
- 备用源请求 ohlcv-1h。首次最多请求近 60 天，每次单标的限 1600 行；有数据后从最近收盘所在 UTC 日期增量查询，保留短重叠。无可用数据时可能反复请求同一窗口，请在提供商侧设置预算及告警。
- GC=F、SI=F 对应按成交量滚动的 GC.v.0、SI.v.0。交割月独立使用 raw_symbol。只接收已收盘且最新时间匹配市场日历的小时序列。既有小时记录不覆盖，ibars.source 记录实际来源。
- 所有来源失败时保持市场失败状态，取消待开仓指令，按原逻辑尝试已持有合约的退出保护。不会构造价格、放宽预检或自动添加交割月。

## 验收

在隔离的同版本目录运行 python -m pytest -q tests/test_comex_router.py 和 python -m pytest -q。测试使用模拟响应，不产生付费请求。生产启用前在隔离库确认真实 CSV 的 symbol、ts_event、成交量、价格单位、最新完整小时到达时间和具体交割月映射。连续合约换月规则可能不同，必须比对换月附近的价格与合约归属。历史接口如无法满足每小时第 3 分钟的时效要求，应保留失败保护并评估有授权的实时订阅。不要将回测或单元测试成功当作可实时供数的证明。

只读核查来源：

```sql
SELECT symbol,source,count(*),max(ts) FROM ibars
WHERE market='comex' AND period='1h' GROUP BY symbol,source;
SELECT k,v FROM kv WHERE k IN ('cycle:comex','feed_health:comex');
```

切换问题查看 runner 的 COMEX rejected 日志。恢复单源时撤掉 FANREN_COMEX_DATABENTO 并重启 runner，保留历史来源标记。不要删除 WAL 或覆盖生产 research.toml。
