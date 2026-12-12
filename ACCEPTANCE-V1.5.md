# V1.5 商业版开发验收记录

## 版本与环境

2026-12-11 在 Debian 13、Python 3.12.14、SQLite 3.53.1、pytest 9.2.0 上核验。main 起点为 `3902147a351d93417d6e32eaac81bc9c74f35ca9`，在独立工作树运行 `python -m pytest -q` 得到 **107 passed in 5.95s**，0 失败、0 跳过。审查基线 `57a54eb9cb3b835b89ccdc2dcfd08d0e1a76f360` 之后，main 经 PR #6 纳入成交与队列原子提交和预检修复。交接提交 `6767166197ee4fa5da1da16e6c2a266e310ad7ed` 已在 main 历史中。续接同任务远端分支 `c3809e80ed784bc8efb38410be65ac794b6008ea`，整合 PR #5 的 `6a146c5ccb540bd1aa30dd93e52970915e222b42`，将论点建表移出成交事务。

候选代码 `09214573bbce21fe84b31a573bc8ba5f28b33243`。独立检出、新建 venv 安装 `python -m pip install -e '.[dev]'` 后，执行 `python -m pytest -q`，实得 **179 passed in 179.59s (0:02:59)**，0 失败、0 跳过。下表“命令”栏为仓库根目录执行 `python -m pytest -q` 的参数。预期流水为固定本地样本，账户全部隔离。复核人待负责人指定。

