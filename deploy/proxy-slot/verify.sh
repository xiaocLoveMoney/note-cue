#!/usr/bin/env bash
# 代理槽位实测脚本：在本机 Docker 上起临时测试环境，逐项断言边车行为，结束后清理。
#
# 用法：deploy/proxy-slot/verify.sh            （可重复运行；macOS 自带的 bash 3.2 也能跑）
#   KEEP_IMAGES=1   结束后保留 ncx-ps-* 测试镜像，下次运行省去构建
#   APT_MIRROR=...  构建边车镜像时使用的 Debian 镜像源（如 http://mirrors.cloud.tencent.com）
#   APK_MIRROR=...  构建测试工具镜像（Alpine：gost、tinyproxy、socat、tcpdump）时使用的 Alpine 镜像源
#
# 约束：容器、网络、镜像、compose 项目一律 ncx-ps 前缀；端口只绑 127.0.0.1 的 20000 以上空闲端口；
# 不动本机已有资源，不碰仓库 data/；测试账号口令运行时随机生成，不落盘到仓库。
# 输出：每项 PASS / FAIL / INFO，最后汇总；退出码 = FAIL 数（0 表示全部通过）。

set -u

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
readonly SCRIPT_DIR
readonly PREFIX="ncx-ps"
readonly NET="$PREFIX-net"
# 模拟「公网代理」用的内部网络：网段不在受限清单里，--internal 不接外网，包不会离开本机
readonly PUBLIC_NET="$PREFIX-pub"
readonly PUBLIC_SUBNET="11.77.0.0/24"
# 写进边车 /etc/hosts 的测试域名，改它的指向来模拟 DNS 改解析
readonly REBIND_HOST="rebind.$PREFIX.test"
readonly SIDECAR_IMAGE="$PREFIX-sidecar:test"
readonly TOOLS_IMAGE="$PREFIX-tools:test"
readonly BASE_IMAGE="alpine:3.23"
readonly LLBOT_IMAGE="linyuchen/llbot:9.0.13@sha256:24e9a9e37773391769a78e4f67d195f39a07e2ea6890cf8825760622daba4f71"
readonly EXAMPLE_PROJECT="$PREFIX-example"
readonly EXAMPLE_FILE="$SCRIPT_DIR/compose.proxy-slot.example.yaml"

readonly C_SLOT="$PREFIX-slot"
readonly C_APP="$PREFIX-app"
readonly C_CAPTURE="$PREFIX-capture"
readonly C_TARGET="$PREFIX-target"
readonly C_CLIENT="$PREFIX-client"
readonly C_SOCKS_A="$PREFIX-socks-a"
readonly C_SOCKS_B="$PREFIX-socks-b"
readonly C_HTTP_STRICT="$PREFIX-http-strict"
readonly C_HTTP_OPEN="$PREFIX-http-open"
readonly C_HELPER="$PREFIX-helper"
readonly C_SOCKS_PUB="$PREFIX-socks-pub"
readonly C_NO_FIREWALL="$PREFIX-no-firewall"

readonly SOCKS_PORT=1080
readonly HTTP_PROXY_PORT=8888
readonly TARGET_TLS_PORT=443
readonly TARGET_ALT_PORT=14000
readonly TARGET_HOLD_PORT=15000
readonly TARGET_UDP_PORT=5353
readonly WEBUI_PORT=3080
readonly ONEBOT_PORT=3001
readonly MIN_HOST_PORT=20000
readonly HOST_PORT_SPAN=20000
# 与 deploy/gen_slots.py 生成的边车权限一致
readonly SIDECAR_PRIVILEGES=(--security-opt no-new-privileges --cap-drop ALL --cap-add NET_ADMIN
    --cap-add DAC_OVERRIDE --cap-add SETUID --cap-add SETGID --cap-add KILL)
readonly PROBE_SECONDS=3
readonly STATUS_REFRESH_SECONDS=2
# 边车不带任何环境变量时的刷新周期（proxy-slot.sh 的缺省值），示例 compose 用的就是它
readonly DEFAULT_STATUS_REFRESH_SECONDS=10
# 刷新周期之外给轮询间隔、一次探测和容器调度留的余量
readonly STATUS_REFRESH_SLACK_SECONDS=8
readonly STATE_TIMEOUT_SECONDS=25
readonly CONNECT_TIMEOUT_MS=4000
readonly IDLE_SECONDS_BEFORE_STATS=15

WORK_DIR=""
SLOT_DIR=""
PASS_COUNT=0
FAIL_COUNT=0
RESULTS=""
HAS_IPV6=0

# ------------------------------------------------------------------ 输出与断言

say() {
    printf '%s\n' "$*"
}

record() {
    RESULTS="$RESULTS$1"$'\n'
    say "$1"
}

pass() {
    PASS_COUNT=$((PASS_COUNT + 1))
    record "PASS  $*"
}

fail() {
    FAIL_COUNT=$((FAIL_COUNT + 1))
    record "FAIL  $*"
}

info() {
    record "INFO  $*"
}

check() {
    # check <描述> <命令...>：命令成功记 PASS，否则 FAIL
    desc="$1"
    shift
    if "$@"; then
        pass "$desc"
    else
        fail "$desc"
    fi
}

die() {
    say "ERROR $*" >&2
    exit 100
}

# ------------------------------------------------------------------ 清理

# 由 trap EXIT 调用
# shellcheck disable=SC2329
cleanup() {
    say "---- cleanup"
    if [ -f "$EXAMPLE_FILE" ]; then
        docker compose -p "$EXAMPLE_PROJECT" -f "$EXAMPLE_FILE" down --volumes --remove-orphans >/dev/null 2>&1
    fi
    ids=$(docker ps -aq --filter "name=^${PREFIX}-")
    if [ -n "$ids" ]; then
        # shellcheck disable=SC2086
        docker rm -f $ids >/dev/null 2>&1
    fi
    docker network rm "$NET" "$PUBLIC_NET" >/dev/null 2>&1
    if [ -n "$WORK_DIR" ] && [ -d "$WORK_DIR" ]; then
        # 容器写进绑定目录的文件可能属于 root，用一次性容器删
        docker run --rm --name "$C_HELPER" -v "$WORK_DIR:/work" "$BASE_IMAGE" sh -c 'rm -rf /work/* /work/.[!.]*' \
            >/dev/null 2>&1
        rm -rf "$WORK_DIR"
    fi
    if [ "${KEEP_IMAGES:-0}" != "1" ]; then
        docker image rm "$SIDECAR_IMAGE" "$TOOLS_IMAGE" >/dev/null 2>&1
    fi
}

# ------------------------------------------------------------------ 工具函数

random_alnum() {
    LC_ALL=C tr -dc 'A-Za-z0-9' </dev/urandom | head -c "$1"
}

