#!/bin/bash
# Refresh Duck.ai proxy pool; restart the pool only when it was updated.
LOG=/var/log/duckapi-refresh.log
ts=$(date -u +%FT%TZ)
if /opt/duckapi/.venv/bin/python /opt/duckapi/proxy_refresh.py >> "$LOG" 2>&1; then
  echo "[refresh $ts] pool updated -> restarting duckapi-pool" >> "$LOG"
  systemctl restart duckapi-pool
else
  rc=$?
  echo "[refresh $ts] pool not updated (rc=$rc) -> keeping current instances" >> "$LOG"
fi
