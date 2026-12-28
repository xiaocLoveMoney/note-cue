"""账号服务与同步服务共用的底层：打开平台客户端（含时限、异常归类、关闭 HTTP 客户端），以及凭据与会话的加解密。

平台客户端抛出的异常可能带着响应内容，日志只写用户 id、平台与错误类名。
"""

import asyncio
import logging
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from zoneinfo import ZoneInfo

import httpx

from note_cue.consts.study_consts import SYNC_TIMEOUT_SECONDS, StudyPlatform
from note_cue.manager.egress import EgressError, UserHttpClients
from note_cue.manager.secret_box import SecretBox, SecretDecryptError
from note_cue.manager.study.session import dump_session, load_session
from note_cue.manager.study.types import (
    PageChangedError,
    PlatformUnreachableError,
    StudyClient,
    StudyCredential,
    StudyError,
    StudySession,
)
from note_cue.model.orm import StudyAccount

logger = logging.getLogger(__name__)

StudyClientFactory = Callable[[StudyPlatform, httpx.AsyncClient, ZoneInfo], StudyClient]
"""``manager.study.factory.build_study_client`` 的签名；测试里换成假客户端。"""


class StudyGateway:
    """平台客户端的入口（单例，无状态）。"""

    def __init__(
        self, http_clients: UserHttpClients, box: SecretBox, client_factory: StudyClientFactory, tz: ZoneInfo
    ) -> None:
        """
        Args:
            http_clients: 按用户的 HTTP 客户端，每次连接都另建独立的一个。
            box: 系统的加密器，按用户派生后使用。
            client_factory: 建平台客户端。
            tz: 本地时区。
        """
        self._http_clients = http_clients
        self._box = box
        self._client_factory = client_factory
        self._tz = tz

    @asynccontextmanager
    async def connect(
        self, user_id: int, platform: StudyPlatform, *, timeout_seconds: float | None = SYNC_TIMEOUT_SECONDS
    ) -> AsyncIterator[StudyClient]:
        """打开一个平台客户端，退出时（含异常、超时、取消）关闭它的 HTTP 客户端。

        代码块里只做平台请求，不读写数据库：块里的意外异常一律按平台问题归类。

        Args:
            user_id: 用户，决定走哪个出口代理。
            platform: 平台。
            timeout_seconds: 整个代码块的总时限；None 表示由调用方自己限时。

        Raises:
            StudyError: 平台客户端抛出的原样抛出；代理不通、网络错误、超时为 ``PlatformUnreachableError``，
                其他意外为 ``PageChangedError``。
        """
        try:
            http = await self._http_clients.standalone(user_id)
        except EgressError as e:
            raise PlatformUnreachableError("egress proxy is not usable") from e
        try:
            async with asyncio.timeout(timeout_seconds):
                yield self._client_factory(platform, http, self._tz)
        except StudyError:
            raise
        except TimeoutError:
            raise PlatformUnreachableError("platform timed out") from None
        except httpx.HTTPError as e:
            # 异常文本可能带完整地址，不保留因果链
            logger.warning("study http error, user_id=%d, platform=%s, error=%s", user_id, platform, type(e).__name__)
            raise PlatformUnreachableError("platform request failed") from None
        except Exception as e:
            logger.error("study client crashed, user_id=%d, platform=%s, error=%s", user_id, platform, type(e).__name__)
            raise PageChangedError("unexpected platform client failure") from None
        finally:
            await http.aclose()

    def seal(self, user_id: int, text: str) -> str:
        """加密一段文本；空串仍为空串。"""
        return self._box.for_user(user_id).encrypt(text) if text else ""

    def seal_session(self, user_id: int, session: StudySession) -> str:
        """加密登录会话。"""
        return self.seal(user_id, dump_session(session))

    def read_session(self, account: StudyAccount) -> StudySession | None:
        """账号里保存的会话；没有、解不开或格式不认识时为 None（当作登录已失效）。"""
        text = self._open(account, account.session_cipher)
        if not text:
            return None
        try:
            return load_session(text)
        except ValueError:
            logger.warning("study session unreadable, user_id=%d, platform=%s", account.user_id, account.platform)
            return None

    def read_account_name(self, account: StudyAccount) -> str | None:
        """保存的登录账号；扫码绑定的或解不开的为 None。"""
        return self._open(account, account.account_cipher) or None

    def read_credential(self, account: StudyAccount) -> StudyCredential | None:
        """保存的账号密码；扫码绑定的或解不开的为 None。"""
        name = self.read_account_name(account)
        password = self._open(account, account.password_cipher)
        return StudyCredential(name, password) if name and password else None

    def _open(self, account: StudyAccount, cipher: str) -> str:
        if not cipher:
            return ""
        try:
            return self._box.for_user(account.user_id).decrypt(cipher)
        except SecretDecryptError:
            logger.warning("study secret unreadable, user_id=%d, platform=%s", account.user_id, account.platform)
            return ""
