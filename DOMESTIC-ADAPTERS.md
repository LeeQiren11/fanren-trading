# 国内交易适配器接入契约 v0.1（V1.5 补充）

状态：设计预留，未接外部账户、未验收、不得发送真实订单。2026-12-12。

## 1. 路线决定与边界

- 国内期货首选路线：支持 CTP 的期货公司，先接其认可的仿真环境；SimNow 用于接口开发验证。并未指定开户期货公司，也不保证任何账户获准使用 API。
- 境内证券首选候选：券商提供的 MiniQMT + XtQuant（xtdata 行情、xttrader 交易）。PTrade 为替代候选，待取得所选券商正式文档、运行与通信限制后确定。两者首期只实现一个，不重复建设。
- 富途作为可选境外主平台，单独适配；不能以 A 股行情权限代替真实证券交易权限。非 A 股通、北交所、ETF、可转债需逐品种确认，不默认全覆盖。
- 不把 CTP、QMT、PTrade 当作交易平台账户或券商。多 API 统一的是内部调用协议，不是资金账户、结算、保证金或授权。

## 2. 官方依据与待确认

1. SimNow 官方 https://www.simnow.com.cn/ ：上期技术提供的期货仿真平台。其官网 7×24 环境公告明确仅服务 CTP API 测试、不提供结算等其他服务。因此不能把该环境的连通性测试当成 T15 或日终结算通过。具体前置与版本以接入时官方公告为准，本文件不固化地址或 BrokerID。
2. 迅投官方知识库 https://dict.thinktrader.net/nativeApi/start_now.html ：XtQuant 基于 MiniQMT，使用前须启动 MiniQMT；xttrader 提供报单、撤单、资产/订单/成交/持仓查询及推送。页面标注更新于 2024-07-22，不能据此保证所有券商当前 SDK 版本或权限。
3. PTrade 未取得目标券商正式接口文件，所有具体函数、网络能力、沙箱限制、版本及证券范围均待确认。不得按第三方示例猜接口。

## 3. 部署结构

凡人策略/程序风控 → 持久化订单服务 → 统一网关 → CTP worker 或证券 worker → 官方柜台。

策略与 AI 只提交建议，不持有券商凭证。现有 Ubuntu 主机保留决策与账本，SDK worker 独立进程、独立最小权限。MiniQMT 若所选发行版要求 Windows，则部署独立 Windows worker，通过受控私网/加密双向认证通道与主机通信，不假设能原生运行在 Ubuntu。PTrade 若在券商托管环境运行，先确认外部通信和第三方库权限；若不允许，不通过逆向客户端或绕过限制接入。

## 4. 现有代码不能直接充当官方网关

fanren/trading/gateway.py 中 Gateway 有 identity、submit、lookup、cancel、subscribe、reports。OrderService 明确仅允许 mode=replay；这是保护，不得简单删除该判断来开启实盘。

Intent 缺少期货开平/平今/平昨、交易日、价格与有效期、账户模式、策略版本、规则版本；Execution 缺少执行时间、原币、合约乘数和执行号作用域；Report 仅有 cancelled 布尔值，不能完整表达撤单中、未知和到期。现有现金记账不能直接套用 CTP 保证金账户。

新增接口位置建议：fanren/trading/adapters/base.py（版本化协议）、ctp.py、qmt.py、ptrade.py（按需）。名称为未来规划，当前并不存在这些已完成适配器。

## 5. 统一协议 v1（字段与行为规范）

所有消息带 schema_version、message_id、gateway_id、account_ref、mode、received_at_utc。account_ref 使用内部别名，不把资金账号暴露到公共日志。金额/价格用十进制字符串，时间用带时区 UTC，交易日单列且不能以 UTC 日期推算。

|方法|输入/输出要求|失败行为|
|---|---|---|
|identity / capabilities|返回开户实体、模式、市场白名单、SDK版本、账户别名、原生保护/查单/历史范围能力|与配置不一致即禁止发送|
|resolve_instrument|稳定标的ID、交易所、具体月份、币种、乘数、tick、手数、规则生效期|资料未知只读；禁止连续线作为成交合约|
|submit_intent|client_order_id、decision_id、账户、策略哈希、动作序号、标的、方向、开平、qty、limit、TIF、expires_at、risk_decision_id|本地先持久化；发送超时进入 UNKNOWN，不按新编号重发|
|query_order|内部客户端号到柜台编号映射，返回明确状态和查单范围|未找到不是未受理；查不全保持 UNKNOWN 冻结新增风险|
|cancel_order|原订单编号、稳定撤单请求号|请求接受不是已撤；以最终回报释放未成额度|
|subscribe / recover|订阅回报及从持久化断点查询订单、成交、持仓和资金|订阅与查询去重，完成独立对账后才能恢复|
|account_snapshot|原币现金、可用/冻结/未交收、权益、保证金、持仓方向及可卖/可平量、行情切点和来源|任何必要项缺失拒绝增险，不填零伪装完整|
|reconcile|官方流水/快照或明确独立测试真值，逐项差异与销账|不得用本地账本生成自己的外部真值|