| 手册条款 | 实现文件 | 测试命令 | 实际结果 | 剩余依赖 |
|---|---|---|---|---|
|T1 断线重连|fanren/trading/gateway.py|tests/test_v15_gateway.py|测试网关断流十分钟，重启期间一笔外部成交，资金差异时持续冻结，补查并二次重放共两条唯一成交|目标券商订阅、补单与权威账户快照|
|T2 发送超时|fanren/trading/gateway.py|tests/test_v15_gateway.py|接受后丢应答，用原编号查询仍为一单，无法查单时阻断同账户新增订单|官方查单时限、限频与编号规则|
|T3 部分成交|fanren/trading/gateway.py、fanren/trading/futures_desk.py|tests/test_v15_gateway.py tests/test_v15_restart.py|十手成四撤六，本地保护量四，预留由 60 万降到 36 万，撤余单后为零；国内队列分两次成交并重建保护|网关的单位乘数现金样本与期货模拟账分别验收，原生保护需回单|
|T4 重复乱序|fanren/trading/gateway.py|tests/test_v15_gateway.py|不同执行号乱序重播，累计四手、两条唯一执行，冲突执行编号触发拒绝|实际网关执行号作用域|
|T5 撤成竞态|fanren/trading/gateway.py|tests/test_v15_gateway.py|交换成交与撤单回报顺序，均为已成四、已撤六，费用 40|官方撤单终态与交易日切换样本|
|T6 行情中断|fanren/trading/futures_desk.py、fanren/alerts.py、fanren/core/valuation.py|tests/test_v15_feed_outage.py tests/test_v15_contract_feed.py tests/test_v15_alerts.py tests/test_v15_portfolio.py|信号源故障拦截旧开仓，具体合约行情尚在时可退出；风控配置不可读取时仍可调度原仓止损；过期估值或缺项阻断准入；本地告警重启后按回执去重|盘中连续三周期、细分时段容差、券商限频及值班人五分钟内送达需现场复验|
|T7 冷启动|fanren/trading/futures_desk.py、fanren/store.py|tests/test_v15_crash_matrix.py tests/test_v15_cold_start.py tests/test_v15_scheduler_trace.py|开仓、队列平仓、止损共 18 个 SQL 写边界各退出 50 次，900 次均重开磁盘库，检查保护数量并重放两轮。矩阵内重复成交、无保护净仓、平仓后残留活动保护均为零。另验旧库五类保护异常及策略入口故障订单|矩阵使用预置委托；策略信号和换月分腿另有用例，未将两者计入 900 次|
|T8 熔断|fanren/core/portfolio.py、fanren/core/valuation.py、fanren/operator.py、fanren/run.py|tests/test_v15_portfolio.py tests/test_v15_operator.py|两账户各折合 50 万，分别亏 1.2 万、赚 0.1 万；全局仅一条 1.1% 熔断，另有亏损市场 2.4% 熔断。重开库、反弹、后续 UTC 切点仍保留；另验缺汇率、单市场反例、内部划转和授权解除|外部估值文件提供方、汇率权利与时效配置；其他市场开盘真实拒单回执|
|T9 AI 降级与权限|fanren/ai/council.py、fanren/ai/futures_team.py、fanren/ai/client.py|tests/test_v15_council.py tests/test_ai.py|四席异步消费冻结证据，限制工作连接写权限，重复提交只生成一组意见；越权、超时、缺反方和必需复核缺席按策略处理|真实模型延迟、独立运行身份与凭证隔离、公告披露时点和双影子账比较|
|T10 可成交性|fanren/core/matcher.py、fanren/trading/futures_desk.py、fanren/research/backtest.py|tests/test_v15_protective_exit.py tests/test_v15_roll_sequence.py tests/test_v15_contract_feed.py tests/test_v15_scheduler_trace.py|零量、封板或不足整仓时止损保留；国内换月先平旧后开新，两侧计费；COMEX 连续线比月份线高 10% 的固定样本按月份成交|真实月份报价和换月资料、保护退出部分成交分配与独立盘口校准|
|T11 额度减仓|fanren/core/reservations.py、fanren/core/risk.py、fanren/core/portfolio.py|tests/test_core.py tests/test_v15_portfolio.py|在途委托占用杠杆、保证金和频率额度；持久化高水位并剔除资金流；错误方向、超净仓、T+1 锁定数量被拒绝|负责人签定阈值、并发多账户及部分成交后在途额度的现场对照|
|T12 策略与市场|fanren/research、fanren/trading/equity_desk.py、fanren/trading/futures_desk.py、fanren/markets|tests/test_research.py tests/test_futures_desk.py tests/test_v15_equity_scheduler.py tests/test_v15_scheduler_trace.py|五插件调度样本均开平仓并与独立费用和流水核对；另验 HK 半日收市、US 拆股分红、有效影子会话和三档成本样本外报告|历史成分及退市覆盖、按日期生效的完整市场资料、研究策略样本外独立复核与四周连续运行|
|T13 暂停恢复|fanren/operator.py、fanren/alerts.py|tests/test_v15_operator.py tests/test_v15_alerts.py|人工暂停经重启拦旧队列，恢复需独立凭据，授权解除全局保留市场熔断，存档操作回执|目标机凭据、真实接收端、复核外部保护与账户余额|
|T14 离线保护|fanren/trading/gateway.py、fanren/diagnostics.py|tests/test_v15_gateway.py tests/test_v15_maintenance.py|模式／路由错配零发送，诊断输出排除账户字段。离线两小时官方原生保护尚未验证|确定账户、官方仿真实例、订单能力和保护回单|
|T15 迁移回退|fanren/maintenance.py、fanren/run.py、deploy/workbuddy_prompt.md|tests/test_v15_maintenance.py|重复迁移、异目录恢复、单库第二引擎拒绝启动；另以真实 main 生成旧库，候选迁移两次后与配对的 main 备份回退逐项比对一致|生产备份后的外部补报及切换演练；目标机安装见下方现场记录|

## 订单与账本复跑

```bash
python -m pytest -q -s 'tests/test_v15_scheduler_trace.py::test_trace_from_scheduler[normal]'
python -m pytest -q -s 'tests/test_v15_scheduler_trace.py::test_trace_from_scheduler[restart]'
python -m pytest -q tests/test_v15_paper_admission.py
python -m pytest -q tests/test_v15_scheduler_trace.py::test_comex_delivery_month_trace tests/test_v15_equity_scheduler.py
```

国内黄金两条记录分别使用独立临时库。每库均从 Runner.hourly 的 Donchian 信号得到 decision_id=1，au2702 买 2 手 × 603、卖 2 手 × 590，双侧手续费各 20 元，期末权益 2,973,960 元、净仓零；固定逐笔 reconciliation_id=1。恢复样本在插入成交后令子进程退出，再从同一库继续。两者均经日终调度读取独立对账单，按 decision_id 查成交及日终核对记录。COMEX 样本 MGC2702 成交同价各两手，每侧费用 1.70 美元，期末 29,736.60 美元。

