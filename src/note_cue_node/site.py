"""检查域名与网站：解析到哪里、能不能从外面的网址打开。"""

import ipaddress
import json
import socket
import ssl
import urllib.error
import urllib.request
from http.client import HTTPException

from note_cue_node.consts import COMMAND_TIMEOUT_SECONDS, MAX_HUB_RESPONSE_BYTES, PROGRAM_NAME, SITE_HEALTH_PATH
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


def site_problem(domain: str) -> str:
    """从公开的网址访问一次网站，返回问题说明，正常时为空串。证书按系统设置校验。"""
    request = urllib.request.Request(  # noqa: S310 -- 固定走 HTTPS
        f"https://{domain}{SITE_HEALTH_PATH}", headers={"User-Agent": PROGRAM_NAME}
    )
    opener = create_opener()
    try:
        with opener.open(request, timeout=_SITE_TIMEOUT_SECONDS) as response:
            document = json.loads(response.read(MAX_HUB_RESPONSE_BYTES))
    except urllib.error.HTTPError as error:
        with error:
            return f"网站返回了错误（HTTP {error.code}）"
    except urllib.error.URLError as error:
        is_certificate_problem = isinstance(error.reason, ssl.SSLError)
        return "证书还没有准备好" if is_certificate_problem else "网站打不开"
    except (OSError, HTTPException, ValueError, RecursionError):
        return "网站打不开"
    is_ok = isinstance(document, dict) and document.get("status") == "ok"
    return "" if is_ok else "这个网址打开的不是本机的网站"