订单状态至少包含 PENDING_SEND、SENT_UNCONFIRMED、ACCEPTED、PARTIALLY_FILLED、FILLED、CANCEL_PENDING、CANCELLED、REJECTED、EXPIRED、UNKNOWN。累计成交不倒退；终态冲突进入核对，不丢弃真实迟到成交；撤单仅释放未成交余量。

客户端号生成包含模式、账户、策略版本、标的、信号时刻、动作序号。不得直接假定柜台接受 UUID。worker 将内部号映射至官方编号并持久化。执行去重键按网关、账户、交易所、交易日和官方执行号实际作用域构造，不凭习惯省字段。

## 6. CTP 专项

分别处理行情连接与交易连接、登录认证及结算确认。所需 BrokerID、前置、AppID/AuthCode 等以期货公司文档为准，秘密由操作者配置，不能提交仓库。记录登录会话编号、订单引用和柜台系统号的映射，按选定 SDK 规范核实长度、重用及重连规则。

开仓、平仓、平今、平昨必须显式建模；上海与其他市场的差异按实际规则处理。多空持仓、今昨仓不能仅用净仓替代；保证金、手续费与平今费以账户官方查询和生效版本核验。行情 TradingDay、ActionDay、夜盘跨日分别保留；连续主力仅研究，订单使用月份合约。

条件单或本地止损不等于交易所原生离线保护。能力字段 default=false，取得官方确认与两小时离线回单之前不得放行要求离线保护的真实交易。

## 7. QMT / PTrade 专项

QMT 通过官方 SDK 回调和查询接入，保存异步请求编号、柜台委托号、成交号，不假定 strategy_name 或 remark 是可靠的幂等键。断线后先核订单/成交/资金/持仓，切勿直接重报。

核对资产类型、代码后缀、手数与零股、T+1可卖量、ETF/可转债例外、涨跌停、停牌、公司行动、未交收现金及费用舍入。主机不能仅按持仓总量推算可卖量。签署股票池与产品白名单，不默认支持全部北交所或所有债券。

PTrade 适配同一内部协议，但函数名、执行频率、推送顺序和托管策略生命周期必须根据所选券商版本实现；目前只预留设计，不发布伪造 SDK。

## 8. 凭证与配置契约

建议配置字段：adapter_type、mode（replay/paper/broker_sim/live）、broker_entity、account_ref、allowed_markets、allowed_instruments、sdk_version、worker_endpoint、credential_ref、limits_version、calendar_version、statement_source、native_protection_required。这些是内部设计字段，不是声称官方 API 接受的参数。

默认 enabled=false、mode=replay；未知类型或能力拒绝启动。credential_ref 只指向本机受控秘密存储，不保存秘密本身。行情授权、交易权限、模拟权限分别验证。任何启用真实交易必须另有负责人批准，不因配置改为 live 自动获准。

## 9. 开发任务与验收

A. 取得官方文档、账户实体与版本、支持品种和权限确认。
B. 先实现只读合约/持仓/资金/订单/成交查询及字段转换，记录快照来源。
C. 对回放网关升级协议和独立账：T1断线补报、T2丢应答查单、T3十成四撤六、T4乱序重复、T5撤成竞态，两种顺序均核平。
D. 仅在官方仿真发送固定一笔委托，贯通 decision→intent→order→fill→ledger→reconciliation，核对费用/冻结/可用/保护。
E. T6/T7真实进程故障、T8持久组合熔断、T10月份与限价、T11可平和并发额度、T13鉴权暂停恢复、T14模式错配和离线保护、T15迁移切换。
F. 固定版本连续观察及独立签署，分账户/策略/网关/品种放行；券商未选定的适配器保持不可启用。

禁止以 SDK 导入成功、查询成功、测试网关通过代替官方成交/保护验收。模拟环境没有真实队列深度时需记录不确定性。风险阈值由负责人事前签定，不由适配器自行放宽。

## 10. 后续需要提供的资料（不用在聊天发秘密）

- 国内期货公司名称、账户为仿真还是正式、CTP API/终端接入许可与 SDK 发行包版本。
- 境内证券公司名称、MiniQMT/完整QMT/PTrade可用性、操作系统和运行权限。
- API支持的股票/ETF/可转债及期货合约清单、查询与推送限频、官方数据及商业使用权。
- 仿真测试申请、值班接收端、官方对账单来源、保护单能力书面说明。

尚未选定券商时，可以完成协议、回放测试、字段校验和只读适配骨架；不能承诺官方联调工期、开户资金门槛或支持全部产品。
