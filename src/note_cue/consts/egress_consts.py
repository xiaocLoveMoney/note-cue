"""出站地址校验与按用户 HTTP 客户端的常量（``manager/egress.py``）。"""

import ipaddress
from enum import StrEnum


class ProxyScheme(StrEnum):
    """出口代理允许的协议。其他协议以后再加。"""

    HTTP = "http"
    SOCKS5 = "socks5"
    SOCKS5H = "socks5h"
    """由代理端解析域名。"""


class EgressDenyReason(StrEnum):
    """出站地址被拒的原因。提示文案只按原因给出，不回显解析结果。"""

    SCHEME = "scheme"
    HOST = "host"
    PORT = "port"
    CREDENTIALS = "credentials"
    ADDRESS = "address"
    RESOLVE = "resolve"


EGRESS_DENY_MESSAGES: dict[EgressDenyReason, str] = {
    EgressDenyReason.SCHEME: "地址协议不被允许",
    EgressDenyReason.HOST: "地址缺少主机名或主机名不被允许",
    EgressDenyReason.PORT: "端口不在允许范围内",
    EgressDenyReason.CREDENTIALS: "服务地址里不能带账号口令",
    EgressDenyReason.ADDRESS: "该地址指向内网、本机或保留地址，不被允许",
    EgressDenyReason.RESOLVE: "无法解析该主机名",
}

INVALID_PROXY_MESSAGE = "代理地址无效：需形如 socks5://主机:端口，协议只能是 http、socks5、socks5h，端口必须写明"
INVALID_PROXY_MASK = "（无效的代理地址）"
"""``mask_proxy_url`` 遇到无法解析的地址时显示的占位文本。"""

ALLOWED_SERVICE_SCHEMES = frozenset({"http", "https"})
"""模型接口、Bark 服务地址允许的协议。"""
DEFAULT_PORTS: dict[str, int] = {"http": 80, "https": 443}
MIN_ALLOWED_PORT = 1
MAX_ALLOWED_PORT = 65535
BLOCKED_PORTS = frozenset({0})
"""端口号范围内额外拒绝的端口。"""

BLOCKED_NETWORKS: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = tuple(
    ipaddress.ip_network(network)
    for network in (
        "0.0.0.0/8",  # 未指定 / 本网络
        "10.0.0.0/8",  # 内网
        "100.64.0.0/10",  # 运营商级 NAT
        "127.0.0.0/8",  # 回环
        "169.254.0.0/16",  # 链路本地（含云元数据 169.254.169.254）
        "172.16.0.0/12",  # 内网
        "192.0.0.0/24",  # IETF 协议分配
        "192.168.0.0/16",  # 内网
        "198.18.0.0/15",  # 基准测试
        "224.0.0.0/4",  # 组播
        "240.0.0.0/4",  # 保留
        "255.255.255.255/32",  # 广播
        "::/128",  # 未指定
        "::1/128",  # 回环
        "::ffff:0:0/96",  # IPv4 映射地址（按映射后的 IPv4 再查一次）
        "64:ff9b::/96",  # NAT64
        "fc00::/7",  # 唯一本地（内网）
        "fe80::/10",  # 链路本地
        "ff00::/8",  # 组播
        "fd00:ec2::254/128",  # AWS IPv6 元数据
    )
)
"""解析出的任何一个地址落在这些网段内就拒绝。"""

METADATA_HOSTNAMES = frozenset({"metadata.google.internal", "metadata", "instance-data"})
"""云元数据服务的常见主机名，不经解析直接拒绝。"""

DNS_RESOLVE_TIMEOUT_SECONDS = 5
USER_HTTP_TIMEOUT_SECONDS = 30
MAX_USER_HTTP_CLIENTS = 64
"""按用户缓存的 HTTP 客户端总数上限，超出按最近使用淘汰。"""
PROXY_PROBE_URL = "https://www.gstatic.com/generate_204"
"""设置页「测试代理」经代理请求的固定探测地址。"""
PROXY_MASK_FORMAT = "{scheme}://{host}:{port}"
IPV6_HOST_FORMAT = "[{host}]"
"""URL 里 IPv6 主机名要加方括号。"""
ROOT_PATH = "/"
RETIRED_CLIENT_CLOSE_DELAY_SECONDS = USER_HTTP_TIMEOUT_SECONDS
"""被替换或淘汰的客户端延迟这么久再关闭，让进行中的请求先完成。"""
"""页面与日志里显示代理地址的格式：不含账号口令。"""
