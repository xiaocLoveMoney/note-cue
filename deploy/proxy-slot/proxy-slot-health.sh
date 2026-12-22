#!/bin/sh
# 边车健康检查：只表示「防火墙已就位」，不表示代理可用。
# 应用容器 depends_on 这个健康状态，保证应用的第一个包发出之前出站已经被收紧；代理是否可用看 status.json。
set -u

readonly RUN_DIR="/run/proxy-slot"
readonly READY_MARKER="$RUN_DIR/firewall-ready"
readonly BACKEND_FILE="$RUN_DIR/iptables-backend"
readonly CHAIN_OUT="PSLOT_OUT"
readonly CHAIN_NAT="PSLOT_NAT"

[ -f "$READY_MARKER" ] || exit 1
read -r ipt _ <"$BACKEND_FILE" || exit 1
"$ipt" -C OUTPUT -j "$CHAIN_OUT" 2>/dev/null || exit 1
"$ipt" -t nat -C OUTPUT -j "$CHAIN_NAT" 2>/dev/null || exit 1
exit 0
