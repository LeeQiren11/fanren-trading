#!/bin/sh
# 每日 SQLite 在线备份，保留 14 天（由 fanren-backup.timer 调用）
set -e
DATA=/opt/fanren/data
sqlite3 "$DATA/fanren.db" ".backup $DATA/backup/fanren-$(date -u +%F).db"
find "$DATA/backup" -name 'fanren-*.db' -mtime +14 -delete