两条影子订单的决策、意图编号、逐笔成交 ID、账本和日终记录已保存于 [正常订单](acceptance/normal.json) 和 [故障恢复订单](acceptance/restart.json)。

另一个国内期货自撮合用例预置已取得研究资格的固定策略，从七个交易会话的实际运行积累观察资格，执行当日预检，提交估值切点与额度。策略按最坏允许价格预留一手，具体月份 603 开仓、590 止损，双侧各收 10 元，最终净仓为零、现金 4,986,980 元，按独立日终单核平。

股票三例从日终调度运行 trend_ma，按前日信号在次日模拟。A 股 400 股，开平费用 5.04、6.84 元；港股 400 股，费用 21.34、21.30 港元；美股 454 股，费用 2.27、2.46 美元。三例最终净仓和保护量均为零。

## 现场记录

main 旧库迁移与回退演练使用一条 2 手黄金成交、止损 596、一个未完成平仓委托。旧程序重读两次迁移副本及异目录恢复的旧版备份，成交流水、保护、在途单及现金 2,999,980 元一致。

### Ubuntu 目标机模拟盘

根据项目方提供的实例控制台复验记录，目标机为 Ubuntu 24.04.4 LTS，部署版本为 `6f8d8be7f8b42b1078039ca4ce11adbcf756ce5e`。安装阶段 179 passed（341.12 秒），复验阶段 179 passed（348.39 秒）。交易台、交易引擎、设置、告警、研判五个服务均为 active、enabled，备份定时器处于等待状态。本机 /healthz、/neon、/biz 均返回 HTTP 200，交易台和设置页仅监听回环地址。

从 57a54eb 升级时在途委托为零。实例端已将一致性备份恢复至独立目录并执行两次迁移，升级后核对保留原有 6 笔成交，SQLite 完整性检查为 ok。备份路径由项目方留存于实例。现场曾隔离测试进程与运行账户的 AI 配置，修正服务账户的源码读取权限，并跳过安装脚本重复配置 UFW 的步骤。现场报告确认 SSH 来源拒绝规则逐行一致。

本次实例证据由项目方提供。四周运行、官方券商回单及实盘表现均未取得。

## 富途与 Saxo 只读接入（2026-12-12）

富途只读层仅实现模拟账户、资金与持仓查询，离线用例 32 项（tests/test_futu_reader.py、tests/test_futu_positions.py）。未取得富途授权，未下单。

Saxo 走开发者门户 SIM 应用，PKCE、交易权限关闭。saxo.py 只允许四个只读路径：账户、余额、持仓、未结订单；不存在下单、改单、撤单函数。令牌存 data/（已忽略），权限 600，界面只显示记录数与字段名。

本机经 SSH SOCKS5（FANREN_SAXO_PROXY=socks5h://127.0.0.1:1080）实跑，出口为中国香港实例。实际结果：账户 1 个、EUR 试用账户；余额 1 条、CalculationReliability=Ok、总资产与现金均 EUR 1,000,000.00；持仓 0、未结订单 0；余额内的 OpenPositionsCount 与 OrdersCount 与列表一致。

覆盖要点：令牌过期时按 refresh_token 自动刷新并单次重试 401，其余状态不重试；刷新不要求 PKCE code_verifier；分页链接仅接受同主机同只读路径；余额单对象与列表响应分别校验，缺失字段不被当成零；金额一律 Decimal，布尔与 NaN 拒绝；CalculationReliability 仅 Ok 计为可信，OkWithConditions 为有条件，其余计为受损；错误只保留 HTTP 状态或异常类型。定向用例 64 项。

复跑：FANREN_SAXO_PROXY=socks5h://127.0.0.1:1080 python -m fanren.trading.saxo snapshot

### 标的检索（只读）

saxo.py 仅增加 /ref/v1/instruments 与 /ref/v1/instruments/details/{Uic}/{AssetType} 两个只读路径，资产类型走白名单，关键词、交易所与页大小均限长校验；分页仍限定同主机同只读路径。

