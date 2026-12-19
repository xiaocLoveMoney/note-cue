"""LuckyLilliaBot（LLBot）WebUI 接口客户端：Auth Token 录入、扫码登录、快速登录与退出。

管理口令的来源按优先级：看板保存在库里的口令（用户填写或 note-cue 生成）→ 自动读取 LLBot 的口令文件。
两者都没有时先不带口令探测（LLBot 不把它计入错误次数）：LLBot 还没设置口令才生成一个、设置并存库；
LLBot 已有口令则进入「需要填写口令」，不发送任何猜测。

LLBot 连续 4 次口令错误会锁定 1 小时，所以：
- 被判错的口令把指纹（以会话密钥为键的 HMAC，不是口令摘要）持久化，同一来源里的口令没变就不再发送，跨重启有效；
- 锁定期间在内存里记下解锁时间，到点之前不再发任何请求。

口令、口令摘要与口令文件内容一律不进日志、不进异常信息。
"""

import asyncio
import hashlib
import logging
import math
import os
import secrets
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

import httpx

from note_cue.clock import now_millis
from note_cue.consts.llbot_consts import (
    AUTH_TOKEN_PATH,
    AUTH_TOKEN_STATUS_PATH,
    INSTANCE_API_PREFIX,
    LLBOT_HTTP_TIMEOUT_SECONDS,
    LOCK_REMAINING_MINUTES_FIELD,
    LOGIN_INFO_PATH,
    LOGIN_QRCODE_PATH,
    LOGOUT_PATH,
    MAX_LOCK_MINUTES,
    MAX_WEBUI_PASSWORD_FILE_BYTES,
    MIN_LOCK_MINUTES,
    QRCODE_REFRESH_ON,
    QRCODE_REFRESH_PARAM,
    QUICK_LOGIN_LIST_PATH,
    QUICK_LOGIN_PATH,
    SET_PASSWORD_PATH,
    WEBUI_AUTH_REASON_HEADER,
    WEBUI_PASSWORD_BYTES,
    WEBUI_TOKEN_HEADER,
    WebuiAuthReason,
    WebuiPasswordSlot,
    WebuiPasswordSource,
)
from note_cue.consts.qq_device_consts import (
    LOGIN_CANCEL_PATH,
    LOGIN_CAPTCHA_PATH,
    LOGIN_NEW_DEVICE_PATH,
    LOGIN_STATE_PATH,
    PASSWORD_LOGIN_PATH,
    PLUGIN_CONFIG_PATH,
    PLUGIN_SCHEMA_PATH,
    PLUGINS_PATH,
    SUPPORTED_PROTOCOLS_PATH,
)
from note_cue.consts.time_consts import MILLIS_PER_MINUTE

logger = logging.getLogger(__name__)

Clock = Callable[[], int]
MAX_ERROR_MESSAGE_LENGTH = 200


class LlbotError(Exception):
    """LLBot 接口调用失败的基类。"""


class LlbotUnreachableError(LlbotError):
    """连不上 LLBot WebUI。"""


class LlbotPasswordRejectedError(LlbotError):
    """可用来源里的口令都已被 LLBot 判定为错误（或 LLBot 给出了无法识别的拒绝原因）。"""

    def __init__(self, reason: str) -> None:
        super().__init__(f"llbot webui password rejected, reason={reason}")
        self.reason = reason


class LlbotPasswordRequiredError(LlbotError):
    """LLBot 已设置口令，而 note-cue 两个来源里都没有可用口令：需要用户在看板上填写。"""

    def __init__(self) -> None:
        super().__init__("llbot webui password required")


class LlbotLockedError(LlbotError):
    """LLBot 因口令连续错误锁定了管理接口；``remaining_minutes`` 为剩余分钟数（向上取整）。"""

    def __init__(self, remaining_minutes: int) -> None:
        super().__init__(f"llbot webui locked, remaining_minutes={remaining_minutes}")
        self.remaining_minutes = remaining_minutes


