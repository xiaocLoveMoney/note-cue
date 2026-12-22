# 代理槽位边车：按 egress.conf 里显式写的 mode 控制同一网络命名空间里应用容器的出站。mode=direct 直连；
# mode=proxy 时全部出站 TCP 经 redsocks 转进 HTTP / SOCKS5 代理，UDP、ICMP、IPv6 拒绝；没有文件、内容非法、mode 缺失
# 或未知时一切出站拒绝。设计与实测见 docs/design/multi-user/proxy-slot.md。
#
# 基础镜像用 Debian 而不是 Alpine：Alpine 3.23 的 redsocks 0.5-r3（musl 构建）实测 http-connect 收到代理的 200 后不转发数据，
# Debian trixie 的 redsocks 0.5-2 同场景正常。与 note-cue 应用镜像（python:3.12-slim）同属 trixie-slim，服务器上可共用底层。
#
# 构建时只访问 Debian 软件源（不从 GitHub 下载任何东西）；国内服务器传 APT_MIRROR 走镜像（用 http，slim 镜像没有 CA 证书，
# apt 仍会校验软件包签名），例如
#   docker build --build-arg APT_MIRROR=http://mirrors.cloud.tencent.com -t note-cue-proxy-slot:local .
# 基础镜像经 Docker 已配置的镜像源拉取；也可用 BASE_IMAGE 指向私有仓库里的同版本镜像。
ARG BASE_IMAGE=debian:trixie-slim
FROM ${BASE_IMAGE}

ARG APT_MIRROR=
# 中继进程（redsocks）专用的固定 uid/gid：防火墙按这个 uid 放行到代理的连接
ARG RELAY_UID=61080

RUN set -eu; \
    if [ -n "$APT_MIRROR" ]; then \
        sed -i "s#http://deb.debian.org#${APT_MIRROR%/}#g" /etc/apt/sources.list.d/debian.sources; \
    fi; \
    apt-get update; \
    DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        redsocks iptables netcat-openbsd iproute2; \
    rm -rf /var/lib/apt/lists/*; \
    groupadd -r -g "$RELAY_UID" proxyslot; \
    useradd -r -u "$RELAY_UID" -g proxyslot -M -d /nonexistent -s /usr/sbin/nologin proxyslot; \
    mkdir -p /proxy-slot /run/proxy-slot

COPY --chmod=0755 proxy-slot.sh /usr/local/bin/proxy-slot.sh
COPY --chmod=0755 proxy-slot-health.sh /usr/local/bin/proxy-slot-health.sh
# 用基础镜像自带的 perl-base；构建时先试跑一次，换了没有 perl 的基础镜像会在这里失败
COPY --chmod=0755 resolve-proxy-host.pl /usr/local/bin/resolve-proxy-host.pl
COPY --chmod=0644 blocked-networks.txt /usr/local/share/proxy-slot/blocked-networks.txt
RUN test "$(resolve-proxy-host.pl /usr/local/share/proxy-slot/blocked-networks.txt 127.0.0.1 0)" = "blocked"

ENV PROXY_SLOT_RELAY_UID=${RELAY_UID}

HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --start-interval=1s --retries=3 \
    CMD ["/usr/local/bin/proxy-slot-health.sh"]

ENTRYPOINT ["/usr/local/bin/proxy-slot.sh"]
