# 外部仓库评估（2026-12-13）

jay 指定的三个来源，逐个看了代码、许可证和数据条款。结论：只接两样，其余只借思路或不接。

| 仓库 | 许可证 | 做什么 | 结论 |
|---|---|---|---|
| Hithink-Tech-Org/ThsFund-Skill | MIT（自带 SDK 安装包未写许可证，含使用统计上报） | 同花顺爱基金场外基金买卖，需同花顺 App 授权，会下真实订单 | 不接：不是行情数据，凡人修仙不做场外基金，且涉及真钱 |
| Hithink-Tech-Org/Financial-API（同上组织，数据端） | 客户端 MIT；数据需账号 + API Key，价格与商用条款未在仓库公开 | A 股日线/快照/涨停统计/龙虎榜/复权因子，期货日线/持仓/仓单/基差，交易日历，全 A 十年日线包；无分钟线、无港美股行情 | 已接：fanren/research/ths_finance.py，只做研究，默认关闭 |
| simonlin1212/Vibe-Research | MIT（回测引擎来自 HKUDS/Vibe-Trading，MIT） | A/港/美股投研工作台，168 个数据端点，多为腾讯/新浪/东财/baostock 公开网页接口 | 已接：数字出处闸门（fanren/ai/numgate.py）。数据端点只适合研究，不能作为对外销售产品的数据来源 |
| mattpocock/skills、affaan-m/ECC | MIT | AI 编程助手技能包 | 开发工具，不进系统 |
| multica-ai/andrej-karpathy-skills | 无许可证 | 一份防止模型瞎编的 CLAUDE.md | 只借思路（已由数字闸门落实同类约束） |
| paperclipai/paperclip | MIT | AI 智能体组织架构 + 目标与成本面板 | 借思路给团队页面（属于 #15/#16 的范围） |
| thedotmack/claude-mem | Apache-2.0 | 编程智能体跨会话记忆 | 开发工具，不进系统 |
| morluto/rea、hugohe3/ppt-master | MIT | 拆解 App 功能、文档转 PPT | 无关 |
| debpalash/VoiceStudio | AGPL-3.0 | 声音克隆与配音 | 无关，且 AGPL 不能并入 |
| bilawalsidhu/gods-eye-view | 代码 MIT；不少数据源仅限非商用 | 卫星视角看航班、船只、地震 | 以后给地缘研判组参考；USGS 地震数据属公有领域可用，其余数据源须逐个核条款 |
| cathrynlavery/diagram-design | MIT | 一句话画图 | 可给思维导图式团队图参考（交易台改版线程负责） |

## 启用同花顺金融数据的步骤（需要 jay 操作）

1. 在同花顺金融数据官网注册账号，确认价格、调用额度、能否用于以后对外销售的产品。
2. 在服务器上设置环境变量 `HITHINK_FINANCE_API_KEY`（不写进任何配置文件）。
3. 在 config/research.toml 加：

```toml
[sources.ths_finance]
licence = "同花顺金融数据（客户端 MIT；数据条款见账号）"
enabled = true
research_only = true
```

行情清洗站（PR #17）合并后，这些日线先过清洗站检查和分级，再给研究使用。