class LlbotRequestError(LlbotError):
    """LLBot 处理请求失败；``message`` 为 LLBot 返回的提示，可展示给用户。"""

    def __init__(self, message: str, status_code: int) -> None:
        super().__init__(f"llbot request failed, status={status_code}")
        self.message = message[:MAX_ERROR_MESSAGE_LENGTH]
        self.status_code = status_code


def hash_webui_password(plain: str) -> str:
    """LLBot 约定的口令摘要：SHA-256 十六进制。"""
    return hashlib.sha256(plain.encode("utf-8")).hexdigest()


def create_default_http_client() -> httpx.AsyncClient:
    """没有注入 HTTP 客户端时使用的默认客户端（测试里会被替换成「连不上」的传输层）。"""
    return httpx.AsyncClient(timeout=LLBOT_HTTP_TIMEOUT_SECONDS)


@dataclass(frozen=True, slots=True)
class StoredWebuiPassword:
    """库里保存的管理口令及被拒指纹。

    Attributes:
        value: 口令明文；没有或解不开时为空串。
        source: ``DASHBOARD``、``GENERATED`` 或 ``UNSET``。
        is_unreadable: 库里有密文但解不开（``SESSION_SECRET`` 换过）；此时不生成、不覆盖。
        rejected: 各来源位置被 LLBot 判错的口令指纹。
    """

    value: str = ""
    source: WebuiPasswordSource = WebuiPasswordSource.UNSET
    is_unreadable: bool = False
    rejected: Mapping[WebuiPasswordSlot, str] = field(default_factory=dict)


class WebuiPasswordStore(Protocol):
    """管理口令与被拒指纹的持久化（由 Service 层的设置服务实现）。"""

    async def load_llbot_password(self) -> StoredWebuiPassword:
        """读出库里的口令与被拒指纹。"""
        ...

    def fingerprint_llbot_password(self, plain: str) -> str:
        """口令指纹：以会话密钥为键的 HMAC，不能用来向 LLBot 认证。"""
        ...

    async def save_generated_llbot_password(self, plain: str) -> bool:
        """保存 note-cue 生成的口令；库里已有密文（包括解不开的）时不覆盖并返回 False。"""
        ...

    async def save_llbot_rejections(self, rejected: Mapping[WebuiPasswordSlot, str]) -> None:
        """覆盖保存各来源位置的被拒指纹；位置不在映射里表示清除。"""
        ...


class WebuiPasswordFile:
    """读取 LLBot 的口令文件：不存在、读不了、为空、超过大小上限都当作没有；按 mtime 与大小变化重读。"""

    def __init__(self, path: Path) -> None:
        """
        Args:
            path: 口令文件路径（LLBot 数据目录下的 ``webui_token.txt``）。
        """
        self._path = path
        self._stamp: tuple[int, int] | None = None
        self._value = ""

    async def read(self) -> str:
        """当前文件里的口令（去掉首尾空白）；没有时为空串。"""
        return await asyncio.to_thread(self._read_sync)

    def _read_sync(self) -> str:
        try:
            stat = os.stat(self._path)
        except OSError:
            self._stamp, self._value = None, ""
            return ""
        stamp = (stat.st_mtime_ns, stat.st_size)
        if stamp != self._stamp:
            self._stamp, self._value = stamp, self._load()
        return self._value

    def _load(self) -> str:
        try:
            with open(self._path, "rb") as file:
                data = file.read(MAX_WEBUI_PASSWORD_FILE_BYTES + 1)
        except OSError as e:
            logger.info("llbot webui password file unreadable: %s", type(e).__name__)
            return ""
        if len(data) > MAX_WEBUI_PASSWORD_FILE_BYTES:
            logger.warning("llbot webui password file too large, ignored, limit=%d", MAX_WEBUI_PASSWORD_FILE_BYTES)
            return ""
        try:
            return data.decode("utf-8").strip()
        except UnicodeDecodeError:
            logger.warning("llbot webui password file is not utf-8, ignored")
            return ""