pct_encode() {
    # RFC 3986 userinfo 百分号编码（未保留字符之外全部编码）
    local s="$1" out="" c i
    for ((i = 0; i < ${#s}; i++)); do
        c="${s:i:1}"
        case "$c" in
            [A-Za-z0-9._~-]) out="$out$c" ;;
            *) out="$out$(printf '%%%02X' "'$c")" ;;
        esac
    done
    printf '%s' "$out"
}

sha256_of() {
    shasum -a 256 "$1" 2>/dev/null | awk '{ print $1 }' || sha256sum "$1" | awk '{ print $1 }'
}

container_ip() {
    docker inspect -f "{{with index .NetworkSettings.Networks \"$NET\"}}{{.IPAddress}}{{end}}" "$1"
}

container_ip6() {
    docker inspect -f "{{with index .NetworkSettings.Networks \"$NET\"}}{{.GlobalIPv6Address}}{{end}}" "$1"
}

port_in_use() {
    nc -z 127.0.0.1 "$1" >/dev/null 2>&1
}

pick_free_port() {
    local p tries=0
    while [ "$tries" -lt 50 ]; do
        p=$((MIN_HOST_PORT + RANDOM % HOST_PORT_SPAN))
        if ! port_in_use "$p"; then
            printf '%s' "$p"
            return 0
        fi
        tries=$((tries + 1))
    done
    return 1
}

# 在应用容器（LLBot 镜像，用自带的 node）里发起 TCP 连接，打印 "OK <对端回包>" / "ERR <code>" / "TIMEOUT"
readonly NODE_CONNECT='
const [host, port, ms] = [process.argv[1], +process.argv[2], +process.argv[3]];
const s = require("net").connect({host, port});
let d = "";
s.setTimeout(ms, () => { console.log("TIMEOUT"); process.exit(2); });
s.on("data", x => d += x);
s.on("end", () => { console.log(d ? "OK " + d.trim() : "ERR EMPTY"); process.exit(d ? 0 : 1); });
s.on("error", e => { console.log("ERR " + e.code); process.exit(1); });
'

app_connect() {
    docker exec "$C_APP" node -e "$NODE_CONNECT" "$1" "$2" "$CONNECT_TIMEOUT_MS" 2>/dev/null
}

# 长连接：连上后保持，事件写到应用容器的 /tmp/hold.log（data:... / close）
readonly NODE_HOLD='
const fs = require("fs");
const s = require("net").connect({host: process.argv[1], port: +process.argv[2]});
const w = m => fs.appendFileSync("/tmp/hold.log", m + "\n");
s.on("data", x => w("data:" + String(x).trim()));
s.on("close", () => { w("close"); process.exit(0); });
s.on("error", e => w("error:" + e.code));
setInterval(() => { if (!s.destroyed) s.write("ping\n"); }, 1000);
'

readonly NODE_UDP='
const s = require("dgram").createSocket(process.argv[1].includes(":") ? "udp6" : "udp4");
s.send("probe", +process.argv[2], process.argv[1], e => { console.log(e ? "ERR " + e.code : "SENT"); s.close(); });
'

app_udp_send() {
    docker exec "$C_APP" node -e "$NODE_UDP" "$1" "$2" 2>/dev/null
}

expect_peer() {
    # expect_peer <描述> <目标> <端口> <期望对端 IP>
    local out
    out=$(app_connect "$2" "$3")
    if [ "$out" = "OK peer=$4" ]; then
        pass "$1 -> $out"
    else
        fail "$1 -> got '$out', want 'OK peer=$4'"
    fi
}

expect_blocked() {
    local out
    out=$(app_connect "$2" "$3")
    case "$out" in
        OK*) fail "$1 -> connection succeeded: $out" ;;
        *) pass "$1 -> $out" ;;
    esac
}

write_config() {
    # 原子替换：同目录临时文件 + rename；权限 0600
    local tmp="$SLOT_DIR/.egress.conf.tmp"
    (umask 077 && printf '%s\n' "$1" >"$tmp")
    mv -f "$tmp" "$SLOT_DIR/egress.conf"
}

proxy_conf() {
    # 测试代理都在 Docker 私网里，要带 allow_private=1 才放行；受限网段的检查用 strict_proxy_conf
    printf 'mode=proxy\nproxy=%s\nallow_private=1' "$1"
}

strict_proxy_conf() {
    printf 'mode=proxy\nproxy=%s' "$1"
}

set_hosts() {
    # set_hosts <IP...>：让 REBIND_HOST 在边车里解析成这些地址（整组替换）；/etc/hosts 是挂载的文件，只能原地改写
    docker exec "$C_SLOT" sh -c '
        name=$1; shift
        kept=$(grep -v " $name\$" /etc/hosts)
        { printf "%s\n" "$kept"; for ip in "$@"; do printf "%s %s\n" "$ip" "$name"; done; } >/etc/hosts
    ' sh "$REBIND_HOST" "$@"
}

socks_a_conf() {
    proxy_conf "socks5://$(pct_encode "$SOCKS_A_USER"):$(pct_encode "$SOCKS_A_PASS")@$C_SOCKS_A:$SOCKS_PORT"
}

status_field() {
    json_field "$SLOT_DIR/status.json" "$1"
}

wait_state() {
    # wait_state <期望状态> [match-sha]：等 status.json 到达期望状态；带 match-sha 时还要求 config_sha256 与当前文件一致
    local want="$1" need_sha="${2:-}" deadline sha_now state sha
    deadline=$(($(date +%s) + STATE_TIMEOUT_SECONDS))
    while [ "$(date +%s)" -le "$deadline" ]; do
        state=$(status_field state)
        sha=$(status_field config_sha256)
        sha_now=""
        [ -n "$need_sha" ] && sha_now=$(sha256_of "$SLOT_DIR/egress.conf")
        if [ "$state" = "$want" ] && { [ -z "$need_sha" ] || [ "$sha" = "$sha_now" ]; }; then
            return 0
        fi
        sleep 0.5
    done
    say "      status.json: $(cat "$SLOT_DIR/status.json" 2>/dev/null)"
    return 1
}

json_field() {
    sed -n "s/.*\"$2\":\"\\{0,1\\}\\([^\",}]*\\).*/\\1/p" "$1" 2>/dev/null
}

expect_heartbeat() {
    # expect_heartbeat <描述> <期望状态> [status.json 路径] [刷新周期]：
    # checked_at 在一个周期（加余量）内前进，同时 state 与 since 不变
    local label="$1" want="$2" file="${3:-$SLOT_DIR/status.json}" period="${4:-$STATUS_REFRESH_SECONDS}"
    local before since now deadline
    before=$(json_field "$file" checked_at)
    since=$(json_field "$file" since)
    now="$before"
    deadline=$(($(date +%s) + period + STATUS_REFRESH_SLACK_SECONDS))
    while [ "$(date +%s)" -le "$deadline" ] && [ "${now:-0}" -le "${before:-0}" ]; do
        sleep 0.5
        now=$(json_field "$file" checked_at)
    done
    if [ "${now:-0}" -gt "${before:-0}" ] && [ "$(json_field "$file" state)" = "$want" ] \
        && [ "$(json_field "$file" since)" = "$since" ]; then
        pass "$label: checked_at keeps advancing in state $want (+$((now - before))s, since unchanged)"
    else
        fail "$label: checked_at $before -> ${now:-none}, want state $want since $since: $(cat "$file" 2>/dev/null)"
    fi
}

wait_healthy() {
    local deadline
    deadline=$(($(date +%s) + STATE_TIMEOUT_SECONDS))
    while [ "$(date +%s)" -le "$deadline" ]; do
        [ "$(docker inspect -f '{{.State.Health.Status}}' "$1" 2>/dev/null)" = "healthy" ] && return 0
        sleep 0.5
    done
    return 1
}

wait_webui() {
    local deadline code
    deadline=$(($(date +%s) + 60))
    while [ "$(date +%s)" -le "$deadline" ]; do
        code=$(docker exec "$C_CLIENT" curl -s -o /dev/null -w '%{http_code}' --max-time 3 "http://$1:$WEBUI_PORT/" \
            2>/dev/null)
        case "$code" in
            [1-5]??) printf '%s' "$code"; return 0 ;;
        esac
        sleep 1
    done
    printf '%s' "${code:-none}"
    return 1
}

