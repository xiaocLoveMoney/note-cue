#!/bin/bash
# 代理槽位边车入口（Debian 镜像里的 bash；只用 POSIX 写法，printf %b 依赖 bash 的 \xHH 支持）。
#
# 应用容器与边车共用网络命名空间。边车启动即装好防火墙（先于读配置），之后轮询配置文件 egress.conf，
# 按其中显式写出的 mode 切换三种出站状态：
#   mode=direct            出站不经代理直接放行（必须显式写出，绝不是缺省或出错时的回落）；
#                          受限网段（内网、其他容器、云元数据等）仍不能主动连，回包不受影响
#   mode=proxy + proxy=URL 出站 TCP 一律 REDIRECT 到本机 redsocks，只有中继 uid 能连当前代理的 IP:端口；
#                          UDP、ICMP、IPv6 拒绝；代理不通时连接失败，不回落直连
#                          代理主机解析出的任何一个地址落在受限网段（内网、回环、云元数据等）时断网，
#                          除非另有 allow_private=1；每个探测周期重新解析并检查，防 DNS 重绑定
#   其余一切情况           没有文件、内容非法、mode 缺失或未知、代理地址无法解析：出站全部拒绝（closed）
# 每次切换都不重启应用容器；离开 direct 时，直连期间建立的连接在下一个出站包时被 RST。
# 状态原子写入 status.json，任何状态下都定期刷新其中的 checked_at（停止刷新就说明边车没在运行）；日志与 status.json 只出现 scheme://host:port，不出现账号口令。

set -u
# 配置内容会参与 for 循环的单词拆分，关掉文件名通配，防止 * 之类被展开
set -f

readonly SLOT_DIR="${PROXY_SLOT_DIR:-/proxy-slot}"
readonly CONFIG_FILE="${PROXY_SLOT_CONFIG:-$SLOT_DIR/egress.conf}"
readonly STATUS_FILE="${PROXY_SLOT_STATUS:-$SLOT_DIR/status.json}"
readonly POLL_SECONDS="${PROXY_SLOT_POLL_SECONDS:-2}"
readonly PROBE_SECONDS="${PROXY_SLOT_PROBE_SECONDS:-30}"
# 状态没变化时也按这个周期重写 status.json；要远小于 note-cue 的 SIDECAR_STALE_SECONDS（60 秒）
readonly STATUS_REFRESH_SECONDS="${PROXY_SLOT_STATUS_REFRESH_SECONDS:-10}"
readonly PROBE_TIMEOUT_SECONDS="${PROXY_SLOT_PROBE_TIMEOUT_SECONDS:-3}"
readonly PROBE_QUIT_AFTER_EOF_SECONDS=1
readonly RELAY_PORT="${PROXY_SLOT_RELAY_PORT:-12345}"
readonly RELAY_UID="${PROXY_SLOT_RELAY_UID:-61080}"
readonly RELAY_USER="proxyslot"

readonly RUN_DIR="/run/proxy-slot"
readonly RELAY_CONF="$RUN_DIR/redsocks.conf"
readonly PROBE_REQUEST_FILE="$RUN_DIR/probe.req"
readonly READY_MARKER="$RUN_DIR/firewall-ready"
readonly BACKEND_FILE="$RUN_DIR/iptables-backend"

readonly CHAIN_OUT="PSLOT_OUT"
readonly CHAIN_RELAY="PSLOT_RELAY"
readonly CHAIN_DIRECT="PSLOT_DIRECT"
readonly CHAIN_NAT="PSLOT_NAT"
readonly CHAIN_NAT_DIRECT="PSLOT_NAT_DIRECT"
# 直连期间新建的连接打上这个 conntrack 标记；离开 direct 后带标记的连接一律拒绝
readonly DIRECT_CONNMARK="0x100/0x100"

readonly MODE_DIRECT="direct"
readonly MODE_PROXY="proxy"
readonly ALLOW_PRIVATE_ON="1"
readonly BLOCKED_NETWORKS_FILE="/usr/local/share/proxy-slot/blocked-networks.txt"
readonly RESOLVE_COMMAND="/usr/local/bin/resolve-proxy-host.pl"
readonly MAX_CONFIG_BYTES=4096
readonly MAX_CREDENTIAL_BYTES=255
readonly MAX_HOST_LENGTH=253
readonly MAX_PORT=65535
readonly RELAY_START_WAIT_SECONDS=1
# HTTP 探测请求的目标域名：.invalid 是保留顶级域（RFC 2606），永远解析失败，代理不会真的连出去
readonly HTTP_PROBE_HOST="proxy-slot-probe.invalid"

