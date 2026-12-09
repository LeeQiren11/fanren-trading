# 凡人修仙交易系统：服务器首次部署（给 WorkBuddy）

请你在我的新服务器上部署“凡人修仙交易系统”。这台服务器是腾讯云轻量香港、Ubuntu 24.04，**和币圈魔爪系统的 Vultr 服务器完全无关，不要登录、不要改动那台**。我会把新服务器的 IP 和 root 密码单独告诉你。

要求：
- 每一步执行后把输出给我看；出错就停下，把报错原样给我，不要自己改代码或跳过测试。
- 不要把任何密码、密钥贴到聊天以外的地方；不要开放 22 以外的端口。
- 本系统只做模拟盘。

## 第 1 步：登录并检查
```
ssh root@<服务器IP>
. /etc/os-release && echo $PRETTY_NAME && nproc && free -m && df -h /
```

## 第 2 步：给服务器一把只读的仓库钥匙（部署密钥）
仓库是私有的。在服务器上执行：
```
ssh-keygen -t ed25519 -f /root/.ssh/fanren_deploy -N "" -C fanren-server
cat /root/.ssh/fanren_deploy.pub
cat >> /root/.ssh/config <<'CFG'
Host github-fanren
  HostName github.com
  User git
  IdentityFile /root/.ssh/fanren_deploy
  IdentitiesOnly yes
CFG
chmod 600 /root/.ssh/config
```
把 `cat` 出来的那一行公钥给我。我会在 GitHub 仓库 LeeQiren11/fanren-trading → Settings → Deploy keys → Add deploy key 里粘贴（**不勾**“Allow write access”）。等我说“加好了”再继续。

## 第 3 步：拉代码
```
mkdir -p /opt/fanren
ssh -o StrictHostKeyChecking=accept-new -T github-fanren || true
git clone git@github-fanren:LeeQiren11/fanren-trading.git /opt/fanren/app
cd /opt/fanren/app && git checkout main && git log --oneline -1
```

## 第 4 步：安装
```
bash /opt/fanren/app/deploy/install.sh --unattended
```
最后应看到“交易台正常”和“完成。版本 xxxxxxx”。

## 第 5 步：复验（只读）
```
bash /opt/fanren/app/deploy/verify.sh
```
把从“== 凡人修仙交易系统 复验”到“== 结束 ==”的整段输出原样给我。

## 第 6 步：告诉我怎么在 Mac 上打开交易台
在我的 Mac 终端里保持这条命令运行（关掉就断开）：
```
ssh -N -L 8090:127.0.0.1:8090 root@<服务器IP>
```
然后浏览器打开 http://localhost:8090 （商务主题 http://localhost:8090/biz）。

---

# 以后更新服务器（代码有新版本时）
```
ssh root@<服务器IP>
cd /opt/fanren/app && git pull --ff-only && git log --oneline -1
bash deploy/install.sh --unattended
bash deploy/verify.sh
```
把 verify 的整段输出原样给我。安装脚本可以重复执行，不会删数据。