# ------------------------------------------------------------------ 环境

build_images() {
    say "---- build images"
    docker build -q --build-arg "APT_MIRROR=${APT_MIRROR:-}" -t "$SIDECAR_IMAGE" "$SCRIPT_DIR" >/dev/null \
        || die "sidecar image build failed"
    local mirror_cmd=""
    if [ -n "${APK_MIRROR:-}" ]; then
        mirror_cmd="sed -i 's#^https\\?://dl-cdn.alpinelinux.org/alpine#${APK_MIRROR%/}#' /etc/apk/repositories && "
    fi
    printf 'FROM %s\nRUN %sapk add --no-cache gost tinyproxy socat tcpdump curl\n' "$BASE_IMAGE" "$mirror_cmd" \
        | docker build -q -t "$TOOLS_IMAGE" - >/dev/null || die "tools image build failed"
}

write_tinyproxy_conf() {
    # write_tinyproxy_conf <文件> <用户> <口令> <strict|open>
    {
        printf 'Port %s\nListen 0.0.0.0\nTimeout 30\nLogLevel Info\nMaxClients 20\n' "$HTTP_PROXY_PORT"
        printf 'BasicAuth %s %s\n' "$2" "$3"
        if [ "$4" = "strict" ]; then
            # 与 tinyproxy 发行包默认配置相同：CONNECT 只允许 443 与 563
            printf 'ConnectPort 443\nConnectPort 563\n'
        fi
    } >"$1"
    chmod 0644 "$1"
}

public_ip() {
    docker inspect -f "{{with index .NetworkSettings.Networks \"$PUBLIC_NET\"}}{{.IPAddress}}{{end}}" "$1"
}

start_environment() {
    say "---- start environment"
    if docker network create --ipv6 "$NET" >/dev/null 2>&1; then
        HAS_IPV6=1
    else
        docker network create "$NET" >/dev/null || die "cannot create network $NET"
    fi

    # 目标服务：443 / 14000 回显对端地址后关闭；15000 回显后保持；UDP 5353；tcpdump 记录收到的每个包。
    # IPv4 与 IPv6 分开监听（ipv6only=1），对端地址才不会显示成 v4-mapped 形式
    docker run -d --name "$C_TARGET" --network "$NET" "$TOOLS_IMAGE" sh -c "
        tcpdump -p -i eth0 -nn -l -t 'not arp' >/tmp/rx.txt 2>/dev/null &
        for fam in 4 6; do
            opt=''; [ \$fam = 6 ] && opt=',ipv6only=1'
            socat TCP\$fam-LISTEN:$TARGET_TLS_PORT,fork,reuseaddr\$opt SYSTEM:'echo peer=\$SOCAT_PEERADDR' &
            socat TCP\$fam-LISTEN:$TARGET_ALT_PORT,fork,reuseaddr\$opt SYSTEM:'echo peer=\$SOCAT_PEERADDR' &
            socat TCP\$fam-LISTEN:$TARGET_HOLD_PORT,fork,reuseaddr\$opt SYSTEM:'echo peer=\$SOCAT_PEERADDR; sleep 600' &
            socat UDP\$fam-RECVFROM:$TARGET_UDP_PORT,fork\$opt SYSTEM:'echo udp' &
        done
        wait" >/dev/null || die "target start failed"

    docker run -d --name "$C_SOCKS_A" --network "$NET" "$TOOLS_IMAGE" \
        gost -L "socks5://$(pct_encode "$SOCKS_A_USER"):$(pct_encode "$SOCKS_A_PASS")@:$SOCKS_PORT" >/dev/null \
        || die "socks-a start failed"
    docker run -d --name "$C_SOCKS_B" --network "$NET" "$TOOLS_IMAGE" gost -L "socks5://:$SOCKS_PORT" >/dev/null \
        || die "socks-b start failed"
    docker network create --internal --subnet "$PUBLIC_SUBNET" "$PUBLIC_NET" >/dev/null \
        || die "cannot create network $PUBLIC_NET"
    docker run -d --name "$C_SOCKS_PUB" --network "$NET" "$TOOLS_IMAGE" gost -L "socks5://:$SOCKS_PORT" >/dev/null \
        || die "socks-pub start failed"
    docker network connect "$PUBLIC_NET" "$C_SOCKS_PUB" || die "cannot connect socks-pub to $PUBLIC_NET"
    # 直连模式不能主动连内网，直连的目标用模拟公网里的地址
    docker network connect "$PUBLIC_NET" "$C_TARGET" || die "cannot connect target to $PUBLIC_NET"

    write_tinyproxy_conf "$WORK_DIR/tinyproxy-strict.conf" "$HTTP_USER" "$HTTP_PASS" strict
    write_tinyproxy_conf "$WORK_DIR/tinyproxy-open.conf" "$HTTP_USER" "$HTTP_PASS" open
    docker run -d --name "$C_HTTP_STRICT" --network "$NET" -v "$WORK_DIR/tinyproxy-strict.conf:/etc/tp.conf:ro" \
        "$TOOLS_IMAGE" tinyproxy -d -c /etc/tp.conf >/dev/null || die "http-strict start failed"
    docker run -d --name "$C_HTTP_OPEN" --network "$NET" -v "$WORK_DIR/tinyproxy-open.conf:/etc/tp.conf:ro" \
        "$TOOLS_IMAGE" tinyproxy -d -c /etc/tp.conf >/dev/null || die "http-open start failed"

    docker run -d --name "$C_CLIENT" --network "$NET" "$TOOLS_IMAGE" sleep 3600 >/dev/null || die "client start failed"

    HOST_WEBUI_PORT=$(pick_free_port) || die "no free host port"
    HOST_ONEBOT_PORT=$(pick_free_port) || die "no free host port"
    mkdir -p "$SLOT_DIR"
    chmod 0700 "$SLOT_DIR"
    docker run -d --name "$C_SLOT" --network "$NET" "${SIDECAR_PRIVILEGES[@]}" --init \
        -e "PROXY_SLOT_PROBE_SECONDS=$PROBE_SECONDS" -e "PROXY_SLOT_STATUS_REFRESH_SECONDS=$STATUS_REFRESH_SECONDS" \
        -p "127.0.0.1:$HOST_WEBUI_PORT:$WEBUI_PORT" -p "127.0.0.1:$HOST_ONEBOT_PORT:$ONEBOT_PORT" \
        -v "$SLOT_DIR:/proxy-slot" "$SIDECAR_IMAGE" >/dev/null || die "sidecar start failed"
    wait_healthy "$C_SLOT" || die "sidecar did not become healthy: $(docker logs "$C_SLOT" 2>&1 | tail -5)"

    docker network connect "$PUBLIC_NET" "$C_SLOT" || die "cannot connect sidecar to $PUBLIC_NET"

    # 抓包：与边车共用网络命名空间，记录所有网卡上出方向的包（分析时去掉 lo）
    docker run -d --name "$C_CAPTURE" --network "container:$C_SLOT" "$TOOLS_IMAGE" \
        tcpdump -i any -nn -l -t -Q out 'not arp' >/dev/null || die "capture start failed"

    # 应用容器：LLBot 镜像，不加任何权限、去掉 NET_RAW；不带插件参数（idle 管理器，不登录 QQ）
    docker run -d --name "$C_APP" --network "container:$C_SLOT" --cap-drop NET_RAW --init \
        -e "WEBUI_PORT=$WEBUI_PORT" --entrypoint /startup.sh "$LLBOT_IMAGE" >/dev/null || die "app start failed"

    TARGET_IP=$(container_ip "$C_TARGET")
    TARGET_IP6=$(container_ip6 "$C_TARGET")
    SLOT_IP=$(container_ip "$C_SLOT")
    TARGET_PUBLIC_IP=$(public_ip "$C_TARGET")
    SLOT_PUBLIC_IP=$(public_ip "$C_SLOT")
    SLOT_IP6=$(container_ip6 "$C_SLOT")
    SOCKS_A_IP=$(container_ip "$C_SOCKS_A")
    SOCKS_B_IP=$(container_ip "$C_SOCKS_B")
    HTTP_STRICT_IP=$(container_ip "$C_HTTP_STRICT")
    HTTP_OPEN_IP=$(container_ip "$C_HTTP_OPEN")
    SOCKS_PUB_IP=$(container_ip "$C_SOCKS_PUB")
    SOCKS_PUB_PUBLIC_IP=$(public_ip "$C_SOCKS_PUB")
    PROXY_IPS="$SOCKS_A_IP $SOCKS_B_IP $HTTP_STRICT_IP $HTTP_OPEN_IP $SOCKS_PUB_PUBLIC_IP"
    info "ips: slot=$SLOT_IP ${SLOT_IP6:+slot6=$SLOT_IP6 }target=$TARGET_IP ${TARGET_IP6:+target6=$TARGET_IP6 }socks-a=$SOCKS_A_IP socks-b=$SOCKS_B_IP http-strict=$HTTP_STRICT_IP http-open=$HTTP_OPEN_IP"
    [ "$HAS_IPV6" -eq 1 ] || info "IPv6 network not available on this Docker; IPv6 checks skipped"
}