IPT=""
IPT6=""
IPV6_RULES=0
# 当前生效的指纹（配置文件摘要 + 模式 / 代理解析出的 IP），变化时才重建
APPLIED_FINGERPRINT=""
RELAY_PID=""
STATE="starting"
MODE="none"
DETAIL=""
CONFIG_SHA256=""
PROXY_DISPLAY=""
LAST_PROBE_AT=0
LAST_STATUS_AT=0
SINCE_EPOCH=0

# 解析结果（parse_config 填写）
P_MODE=""
P_SCHEME=""
P_TYPE=""
P_HOST=""
P_PORT=""
P_USER=""
P_PASS=""
P_IP=""
P_ALLOW_PRIVATE=0
RESOLVE_RESULT=""
PARSE_ERROR=""

log() {
    printf '%s proxy-slot: %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*" >&2
}

now_epoch() {
    date +%s
}

# ---------------------------------------------------------------- 状态文件

write_status() {
    # write_status <state> <mode> <detail>
    new_state="$1"
    if [ "$new_state" != "$STATE" ]; then
        log "state $STATE -> $new_state${3:+ ($3)}"
        SINCE_EPOCH=$(now_epoch)
    fi
    STATE="$new_state"
    MODE="$2"
    DETAIL="$3"
    LAST_STATUS_AT=$(now_epoch)
    tmp_status="$STATUS_FILE.tmp.$$"
    # 所有字段都来自本脚本的固定文案、已校验字符集的主机名或十六进制摘要，不含引号与口令
    if ! printf '{"state":"%s","mode":"%s","detail":"%s","proxy":"%s","config_sha256":"%s","since":%s,"checked_at":%s}\n' \
        "$STATE" "$MODE" "$DETAIL" "$PROXY_DISPLAY" "$CONFIG_SHA256" "$SINCE_EPOCH" "$LAST_STATUS_AT" >"$tmp_status"; then
        log "cannot write $STATUS_FILE"
        rm -f "$tmp_status"
        return 0
    fi
    chmod 0644 "$tmp_status"
    mv -f "$tmp_status" "$STATUS_FILE" || log "cannot replace $STATUS_FILE"
}

refresh_status() {
    # 原样重写当前状态，只更新 checked_at；断网状态下 reconcile 不会重写，靠这里证明边车还在运行
    [ $(($(now_epoch) - LAST_STATUS_AT)) -ge "$STATUS_REFRESH_SECONDS" ] || return 0
    write_status "$STATE" "$MODE" "$DETAIL"
}

# ---------------------------------------------------------------- 防火墙

pick_backend() {
    # Docker 在容器网络命名空间里为内置 DNS（127.0.0.11）写的规则用哪个后端，就跟着用哪个；都看不到时优先 nft
    if iptables-legacy-save 2>/dev/null | grep -q DOCKER_OUTPUT; then
        IPT="iptables-legacy"
        IPT6="ip6tables-legacy"
        return 0
    fi
    if iptables-nft -S OUTPUT >/dev/null 2>&1; then
        IPT="iptables-nft"
        IPT6="ip6tables-nft"
        return 0
    fi
    IPT="iptables-legacy"
    IPT6="ip6tables-legacy"
}

ensure_chain() {
    tool="$1"
    table="$2"
    chain="$3"
    "$tool" -t "$table" -N "$chain" 2>/dev/null || "$tool" -t "$table" -F "$chain"
}

