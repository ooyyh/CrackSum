#!/bin/bash
set -e
cd /opt/glm-zai-2api
/opt/glm-zai-2api/.venv/bin/python proxy_refresh.py >> /var/log/glm-zai-2api-refresh.log 2>&1 || true
systemctl restart glm-zai-2api