# ------------------------------------------------------------------ 测试段

test_startup() {
    say "---- startup / no config"
    check "sidecar healthy (firewall installed) before app starts" wait_healthy "$C_SLOT"
    check "status.json state=no_config without config file" wait_state no_config
    expect_heartbeat "no config" no_config
    local code
    code=$(wait_webui "$C_SLOT")
    check "inbound: other container reaches LLBot WebUI via sidecar name :$WEBUI_PORT (HTTP $code)" \
        test "$code" != "none"
    # OneBot WS 端口：不装插件时用一个小 TCP 服务占住 3001 模拟
    docker exec -d "$C_APP" node -e "require('net').createServer(s => s.end('onebot-stub\n')).listen($ONEBOT_PORT)"
    sleep 1
    local out
    out=$(docker exec "$C_CLIENT" sh -c "curl -s --max-time 3 telnet://$C_SLOT:$ONEBOT_PORT </dev/null" 2>/dev/null)
    check "inbound: other container reaches app :$ONEBOT_PORT (got '$out')" test "$out" = "onebot-stub"
    code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 3 "http://127.0.0.1:$HOST_WEBUI_PORT/" 2>/dev/null)
    check "inbound: host 127.0.0.1:$HOST_WEBUI_PORT -> WebUI (HTTP $code)" test "${code:-000}" != "000"
    out=$(curl -s --max-time 3 "telnet://127.0.0.1:$HOST_ONEBOT_PORT" </dev/null 2>/dev/null)
    check "inbound: host 127.0.0.1:$HOST_ONEBOT_PORT -> app :$ONEBOT_PORT (got '$out')" test "$out" = "onebot-stub"
    expect_blocked "no config: app -> target:$TARGET_TLS_PORT blocked" "$TARGET_IP" "$TARGET_TLS_PORT"
    expect_blocked "no config: app -> target:$TARGET_ALT_PORT blocked" "$TARGET_IP" "$TARGET_ALT_PORT"
    local dns
    dns=$(docker exec "$C_APP" node -e "require('dns').lookup('$C_TARGET', (e, a) => console.log(e ? e.code : a))")
    info "DNS from app (Docker embedded DNS 127.0.0.11) still works with outbound closed: $C_TARGET -> $dns"
}

test_socks5_auth() {
    say "---- SOCKS5 with user/password (password contains special characters)"
    write_config "$(socks_a_conf)"
    check "socks5 auth: status active with matching config_sha256" wait_state active match-sha
    expect_heartbeat "socks5 auth" active
    expect_peer "socks5: app -> target:$TARGET_TLS_PORT exits via socks-a" "$TARGET_IP" "$TARGET_TLS_PORT" "$SOCKS_A_IP"
    expect_peer "socks5: app -> target:$TARGET_ALT_PORT (non-80/443) exits via socks-a" \
        "$TARGET_IP" "$TARGET_ALT_PORT" "$SOCKS_A_IP"
    local seen
    seen=$(docker logs "$C_SOCKS_A" 2>&1 | grep -c "$TARGET_IP:$TARGET_ALT_PORT")
    check "socks5: proxy side logged connections to $TARGET_IP:$TARGET_ALT_PORT ($seen lines)" test "$seen" -ge 1
    local name_out
    name_out=$(app_connect "$C_TARGET" "$TARGET_ALT_PORT")
    check "socks5: app -> target by hostname exits via socks-a ($name_out)" test "$name_out" = "OK peer=$SOCKS_A_IP"

    write_config "$(proxy_conf "socks5://$(pct_encode "$SOCKS_A_USER"):wrong$(random_alnum 6)@$C_SOCKS_A:$SOCKS_PORT")"
    check "socks5 wrong password: status proxy_auth_failed" wait_state proxy_auth_failed match-sha
    expect_heartbeat "socks5 wrong password" proxy_auth_failed
    expect_blocked "socks5 wrong password: app -> target:$TARGET_ALT_PORT fails" "$TARGET_IP" "$TARGET_ALT_PORT"
}

test_http_proxy() {
    say "---- HTTP CONNECT proxy with Basic auth"
    write_config "$(proxy_conf "http://$HTTP_USER:$HTTP_PASS@$C_HTTP_STRICT:$HTTP_PROXY_PORT")"
    check "http strict: status active" wait_state active match-sha
    expect_peer "http strict (ConnectPort 443/563): app -> target:$TARGET_TLS_PORT via proxy" \
        "$TARGET_IP" "$TARGET_TLS_PORT" "$HTTP_STRICT_IP"
    expect_blocked "http strict (ConnectPort 443/563): app -> target:$TARGET_ALT_PORT refused by proxy ACL" \
        "$TARGET_IP" "$TARGET_ALT_PORT"
    local denied
    denied=$(docker logs "$C_HTTP_STRICT" 2>&1 | grep -i -c "$TARGET_ALT_PORT")
    info "http strict: tinyproxy log lines mentioning port $TARGET_ALT_PORT: $denied ($(docker logs "$C_HTTP_STRICT" 2>&1 | grep -i "$TARGET_ALT_PORT" | tail -1 | cut -c1-160))"

    write_config "$(proxy_conf "http://$HTTP_USER:$HTTP_PASS@$C_HTTP_OPEN:$HTTP_PROXY_PORT")"
    check "http open: status active" wait_state active match-sha
    expect_peer "http open (no ConnectPort): app -> target:$TARGET_ALT_PORT via proxy" \
        "$TARGET_IP" "$TARGET_ALT_PORT" "$HTTP_OPEN_IP"
    expect_peer "http open: app -> target:$TARGET_TLS_PORT via proxy" "$TARGET_IP" "$TARGET_TLS_PORT" "$HTTP_OPEN_IP"

    write_config "$(proxy_conf "http://$HTTP_USER:wrong$(random_alnum 6)@$C_HTTP_OPEN:$HTTP_PROXY_PORT")"
    check "http wrong password: status proxy_auth_failed" wait_state proxy_auth_failed match-sha
    expect_blocked "http wrong password: app -> target:$TARGET_ALT_PORT fails" "$TARGET_IP" "$TARGET_ALT_PORT"
}