# filter OUTPUT 的公共骨架（IPv4 / IPv6 共用）：
#   本机地址放行 → 直连链（direct 时整链放行）→ 直连遗留连接拒绝 → 已建立连接放行 → [中继到代理] → 拒绝
install_filter_rules() {
    tool="$1"
    with_relay="$2"
    ensure_chain "$tool" filter "$CHAIN_DIRECT" || return 1
    ensure_chain "$tool" filter "$CHAIN_OUT" || return 1
    "$tool" -A "$CHAIN_OUT" -o lo -j ACCEPT || return 1
    # 被 REDIRECT 到本机中继的包在 filter 里出接口仍是 eth0，按目的地址类型放行（发往本机地址的包不会离开本机）
    "$tool" -A "$CHAIN_OUT" -m addrtype --dst-type LOCAL -j ACCEPT || return 1
    "$tool" -A "$CHAIN_OUT" -j "$CHAIN_DIRECT" || return 1
    "$tool" -A "$CHAIN_OUT" -m connmark --mark "$DIRECT_CONNMARK" -p tcp -j REJECT --reject-with tcp-reset || return 1
    "$tool" -A "$CHAIN_OUT" -m connmark --mark "$DIRECT_CONNMARK" -j REJECT || return 1
    # 入站连接的回包与中继到代理的已建立连接
    "$tool" -A "$CHAIN_OUT" -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT || return 1
    if [ "$with_relay" = "1" ]; then
        ensure_chain "$tool" filter "$CHAIN_RELAY" || return 1
        "$tool" -A "$CHAIN_OUT" -m owner --uid-owner "$RELAY_UID" -j "$CHAIN_RELAY" || return 1
    fi
    "$tool" -A "$CHAIN_OUT" -p tcp -j REJECT --reject-with tcp-reset || return 1
    "$tool" -A "$CHAIN_OUT" -j REJECT || return 1
    "$tool" -C OUTPUT -j "$CHAIN_OUT" 2>/dev/null || "$tool" -I OUTPUT 1 -j "$CHAIN_OUT" || return 1
    "$tool" -P OUTPUT DROP || return 1
}

install_ipv4_rules() {
    install_filter_rules "$IPT" 1 || return 1
    # nat：发往本机地址（含 Docker 内置 DNS 127.0.0.11 与容器自身 IP）与中继自己的连接不改写；
    # direct 时 PSLOT_NAT_DIRECT 里是 ACCEPT（不做 NAT）；其余 TCP 一律进中继。追加在 DOCKER_OUTPUT 之后。
    ensure_chain "$IPT" nat "$CHAIN_NAT_DIRECT" || return 1
    ensure_chain "$IPT" nat "$CHAIN_NAT" || return 1
    "$IPT" -t nat -A "$CHAIN_NAT" -m addrtype --dst-type LOCAL -j RETURN || return 1
    "$IPT" -t nat -A "$CHAIN_NAT" -m owner --uid-owner "$RELAY_UID" -j RETURN || return 1
    "$IPT" -t nat -A "$CHAIN_NAT" -j "$CHAIN_NAT_DIRECT" || return 1
    "$IPT" -t nat -A "$CHAIN_NAT" -p tcp -j REDIRECT --to-ports "$RELAY_PORT" || return 1
    "$IPT" -t nat -C OUTPUT -j "$CHAIN_NAT" 2>/dev/null || "$IPT" -t nat -A OUTPUT -j "$CHAIN_NAT" || return 1
}

ipv6_disabled() {
    [ ! -e /proc/net/if_inet6 ] && return 0
    [ "$(cat /proc/sys/net/ipv6/conf/all/disable_ipv6 2>/dev/null)" = "1" ]
}

install_firewall() {
    pick_backend
    if ! install_ipv4_rules; then
        log "failed to install IPv4 rules with $IPT"
        return 1
    fi
    # redsocks 只支持 IPv4：proxy / closed 下 IPv6 出站一律拒绝（REJECT 让应用快速回落到 IPv4）
    if install_filter_rules "$IPT6" 0; then
        IPV6_RULES=1
    elif ipv6_disabled; then
        log "IPv6 rules skipped: IPv6 is disabled in this network namespace"
    else
        log "failed to install IPv6 rules with $IPT6 while IPv6 is enabled"
        return 1
    fi
    printf '%s %s\n' "$IPT" "$IPT6" >"$BACKEND_FILE"
    log "firewall installed ($IPT), outbound is closed until a valid mode is configured"
}

set_relay_target() {
    # 只有中继 uid 能连当前代理的 IP:端口；参数为空时清空，中继 uid 也什么都连不了
    "$IPT" -F "$CHAIN_RELAY" || return 1
    [ -n "${1:-}" ] || return 0
    "$IPT" -A "$CHAIN_RELAY" -p tcp -d "$1" --dport "$2" -j ACCEPT
}

blocked_networks() {
    # blocked_networks 4|6：受限网段清单里该协议族的网段，每行一个
    sed -e 's/#.*//' -e 's/[[:space:]]//g' "$BLOCKED_NETWORKS_FILE" | while IFS= read -r network; do
        case "$1:$network" in
            4:*:* | *:) ;;
            4:* | 6:*:*) printf '%s\n' "$network" ;;
        esac
    done
}

reject_blocked_networks() {
    # 直连链的开头：不能主动连受限网段。只拦新连接，别的容器（note-cue）连进来的回包照常放行
    networks=$(blocked_networks "$2")
    [ -n "$networks" ] || return 1
    for network in $networks; do
        "$1" -A "$CHAIN_DIRECT" -d "$network" -m conntrack --ctstate NEW -j REJECT || return 1
    done
}

