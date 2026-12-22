"""与管理后台通信：登记与上报。只走 HTTPS，不跟随跳转，令牌不会被带到别的主机。"""

import urllib.error
import urllib.request
from collections.abc import Mapping
from http.client import HTTPException
from typing import Any

from note_cue_node.consts import (
    HUB_HEARTBEAT_PATH,
    HUB_PROTOCOL,
    HUB_REGISTER_PATH,
    HUB_TIMEOUT_SECONDS,
    MAX_HUB_RESPONSE_BYTES,
    PROGRAM_NAME,
)
from note_cue_node.errors import HubError, HubRejectedError, InstallCodeError
from note_cue_node.files import dump_json, parse_object, require_int, require_object, require_text
from note_cue_node.patterns import TOKEN_PATTERN
from note_cue_node.state import ReleaseTarget
from note_cue_release.consts import MAX_SEQUENCE
from note_cue_release.fetch import Opener, create_opener
from note_cue_release.patterns import VERSION_PATTERN

_HTTP_OK = 200
_HTTP_UNAUTHORIZED = 401
_HTTP_FORBIDDEN = 403
_HTTP_TOO_MANY_REQUESTS = 429


class _HttpError(Exception):
    """管理后台返回了 200 以外的状态码。"""

    def __init__(self, status: int) -> None:
        super().__init__(status)
        self.status = status


class HubClient:
    """管理后台的节点接口。"""

    def __init__(self, hub_url: str, opener: Opener | None = None) -> None:
        """
        Args:
            hub_url: 管理后台地址，已核对是 HTTPS。
            opener: 发请求的对象，必须不自动跟随跳转；默认用 ``create_opener``。
        """
        self._hub_url = hub_url
        self._opener = opener if opener is not None else create_opener()

    def register(self, install_code: str, arch: str) -> str:
        """用安装码换节点令牌。

        Raises:
            InstallCodeError: 安装码无效、过期或已经用过。
            HubError: 管理后台不可用。
        """
        try:
            raw = self._post(HUB_REGISTER_PATH, {"token": install_code, "arch": arch}, {})
        except _HttpError as error:
            if error.status == _HTTP_FORBIDDEN:
                raise InstallCodeError("安装码无效、过期或已经用过，请回网页重新生成安装码") from error
            raise _unavailable(error) from error
        try:
            return require_text(parse_object(raw, ("node_token",))["node_token"], TOKEN_PATTERN)
        except ValueError:
            # 不保留原异常，免得带出响应内容
            raise HubError("管理后台的回应格式不对，请回网页重新生成安装码后再试") from None

    def heartbeat(self, node_token: str, report: Mapping[str, Any]) -> ReleaseTarget | None:
        """上报状态，取回推荐版本。

        Raises:
            HubRejectedError: 令牌无效或已被吊销。
            HubError: 管理后台不可用。
        """
        headers = {"Authorization": f"Bearer {node_token}"}
        try:
            raw = self._post(HUB_HEARTBEAT_PATH, report, headers)
        except _HttpError as error:
            if error.status == _HTTP_UNAUTHORIZED:
                raise HubRejectedError("管理后台不再认识这台服务器，请回网页重新生成安装码并重新登记") from error
            raise _unavailable(error) from error
        try:
            return _parse_recommendation(raw)
        except ValueError as error:
            raise HubError("管理后台的回应格式不对") from error

    def _post(self, path: str, document: Mapping[str, Any], headers: Mapping[str, str]) -> bytes:
        request = urllib.request.Request(  # noqa: S310 -- 地址已核对只走 HTTPS
            f"{self._hub_url}{path}",
            data=dump_json(document),
            headers={"Content-Type": "application/json", "User-Agent": PROGRAM_NAME, **headers},
            method="POST",
        )
        try:
            with self._opener.open(request, timeout=HUB_TIMEOUT_SECONDS) as response:
                if response.status != _HTTP_OK:
                    raise _HttpError(response.status)
                body = response.read(MAX_HUB_RESPONSE_BYTES + 1)
        except urllib.error.HTTPError as error:
            with error:
                raise _HttpError(error.code) from None
        except (OSError, HTTPException, ValueError) as error:
            raise HubError(f"连不上管理后台（{type(error).__name__}）") from error
        if len(body) > MAX_HUB_RESPONSE_BYTES:
            raise HubError("管理后台的回应太长")
        return body


def _unavailable(error: _HttpError) -> HubError:
    if error.status == _HTTP_TOO_MANY_REQUESTS:
        return HubError("请求太频繁，管理后台暂时不接受，请过一会儿再试")
    return HubError(f"管理后台返回了错误（HTTP {error.status}）")


def _parse_recommendation(raw: bytes) -> ReleaseTarget | None:
    fields = parse_object(raw, ("protocol", "recommended"))
    if type(fields["protocol"]) is not int or fields["protocol"] != HUB_PROTOCOL:
        raise ValueError("协议版本不支持")
    if fields["recommended"] is None:
        return None
    recommended = require_object(fields["recommended"], ("version", "sequence"))
    return ReleaseTarget(
        version=require_text(recommended["version"], VERSION_PATTERN),
        sequence=require_int(recommended["sequence"], MAX_SEQUENCE),
    )