test_switch() {
    say "---- hot switch socks-a -> socks-b (socks5h, no auth) without restarting the app"
    write_config "$(socks_a_conf)"
    check "switch: status active on socks-a" wait_state active match-sha
    docker exec "$C_APP" rm -f /tmp/hold.log
    docker exec -d "$C_APP" node -e "$NODE_HOLD" "$TARGET_IP" "$TARGET_HOLD_PORT"
    sleep 1
    local held
    held=$(docker exec "$C_APP" cat /tmp/hold.log 2>/dev/null | tr '\n' ' ')
    check "switch: long-lived connection opened via socks-a ($held)" test "$held" = "data:peer=$SOCKS_A_IP "

    local app_started
    app_started=$(docker inspect -f '{{.State.StartedAt}}' "$C_APP")
    write_config "$(proxy_conf "socks5h://$C_SOCKS_B:$SOCKS_PORT")"
    check "switch: status active on socks-b" wait_state active match-sha
    expect_peer "switch: new connection exits via socks-b" "$TARGET_IP" "$TARGET_ALT_PORT" "$SOCKS_B_IP"
    sleep 1
    held=$(docker exec "$C_APP" cat /tmp/hold.log 2>/dev/null | tr '\n' ' ')
    check "switch: old connection through socks-a was closed by relay restart ($held)" \
        sh -c "printf '%s' '$held' | grep -q close"
    check "switch: app container was not restarted" \
        test "$(docker inspect -f '{{.State.StartedAt}}' "$C_APP")" = "$app_started"
}

blocked_round() {
    # 在当前失败状态下把各种出站都试一遍：TCP 443 / 14000、UDP、IPv6
    local label="$1"
    expect_blocked "$label: app -> target:$TARGET_TLS_PORT fails" "$TARGET_IP" "$TARGET_TLS_PORT"
    expect_blocked "$label: app -> target:$TARGET_ALT_PORT fails" "$TARGET_IP" "$TARGET_ALT_PORT"
    info "$label: app UDP -> target:$TARGET_UDP_PORT send result: $(app_udp_send "$TARGET_IP" "$TARGET_UDP_PORT")"
    if [ "$HAS_IPV6" -eq 1 ] && [ -n "$TARGET_IP6" ]; then
        expect_blocked "$label: app -> [$TARGET_IP6]:$TARGET_ALT_PORT (IPv6) fails" "$TARGET_IP6" "$TARGET_ALT_PORT"
    fi
}

test_fail_closed() {
    say "---- fail closed"
    write_config "$(socks_a_conf)"
    check "fail-closed setup: active on socks-a" wait_state active match-sha

    # 代理按容器名配置时，停掉容器后 Docker 内置 DNS 不再解析它的名字：边车进入 proxy_unresolvable
    docker stop -t 1 "$C_SOCKS_A" >/dev/null
    check "proxy (by name) stopped: status proxy_unresolvable" wait_state proxy_unresolvable
    expect_heartbeat "proxy (by name) stopped" proxy_unresolvable
    blocked_round "proxy (by name) stopped"
    docker start "$C_SOCKS_A" >/dev/null
    SOCKS_A_IP=$(container_ip "$C_SOCKS_A")
    PROXY_IPS="$PROXY_IPS $SOCKS_A_IP"
    check "proxy back: status active again (re-resolved socks-a -> $SOCKS_A_IP)" wait_state active
    expect_peer "proxy back: app -> target:$TARGET_ALT_PORT via socks-a" "$TARGET_IP" "$TARGET_ALT_PORT" "$SOCKS_A_IP"

    # 代理按 IP 配置时停掉容器：TCP 连不上，边车进入 proxy_unreachable
    write_config "$(proxy_conf "socks5://$SOCKS_B_IP:$SOCKS_PORT")"
    check "proxy by IP: status active" wait_state active match-sha
    docker stop -t 1 "$C_SOCKS_B" >/dev/null
    check "proxy (by IP) stopped: status proxy_unreachable" wait_state proxy_unreachable
    expect_heartbeat "proxy (by IP) stopped" proxy_unreachable
    blocked_round "proxy (by IP) stopped"
    docker start "$C_SOCKS_B" >/dev/null
    SOCKS_B_IP=$(container_ip "$C_SOCKS_B")
    PROXY_IPS="$PROXY_IPS $SOCKS_B_IP"

    rm -f "$SLOT_DIR/egress.conf"
    check "config deleted: status no_config" wait_state no_config
    expect_heartbeat "config deleted" no_config
    blocked_round "config deleted"

    write_config "this is not a config"
    if wait_state invalid_config match-sha; then
        pass "invalid config: status invalid_config ($(status_field detail))"
    else
        fail "invalid config: status invalid_config"
    fi
    expect_heartbeat "config invalid" invalid_config
    blocked_round "config invalid"

    write_config "$(proxy_conf "socks5://$PREFIX-no-such-host:$SOCKS_PORT")"
    check "unresolvable proxy host: status proxy_unresolvable" wait_state proxy_unresolvable match-sha
    blocked_round "proxy unresolvable"
}

# ---- 抓包窗口：记下抓包日志与目标收包日志的行号，之后只分析窗口内新增的行
cap_lines() {
    # -i any 的行格式是「网卡 Out IP src > dst」：去掉 lo，再去掉前两列
    docker logs "$C_CAPTURE" 2>/dev/null | grep -v '^lo ' | sed -E 's/^[^ ]+ +Out +//'
}

cap_mark() {
    cap_lines | wc -l | tr -d ' '
}

rx_mark() {
    docker exec "$C_TARGET" sh -c 'wc -l </tmp/rx.txt' 2>/dev/null | tr -d ' '
}

assert_window_clean() {
    # assert_window_clean <描述> <cap 起始行> <rx 起始行>：窗口内 slot 只发往代理（入站连接的回包除外），
    # 目标没收到来自 slot IP 的包
    local label="$1" cap_from="$2" rx_from="$3" proxies_re filtered total to_proxy leaks target_seen
    sleep 1
    proxies_re=$(printf '%s' "$PROXY_IPS" | tr ' ' '\n' | grep -v '^$' | sort -u | sed 's/\./\\./g' | paste -sd'|' -)
    # tcpdump -t 行格式："IP src.port > dst.port: ..."；去掉入站连接的回包（源端口 3080 / 3001）
    filtered=$(cap_lines | tail -n +"$((cap_from + 1))" \
        | grep -E '^IP6? ' \
        | grep -v -E "^IP6? [^ ]+\.($WEBUI_PORT|$ONEBOT_PORT) > ")
    total=$(printf '%s\n' "$filtered" | grep -c -E '^IP')
    to_proxy=$(printf '%s\n' "$filtered" | grep -c -E "> ($proxies_re)\.")
    leaks=$(printf '%s\n' "$filtered" | grep -E '^IP' | grep -v -E "> ($proxies_re)\.")
    if [ -z "$leaks" ]; then
        pass "$label: slot sent nothing but proxy traffic (outbound packets=$total, to proxies=$to_proxy)"
    else
        fail "$label: outbound packets to non-proxy destinations: $(printf '%s\n' "$leaks" | head -5 | tr '\n' ';')"
    fi
    # 只数「源是 slot、目的是目标本身」的包；目标抓包用 -p（非混杂），网桥对未知 MAC 泛洪的别人的帧不计入
    local rx_lines
    rx_lines=$(docker exec "$C_TARGET" sh -c "tail -n +$((rx_from + 1)) /tmp/rx.txt" 2>/dev/null \
        | grep -E "^IP6? ($SLOT_IP|${SLOT_IP6:-none})\.[0-9]+ > ($TARGET_IP|${TARGET_IP6:-none})\.")
    target_seen=$(printf '%s' "$rx_lines" | grep -c -E '^IP')
    if [ "$target_seen" -eq 0 ]; then
        pass "$label: target received no packet from the slot IP"
    else
        fail "$label: target received $target_seen packets from the slot IP: $(printf '%s\n' "$rx_lines" | head -3 | tr '\n' ';')"
    fi
}

