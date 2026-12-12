#!/usr/bin/env bash
# Fix the application tree's ownership and modes after any checkout (install or code update),
# then prove the service user can import the modules it runs.
# Background: a deploy once left run.py unreadable by the fanren user and the services failed to start.
# Usage: deploy/app_perms.sh            (from install.sh, or by hand after `git reset --hard <SHA>`)
set -euo pipefail
umask 022
APP=${APP:-/opt/fanren/app}
VENV=${VENV:-/opt/fanren/venv}
SVC_USER=${SVC_USER:-fanren}

[ -d "$APP/.git" ] || { echo "PERMS_FAIL: $APP is not a git checkout"; exit 1; }
chown -R "root:$SVC_USER" "$APP"
chmod -R u=rwX,g=rX,o=rX "$APP"

bad=$(find "$APP" -path "$APP/.git" -prune -o \( ! -group "$SVC_USER" -o ! -perm -g=r \) -print | head -5)
if [ -n "$bad" ]; then
  echo "PERMS_FAIL: entries not readable by group $SVC_USER:"
  echo "$bad"
  exit 1
fi

(cd "$APP" && sudo -u "$SVC_USER" "$VENV/bin/python" -c \
  'import fanren.alerts, fanren.desk.server, fanren.desk.settings, fanren.run; print("IMPORT_OK")')
echo "PERMS_OK $(git -C "$APP" rev-parse --short HEAD)"