@dataclass(frozen=True, slots=True)
class WebuiPasswordStatus:
    """看板「LLBot 管理口令」卡片要展示的状态（不含口令本身与长度）。

    Attributes:
        source: 当前会使用的口令来源；都没有或都已被拒为 ``UNSET``。
        has_stored: 库里保存着口令（看板填写或 note-cue 生成，包括解不开的），可以清除。
        is_stored_rejected: 库里的口令已被 LLBot 判定为错误。
        is_stored_unreadable: 库里的口令解不开（``SESSION_SECRET`` 换过）。
        is_file_rejected: 口令文件里的口令已被 LLBot 判定为错误。
        locked_minutes: LLBot 锁定的剩余分钟数；没锁定为 0。
    """

    source: WebuiPasswordSource
    has_stored: bool = False
    is_stored_rejected: bool = False
    is_stored_unreadable: bool = False
    is_file_rejected: bool = False
    locked_minutes: int = 0


@dataclass(frozen=True, slots=True)
class _Candidate:
    slot: WebuiPasswordSlot
    source: WebuiPasswordSource
    plain: str
    fingerprint: str


@dataclass(slots=True)
class _Credentials:
    stored: StoredWebuiPassword
    candidates: list[_Candidate]
    """还能发送的口令，按优先级排列（已被判错的不在内）。"""
    rejected: dict[WebuiPasswordSlot, str]
    """各来源位置的被拒指纹（随本次调用更新）。"""
    skipped: set[WebuiPasswordSlot]
    """因为曾被判错而没有列入候选的来源位置。"""