report_counters() {
    local counters
    counters=$(docker exec "$C_SLOT" sh -c 'read -r t _ </run/proxy-slot/iptables-backend; $t -L PSLOT_OUT -v -x -n' \
        | awk '/REJECT/ { printf "%s %s pkts; ", $3, $1 }')
    info "iptables PSLOT_OUT REJECT counters (attempts stopped inside the netns): $counters"
    counters=$(docker exec "$C_SLOT" sh -c 'read -r _ t </run/proxy-slot/iptables-backend; $t -L PSLOT_OUT -v -x -n' \
        2>/dev/null | awk '/REJECT/ { printf "%s %s pkts; ", $3, $1 }')
    info "ip6tables PSLOT_OUT REJECT counters: ${counters:-n/a}"
}

hold_open() {
    docker exec "$C_APP" rm -f /tmp/hold.log
    docker exec -d "$C_APP" node -e "$NODE_HOLD" "${1:-$TARGET_IP}" "$TARGET_HOLD_PORT"
    sleep 1
}

hold_log() {
    docker exec "$C_APP" cat /tmp/hold.log 2>/dev/null | grep -v '^data:ping' | tr '\n' ' '
}

test_direct() {
    say "---- explicit direct mode and switching without restarting the app"
    local app_started held cap_from rx_from
    app_started=$(docker inspect -f '{{.State.StartedAt}}' "$C_APP")

    # 代理 -> 直连
    write_config "$(socks_a_conf)"
    check "direct setup: active on socks-a" wait_state active match-sha
    hold_open
    held=$(hold_log)
    check "proxy->direct: long-lived connection opened via socks-a ($held)" test "$held" = "data:peer=$SOCKS_A_IP "
    write_config "mode=direct"
    check "mode=direct: status direct" wait_state direct match-sha
    expect_heartbeat "mode=direct" direct
    expect_peer "mode=direct: app -> public target:$TARGET_ALT_PORT goes out directly" \
        "$TARGET_PUBLIC_IP" "$TARGET_ALT_PORT" "$SLOT_PUBLIC_IP"
    expect_peer "mode=direct: app -> public target:$TARGET_TLS_PORT goes out directly" \
        "$TARGET_PUBLIC_IP" "$TARGET_TLS_PORT" "$SLOT_PUBLIC_IP"
    blocked_round "mode=direct, private network"
    expect_blocked "mode=direct: cloud metadata address" 169.254.169.254 80
    local code
    code=$(wait_webui "$C_SLOT")
    check "mode=direct: other container still reaches LLBot WebUI (HTTP $code)" test "$code" != "none"
    info "mode=direct: app UDP -> target:$TARGET_UDP_PORT: $(app_udp_send "$TARGET_IP" "$TARGET_UDP_PORT")"
    sleep 1
    held=$(hold_log)
    check "proxy->direct: old proxied connection was closed ($held)" sh -c "printf '%s' '$held' | grep -q close"

    # 直连 -> 代理：直连期间建立的长连接在下一个出站包时被 RST，新连接走代理
    hold_open "$TARGET_PUBLIC_IP"
    held=$(hold_log)
    check "direct->proxy: long-lived direct connection opened ($held)" test "$held" = "data:peer=$SLOT_PUBLIC_IP "
    write_config "$(proxy_conf "socks5h://$C_SOCKS_B:$SOCKS_PORT")"
    check "direct->proxy: status active on socks-b" wait_state active match-sha
    cap_from=$(cap_mark)
    rx_from=$(rx_mark)
    expect_peer "direct->proxy: new connection exits via socks-b" "$TARGET_IP" "$TARGET_ALT_PORT" "$SOCKS_B_IP"
    sleep 2
    held=$(hold_log)
    check "direct->proxy: leftover direct connection was reset ($held)" \
        sh -c "printf '%s' '$held' | grep -q -E 'error:|close'"
    assert_window_clean "direct->proxy window" "$cap_from" "$rx_from"
    check "direct<->proxy switches: app container was never restarted" \
        test "$(docker inspect -f '{{.State.StartedAt}}' "$C_APP")" = "$app_started"
}

corrupt_from_direct() {
    # corrupt_from_direct <描述> <期望状态>：当前 SLOT_DIR/.next 已备好非法内容；先切到 direct，再换成非法内容
    local label="$1" want="$2" cap_from rx_from
    write_config "mode=direct"
    wait_state direct match-sha >/dev/null || { fail "$label: could not enter direct first"; return; }
    mv -f "$SLOT_DIR/.next" "$SLOT_DIR/egress.conf"
    if ! wait_state "$want" match-sha; then
        fail "$label: status did not become $want"
        return
    fi
    cap_from=$(cap_mark)
    rx_from=$(rx_mark)
    expect_blocked "$label ($(status_field detail)): app -> target:$TARGET_ALT_PORT blocked, no fallback to direct" \
        "$TARGET_IP" "$TARGET_ALT_PORT"
    assert_window_clean "$label" "$cap_from" "$rx_from"
}

stage_next() {
    (umask 077 && printf '%s\n' "$1" >"$SLOT_DIR/.next")
}

