"""检查域名与网站：解析到哪里、能不能从外面的网址打开。"""

import ipaddress
import json
import socket
import ssl
import urllib.error
import urllib.request
from http.client import HTTPException

from note_cue_node.consts import (
    COMMAND_TIMEOUT_SECONDS,
    HUB_HEALTH_PATH,
    HUB_TIMEOUT_SECONDS,
    MAX_HUB_RESPONSE_BYTES,
    PROGRAM_NAME,
    SITE_HEALTH_PATH,
)
from note_cue_node.errors import ConfigError
from note_cue_node.patterns import DOMAIN_PATTERN
from note_cue_release.fetch import create_opener

_HTTPS_PORT = 443
_SITE_TIMEOUT_SECONDS = min(10, COMMAND_TIMEOUT_SECONDS)
# 只用来让系统选出对外的网卡，UDP 的 connect 不发出任何数据
_ROUTE_PROBE_ADDRESS = ("192.0.2.1", 9)


def normalize_domain(value: str) -> str:
    """核对域名并转成小写。

    Raises:
        ConfigError: 格式不对。
    """
    domain = value.strip().lower()
    if DOMAIN_PATTERN.fullmatch(domain) is None:
        raise ConfigError("域名格式不对，只写域名本身，不要带 https://")
    return domain


def normalize_public_ip(value: str) -> str:
    """核对公网 IPv4 地址。

    Raises:
        ConfigError: 不是公网 IPv4 地址。
    """
    try:
        address = ipaddress.IPv4Address(value.strip())
    except ValueError as error:
        raise ConfigError("IP 地址格式不对，应该是四段数字，例如 203.0.113.7") from error
    if not address.is_global:
        raise ConfigError("这是内网地址，请填云服务商控制台里显示的公网 IP")
    return str(address)


def detect_public_ip() -> str:
    """网卡上直接绑着公网地址时返回它；云服务器大多只看得到内网地址，返回空串。不访问任何外部服务。"""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(_ROUTE_PROBE_ADDRESS)
            address = probe.getsockname()[0]
    except OSError:
        return ""
    return address if ipaddress.IPv4Address(address).is_global else ""


def resolve_domain(domain: str) -> tuple[str, ...]:
    """查询域名的 IPv4 地址，排序去重；还没有记录时为空。"""
    try:
        results = socket.getaddrinfo(domain, _HTTPS_PORT, socket.AF_INET, socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        return ()
    return tuple(sorted({str(result[4][0]) for result in results}))


def fetch_health(url: str, timeout: float) -> bool:
    """请求一次健康检查网址，回答的是 ``{"status": "ok"}`` 才算正常。证书按系统设置校验，不跟随跳转。

    Args:
        url: 完整的 HTTPS 网址。
        timeout: 从连接到读完正文的总秒数。

    Raises:
        OSError: 连不上、超时或状态码不对（``URLError`` 与 ``HTTPError`` 都是它的子类）。
        HTTPException: 响应不合 HTTP 格式。
        ValueError: 正文不是 JSON。
        RecursionError: 正文嵌套太深。
    """
    request = urllib.request.Request(url, headers={"User-Agent": PROGRAM_NAME})  # noqa: S310 -- 调用方只给 HTTPS
    with create_opener().open(request, timeout=timeout) as response:
        document = json.loads(response.read(MAX_HUB_RESPONSE_BYTES))
    return isinstance(document, dict) and document.get("status") == "ok"


def is_hub_reachable(hub_url: str) -> bool:
    """能否打开管理后台。"""
    try:
        return fetch_health(f"{hub_url}{HUB_HEALTH_PATH}", HUB_TIMEOUT_SECONDS)
    except (OSError, HTTPException, ValueError, RecursionError):
        return False


def site_problem(domain: str) -> str:
    """从公开的网址访问一次网站，返回问题说明，正常时为空串。证书按系统设置校验。"""
    try:
        is_ok = fetch_health(f"https://{domain}{SITE_HEALTH_PATH}", _SITE_TIMEOUT_SECONDS)
    except urllib.error.HTTPError as error:
        with error:
            return f"网站返回了错误（HTTP {error.code}）"
    except urllib.error.URLError as error:
        is_certificate_problem = isinstance(error.reason, ssl.SSLError)
        return "证书还没有准备好" if is_certificate_problem else "网站打不开"
    except (OSError, HTTPException, ValueError, RecursionError):
        return "网站打不开"
    return "" if is_ok else "这个网址打开的不是本机的网站"
