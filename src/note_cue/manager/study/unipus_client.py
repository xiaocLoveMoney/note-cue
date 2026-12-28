"""U校园的只读客户端：统一登录一次，新旧两版都读，合成一个结果。

很多学生只有其中一版有课，另一版为空是正常情况。
"""

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Mapping

import httpx

from note_cue.clock import now_millis
from note_cue.consts.study_consts import MAX_TASKS_PER_ACCOUNT, OPEN_TASK_STATES
from note_cue.consts.unipus_consts import (
    CAPTCHA_WORDS,
    CREDENTIAL_WORDS,
    FETCH_BUDGET_SECONDS,
    LOGIN_OK_FIELD,
    NEW_BUDGET_SECONDS,
    NEW_SERVICE_URL,
    SSO_LOGIN_API,
    THROTTLE_WORDS,
    UNIPUS_COOKIE_DOMAIN,
    UNIPUS_HOSTS,
)
from note_cue.manager.study.http_session import HostPolicy, Sleep, StudyHttp, ensure_ok
from note_cue.manager.study.parsing import as_dict, clean_text, first_id
from note_cue.manager.study.types import (
    CaptchaRequiredError,
    CredentialRejectedError,
    FetchResult,
    KnownTask,
    PageChangedError,
    PlatformUnreachableError,
    SessionExpiredError,
    StudyCredential,
    StudyError,
    StudySession,
)
from note_cue.manager.study.unipus_common import MAX_MESSAGE_LENGTH, EditionResult, merge_results
from note_cue.manager.study.unipus_new import UnipusNewReader
from note_cue.manager.study.unipus_old import UnipusOldReader

logger = logging.getLogger(__name__)

UNIPUS_POLICY = HostPolicy(UNIPUS_HOSTS, UNIPUS_COOKIE_DOMAIN)
TIMEOUT_GRACE_SECONDS = 1.0
"""逐门课读取自己会在预算用完时停下并保留已读到的；外层的超时晚这么久，只兜底。"""


def _raise_login_refused(message: str) -> None:
    """按平台给的原因分类；原文不进异常文本。"""
    if any(word in message for word in CAPTCHA_WORDS):
        raise CaptchaRequiredError("U校园要求安全验证")
    if any(word in message for word in CREDENTIAL_WORDS):
        raise CredentialRejectedError("U校园账号或密码错误")
    if any(word in message for word in THROTTLE_WORDS):
        raise PlatformUnreachableError("U校园登录过于频繁")
    raise PageChangedError("U校园拒绝了登录，原因不认识")


def _nothing_read(errors: list[StudyError]) -> StudyError:
    """两版都没读到时抛哪个错误。

    只开通一版的账号，没开通的那版每次都像是登录失效；所以两版都失效才算登录失效，
    否则按另一版的错误处理（稍后再试），只标明有一部分是登录失效。
    """
    other = next((error for error in errors if not isinstance(error, SessionExpiredError)), None)
    if other is None:
        return errors[0]
    other.has_expired_part = len(errors) > 1 and any(isinstance(error, SessionExpiredError) for error in errors)
    return other


class UnipusClient:
    """U校园客户端，实现 ``StudyClient``。"""

    def __init__(
        self,
        http: httpx.AsyncClient,
        *,
        clock: Callable[[], int] = now_millis,
        sleep: Sleep = asyncio.sleep,
        budget_seconds: float = FETCH_BUDGET_SECONDS,
        new_budget_seconds: float = NEW_BUDGET_SECONDS,
    ) -> None:
        """
        Args:
            http: 按用户的出口代理建好的客户端，由上层关闭。
            clock: 取当前毫秒时间戳，测试里可替换。
            sleep: 请求间隔的等待函数，测试里可替换。
            budget_seconds: 读两个版本的总时限。
            new_budget_seconds: 其中新版的时限。
        """
        self._http = http
        self._clock = clock
        self._sleep = sleep
        self._budget = budget_seconds
        self._new_budget = new_budget_seconds

    async def login(self, credential: StudyCredential) -> StudySession:
        """用账号密码登录；见 ``StudyClient.login``。"""
        web = self._open(StudySession())
        body = {
            "username": credential.account.strip(),
            "password": credential.password,
            "remember": True,
            "agreement": True,
            "service": NEW_SERVICE_URL,
        }
        response = await web.post_json(SSO_LOGIN_API, body)
        ensure_ok(response)
        payload = as_dict(response.json())
        result = payload.get(LOGIN_OK_FIELD)
        if not isinstance(result, dict):
            if "msg" not in payload:
                raise PageChangedError("U校园登录接口的结构变了")
            _raise_login_refused(clean_text(payload.get("msg"), MAX_MESSAGE_LENGTH))
        cookies = web.cookies.snapshot()
        if not cookies:
            raise PageChangedError("U校园登录接口没有下发登录状态")
        return StudySession(cookies, first_id(as_dict(result), "openid", "openId"))

    async def fetch(self, session: StudySession, known: Mapping[str, KnownTask]) -> FetchResult:
        """读取两个版本的全部作业；见 ``StudyClient.fetch``。"""
        web = self._open(session)
        stop_at = time.monotonic() + self._budget
        new_reader = UnipusNewReader(web, session.user_key, known, self._clock)
        outcomes = [await self._attempt(new_reader.read, min(stop_at, time.monotonic() + self._new_budget))]
        outcomes.append(await self._attempt(UnipusOldReader(web, self._clock).read, stop_at))
        errors = [outcome for outcome in outcomes if isinstance(outcome, StudyError)]
        results = [outcome for outcome in outcomes if isinstance(outcome, EditionResult)]
        if not results:
            raise _nothing_read(errors)
        merged = merge_results(results, is_complete=not errors)
        tasks = sorted(merged.tasks, key=lambda task: task.state not in OPEN_TASK_STATES)
        kept = tuple(tasks[:MAX_TASKS_PER_ACCOUNT])
        return FetchResult(
            tasks=kept,
            is_complete=merged.is_complete and len(kept) == len(tasks),
            session=StudySession(web.cookies.snapshot(), session.user_key),
            unverified_keys=merged.unverified_keys & {task.external_key for task in kept},
            has_expired_part=any(isinstance(error, SessionExpiredError) for error in errors),
        )

    def _open(self, session: StudySession) -> StudyHttp:
        return StudyHttp(self._http, UNIPUS_POLICY, session.cookies, sleep=self._sleep)

    @staticmethod
    async def _attempt(read: Callable[[float], Awaitable[EditionResult]], stop_at: float) -> EditionResult | StudyError:
        """读一个版本；失败（含意外异常）时返回错误，由调用方决定要不要抛。"""
        remaining = stop_at - time.monotonic()
        if remaining <= 0:
            return PlatformUnreachableError("读取 U校园超时")
        try:
            async with asyncio.timeout(remaining + TIMEOUT_GRACE_SECONDS):
                return await read(stop_at)
        except TimeoutError:
            return PlatformUnreachableError("读取 U校园超时")
        except StudyError as e:
            logger.info("unipus edition failed: %s", type(e).__name__)
            return e
        except Exception as e:
            # 一版出了意外不能让另一版也读不了
            logger.warning("unipus edition crashed: %s", type(e).__name__)
            return PageChangedError("U校园的页面内容处理不了")