test_corrupt_never_direct() {
    say "---- broken config never falls back to direct (each case starts from mode=direct)"
    local bad
    # 一行一个用例，\n 表示换行
    while IFS= read -r bad; do
        [ -n "$bad" ] || continue
        stage_next "$(printf '%b' "$bad")"
        corrupt_from_direct "broken config [$bad]" invalid_config
    done <<CASES
mode=direkt
mode=DIRECT
mode=
mode=direct\\nmode=proxy
mode=direct\\nproxy=socks5://$C_SOCKS_B:$SOCKS_PORT
mode=direct\\nextra=1
mode direct
proxy=socks5://$C_SOCKS_B:$SOCKS_PORT
socks5://$C_SOCKS_B:$SOCKS_PORT
mode=proxy
mode=proxy\\nproxy=https://$C_HTTP_OPEN:$HTTP_PROXY_PORT
mode=proxy\\nproxy=socks5://$C_SOCKS_B
mode=proxy\\nproxy=socks4://$C_SOCKS_B:$SOCKS_PORT
mode=proxy\\nproxy=socks5://user-without-password@$C_SOCKS_B:$SOCKS_PORT
mode=proxy\\nproxy=socks5://$C_SOCKS_B:$SOCKS_PORT\\nallow_private=0
mode=proxy\\nproxy=socks5://$C_SOCKS_B:$SOCKS_PORT\\nallow_private=true
mode=proxy\\nproxy=socks5://$C_SOCKS_B:$SOCKS_PORT\\nallow_private=
mode=proxy\\nproxy=socks5://$C_SOCKS_B:$SOCKS_PORT\\nallow_private=1\\nallow_private=1
mode=direct\\nallow_private=1
CASES
    (umask 077 && : >"$SLOT_DIR/.next")
    corrupt_from_direct "broken config [empty file]" invalid_config
    (umask 077 && head -c 64 /dev/urandom >"$SLOT_DIR/.next")
    corrupt_from_direct "broken config [64 random bytes]" invalid_config
    stage_next "$(proxy_conf "socks5://$PREFIX-no-such-host:$SOCKS_PORT")"
    corrupt_from_direct "proxy host unresolvable" proxy_unresolvable

    write_config "mode=direct"
    wait_state direct match-sha >/dev/null
    rm -f "$SLOT_DIR/egress.conf"
    check "direct -> config deleted: status no_config" wait_state no_config
    local cap_from rx_from
    cap_from=$(cap_mark)
    rx_from=$(rx_mark)
    blocked_round "direct -> config deleted"
    assert_window_clean "direct -> config deleted" "$cap_from" "$rx_from"
}

assert_never_contacted() {
    # assert_never_contacted <描述> <cap 起始行> <IP...>：从起始行起没有任何发往这些地址的包（含切换瞬间与探测）
    local label="$1" cap_from="$2" ip hits=""
    shift 2
    for ip in "$@"; do
        hits="$hits$(cap_lines | tail -n +"$((cap_from + 1))" | grep -F "> $ip." | head -3)"
    done
    if [ -z "$hits" ]; then
        pass "$label: no outbound packet to $*"
    else
        fail "$label: packets sent to restricted address: $hits"
    fi
}

test_restricted_addresses() {
    say "---- proxy host resolving to restricted addresses (no allow_private)"
    local ips cap_all
    # 一行一个用例：代理主机解析出的全部地址
    while IFS= read -r ips; do
        [ -n "$ips" ] || continue
        # shellcheck disable=SC2086
        set_hosts $ips
        cap_all=$(cap_mark)
        stage_next "$(strict_proxy_conf "socks5://$REBIND_HOST:$SOCKS_PORT")"
        corrupt_from_direct "proxy host -> $ips" proxy_address_blocked
        # shellcheck disable=SC2086
        assert_never_contacted "proxy host -> $ips" "$cap_all" $ips
    done <<CASES
127.0.0.1
169.254.169.254
10.1.2.3
172.16.5.4
192.168.7.8
100.64.0.9
fd00::1234
::ffff:10.1.2.3
CASES
    # 公网与受限地址混在一起，任何一个受限就断网
    set_hosts "$SOCKS_PUB_PUBLIC_IP" 10.1.2.3
    stage_next "$(strict_proxy_conf "socks5://$REBIND_HOST:$SOCKS_PORT")"
    corrupt_from_direct "proxy host -> public + 10.1.2.3" proxy_address_blocked
    set_hosts "$SOCKS_PUB_PUBLIC_IP" fd00::1234
    stage_next "$(strict_proxy_conf "socks5://$REBIND_HOST:$SOCKS_PORT")"
    corrupt_from_direct "proxy host -> public + fd00::1234" proxy_address_blocked
    # 不经域名：直接写 IP，以及 getaddrinfo 也认的十六进制写法
    stage_next "$(strict_proxy_conf "socks5://$SOCKS_B_IP:$SOCKS_PORT")"
    corrupt_from_direct "proxy literal $SOCKS_B_IP" proxy_address_blocked
    stage_next "$(strict_proxy_conf "socks5://0x7f.1:$SOCKS_PORT")"
    corrupt_from_direct "proxy literal 0x7f.1" proxy_address_blocked
    expect_heartbeat "restricted address" proxy_address_blocked

    # 同一个受限地址，带 allow_private=1 就放行
    write_config "$(proxy_conf "socks5://$SOCKS_B_IP:$SOCKS_PORT")"
    check "allow_private=1: status active on $SOCKS_B_IP" wait_state active match-sha
    expect_peer "allow_private=1: app -> target:$TARGET_ALT_PORT via socks-b" \
        "$TARGET_IP" "$TARGET_ALT_PORT" "$SOCKS_B_IP"
}

test_dns_rebinding() {
    say "---- DNS rebinding: public address first, then restricted, config file unchanged"
    local held changed_at elapsed cap_all cap_from rx_from
    set_hosts "$SOCKS_PUB_PUBLIC_IP"
    write_config "$(strict_proxy_conf "socks5://$REBIND_HOST:$SOCKS_PORT")"
    check "rebinding: active while $REBIND_HOST -> $SOCKS_PUB_PUBLIC_IP (no allow_private)" wait_state active match-sha
    expect_peer "rebinding: app -> target:$TARGET_ALT_PORT via socks-pub" "$TARGET_IP" "$TARGET_ALT_PORT" "$SOCKS_PUB_IP"
    hold_open
    held=$(hold_log)
    check "rebinding: long-lived connection opened via socks-pub ($held)" test "$held" = "data:peer=$SOCKS_PUB_IP "

    cap_all=$(cap_mark)
    set_hosts 10.1.2.3
    changed_at=$(date +%s)
    check "rebinding: status proxy_address_blocked after the name moved to 10.1.2.3" \
        wait_state proxy_address_blocked match-sha
    elapsed=$(($(date +%s) - changed_at))
    check "rebinding: closed within one check period (${elapsed}s, probe period ${PROBE_SECONDS}s)" \
        test "$elapsed" -le "$((PROBE_SECONDS + STATUS_REFRESH_SLACK_SECONDS))"
    cap_from=$(cap_mark)
    rx_from=$(rx_mark)
    expect_blocked "rebinding: app -> target:$TARGET_ALT_PORT blocked" "$TARGET_IP" "$TARGET_ALT_PORT"
    held=$(hold_log)
    check "rebinding: old connection was closed ($held)" sh -c "printf '%s' '$held' | grep -q -E 'error:|close'"
    assert_window_clean "rebinding" "$cap_from" "$rx_from"
    assert_never_contacted "rebinding" "$cap_all" 10.1.2.3

    set_hosts "$SOCKS_PUB_PUBLIC_IP"
    check "rebinding: active again once the name is back to a public address" wait_state active match-sha
}

test_secrets_not_logged() {
    say "---- secrets in logs"
    local logs ps_out secret leaked=0
    logs="$(docker logs "$C_SLOT" 2>&1)$(cat "$SLOT_DIR/status.json")"
    ps_out=$(docker exec "$C_SLOT" ps -o args 2>/dev/null)
    for secret in "$SOCKS_A_PASS" "$(pct_encode "$SOCKS_A_PASS")" "$HTTP_PASS"; do
        case "$logs$ps_out" in
            *"$secret"*) leaked=1 ;;
        esac
    done
    check "proxy passwords absent from sidecar logs, status.json and process list" test "$leaked" -eq 0
    check "status.json is world-readable (no secrets in it, note-cue reads it)" \
        sh -c "ls -l '$SLOT_DIR/status.json' | grep -q '^-rw-r--r--'"
}

