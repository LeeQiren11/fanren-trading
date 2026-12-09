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
