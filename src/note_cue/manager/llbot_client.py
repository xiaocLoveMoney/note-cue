"""LuckyLilliaBot（LLBot）WebUI 接口客户端：Auth Token 录入、扫码登录、快速登录与退出。

WebUI 口令由 note-cue 保管（加密存库），首次连接到尚未设置口令的 LLBot 时由本客户端设置；
同一个口令被拒绝后不再重试，避免触发 LLBot 的连续错误锁定。
"""

import hashlib
import logging
from collections.abc import Awaitable, Callable
from typing import Any

import httpx

from note_cue.consts.llbot_consts import (
    AUTH_TOKEN_PATH,
    AUTH_TOKEN_STATUS_PATH,
    INSTANCE_API_PREFIX,
    LLBOT_HTTP_TIMEOUT_SECONDS,
    LOGIN_INFO_PATH,
    LOGIN_QRCODE_PATH,
    LOGOUT_PATH,
    QRCODE_REFRESH_ON,
    QRCODE_REFRESH_PARAM,
    QUICK_LOGIN_LIST_PATH,
    QUICK_LOGIN_PATH,
    SET_PASSWORD_PATH,
    WEBUI_AUTH_REASON_HEADER,
    WEBUI_TOKEN_HEADER,
    WebuiAuthReason,
)

logger = logging.getLogger(__name__)

PasswordProvider = Callable[[], Awaitable[str]]
MAX_ERROR_MESSAGE_LENGTH = 200


class LlbotError(Exception):
    """LLBot 接口调用失败的基类。"""


class LlbotUnreachableError(LlbotError):
    """连不上 LLBot WebUI。"""


class LlbotPasswordRejectedError(LlbotError):
    """LLBot 拒绝了 note-cue 保管的 WebUI 口令（口令不一致或已被锁定）。"""

    def __init__(self, reason: str) -> None:
        super().__init__(f"llbot webui password rejected, reason={reason}")
        self.reason = reason


class LlbotRequestError(LlbotError):
    """LLBot 处理请求失败；``message`` 为 LLBot 返回的提示，可展示给用户。"""

    def __init__(self, message: str, status_code: int) -> None:
        super().__init__(f"llbot request failed, status={status_code}")
        self.message = message[:MAX_ERROR_MESSAGE_LENGTH]
        self.status_code = status_code


def hash_webui_password(password: str) -> str:
    """LLBot 约定的口令摘要：SHA-256 十六进制。"""
    return hashlib.sha256(password.encode("utf-8")).hexdigest()


class LlbotClient:
    """LLBot WebUI 接口客户端。"""

    def __init__(
        self,
        base_url: str,
        instance: str,
        password: PasswordProvider,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        """
        Args:
            base_url: WebUI 地址，如 ``http://llbot:3080``。
            instance: LLBot 实例名。
            password: 返回 note-cue 保管的 WebUI 口令（每次调用现取，看板上修改后立即生效）。
            client: 可注入的 HTTP 客户端，便于测试。
        """
        self._base_url = base_url.rstrip("/")
        self._instance_prefix = INSTANCE_API_PREFIX.format(instance=instance)
        self._password = password
        self._client = client or httpx.AsyncClient(timeout=LLBOT_HTTP_TIMEOUT_SECONDS)
        self._rejected_digest: str | None = None

    async def get_auth_token_status(self) -> dict[str, Any]:
        """Auth Token 与在线状态：``online``、``hasToken``、``validation``、``message``、``loginError``。"""
        return await self._call("GET", AUTH_TOKEN_STATUS_PATH)

    async def set_auth_token(self, token: str) -> None:
        """提交 Auth Token；LLBot 保存后异步校验，校验通过即可扫码。"""
        await self._call("POST", AUTH_TOKEN_PATH, json={"token": token})

    async def get_login_info(self) -> dict[str, Any]:
        """当前账号：``uin``、``nick``、``online`` 等。"""
        return await self._call("GET", LOGIN_INFO_PATH)

    async def get_login_qrcode(self, should_refresh: bool = False) -> dict[str, Any]:
        """登录二维码：``pngBase64QrcodeData``（data URL）、``expireTime``（秒）。"""
        params = {QRCODE_REFRESH_PARAM: QRCODE_REFRESH_ON} if should_refresh else None
        return await self._call("GET", LOGIN_QRCODE_PATH, params=params)

    async def get_quick_login_list(self) -> dict[str, Any]:
        """登录过的账号：``LocalLoginInfoList`` 列表，元素含 ``uin``、``nickName``。"""
        return await self._call("GET", QUICK_LOGIN_LIST_PATH)

    async def quick_login(self, uin: str) -> None:
        """用登录过的账号免扫码登录。"""
        await self._call("POST", QUICK_LOGIN_PATH, json={"uin": uin})

    async def logout(self) -> None:
        """退出当前账号。"""
        await self._call("POST", LOGOUT_PATH)

    async def close(self) -> None:
        """关闭 HTTP 客户端。"""
        await self._client.aclose()

    async def _call(
        self, method: str, path: str, *, json: dict[str, str] | None = None, params: dict[str, str] | None = None
    ) -> dict[str, Any]:
        password = await self._password()
        digest = hash_webui_password(password)
        if digest == self._rejected_digest:
            raise LlbotPasswordRejectedError(WebuiAuthReason.INVALID)
        url = self._base_url + self._instance_prefix + path
        response = await self._send(method, url, digest, json=json, params=params)
        if response.headers.get(WEBUI_AUTH_REASON_HEADER) == WebuiAuthReason.UNSET:
            await self._set_password(password)
            response = await self._send(method, url, digest, json=json, params=params)
        reason = response.headers.get(WEBUI_AUTH_REASON_HEADER)
        if reason:
            if reason != WebuiAuthReason.LOCKED:
                self._rejected_digest = digest
            logger.warning("llbot rejected webui password, reason=%s", reason)
            raise LlbotPasswordRejectedError(reason)
        return self._unwrap(response)

    async def _send(
        self,
        method: str,
        url: str,
        digest: str,
        *,
        json: dict[str, str] | None = None,
        params: dict[str, str] | None = None,
    ) -> httpx.Response:
        try:
            return await self._client.request(
                method, url, headers={WEBUI_TOKEN_HEADER: digest}, json=json, params=params
            )
        except httpx.HTTPError as e:
            raise LlbotUnreachableError(f"llbot request failed: {type(e).__name__}") from e

    async def _set_password(self, password: str) -> None:
        """LLBot 尚未设置 WebUI 口令时，设为 note-cue 保管的口令（只在未设置时被接受）。"""
        try:
            response = await self._client.post(self._base_url + SET_PASSWORD_PATH, json={"token": password})
        except httpx.HTTPError as e:
            raise LlbotUnreachableError(f"llbot set password failed: {type(e).__name__}") from e
        self._unwrap(response)
        logger.info("llbot webui password initialized by note-cue")

    @staticmethod
    def _unwrap(response: httpx.Response) -> dict[str, Any]:
        try:
            body = response.json()
        except ValueError as e:
            raise LlbotRequestError("", response.status_code) from e
        if not isinstance(body, dict) or not body.get("success"):
            message = body.get("message") if isinstance(body, dict) else ""
            raise LlbotRequestError(str(message or ""), response.status_code)
        data = body.get("data")
        return data if isinstance(data, dict) else {}