test_memory() {
    say "---- memory"
    write_config "$(socks_a_conf)"
    wait_state active match-sha >/dev/null
    sleep "$IDLE_SECONDS_BEFORE_STATS"
    local stats
    stats=$(docker stats --no-stream --format '{{.Name}}={{.MemUsage}}' "$C_SLOT" "$C_APP" | tr '\n' ' ')
    info "memory (idle, proxy active, LLBot without plugins and without QQ login): $stats"
    info "sidecar image size: $(docker image inspect -f '{{.Size}}' "$SIDECAR_IMAGE" | awk '{ printf "%.1f MB", $1 / 1000000 }')"
}

test_sidecar_restart() {
    say "---- sidecar restart"
    # 边车停掉后 checked_at 不再前进：过期只说明边车没在运行
    docker stop -t 1 "$C_SLOT" >/dev/null
    local stopped_at
    stopped_at=$(status_field checked_at)
    sleep $((STATUS_REFRESH_SECONDS + STATUS_REFRESH_SLACK_SECONDS))
    check "sidecar stopped: checked_at stops advancing" test "$(status_field checked_at)" = "$stopped_at"
    docker start "$C_SLOT" >/dev/null
    wait_healthy "$C_SLOT" >/dev/null
    local ifaces
    ifaces=$(docker exec "$C_APP" sh -c "ip -o -4 addr | awk '{ print \$2 }' | tr '\n' ' '")
    info "after sidecar restart the app keeps its old netns with only: $ifaces"
    expect_blocked "after sidecar restart (app not restarted): app outbound fails" "$TARGET_IP" "$TARGET_ALT_PORT"
    docker restart -t 1 "$C_APP" >/dev/null
    sleep 2
    wait_state active >/dev/null
    expect_peer "after app restart: app rejoins sidecar netns and exits via socks-a" \
        "$TARGET_IP" "$TARGET_ALT_PORT" "$SOCKS_A_IP"
}

test_firewall_error() {
    say "---- firewall cannot be installed (no NET_ADMIN)"
    local dir="$WORK_DIR/no-firewall" deadline
    mkdir -p "$dir"
    docker run -d --name "$C_NO_FIREWALL" --network "$NET" --init \
        -e "PROXY_SLOT_STATUS_REFRESH_SECONDS=$STATUS_REFRESH_SECONDS" \
        -v "$dir:/proxy-slot" "$SIDECAR_IMAGE" >/dev/null || { fail "firewall_error: container start failed"; return; }
    deadline=$(($(date +%s) + STATE_TIMEOUT_SECONDS))
    while [ "$(date +%s)" -le "$deadline" ] && [ "$(json_field "$dir/status.json" state)" != "firewall_error" ]; do
        sleep 0.5
    done
    expect_heartbeat "no NET_ADMIN" firewall_error "$dir/status.json"
    check "no NET_ADMIN: sidecar is not healthy" \
        test "$(docker inspect -f '{{.State.Health.Status}}' "$C_NO_FIREWALL")" != "healthy"
    docker rm -f "$C_NO_FIREWALL" >/dev/null 2>&1
}

test_example_compose() {
    say "---- example compose ($EXAMPLE_PROJECT)"
    local env_args=(PROXY_SLOT_IMAGE="$SIDECAR_IMAGE" PROXY_SLOT_DATA_DIR="$WORK_DIR/example/proxy-slots"
        LLBOT_SLOT_DATA_DIR="$WORK_DIR/example/llbot-slots")
    mkdir -p "$WORK_DIR/example/proxy-slots/slot1" "$WORK_DIR/example/proxy-slots/slot2"
    check "example compose: config validates" \
        env "${env_args[@]}" docker compose -p "$EXAMPLE_PROJECT" -f "$EXAMPLE_FILE" config -q
    if ! env "${env_args[@]}" docker compose -p "$EXAMPLE_PROJECT" -f "$EXAMPLE_FILE" up -d --no-build --wait \
        --wait-timeout 90 slot1-egress slot2-egress >/dev/null 2>&1; then
        fail "example compose: egress services did not become healthy"
        return
    fi
    env "${env_args[@]}" docker compose -p "$EXAMPLE_PROJECT" -f "$EXAMPLE_FILE" up -d --no-build >/dev/null 2>&1
    sleep 5
    local s
    for s in slot1 slot2; do
        check "example $s: status.json written (state=$(sed -n 's/.*"state":"\([a-z_]*\)".*/\1/p' \
            "$WORK_DIR/example/proxy-slots/$s/status.json" 2>/dev/null))" \
            test -s "$WORK_DIR/example/proxy-slots/$s/status.json"
        info "example $s-llbot: $(docker inspect -f '{{.State.Status}} restarts={{.RestartCount}}' \
            "$EXAMPLE_PROJECT-$s-llbot-1" 2>/dev/null)"
    done
    expect_heartbeat "example slot1 (default settings)" no_config \
        "$WORK_DIR/example/proxy-slots/slot1/status.json" "$DEFAULT_STATUS_REFRESH_SECONDS"
    local code
    code=$(docker run --rm --name "$C_HELPER" --network "${EXAMPLE_PROJECT}_default" "$TOOLS_IMAGE" \
        curl -s -o /dev/null -w '%{http_code}' --retry 20 --retry-all-errors --retry-delay 2 --max-time 3 \
        "http://slot1-llbot:$WEBUI_PORT/" 2>/dev/null)
    check "example: other container reaches slot1 LLBot via alias slot1-llbot:$WEBUI_PORT (HTTP $code)" \
        test "${code:-000}" != "000"
    info "example llbot log tail: $(docker logs "$EXAMPLE_PROJECT-slot1-llbot-1" 2>&1 | tail -2 | tr '\n' ' ' | cut -c1-200)"
    env "${env_args[@]}" docker compose -p "$EXAMPLE_PROJECT" -f "$EXAMPLE_FILE" down --volumes >/dev/null 2>&1
}

main() {
    command -v docker >/dev/null || die "docker not found"
    WORK_DIR=$(mktemp -d "${TMPDIR:-/tmp}/$PREFIX.XXXXXX")
    SLOT_DIR="$WORK_DIR/slot"
    trap cleanup EXIT
    # 上次中断留下的同名资源先清掉（只清 ncx-ps 前缀）
    docker ps -aq --filter "name=^${PREFIX}-" | xargs docker rm -f >/dev/null 2>&1
    docker network rm "$NET" "$PUBLIC_NET" >/dev/null 2>&1

    # 测试账号口令运行时随机生成；SOCKS 口令故意带上需要百分号编码与 redsocks 转义的字符
    SOCKS_A_USER="u$(random_alnum 8)"
    SOCKS_A_PASS="$(random_alnum 16)@:/\"\\% "
    HTTP_USER="h$(random_alnum 8)"
    HTTP_PASS="$(random_alnum 20)"

    build_images
    start_environment
    test_startup
    test_socks5_auth
    test_http_proxy
    test_switch
    test_fail_closed
    say "---- packet capture over everything so far (no direct mode used yet)"
    assert_window_clean "whole run before any direct mode" 0 0
    report_counters
    test_direct
    test_corrupt_never_direct
    test_restricted_addresses
    test_dns_rebinding
    test_secrets_not_logged
    test_memory
    test_sidecar_restart
    test_firewall_error
    test_example_compose

    say ""
    say "==== summary: $PASS_COUNT passed, $FAIL_COUNT failed"
    printf '%s' "$RESULTS" | grep '^FAIL' || true
    return "$FAIL_COUNT"
}

main "$@"
exit $?
