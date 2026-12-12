#!/usr/bin/env bash
# Backup restore drill (handbook V1.5 §7 / §12.1 P0-3). READ-ONLY for production.
# Restores a backup into a throwaway directory, checks it against the live database, and deletes the
# throwaway copy. Never writes to /opt/fanren/data and never stops a service.
#
# Usage:  deploy/restore_drill.sh /opt/fanren/data/backup/fanren-YYYY-MM-DD.db
#         deploy/restore_drill.sh /opt/fanren/deploy-backup-<stamp>/fanren.db
# The source compared against is the live DB, so run it right after a backup; a live DB that has
# moved on since the backup will show differences in newer rows. Use --backup-vs-backup to compare the
# backup with itself after restore instead.
set -euo pipefail
BACKUP=${1:?"usage: $0 BACKUP_DB [--backup-vs-backup]"}
MODE=${2:-live}
LIVE=${LIVE_DB:-/opt/fanren/data/fanren.db}
APP=${APP:-/opt/fanren/app}
VENV=${VENV:-/opt/fanren/venv}

[ -f "$BACKUP" ] || { echo "DRILL_FAIL: no backup file $BACKUP"; exit 1; }
WORK=$(mktemp -d /tmp/fanren-restore-XXXXXX)
trap 'rm -rf "$WORK"' EXIT
chmod 700 "$WORK"

# 1. Restore: copy the backup's file bytes with SQLite's own backup API, into the throwaway dir.
"$VENV/bin/python" -I - "$BACKUP" "$WORK/restored.db" <<'PY'
import sqlite3, sys
src = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True)
dst = sqlite3.connect(sys.argv[2])
src.backup(dst)
dst.close(); src.close()
PY
echo "RESTORED_TO_TMP $(stat -c %s "$WORK/restored.db") bytes"

# 2. Integrity of the restored copy.
ic=$("$VENV/bin/python" -I -c 'import sqlite3,sys; print(sqlite3.connect(sys.argv[1]).execute("PRAGMA integrity_check").fetchone()[0])' "$WORK/restored.db")
echo "INTEGRITY $ic"
[ "$ic" = "ok" ] || { echo "DRILL_FAIL: integrity_check not ok"; exit 1; }

# 3. Reconcile against the reference copy.
if [ "$MODE" = "--backup-vs-backup" ]; then
  REF="$BACKUP"
else
  REF="$LIVE"
fi
cd "$APP"
"$VENV/bin/python" -m fanren.ops.restore_check "$REF" "$WORK/restored.db"
echo "DRILL_DONE (throwaway copy removed)"
