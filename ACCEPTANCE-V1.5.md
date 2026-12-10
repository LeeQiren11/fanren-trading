# V1.5 分批验收记录（非放行单）

隔离环境：macOS、Python 3.13.12、SQLite 磁盘临时库。基于 main `3902147a351d93417d6e32eaac81bc9c74f35ca9`。手册指定的 Python 3.12 / Ubuntu 回归仍待执行。固定行情仅用于本地验收。

在仓库根目录用 `python -m pytest -q` 运行全部测试。下表命令省略 `python -m pytest -q` 前缀；“—”表示尚无本批验收命令，不是跳过后通过。

|手册条款|实现文件|测试命令|实际结果|剩余依赖|
|---|---|---|---|---|
|T1 断线重连|—|—|未验收|回放网关、外部真值|
|T2 超时查单|fanren/trading/futures_desk.py|tests/test_v15_restart.py|模拟委托稳定编号随队列原子落盘，成交后和重启后重提同一意图均不重复入队|未知状态和外部权威查单未验收|
|T3 部分成交|fanren/trading/futures_desk.py|tests/test_v15_restart.py|国内期货影子账：两手委托按四根单手成交量先买 1+1、再卖 1+1；每次关闭重开数据库并重复运行，核对队列、保护量与逐笔成交|模拟委托未冻结资金，保护退出仍整仓等待；非券商回单|
|T4 重复乱序|—|—|未验收|执行编号与去重|
|T5 撤成竞态|—|—|未验收|两种顺序的独立终态账|
|T6 数据故障|fanren/trading/futures_desk.py|tests/test_v15_feed_outage.py|信号源失败时旧开仓队列被移除；独立合约源仍可用则保护退出照常；两源均失败不虚构平仓，重复执行无重复成交|陈旧行情与按日历容差、独立告警送达仍未验收|
|T7 冷启动|fanren/trading/futures_desk.py|tests/test_v15_crash_matrix.py|11 个边界 × 50 次退出；开仓、队列平仓和止损均重开同一 SQLite 库，重放两轮后与无中断记录一致|影子账直接预置委托；尚非从策略决策到日终对账；信号消费、换月及旧库损坏保护需另验|
|T8 熔断|fanren/core/portfolio.py、fanren/trading/futures_desk.py|tests/test_v15_portfolio.py|固定双账户输入，组合损失 1.1%，单市场反例及缺汇率输入均有断言；重启反弹后旧开仓受阻|调度端自动采集五插件一致切点估值、资金划转、授权恢复尚待验证|
|T9 AI 权限|fanren/ai|—|未验收|四席异步、迟到与超限|
|T10 可成交性|fanren/core/matcher.py、fanren/trading/futures_desk.py|tests/test_v15_protective_exit.py|零量、跌停封板和不足整仓的量均不记止损成交；重启并反弹后仍执行已触发退出|部分成交分配、真实月份和其他 T10 边界仍待验收|
|T11 额度减仓|fanren/core/risk.py|tests/test_core.py|核心测试 20 项通过：熔断时仅合法减仓豁免；空仓、同向、超净仓、非正数量与 T+1 锁仓均被拒绝|在途预留、并发委托及全调度链仍待验证|
|T12 研究及市场|fanren/research、fanren/markets|—|未完整验收|各市场正常调度及独立对账、有效影子会话|
|T13 暂停恢复|—|—|未验收|独立鉴权、回执、告警|
|T14 离线保护|—|—|未验收|目标账户、官方仿真保护回单|
|T15 迁移回退|deploy|—|未验收|重复迁移、异目录恢复、单引擎切换|

## 换月分腿顺序

`python -m pytest -q tests/test_v15_roll_sequence.py`：旧合约两手遇零量及两次单手成交，每周期关闭重开数据库；新合约必须等旧仓完全退出后下一根行情才成交，不能使用旧仓退出前的新合约历史行情补填。两腿分别计费。本地影子账用例，不等同券商移仓验收。

## 旧库重启的保护差异

`python -m pytest -q tests/test_v15_cold_start.py`。分别制造净仓无保护、保护数量偏小、方向相反、历史保护未记录数量、空仓残留保护。关闭数据库后通过 Runner.hourly 重新打开；即使本日预检成功，旧开仓队列也不能增加模拟盘风险，合法退出不受拦截。查看快照市场字段 `protection_gaps`：null 表示尚无核对结果，空列表表示该次检查没有发现数量或方向差异。此检查不是券商保护回执，也不验证冻结资金和挂单余量。

## 国内黄金正常与恢复记录

在仓库根目录分别运行 `python -m pytest -q -s 'tests/test_v15_scheduler_trace.py::test_trace_from_scheduler[normal]'` 和 `python -m pytest -q -s 'tests/test_v15_scheduler_trace.py::test_trace_from_scheduler[restart]'`。均走 Runner.hourly → 国内黄金 Donchian 影子策略 → 实际月份 au2702 → 委托 → 成交 → 保护退出 → 固定外部预期对照。开仓 603 × 2、平仓 590 × 2、两侧手续费各 20 元；重放账本权益 2,973,960 元，末仓为零。按 decision_id 查询 decision_fills 和 trade_reconciliation。恢复样本在写入成交后真实退出，再从同一磁盘库继续。固定对账单由测试提供，不是券商回单；覆盖单笔核账，不代表已接通账户级日终外部对账任务。

T7 样本：国内黄金具体月份 au2702，固定 600 元、80 手成交量；预期先买 2 手，再卖 2 手。子进程通过连接专属 SQLite AFTER 触发器在行变更后 `os._exit(73)`，父进程验证退出码和重开后的状态。未使用生产账户、数据库或密钥。四周观测、券商回单、实盘业绩均未取得。