实跑结果：`search --keywords gold --asset-types ContractFutures --top 12` 返回 12 条 COMEX 合约，含 GC 与 MGC 各月份。MGCG7 等四条规格为 USD、ContractSize 10.0、TickSize 0.1、MinimumTradeSize 1.0、IsTradable=True、TradingStatus=Tradable。另有白银 SI、铜 HG、恒指 HSI/HTI、A50（SGX-DT）、日经 NK225（OSA）与 SSI（SGX-DT）、Stoxx（EUREX）。这些只说明模拟环境可见且标记可交易，**不代表本应用已获交易权限**。

复跑：FANREN_SAXO_PROXY=socks5h://127.0.0.1:1080 python -m fanren.trading.saxo search --keywords gold --asset-types ContractFutures --top 12

边界：这是券商模拟环境的只读快照，不是官方回单，不是日终对账，不代表任何品种可交易或已获交易权限。交易权限关闭后不可修改，模拟下单须另建应用并重新授权。余额口径为 Saxo 自身计算。本地交叉核对见下一节；核对通过也不等于券商确认或日终对账。

## 阶段 C 代码侧（2026-12-12）

在 `codex/fanren-v1.5` 之上补了三件事，全部用夹具，不访问 Saxo，不写真实 webhook。全量 `python3 -m pytest -q`：**324 passed**，0 失败、0 跳过。

| 阻断 | 代码状态 | 证据 | 仍须负责人提供 |
|---|---|---|---|
| 组合估值 | 部分完成 | 估值文件仍是准入来源。`portfolio.broker_crosscheck` 打开后，Saxo 只读快照按原币比较权益；缺总额、可靠性不是 Ok、缺汇率都令 `portfolio_assessment.valid=false`。数字不一致时不改写估值文件。`tests/test_v15_stage_c.py` 的 T8、`tests/test_broker_crosscheck.py` | `portfolio.accounts`、`portfolio-marks.json`、`valuation_max_age_seconds`、汇率授权，以及一份现场红acted 快照。未配置时调度行为与以前相同 |
| 独立对账 | 部分完成 | 成交对账仍用 `statements/`。新增 `broker_crosscheck:{market}`，比较现金、权益、持仓和未结订单。缺字段保持缺失，不记成 0。权威标记固定为 `none`，不写入 `trade_reconciliation` 或 `day_statement`。差异会挡住新开仓和恢复 | 快照必须来自 SIM 试用账户。它不是官方回单，不能当作日终核平 |
| 告警送达 | 部分完成 | `FANREN_ALERT_WEBHOOK` 与可选的 `FANREN_ALERT_ESCALATION_WEBHOOK`。退避 0/30/90/210 秒，两次失败或满 2 分钟后升级。确认体必须是 `{"accepted": true, "id": <告警编号>}`。五分钟窗口写入 `alert_sla:{id}`，超时打开 `alert_delivery`。`tests/test_v15_alert_delivery.py` | 真正的 HTTPS 地址。本仓库不设默认端点，未配置时告警只留在本地 |
| T7 | 部分完成 | 空库、仅昨日预检通过、今日预检失败均零新开仓：`test_t7_preflight_cold_start_opens_nothing`。既有 18 个写边界 × 50 次矩阵未改计入口径 | 信号游标、止盈、换月两腿仍不在那 900 次里面 |
| T8 | 部分完成 | 50 万 + 50 万、亏 1.2 万、赚 0.1 万，全局 1.1% 熔断仍在。快照一致也不解除熔断；另一市场 `entry_blocker` 返回全局熔断。快照不一致或总额缺失则估值失效 | 现场估值文件、签定阈值、其他市场的真实拒单回执 |
| T13 | 部分完成 | 暂停后旧开仓被拒，平仓仍成交；重启后交叉核对未通过不能恢复，勾平后恢复留回执。告警在同一时刻确认，`within_sla` 为真。`test_t13_pause_blocks_old_open_close_still_fills_and_resume_waits_for_crosscheck` | 目标机操作凭据、真实接收端、外部保护与账户余额复核 |

## 交易台 Saxo 面板（前端与后台，2026-12-12）