set_direct() {
    # set_direct on|off；关闭总是先做，且任何一步失败都视为错误
    "$IPT" -F "$CHAIN_DIRECT" || return 1
    "$IPT" -t nat -F "$CHAIN_NAT_DIRECT" || return 1
    if [ "$IPV6_RULES" -eq 1 ]; then
        "$IPT6" -F "$CHAIN_DIRECT" || return 1
    fi
    [ "$1" = "on" ] || return 0
    "$IPT" -t nat -A "$CHAIN_NAT_DIRECT" -j ACCEPT || return 1
    reject_blocked_networks "$IPT" 4 || return 1
    "$IPT" -A "$CHAIN_DIRECT" -m conntrack --ctstate NEW -j CONNMARK --set-xmark "$DIRECT_CONNMARK" || return 1
    "$IPT" -A "$CHAIN_DIRECT" -j ACCEPT || return 1
    if [ "$IPV6_RULES" -eq 1 ]; then
        reject_blocked_networks "$IPT6" 6 || return 1
        "$IPT6" -A "$CHAIN_DIRECT" -m conntrack --ctstate NEW -j CONNMARK --set-xmark "$DIRECT_CONNMARK" || return 1
        "$IPT6" -A "$CHAIN_DIRECT" -j ACCEPT || return 1
    fi
}

# ---------------------------------------------------------------- 配置解析

is_decimal() {
    case "$1" in
        '' | *[!0-9]*) return 1 ;;
        *) return 0 ;;
    esac
}

# 百分号解码 URL 的 userinfo；拒绝 %00、残缺的 %、原样出现的反斜杠，解码结果不得含控制字符
percent_decode() {
    raw="$1"
    case "$raw" in
        *\\*) return 1 ;;
    esac
    printf '%s' "$raw" | grep -Eq '%($|.$|[^0-9A-Fa-f]|.[^0-9A-Fa-f])' && return 1
    printf '%s' "$raw" | grep -q '%00' && return 1
    escaped=$(printf '%s' "$raw" | sed 's/%\([0-9A-Fa-f][0-9A-Fa-f]\)/\\x\1/g')
    # 末尾加哨兵字符防止命令替换吃掉结尾换行，随后去掉
    decoded=$(printf '%b_' "$escaped")
    decoded="${decoded%_}"
    if printf '%s' "$decoded" | LC_ALL=C grep -q '[[:cntrl:]]'; then
        return 1
    fi
    # grep 按行匹配看不到换行本身，单独数换行
    [ "$(printf '%s' "$decoded" | wc -l | tr -d ' ')" -eq 0 ] || return 1
    printf '%s' "$decoded"
}

byte_length() {
    printf '%s' "$1" | wc -c | tr -d ' '
}

parse_error() {
    PARSE_ERROR="$1"
    return 1
}

