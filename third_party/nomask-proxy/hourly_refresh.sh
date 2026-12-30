#!/bin/bash
cd /opt/nomask-proxy
/opt/nomask-proxy/.venv/bin/python proxyfilter.py 150 80 12 >> /var/log/nomask-refresh.log 2>&1 || true
systemctl restart nomask-proxy