class LlbotClient:
    """LLBot WebUI 接口客户端。"""

    def __init__(
        self,
        base_url: str,
        instance: str,
        store: WebuiPasswordStore,
        password_file: WebuiPasswordFile,
        client: httpx.AsyncClient | None = None,
        clock: Clock = now_millis,
    ) -> None:
        """
        Args:
            base_url: WebUI 地址，如 ``http://llbot:3080``。
            instance: LLBot 实例名。
            store: 库里的口令与被拒指纹（每次调用现取，看板上修改后立即生效）。
            口令文件（参数 password_file）：LLBot 的 WebUI 口令文件。
            client: 可注入的 HTTP 客户端，便于测试。
            clock: 当前毫秒时间戳，便于测试锁定倒计时。
        """
        self._base_url = base_url.rstrip("/")
        self._instance_prefix = INSTANCE_API_PREFIX.format(instance=instance)
        self._store = store
        self._password_file = password_file
        self._client = client or create_default_http_client()
        self._clock = clock
        self._locked_until = 0
        # 串行化：并发请求（页面与轮询）不会拿同一个错误口令各试一次
        self._mutex = asyncio.Lock()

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

    async def get_supported_protocols(self) -> dict[str, Any]:
        """签名服务允许当前 Auth Token 使用的纯协议：``protocols``、``quas``、``source``。"""
        return await self._call("GET", SUPPORTED_PROTOCOLS_PATH)

    async def list_plugins(self) -> list[Any]:
        """已安装的插件列表，元素含 ``id``、``name`` 等；内容不可信，由调用方检查。"""
        data = await self._call_data("GET", PLUGINS_PATH)
        return data if isinstance(data, list) else []

    async def get_plugin_schema(self, plugin_id: str) -> dict[str, Any]:
        """插件配置：``effective``（含默认值的生效配置）与 ``rev``（乐观锁版本）。

        Args:
            plugin_id: 插件 id，调用方须先按 ``PLUGIN_ID_PATTERN`` 校验。
        """
        return await self._call("GET", PLUGIN_SCHEMA_PATH.format(plugin_id=plugin_id))

    async def update_plugin_config(self, plugin_id: str, config: dict[str, Any], if_rev: str | int) -> None:
        """整体写入插件配置；``if_rev`` 与 LLBot 当前版本不一致时 LLBot 返回 409。

        Args:
            plugin_id: 插件 id，调用方须先按 ``PLUGIN_ID_PATTERN`` 校验。
            config: 完整配置。
            if_rev: 读取配置时拿到的 ``rev``。

        Raises:
            LlbotRequestError: LLBot 拒绝，冲突时 ``status_code`` 为 409。
        """
        await self._call(
            "PUT", PLUGIN_CONFIG_PATH.format(plugin_id=plugin_id), json={"config": config, "ifRev": if_rev}
        )

    async def get_password_login_state(self) -> dict[str, Any]:
        """账号密码登录的进度：``phase``、``message``、``error``、``captcha``、``newDevice`` 等。"""
        return await self._call("GET", LOGIN_STATE_PATH)

    async def password_login(self, uin: str, password: str) -> dict[str, Any]:
        """发起账号密码登录，返回登录进度。密码只放在这一次请求体里，不记日志、不进异常信息。

        Raises:
            LlbotRequestError: LLBot 拒绝，``message`` 为它给出的原因。
        """
        return await self._call("POST", PASSWORD_LOGIN_PATH, json={"uin": uin, "password": password})

    async def submit_login_captcha(self, ticket: str, randstr: str) -> dict[str, Any]:
        """提交滑块验证结果；sid 由 LLBot 沿用本次登录流程里记下的值。"""
        return await self._call("POST", LOGIN_CAPTCHA_PATH, json={"ticket": ticket, "randstr": randstr})

    async def submit_new_device_sig(self, sig: str) -> dict[str, Any]:
        """手动提交新设备验证凭证（``deviceCheckSucceedSig``）。"""
        return await self._call("POST", LOGIN_NEW_DEVICE_PATH, json={"sig": sig})

    async def cancel_password_login(self) -> None:
        """取消进行中的账号密码登录。"""
        await self._call("POST", LOGIN_CANCEL_PATH)

    async def close(self) -> None:
        """关闭 HTTP 客户端。"""
        await self._client.aclose()

    async def password_status(self) -> WebuiPasswordStatus:
        """管理口令的来源与状态，供看板展示；只读库和口令文件，不访问 LLBot。"""
        credentials = await self._credentials()
        stored = credentials.stored
        return WebuiPasswordStatus(
            source=credentials.candidates[0].source if credentials.candidates else WebuiPasswordSource.UNSET,
            has_stored=bool(stored.value) or stored.is_unreadable,
            is_stored_rejected=WebuiPasswordSlot.STORED in credentials.skipped,
            is_stored_unreadable=stored.is_unreadable,
            is_file_rejected=WebuiPasswordSlot.FILE in credentials.skipped,
            locked_minutes=self._remaining_lock_minutes(),
        )

    async def _call(
        self, method: str, path: str, *, json: dict[str, Any] | None = None, params: dict[str, str] | None = None
    ) -> dict[str, Any]:
        """带鉴权调用 LLBot，返回对象形式的 ``data``；``data`` 不是对象时返回空字典。"""
        data = await self._call_data(method, path, json=json, params=params)
        return data if isinstance(data, dict) else {}

    async def _call_data(
        self, method: str, path: str, *, json: dict[str, Any] | None = None, params: dict[str, str] | None = None
    ) -> Any:
        """带鉴权调用 LLBot 并返回响应里原样的 ``data``（类型不可信，由调用方检查）。所有请求都经这里鉴权。"""
        async with self._mutex:
            self._raise_if_locked()
            url = self._base_url + self._instance_prefix + path
            credentials = await self._credentials()
            for candidate in credentials.candidates:
                response = await self._send(method, url, candidate.plain, json=json, params=params)
                reason = response.headers.get(WEBUI_AUTH_REASON_HEADER)
                if reason == WebuiAuthReason.UNSET:
                    await self._set_password(candidate.plain)
                    response = await self._send(method, url, candidate.plain, json=json, params=params)
                    reason = response.headers.get(WEBUI_AUTH_REASON_HEADER)
                if not reason:
                    await self._clear_rejection(candidate.fingerprint, credentials, candidate.slot)
                    return self._unwrap(response)
                if reason == WebuiAuthReason.LOCKED:
                    raise self._lock_from(response)
                # wrong、required（带了口令却被当作没带）以及未知原因一律按拒绝处理：记下指纹，不再重试
                await self._reject(candidate, credentials, reason)
            return await self._probe(method, url, credentials, json=json, params=params)

    async def _probe(
        self,
        method: str,
        url: str,
        credentials: _Credentials,
        *,
        json: dict[str, Any] | None,
        params: dict[str, str] | None,
    ) -> Any:
        """没有可发送的口令：不带口令探测一次（LLBot 不计入错误次数），只有 LLBot 还没设置口令时才设置。"""
        response = await self._send(method, url, None, json=json, params=params)
        reason = response.headers.get(WEBUI_AUTH_REASON_HEADER)
        if not reason:
            return self._unwrap(response)
        if reason == WebuiAuthReason.LOCKED:
            raise self._lock_from(response)
        if reason == WebuiAuthReason.REQUIRED:
            if credentials.skipped:
                raise LlbotPasswordRejectedError(WebuiAuthReason.WRONG)
            raise LlbotPasswordRequiredError()
        if reason != WebuiAuthReason.UNSET:
            logger.warning("llbot refused an unauthenticated probe, reason=%s", reason)
            raise LlbotPasswordRejectedError(reason)
        initial = await self._password_for_unset_llbot(credentials.stored)
        await self._set_password(initial)
        response = await self._send(method, url, initial, json=json, params=params)
        reason = response.headers.get(WEBUI_AUTH_REASON_HEADER)
        if reason == WebuiAuthReason.LOCKED:
            raise self._lock_from(response)
        if reason:
            logger.warning("llbot refused the password it was just given, reason=%s", reason)
            raise LlbotPasswordRejectedError(reason)
        await self._clear_rejection(self._store.fingerprint_llbot_password(initial), credentials)
        return self._unwrap(response)

    async def _password_for_unset_llbot(self, stored: StoredWebuiPassword) -> str:
        """LLBot 还没有口令时设给它的口令：库里有就用库里的；解不开时不生成也不覆盖；否则生成并先存库。

        Raises:
            LlbotPasswordRequiredError: 库里的口令解不开，需要用户重新填写或改回原来的 ``SESSION_SECRET``。
        """
        if stored.value:
            return stored.value
        if stored.is_unreadable:
            logger.warning("stored llbot webui password cannot be decrypted; not generating a replacement")
            raise LlbotPasswordRequiredError()
        generated = secrets.token_urlsafe(WEBUI_PASSWORD_BYTES)
        # 先存库再设置：设置成功而存库失败会让 note-cue 自己也不知道口令
        if not await self._store.save_generated_llbot_password(generated):
            raise LlbotPasswordRequiredError()
        return generated

    async def _credentials(self) -> _Credentials:
        stored = await self._store.load_llbot_password()
        rejected = dict(stored.rejected)
        file_value = await self._password_file.read()
        sources = (
            (WebuiPasswordSlot.STORED, stored.source, stored.value),
            (WebuiPasswordSlot.FILE, WebuiPasswordSource.FILE, file_value),
        )
        candidates: list[_Candidate] = []
        skipped: set[WebuiPasswordSlot] = set()
        seen: set[str] = set()
        for slot, source, plain in sources:
            if not plain or plain in seen:
                continue
            seen.add(plain)
            fingerprint = self._store.fingerprint_llbot_password(plain)
            if rejected.get(slot) == fingerprint:
                skipped.add(slot)
                continue
            candidates.append(_Candidate(slot, source, plain, fingerprint))
        return _Credentials(stored, candidates, rejected, skipped)

    async def _clear_rejection(
        self, fingerprint: str, credentials: _Credentials, accepted_slot: WebuiPasswordSlot | None = None
    ) -> None:
        """口令被接受：清掉与它相同的被拒指纹，以及它所在来源位置的旧记录（只在确有记录时写库）。"""
        remaining = {
            slot: value
            for slot, value in credentials.rejected.items()
            if value != fingerprint and slot != accepted_slot
        }
        if remaining == credentials.rejected:
            return
        credentials.rejected = remaining
        await self._store.save_llbot_rejections(remaining)
        logger.info("llbot accepted a previously rejected webui password; rejection cleared")

    async def _reject(self, candidate: _Candidate, credentials: _Credentials, reason: str) -> None:
        logger.warning("llbot rejected webui password, source=%s, reason=%s", candidate.source.value, reason)
        credentials.rejected = {**credentials.rejected, candidate.slot: candidate.fingerprint}
        credentials.skipped.add(candidate.slot)
        await self._store.save_llbot_rejections(credentials.rejected)

    def _raise_if_locked(self) -> None:
        minutes = self._remaining_lock_minutes()
        if minutes:
            raise LlbotLockedError(minutes)

    def _remaining_lock_minutes(self) -> int:
        remaining = self._locked_until - self._clock()
        return math.ceil(remaining / MILLIS_PER_MINUTE) if remaining > 0 else 0

    def _lock_from(self, response: httpx.Response) -> LlbotLockedError:
        """按响应体的剩余分钟数记下解锁时间；值不合法按 1 小时。"""
        try:
            body = response.json()
        except ValueError:
            body = None
        value = body.get(LOCK_REMAINING_MINUTES_FIELD) if isinstance(body, dict) else None
        is_int = isinstance(value, int) and not isinstance(value, bool)
        minutes = value if is_int and MIN_LOCK_MINUTES <= value <= MAX_LOCK_MINUTES else MAX_LOCK_MINUTES
        self._locked_until = self._clock() + minutes * MILLIS_PER_MINUTE
        logger.warning("llbot webui is locked, remaining_minutes=%d; requests paused until then", minutes)
        return LlbotLockedError(minutes)

    async def _send(
        self,
        method: str,
        url: str,
        plain: str | None,
        *,
        json: dict[str, Any] | None = None,
        params: dict[str, str] | None = None,
    ) -> httpx.Response:
        headers = {WEBUI_TOKEN_HEADER: hash_webui_password(plain)} if plain else None
        try:
            return await self._client.request(method, url, headers=headers, json=json, params=params)
        except httpx.HTTPError as e:
            raise LlbotUnreachableError(f"llbot request failed: {type(e).__name__}") from e

    async def _set_password(self, plain: str) -> None:
        """LLBot 尚未设置 WebUI 口令时设置它。这个请求不带口令：LLBot 若其实已有口令，只会回 required，不计错误。"""
        try:
            response = await self._client.post(self._base_url + SET_PASSWORD_PATH, json={"token": plain})
        except httpx.HTTPError as e:
            raise LlbotUnreachableError(f"llbot set password failed: {type(e).__name__}") from e
        reason = response.headers.get(WEBUI_AUTH_REASON_HEADER)
        if reason == WebuiAuthReason.LOCKED:
            raise self._lock_from(response)
        if reason:
            raise LlbotPasswordRejectedError(reason)
        self._unwrap(response)
        logger.info("llbot webui password initialized by note-cue")

    @staticmethod
    def _unwrap(response: httpx.Response) -> Any:
        try:
            body = response.json()
        except ValueError as e:
            raise LlbotRequestError("", response.status_code) from e
        if not isinstance(body, dict) or not body.get("success"):
            message = body.get("message") if isinstance(body, dict) else ""
            raise LlbotRequestError(str(message or ""), response.status_code)
        return body.get("data")
