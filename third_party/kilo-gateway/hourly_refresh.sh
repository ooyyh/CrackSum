#!/bin/bash
cd /opt/kilo-gateway
/opt/bun/bin/bun kilo_proxyfilter.ts --max 120 --min 10 --conc 80 --timeout 12000 >> /var/log/kilo-refresh.log 2>&1 || true
systemctl restart kilo-gateway
