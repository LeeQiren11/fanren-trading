# COMEX 小时行情自动切换

基线为 34bf09b。仅影响模拟系统的 COMEX 整点刷新与退出保护。国内期货、股票、AI、交割月配置和预检条件保持原样。未使用 TradingView MCP。

## 启用条件

正常轮询无需人工操作。主源沿用 Yahoo。需确认两个供应商允许相应的服务器使用及存储。备用源使用 Databento Historical API，可能按量收费。仅在有 GLBX.MDP3 授权、预算和可用时效验证后，通过现有密钥管理系统向 fanren-runner 注入 DATABENTO_API_KEY 和 FANREN_COMEX_DATABENTO=1。缺少任一个条件时不发送付费请求。不要把密钥写入仓库、报告或命令行。更改服务环境需在维护窗口重启 runner。

## 自动运行

- 每轮先用 Yahoo。429、403、401 触发整个来源两小时冷却，其他取数错误使该标的在该来源冷却一小时。冷却状态仅保存在进程内，下次到期的整点周期重新尝试。不会等待操作员输入。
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
