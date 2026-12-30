#!/bin/bash
cd /opt/chatgpt-proxy
/opt/chatgpt-proxy/.venv/bin/python proxyfilter.py 80 80 12 24 25 160 >> /var/log/chatgpt-refresh.log 2>&1 || true
systemctl restart chatgpt-proxy
