# 凡人修仙交易系统：设默认分支为 main + 部署到新服务器（给 WorkBuddy）

仓库 LeeQiren11/fanren-trading 现在已经是**公开**的，拉代码不需要任何授权或部署密钥。
服务器是腾讯云轻量香港（Ubuntu 24.04），和币圈魔爪系统的 Vultr 服务器无关，**不要登录、不要改动那台**。

规则：每一步执行后把输出给我看；出错就停下把报错原样给我，不要自己改代码、不要跳过测试；不开放 22 以外的端口；本系统只做模拟盘。

## 第 A 步：把仓库默认分支改成 main（在你自己这边做，用你已有的 GitHub 授权）
```
gh api -X PATCH repos/LeeQiren11/fanren-trading -f default_branch=main --jq .default_branch
```
- 输出 `main` 就成功。
- 如果返回 403/404（授权没有管理权限），**不要反复重新授权**，告诉我“默认分支没改成，需要手动改”，然后直接继续第 B 步。这一步不影响部署。

## 第 B 步：登录服务器并检查
```
ssh root@<服务器IP>
. /etc/os-release && echo $PRETTY_NAME && nproc && free -m && df -h /
```

## 第 C 步：拉代码（公开仓库，用 HTTPS，无需密钥）
```
mkdir -p /opt/fanren
[ -d /opt/fanren/app/.git ] || git clone -b main https://github.com/LeeQiren11/fanren-trading.git /opt/fanren/app
cd /opt/fanren/app && git checkout main && git pull --ff-only && git log --oneline -1
```
之前生成的 /root/.ssh/fanren_deploy 用不上了，留着不碍事。

## 第 D 步：安装
```
bash /opt/fanren/app/deploy/install.sh --unattended
```
最后应看到“交易台正常”和“完成。版本 xxxxxxx”。

## 第 E 步：复验（只读）
```
bash /opt/fanren/app/deploy/verify.sh
```
把从“== 凡人修仙交易系统 复验”到“== 结束 ==”的整段输出原样给我。

## 第 F 步：告诉我怎么在 Mac 上看交易台
在我的 Mac 终端里保持这条命令运行（关掉就断开）：
```
ssh -N -L 8090:127.0.0.1:8090 root@<服务器IP>
```
然后浏览器打开 http://localhost:8090 （商务主题 http://localhost:8090/biz）。现在还没有交易数据，页面显示“暂无权益记录”是正常的。

---
以后更新：`cd /opt/fanren/app && git pull --ff-only && bash deploy/install.sh --unattended && bash deploy/verify.sh`，把 verify 输出给我。

## V1.5 候选版本复验

按 PR 记录的完整 SHA 检出到独立目录，在临时库运行 `python -m pytest -q`。逐项证据、现场依赖和成交重放入口见仓库根目录的 `ACCEPTANCE-V1.5.md`。保留已部署的程序提交及其对应备份。生产启用前须取得目标模式的放行记录。

暂停和恢复使用本机命令 `python -m fanren.operator pause --market futures_cn --actor NAME --reason REASON --id UNIQUE_ID --db DB`。恢复时动词为 `resume`，使用另一份凭据。由管理员在 /etc/fanren/operators.json 配置每位操作者 pause、resume 令牌各自的 SHA-256 十六进制摘要，只授予所需操作，限制文件写权限。原令牌由命令交互读取。恢复人工暂停后其他熔断仍按其范围生效。

若运行自撮合期货模拟盘，在 config/paper.toml 的 futures 节配置负责人确认的 valuation_max_age_seconds、max_leverage、orders_per_hour、orders_per_day，在 config/risk.toml 的 limits 节配置 max_drawdown。portfolio.accounts 按账户列出 [市场, 原币]。估值源以原子文件替换更新数据目录中的 portfolio-marks.json。cut 为 UTC 切点，opening、current 各含完整账户集合，每行字段为 account、market、currency、equity、rate、at、source，可附 external_cny 和 internal_cny。opening 使用 UTC 当日零点；各金额、汇率用十进制字符串。当前原价及汇率不足时暂停新增风险。

当日独立对账文件放在数据目录 statements/市场/YYYY-MM-DD/ 下。每个 JSON 文件填写 market、day、mode、tag、source、fills，各成交按发生顺序写 [合约, 方向, 数量, 原价, 费用]。空数组仅用于明确核实的无成交账户。展示查询使用 /api/health/markets、/api/decisions/编号、/api/reconciliation。

升级前用 `python -m fanren.maintenance backup DB BACKUP` 保存一致性副本，用 `python -m fanren.maintenance restore BACKUP NEW_DB` 在异目录恢复，以候选版本执行两次 `python -m fanren.maintenance migrate NEW_DB`。复核净仓、保护、在途单、现金与最后成交。回退时先停止消费，保留当前账本，配对上一版本程序与备份，并核对备份后的外部执行。只有账实核平后再恢复消费。禁止对正在写入的 DB 原地覆盖。

fanren-alerts 每 30 秒读取心跳、行情、保护、账差、熔断、券商只读交叉核对及未确认告警。接收端写在 /etc/fanren/alerts.env：`FANREN_ALERT_WEBHOOK` 为主通道，`FANREN_ALERT_ESCALATION_WEBHOOK` 为另一条 HTTPS。两条都不能带用户名或密码。请求带幂等编号。接收端须返回 `{"accepted": true, "id": <告警编号>}`，否则不算送达。主通道按 0、30、90、210 秒退避；两次失败或满两分钟后改走升级通道。自打开至确认超过五分钟记为超时，并另开一条“告警未确认”事件。未配置地址时告警只留在本机。fanren-council 独立消费已冻结的研究证据，按 decision_id 查询模型、提示词版本、观点及有效期。

Saxo 只读交叉核对默认关闭。负责人要启用时，在 paper.toml 增加 `portfolio.broker_crosscheck`（`snapshot`、`tolerance`、按账户的 `links`），并把红acted 快照放到数据目录。生成命令（在已有 SIM 令牌的机器上，不在仓库里写令牌）：

```bash
FANREN_SAXO_PROXY=socks5h://127.0.0.1:1080 python -m fanren.trading.saxo snapshot --out data/saxo-snapshot.json
```

该文件只用于和本地估值、纸面账交叉核对。它不是券商确认，不是日终对账，也不表示已获交易权限。缺金额、缺笔数或 CalculationReliability 不是 Ok 时，新开仓保持关闭。