parse_proxy_url() {
    url="$1"
    case "$url" in
        *://*) ;;
        *) parse_error "proxy URL missing scheme" || return 1 ;;
    esac
    P_SCHEME="${url%%://*}"
    rest="${url#*://}"
    case "$P_SCHEME" in
        http) P_TYPE="http-connect" ;;
        socks5 | socks5h) P_TYPE="socks5" ;;
        *) parse_error "unsupported proxy scheme (use http, socks5 or socks5h)" || return 1 ;;
    esac

    rest="${rest%/}"
    case "$rest" in
        */* | *\?* | *\#*) parse_error "path, query or fragment not allowed in proxy URL" || return 1 ;;
    esac

    hostport="$rest"
    case "$rest" in
        *@*)
            userinfo="${rest%@*}"
            hostport="${rest##*@}"
            case "$userinfo" in
                *:*) ;;
                *) parse_error "credentials must be user:password" || return 1 ;;
            esac
            P_USER=$(percent_decode "${userinfo%%:*}") || parse_error "bad percent-encoding in user name" || return 1
            P_PASS=$(percent_decode "${userinfo#*:}") || parse_error "bad percent-encoding in password" || return 1
            [ -n "$P_USER" ] || parse_error "empty user name" || return 1
            [ -n "$P_PASS" ] || parse_error "empty password" || return 1
            [ "$(byte_length "$P_USER")" -le "$MAX_CREDENTIAL_BYTES" ] || parse_error "user name too long" || return 1
            [ "$(byte_length "$P_PASS")" -le "$MAX_CREDENTIAL_BYTES" ] || parse_error "password too long" || return 1
            ;;
    esac

    case "$hostport" in
        \[*) parse_error "IPv6 proxy address is not supported" || return 1 ;;
        *:*) ;;
        *) parse_error "proxy port is required" || return 1 ;;
    esac
    P_HOST="${hostport%:*}"
    P_PORT="${hostport##*:}"
    is_decimal "$P_PORT" || parse_error "proxy port must be a number" || return 1
    { [ "$P_PORT" -ge 1 ] && [ "$P_PORT" -le "$MAX_PORT" ]; } || parse_error "proxy port out of range" || return 1
    [ -n "$P_HOST" ] || parse_error "empty proxy host" || return 1
    [ "${#P_HOST}" -le "$MAX_HOST_LENGTH" ] || parse_error "proxy host too long" || return 1
    printf '%s' "$P_HOST" | grep -Eq '^[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?$' \
        || parse_error "invalid proxy host" || return 1
    return 0
}

# 配置文件：key=value 行，忽略空行、# 注释与每行首尾空白；只认 mode、proxy、allow_private，各最多一次。
#   mode=direct              （此时不得出现 proxy 与 allow_private）
#   mode=proxy + proxy=URL [+ allow_private=1]
# 任何不符合的内容（含缺少 mode、未知 mode、未知键、重复键、多余的键、allow_private 不是 1）都判为非法。
parse_config() {
    P_MODE=""
    P_SCHEME=""
    P_TYPE=""
    P_HOST=""
    P_PORT=""
    P_USER=""
    P_PASS=""
    P_ALLOW_PRIVATE=0
    PARSE_ERROR=""

    size=$(wc -c <"$CONFIG_FILE" | tr -d ' ')
    [ "$size" -le "$MAX_CONFIG_BYTES" ] || parse_error "config file larger than $MAX_CONFIG_BYTES bytes" || return 1
    if LC_ALL=C tr -d '\r\n\t' <"$CONFIG_FILE" | LC_ALL=C grep -q '[[:cntrl:]]'; then
        parse_error "config file contains control characters" || return 1
    fi

    lines=$(tr -d '\r' <"$CONFIG_FILE" | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//' | grep -v -e '^$' -e '^#')
    mode_value=""
    mode_seen=0
    proxy_value=""
    proxy_seen=0
    allow_private_value=""
    allow_private_seen=0
    newline='
'
    old_ifs="$IFS"
    IFS="$newline"
    for line in $lines; do
        case "$line" in
            *=*) ;;
            *) IFS="$old_ifs"; parse_error "line without '=' (expected key=value)" || return 1 ;;
        esac
        key="${line%%=*}"
        value="${line#*=}"
        # 允许等号两侧有空白
        key=$(printf '%s' "$key" | sed 's/[[:space:]]*$//')
        value=$(printf '%s' "$value" | sed 's/^[[:space:]]*//')
        case "$key" in
            mode)
                [ "$mode_seen" -eq 0 ] || { IFS="$old_ifs"; parse_error "duplicate key mode" || return 1; }
                mode_seen=1
                mode_value="$value"
                ;;
            proxy)
                [ "$proxy_seen" -eq 0 ] || { IFS="$old_ifs"; parse_error "duplicate key proxy" || return 1; }
                proxy_seen=1
                proxy_value="$value"
                ;;
            allow_private)
                [ "$allow_private_seen" -eq 0 ] \
                    || { IFS="$old_ifs"; parse_error "duplicate key allow_private" || return 1; }
                allow_private_seen=1
                allow_private_value="$value"
                ;;
            *)
                IFS="$old_ifs"
                parse_error "unknown key (only mode, proxy and allow_private are allowed)" || return 1
                ;;
        esac
    done
    IFS="$old_ifs"

    if [ "$allow_private_seen" -eq 1 ]; then
        [ "$allow_private_value" = "$ALLOW_PRIVATE_ON" ] || parse_error "allow_private must be 1 when set" || return 1
        P_ALLOW_PRIVATE=1
    fi
    [ "$mode_seen" -eq 1 ] || parse_error "mode is missing" || return 1
    case "$mode_value" in
        "$MODE_DIRECT")
            [ "$proxy_seen" -eq 0 ] || parse_error "proxy must not be set when mode=direct" || return 1
            [ "$allow_private_seen" -eq 0 ] \
                || parse_error "allow_private must not be set when mode=direct" || return 1
            P_MODE="$MODE_DIRECT"
            return 0
            ;;
        "$MODE_PROXY")
            [ "$proxy_seen" -eq 1 ] || parse_error "proxy is required when mode=proxy" || return 1
            parse_proxy_url "$proxy_value" || return 1
            P_MODE="$MODE_PROXY"
            return 0
            ;;
        *)
            parse_error "unknown mode (use direct or proxy)" || return 1
            ;;
    esac
}

