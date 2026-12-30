#!/bin/bash
cd /opt/faceb-proxy
/opt/faceb-proxy/.venv/bin/python proxyfilter.py 120 80 18 >> /var/log/faceb-refresh.log 2>&1 || true
systemctl restart faceb-proxy
