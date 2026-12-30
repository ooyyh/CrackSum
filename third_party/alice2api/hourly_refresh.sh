#!/bin/bash
# Refresh Alice proxy pool; restart only when the pool was updated.
LOG=/var/log/alice2api-refresh.log
ts=$(date -u +%FT%TZ)
if /opt/alice2api/.venv/bin/python /opt/alice2api/proxyfilter.py --max 40 --min 3 >> "$LOG" 2>&1; then
  echo "[refresh $ts] pool updated -> restarting alice2api" >> "$LOG"
  systemctl restart alice2api
else
  rc=$?
  echo "[refresh $ts] pool not updated (rc=$rc) -> keeping current pool" >> "$LOG"
fi