# 解析一次并检查全部地址：RESOLVE_RESULT 为 ok / blocked / unresolved，ok 时 P_IP 是之后唯一使用的 IP
# （防火墙放行、redsocks 上游、探测都用它，不再解析）
resolve_proxy_host() {
    P_IP=""
    RESOLVE_RESULT="unresolved"
    if ! resolved=$("$RESOLVE_COMMAND" "$BLOCKED_NETWORKS_FILE" "$P_HOST" "$P_ALLOW_PRIVATE"); then
        log "proxy host resolver failed"
        return 0
    fi
    case "$resolved" in
        "ok "*)
            P_IP="${resolved#ok }"
            RESOLVE_RESULT="ok"
            ;;
        blocked) RESOLVE_RESULT="blocked" ;;
    esac
}

# ---------------------------------------------------------------- 中继

relay_alive() {
    [ -n "$RELAY_PID" ] && kill -0 "$RELAY_PID" 2>/dev/null
}

stop_relay() {
    if relay_alive; then
        kill "$RELAY_PID" 2>/dev/null
        wait "$RELAY_PID" 2>/dev/null
    fi
    RELAY_PID=""
}

redsocks_escape() {
    printf '%s' "$1" | sed -e 's/\\/\\\\/g' -e 's/"/\\"/g'
}

write_relay_conf() {
    old_umask=$(umask)
    umask 077
    {
        printf 'base {\n'
        printf '    log_debug = off;\n    log_info = on;\n    log = stderr;\n    daemon = off;\n'
        printf '    user = %s;\n    group = %s;\n    redirector = iptables;\n}\n' "$RELAY_USER" "$RELAY_USER"
        printf 'redsocks {\n'
        printf '    local_ip = 127.0.0.1;\n    local_port = %s;\n' "$RELAY_PORT"
        printf '    ip = %s;\n    port = %s;\n    type = %s;\n' "$P_IP" "$P_PORT" "$P_TYPE"
        if [ -n "$P_USER" ]; then
            printf '    login = "%s";\n' "$(redsocks_escape "$P_USER")"
            printf '    password = "%s";\n' "$(redsocks_escape "$P_PASS")"
        fi
        printf '}\n'
    } >"$RELAY_CONF"
    status=$?
    umask "$old_umask"
    return "$status"
}

start_relay() {
    write_relay_conf || return 1
    if ! redsocks -t -c "$RELAY_CONF" >/dev/null 2>&1; then
        log "redsocks rejected the generated config"
        return 1
    fi
    # 不用 -p：redsocks 降权后才写 pidfile，会因权限失败退出；进程号由本脚本自己记录
    redsocks -c "$RELAY_CONF" &
    RELAY_PID=$!
    sleep "$RELAY_START_WAIT_SECONDS"
    relay_alive
}

# ---------------------------------------------------------------- 探测

octal_byte() {
    # 格式串只含本函数生成的三位八进制转义（0..255），不含外部输入
    # shellcheck disable=SC2059
    printf "\\$(printf '%03o' "$1")"
}

# 以中继 uid 连代理（防火墙只放行这个 uid 到代理），把请求文件发过去，输出回包的十六进制
probe_exchange() {
    # netcat-openbsd：-w 连接与空闲超时，-q 标准输入读完后再等这么久就退出（不必等满空闲超时）
    setpriv --reuid="$RELAY_USER" --regid="$RELAY_USER" --clear-groups \
        nc -n -w "$PROBE_TIMEOUT_SECONDS" -q "$PROBE_QUIT_AFTER_EOF_SECONDS" "$P_IP" "$P_PORT" <"$PROBE_REQUEST_FILE" 2>/dev/null \
        | head -c 64 | od -An -tx1 | tr -d ' \n'
}

probe_socks5() {
    old_umask=$(umask)
    umask 077
    if [ -n "$P_USER" ]; then
        {
            printf '\005\001\002\001'
            octal_byte "$(byte_length "$P_USER")"
            printf '%s' "$P_USER"
            octal_byte "$(byte_length "$P_PASS")"
            printf '%s' "$P_PASS"
        } >"$PROBE_REQUEST_FILE"
    else
        printf '\005\001\000' >"$PROBE_REQUEST_FILE"
    fi
    umask "$old_umask"
    reply=$(probe_exchange)
    rm -f "$PROBE_REQUEST_FILE"
    case "$reply" in
        '') echo "proxy_unreachable" ;;
        0500* | 05020100*) echo "active" ;;
        05ff* | 050201*) echo "proxy_auth_failed" ;;
        0502) echo "proxy_unreachable" ;;
        *) echo "proxy_protocol_error" ;;
    esac
}

