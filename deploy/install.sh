#!/usr/bin/env bash
# 凡人修仙交易系统 服务器安装 / 更新（Ubuntu 24.04，root 运行，可重复执行）
#   bash deploy/install.sh --unattended
# 代码目录 /opt/fanren/app，数据 /opt/fanren/data，虚拟环境 /opt/fanren/venv。
# 交易台只监听 127.0.0.1:8090，经 SSH 隧道访问；不开放任何新端口。
set -euo pipefail

APP=/opt/fanren/app
DATA=/opt/fanren/data
VENV=/opt/fanren/venv
SVC_USER=fanren
PORT=${FANREN_DESK_PORT:-8090}

say() { printf '\n==> %s\n' "$*"; }
[ "$(id -u)" -eq 0 ] || { echo "请用 root 运行"; exit 1; }
[ -f "$APP/pyproject.toml" ] || { echo "找不到 $APP/pyproject.toml：先把仓库克隆到 $APP"; exit 1; }
. /etc/os-release
[ "${VERSION_ID:-}" = "24.04" ] || echo "提示：只在 Ubuntu 24.04 上测过，当前 ${PRETTY_NAME:-未知}"

say "系统软件"
export DEBIAN_FRONTEND=noninteractive
apt-get update -q
apt-get install -y -q python3 python3-venv python3-pip git sqlite3 ufw curl ca-certificates

say "运行用户与目录"
id -u "$SVC_USER" >/dev/null 2>&1 || useradd --system --home /opt/fanren --shell /usr/sbin/nologin "$SVC_USER"
mkdir -p "$DATA" "$DATA/backup" /opt/fanren/logs
chown -R "$SVC_USER:$SVC_USER" "$DATA" /opt/fanren/logs
chmod 750 "$DATA"
git config --global --add safe.directory "$APP" || true

say "Python 虚拟环境"
[ -x "$VENV/bin/python" ] || python3 -m venv "$VENV"
"$VENV/bin/pip" install -q --upgrade pip
"$VENV/bin/pip" install -q -e "$APP[dev]"

say "数据库（已存在则只补表，不删数据）"
"$APP/deploy/app_perms.sh"
sudo -u "$SVC_USER" env PYTHONPATH="$APP" "$VENV/bin/python" -c \
  "from fanren.store import Store; Store('$DATA/fanren.db'); print('ok')"

say "自检测试"
( cd "$APP" && "$VENV/bin/python" -m pytest -q ) || { echo "测试没通过，停止安装"; exit 1; }

say "交易台服务"
cat > /etc/systemd/system/fanren-desk.service <<UNIT
[Unit]
Description=凡人修仙交易系统 交易台（只看，127.0.0.1:$PORT）
After=network-online.target

[Service]
User=$SVC_USER
WorkingDirectory=$APP
ExecStart=$VENV/bin/python -m fanren.desk.server --db $DATA/fanren.db --port $PORT
Restart=always
RestartSec=5
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=true
ReadWritePaths=$DATA /opt/fanren/logs
PrivateTmp=true

[Install]
WantedBy=multi-user.target
UNIT

say "交易服务（期货整点检查、每日任务）"
cat > /etc/systemd/system/fanren-runner.service <<UNIT
[Unit]
Description=凡人修仙交易系统 交易服务（只做模拟盘）
After=network-online.target

[Service]
User=$SVC_USER
WorkingDirectory=$APP
Environment=FANREN_SECRETS=$DATA/secrets.json
ExecStart=$VENV/bin/python -m fanren.run --db $DATA/fanren.db
Restart=always
RestartSec=30
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=true
ReadWritePaths=$DATA /opt/fanren/logs
PrivateTmp=true
MemoryMax=1500M

[Install]
WantedBy=multi-user.target
UNIT

say "设置页（127.0.0.1:8091，填 AI 中转站密钥）"
cat > /etc/systemd/system/fanren-settings.service <<UNIT
[Unit]
Description=凡人修仙交易系统 设置页（只监听本机 8091）
After=network-online.target

[Service]
User=$SVC_USER
WorkingDirectory=$APP
Environment=FANREN_SECRETS=$DATA/secrets.json
ExecStart=$VENV/bin/python -m fanren.desk.settings --db $DATA/fanren.db --port 8091
Restart=always
RestartSec=5
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=true
ReadWritePaths=$DATA
PrivateTmp=true

[Install]
WantedBy=multi-user.target
UNIT

for worker in council alerts; do
  module=fanren.alerts
  if [ "$worker" = council ]; then module=fanren.ai.council; fi
  cat > "/etc/systemd/system/fanren-$worker.service" <<UNIT
[Unit]
Description=Fanren $worker
After=network-online.target

[Service]
User=$SVC_USER
WorkingDirectory=$APP
Environment=FANREN_SECRETS=$DATA/secrets.json
EnvironmentFile=-/etc/fanren/$worker.env
ExecStart=$VENV/bin/python -m $module --db $DATA/fanren.db
Restart=on-failure
RestartSec=10
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=true
ReadWritePaths=$DATA
PrivateTmp=true

[Install]
WantedBy=multi-user.target
UNIT
done

say "每日数据库备份（保留 14 天）"
cat > /etc/systemd/system/fanren-backup.service <<UNIT
[Unit]
Description=凡人修仙交易系统 数据库备份

[Service]
Type=oneshot
User=$SVC_USER
ExecStart=/bin/sh $APP/deploy/backup.sh
UNIT
cat > /etc/systemd/system/fanren-backup.timer <<UNIT
[Unit]
Description=每天 UTC 20:30 备份（A股/港股收盘后、美股盘中前）

[Timer]
OnCalendar=*-*-* 20:30:00 UTC
Persistent=true

[Install]
WantedBy=timers.target
UNIT

systemctl daemon-reload
systemctl enable --now fanren-backup.timer >/dev/null
systemctl enable fanren-council.service fanren-alerts.service fanren-desk.service fanren-runner.service fanren-settings.service >/dev/null
systemctl restart fanren-council.service fanren-alerts.service fanren-desk.service fanren-runner.service fanren-settings.service

say "防火墙：只放行 SSH"
ufw_status=$(LC_ALL=C ufw status)
if [[ "$ufw_status" == "Status: active"* ]]; then
  say "沿用当前启用的 UFW 规则"
elif [[ "$ufw_status" == "Status: inactive" ]]; then
  ufw allow OpenSSH >/dev/null
  ufw --force enable >/dev/null
else
  echo "无法识别 UFW 状态，停止配置防火墙" >&2
  exit 1
fi

say "检查交易台"
for i in 1 2 3 4 5 6 7 8 9 10; do
  curl -fs "http://127.0.0.1:$PORT/healthz" >/dev/null && break
  sleep 1
done
curl -fs "http://127.0.0.1:$PORT/healthz" >/dev/null && echo "交易台正常：127.0.0.1:$PORT" || { journalctl -u fanren-desk -n 30 --no-pager; exit 1; }

say "完成。版本 $(git -C "$APP" rev-parse --short HEAD)"