后台：fanren/desk/saxo_feed.py 提供只读看板与合约检索，fanren/desk/server.py 新增三条只读路由：/api/saxo、/api/saxo/instruments、/api/saxo/instrument。只复制白名单字段，账户密钥、客户端号与令牌不进入响应；金额按币种分列，Decimal 转字符串避免精度损失。券商异常按类型降级为 available=false 与短原因，20 秒缓存，不重试、不抛出、不影响 /api/snapshot 与其余面板。搜索参数限 keywords≤64、asset≤32、top≤50，非法请求返回 400。

前端：page.html 新增“Saxo 模拟”标签页与总览卡片，含总资产/现金、余额与计算可靠性、持仓、未结订单、券商声明计数与列表计数一致性、只读边界说明，以及合约检索与规格面板。不可用时按原因给出可执行提示（401 重新授权、连接拒绝查代理、缺凭据补文件）。窄屏（≤920px）下页头换行并压缩标题，宽表格在卡片内横向滚动。

实测：交易台在本机 8096 端口启动，/api/saxo 返回 available=false、reason=POST HTTP 401（SIM 授权已于 02:03 UTC 过期，refresh 亦被拒绝，需重新浏览器授权）；错误搜索与非法 uic 返回 400；页面包含面板与提示。此前 8095 端口一次性实例的 /api/saxo 在代理未运行时返回 ConnectionRefusedError，说明断链降级正常。UI 用注入桩数据（1 EUR 试用账户、MGCG7 多 2 手、0700.HK 空 300 股、1 条 Working 卖单）在 761×821 视口核对了布局、检索与规格点击，桩数据未入库、未提交。

定向用例 tests/test_desk_saxo.py 9 项：字段脱敏、跨币种不合并、坏记录报错而非归零、缺凭据降级、异常只留类型、缓存期内不重试、检索与规格投影白名单、路由 400 校验、不可用时交易台仍正常。

复跑：python -m pytest -q tests/test_desk_saxo.py

边界：这是本机交易台的只读券商面板，不等于官方回单或日终对账；当前没有有效 SIM 授权，实时数据需重新授权后才可复核。面板不能下单，也不改变交易权限。

合并核验：本面板提交已变基到集成分支 19875f3（含 PR #8–#14 的交叉核对、告警送达、研究台等改动），冲突仅 ACCEPTANCE-V1.5.md，已保留双方章节。合并后全量 **349 passed**，0 失败、0 跳过，730.95 秒（macOS / Python 3.13.12）；面板相关定向 124 项通过。推送提交 b00343d4d5e393ba3add427404c8b5037302f885。

前端细节补齐（2026-12-12 22:05 CST）：持仓表与合约检索表的“类型”列此前直接打印 Saxo 的 AssetType 枚举（ContractFutures 等），现复用已有 ASSETS 映射显示中文，原始枚举保留在 title 属性中以便追溯，未改变任何字段投影或脱敏规则。改动仅 fanren/desk/page.html，提交 0c54bfd471f657078f326e2d0f71562720868a5e，已推送 codex/fanren-v1.5，本地与远端 SHA 一致。

渲染核对：本机 8098 以演示数据启动（页头“演示数据”徽标可见），注入 1 个 EUR 试用账户、MGCG7 多 2 手与 HSIG7 空 1 手、1 条 Working 买单，761×821 视口下确认持仓/未结订单/余额/检索各表列对齐、类型显示为“期货”、负数量为绿色（按境内习惯下跌色）。首次改动曾误删单元格包裹标签导致表头串列，已在提交前修正并重新截屏确认。

接口校验复核：keywords 超过 64 字符、asset 超过 32 字符均返回 400；检索与规格在无效令牌下返回 available=false、reason=POST HTTP 401，页面按 401 给出重新授权提示，不重试、不影响其他面板。

全量回归：提交 0c54bfd 上 python -m pytest -q tests 得 **349 passed**，0 失败、0 跳过，704.74 秒（macOS / Python 3.13.12）。

边界：实时数据仍缺有效 SIM 令牌（旧令牌 02:03 UTC 过期，refresh 被拒且运营商把 gateway.saxobank.com 解析到 block.centrin.net.id），需重新 PKCE 授权并起 1080 SOCKS5 隧道后才能复核真实账户；本机演示数据不是券商返回。