probe_http() {
    old_umask=$(umask)
    umask 077
    {
        printf 'GET http://%s/ HTTP/1.1\r\nHost: %s\r\nConnection: close\r\n' "$HTTP_PROBE_HOST" "$HTTP_PROBE_HOST"
        if [ -n "$P_USER" ]; then
            printf 'Proxy-Authorization: Basic %s\r\n' "$(printf '%s:%s' "$P_USER" "$P_PASS" | base64 -w 0)"
        fi
        printf '\r\n'
    } >"$PROBE_REQUEST_FILE"
    umask "$old_umask"
    reply=$(probe_exchange)
    rm -f "$PROBE_REQUEST_FILE"
    # "HTTP/1.x 407" 的十六进制：485454502f312e?20343037
    case "$reply" in
        '') echo "proxy_unreachable" ;;
        485454502f312e??20343037*) echo "proxy_auth_failed" ;;
        485454502f*) echo "active" ;;
        *) echo "proxy_protocol_error" ;;
    esac
}

probe_proxy() {
    LAST_PROBE_AT=$(now_epoch)
    if ! relay_alive; then
        write_status "relay_error" "$MODE_PROXY" "relay process is not running"
        return 0
    fi
    if [ "$P_TYPE" = "socks5" ]; then
        result=$(probe_socks5)
    else
        result=$(probe_http)
    fi
    case "$result" in
        active) write_status "active" "$MODE_PROXY" "" ;;
        proxy_unreachable) write_status "proxy_unreachable" "$MODE_PROXY" "cannot connect to proxy" ;;
        proxy_auth_failed) write_status "proxy_auth_failed" "$MODE_PROXY" "proxy rejected credentials or requires them" ;;
        *) write_status "proxy_protocol_error" "$MODE_PROXY" "proxy did not answer as $P_SCHEME" ;;
    esac
}

# ---------------------------------------------------------------- 主循环

hard_close() {
    # 最后手段：撤不掉直连规则时把所有非 lo 网卡关掉（入站也会断），宁可断网也不放行
    log "cannot remove direct rules, bringing down network interfaces"
    # 脚本全局 set -f 关了通配，这里用 ls；网卡名不含空白
    # shellcheck disable=SC2045
    for iface in $(ls /sys/class/net); do
        [ "$iface" = "lo" ] && continue
        ip link set "$iface" down || log "failed to bring down $iface"
    done
}

go_closed() {
    # go_closed <指纹> <state> <detail>：先撤直连、停中继、清空中继放行规则；
    # 此后应用的 TCP 被重定向到一个没人监听的本机端口，立即被拒绝
    if ! set_direct off; then
        hard_close
    fi
    stop_relay
    set_relay_target "" "" || log "failed to clear relay rule"
    P_IP=""
    APPLIED_FINGERPRINT="$1"
    write_status "$2" "none" "$3"
}

apply_direct() {
    fingerprint="$CONFIG_SHA256:direct"
    if [ "$fingerprint" != "$APPLIED_FINGERPRINT" ]; then
        stop_relay
        set_relay_target "" "" || log "failed to clear relay rule"
        P_IP=""
        log "applying mode=direct (outbound is not proxied)"
        if ! set_direct on; then
            go_closed "$fingerprint:error" "firewall_error" "failed to enable direct mode"
            return 0
        fi
        APPLIED_FINGERPRINT="$fingerprint"
    fi
    LAST_PROBE_AT=$(now_epoch)
    write_status "direct" "$MODE_DIRECT" ""
}

