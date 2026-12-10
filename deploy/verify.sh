#!/usr/bin/env bash
# 只读复验：不改任何东西。把整段输出原样贴回给 Claude。
APP=/opt/fanren/app; DATA=/opt/fanren/data; VENV=/opt/fanren/venv; PORT=${FANREN_DESK_PORT:-8090}
echo "== 凡人修仙交易系统 复验 $(date -u '+%F %T') UTC =="
echo "系统: $(. /etc/os-release; echo "$PRETTY_NAME") / $(nproc) 核 / $(free -m | awk '/Mem/{print $2}') MB 内存"
echo "磁盘: $(df -h /opt | awk 'NR==2{print $4" 可用 / "$2}')"
echo "版本: $(git -C "$APP" rev-parse --short HEAD 2>/dev/null) 分支 $(git -C "$APP" rev-parse --abbrev-ref HEAD 2>/dev/null)"
echo "Python: $($VENV/bin/python -V 2>&1)"
echo "交易台服务: $(systemctl is-active fanren-desk) / 开机自启 $(systemctl is-enabled fanren-desk 2>&1)"
echo "交易服务: $(systemctl is-active fanren-runner) / 开机自启 $(systemctl is-enabled fanren-runner 2>&1)"
echo "设置页: $(systemctl is-active fanren-settings)；AI 已配置: $([ -s $DATA/secrets.json ] && echo 是 || echo 否)；今日 AI 调用: $(sqlite3 "$DATA/fanren.db" "SELECT count(*)||' 次，失败 '||sum(ok=0) FROM ai_calls WHERE day=date('now')" 2>/dev/null)"
echo "整点检查:"; for m in futures_cn comex; do echo "  $m: $(sqlite3 "$DATA/fanren.db" "SELECT v FROM kv WHERE k='cycle:$m'" 2>/dev/null | cut -c1-300)"; done
echo "主力合约:"; sqlite3 "$DATA/fanren.db" "SELECT k, json_extract(v,'$.main') FROM kv WHERE k LIKE 'roll:%'" 2>/dev/null | sed 's/^/  /'
echo "小时线条数:"; sqlite3 "$DATA/fanren.db" "SELECT market, symbol, period, count(*), max(ts) FROM ibars GROUP BY 1,2,3" 2>/dev/null | sed 's/^/  /'
echo "今日任务:"; sqlite3 "$DATA/fanren.db" "SELECT job, status, substr(detail,1,120) FROM job_runs WHERE run_day >= date('now','-1 day') ORDER BY job" 2>/dev/null | sed 's/^/  /'
echo "决策日志(最近 8 条):"; sqlite3 "$DATA/fanren.db" "SELECT ts, market, setup, symbol, action, mode, substr(reason,1,60) FROM decisions ORDER BY id DESC LIMIT 8" 2>/dev/null | sed 's/^/  /'
echo "成交笔数:"; sqlite3 "$DATA/fanren.db" "SELECT market, mode, count(*) FROM fills GROUP BY 1,2" 2>/dev/null | sed 's/^/  /'
echo "备份定时: $(systemctl is-active fanren-backup.timer)；最近备份 $(ls -1t $DATA/backup 2>/dev/null | head -1)"
echo "healthz: $(curl -fs http://127.0.0.1:$PORT/healthz || echo 失败)"
echo "监听地址:"; ss -ltnp 2>/dev/null | awk -v p=":$PORT" '$4 ~ p {print "  "$4}'
echo "防火墙: $(ufw status 2>/dev/null | head -1)"
echo "数据库表:"; sqlite3 "$DATA/fanren.db" "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name" 2>&1 | sed 's/^/  /'
echo "快照:"; curl -fs --compressed http://127.0.0.1:$PORT/api/snapshot | "$VENV/bin/python" -c \
  'import json,sys; s=json.load(sys.stdin); print("  ", s["mode"], "演示" if s.get("demo") else "真实", [m["id"]+("开" if m["open"] else "休") for d in s["desks"] for m in d["markets"]])' 2>&1
echo "测试:"; (cd "$APP" && "$VENV/bin/python" -m pytest -q 2>&1 | tail -2)
echo "最近日志:"; journalctl -u fanren-desk -u fanren-runner -n 8 --no-pager 2>&1 | sed 's/^/  /'
echo "== 结束 =="