apply_proxy() {
    resolve_proxy_host
    if [ "$RESOLVE_RESULT" = "blocked" ]; then
        if [ "$APPLIED_FINGERPRINT" != "$CONFIG_SHA256:blocked" ]; then
            log "proxy host for $PROXY_DISPLAY resolves to a restricted address"
            go_closed "$CONFIG_SHA256:blocked" "proxy_address_blocked" "proxy host resolves to a restricted address"
        fi
        LAST_PROBE_AT=$(now_epoch)
        return 0
    fi
    if [ "$RESOLVE_RESULT" != "ok" ]; then
        if [ "$APPLIED_FINGERPRINT" != "$CONFIG_SHA256:unresolved" ]; then
            log "cannot resolve proxy host for $PROXY_DISPLAY"
            go_closed "$CONFIG_SHA256:unresolved" "proxy_unresolvable" "cannot resolve proxy host"
        fi
        LAST_PROBE_AT=$(now_epoch)
        return 0
    fi

    fingerprint="$CONFIG_SHA256:$P_IP"
    if [ "$fingerprint" != "$APPLIED_FINGERPRINT" ]; then
        # 先撤直连再改中继：切换过程中任何时刻都不会出现「既不走代理又放行」
        if ! set_direct off; then
            go_closed "$fingerprint:error" "firewall_error" "failed to disable direct mode"
            return 0
        fi
        stop_relay
        auth_flag="no"
        [ -n "$P_USER" ] && auth_flag="yes"
        log "applying mode=proxy $PROXY_DISPLAY (ip $P_IP, auth $auth_flag)"
        if ! set_relay_target "$P_IP" "$P_PORT"; then
            go_closed "$fingerprint:error" "firewall_error" "failed to update relay rule"
            return 0
        fi
        if ! start_relay; then
            stop_relay
            set_relay_target "" "" || log "failed to clear relay rule"
            APPLIED_FINGERPRINT="$fingerprint:error"
            # 清掉 P_IP：不在每个轮询周期重试，等下一次探测周期再试
            P_IP=""
            LAST_PROBE_AT=$(now_epoch)
            write_status "relay_error" "$MODE_PROXY" "relay failed to start"
            return 0
        fi
        APPLIED_FINGERPRINT="$fingerprint"
    fi
    probe_proxy
}

reconcile() {
    if [ ! -f "$CONFIG_FILE" ]; then
        CONFIG_SHA256=""
        PROXY_DISPLAY=""
        [ "$APPLIED_FINGERPRINT" = "absent" ] && return 0
        log "no config file at $CONFIG_FILE"
        go_closed "absent" "no_config" "config file not found"
        return 0
    fi

    CONFIG_SHA256=$(sha256sum "$CONFIG_FILE" 2>/dev/null | awk '{ print $1 }')
    if [ -z "$CONFIG_SHA256" ]; then
        PROXY_DISPLAY=""
        [ "$APPLIED_FINGERPRINT" = "unreadable" ] && return 0
        go_closed "unreadable" "invalid_config" "config file is not readable"
        return 0
    fi

    config_changed=1
    case "$APPLIED_FINGERPRINT" in
        "$CONFIG_SHA256"*) config_changed=0 ;;
    esac
    probe_due=0
    [ $(($(now_epoch) - LAST_PROBE_AT)) -ge "$PROBE_SECONDS" ] && probe_due=1

    # 配置没变且不到探测时间：proxy 模式下只确认中继还活着
    if [ "$config_changed" -eq 0 ] && [ "$probe_due" -eq 0 ]; then
        if [ -n "$P_IP" ] && ! relay_alive; then
            log "relay exited unexpectedly, restarting"
            APPLIED_FINGERPRINT=""
        else
            return 0
        fi
    fi

    if ! parse_config; then
        PROXY_DISPLAY=""
        if [ "$APPLIED_FINGERPRINT" != "$CONFIG_SHA256:invalid" ]; then
            log "invalid config: $PARSE_ERROR"
            go_closed "$CONFIG_SHA256:invalid" "invalid_config" "$PARSE_ERROR"
        fi
        LAST_PROBE_AT=$(now_epoch)
        return 0
    fi

    if [ "$P_MODE" = "$MODE_DIRECT" ]; then
        PROXY_DISPLAY=""
        apply_direct
        return 0
    fi
    PROXY_DISPLAY="$P_SCHEME://$P_HOST:$P_PORT"
    apply_proxy
}

shutdown() {
    log "stopping"
    stop_relay
    exit 0
}

main() {
    mkdir -p "$RUN_DIR"
    rm -f "$READY_MARKER"
    trap shutdown TERM INT

    if ! install_firewall; then
        # 不退出：退出会触发重启策略反复重建网络命名空间；保持不健康，应用容器不会被启动
        write_status "firewall_error" "none" "failed to install firewall rules"
        while true; do
            sleep "$POLL_SECONDS" &
            wait $!
            refresh_status
        done
    fi
    touch "$READY_MARKER"
    SINCE_EPOCH=$(now_epoch)
    write_status "starting" "none" ""

    while true; do
        reconcile
        refresh_status
        sleep "$POLL_SECONDS" &
        wait $!
    done
}

main "$@"
