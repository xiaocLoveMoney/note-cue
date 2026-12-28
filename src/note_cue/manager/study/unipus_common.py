"""U校园新旧两版共用的部分：换取站点登录、判断登录失效、逐门课读取。"""

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from http import HTTPStatus
from typing import Any
from urllib.parse import urlencode

from note_cue.consts.unipus_consts import CAS_LOGIN_URL, LOGGED_OUT_CODES, LOGGED_OUT_WORDS, SSO_HOST
from note_cue.manager.study.http_session import RedirectBlockedError, StudyHttp, StudyResponse, ensure_ok
from note_cue.manager.study.parsing import clean_text, to_int
from note_cue.manager.study.types import (
    PageChangedError,
    PlatformUnreachableError,
    RemoteTask,
    SessionExpiredError,
    StudyError,
)

logger = logging.getLogger(__name__)

MAX_MESSAGE_LENGTH = 200
STATUS_FIELDS = ("code", "status")
SESSION_EXPIRED_MESSAGE = "U校园登录已失效"


@dataclass(frozen=True, slots=True)
class EditionResult:
    """一个版本（或一门课）的读取结果。"""

    tasks: tuple[RemoteTask, ...] = ()
    is_complete: bool = True
    unverified_keys: frozenset[str] = frozenset()


def merge_results(results: Iterable[EditionResult], *, is_complete: bool) -> EditionResult:
    """合并多份结果；任何一份不完整，合起来就不完整。"""
    parts = tuple(results)
    return EditionResult(
        tasks=tuple(task for part in parts for task in part.tasks),
        is_complete=is_complete and all(part.is_complete for part in parts),
        unverified_keys=frozenset(key for part in parts for key in part.unverified_keys),
    )


def is_sso_page(response: StudyResponse) -> bool:
    """是否停在统一登录页：没有登录，或登录已失效。"""
    return response.host == SSO_HOST


async def enter_service(web: StudyHttp, service_url: str) -> None:
    """用统一登录的 Cookie 换取某个站点的登录。

    Raises:
        SessionExpiredError: 统一登录也失效了。
    """
    try:
        response = await web.get(f"{CAS_LOGIN_URL}?{urlencode({'service': service_url})}")
    except RedirectBlockedError:
        # 登录后可能被带到别的站点；Cookie 已经收下，登录成没成由调用方重读一次来判断
        logger.info("unipus service login stopped early")
        return
    if is_sso_page(response):
        raise SessionExpiredError(SESSION_EXPIRED_MESSAGE)


def read_api(response: StudyResponse) -> dict[str, Any]:
    """检查接口响应并返回 JSON 对象。

    Raises:
        SessionExpiredError: 没有登录。
        PlatformUnreachableError: 5xx、限流或被拦截。
        PageChangedError: 不是预期的 JSON。
    """
    if is_sso_page(response) or response.status == HTTPStatus.UNAUTHORIZED:
        raise SessionExpiredError(SESSION_EXPIRED_MESSAGE)
    if response.status == HTTPStatus.FORBIDDEN and response.body.lstrip().startswith(b"{"):
        # 网关用 403 加 JSON 表示没有登录；防火墙拦截返回的是 HTML，由 ensure_ok 按限流处理
        raise SessionExpiredError(SESSION_EXPIRED_MESSAGE)
    ensure_ok(response)
    payload = response.json()
    if not isinstance(payload, dict):
        raise PageChangedError("U校园接口的结构变了")
    message = clean_text(payload.get("msg") or payload.get("message"), MAX_MESSAGE_LENGTH)
    is_logged_out = any(to_int(payload.get(name)) in LOGGED_OUT_CODES for name in STATUS_FIELDS)
    if is_logged_out or any(word in message for word in LOGGED_OUT_WORDS):
        raise SessionExpiredError(SESSION_EXPIRED_MESSAGE)
    return payload


async def read_each[Course](
    courses: Iterable[Course], read: Callable[[Course], Awaitable[EditionResult]], stop_at: float
) -> EditionResult:
    """逐门课读取。个别课失败（含意外异常）只标记不完整；一门都没读到才抛错。

    Args:
        courses: 要读的课。
        read: 读一门课。
        stop_at: ``time.monotonic()`` 到这个时刻就不再往下读。

    Raises:
        StudyError: 有课但一门都没读到；会话失效优先，其余取第一个错误。
    """
    results: list[EditionResult] = []
    errors: list[StudyError] = []
    for course in courses:
        remaining = stop_at - time.monotonic()
        if remaining <= 0:
            errors.append(PlatformUnreachableError("读取 U校园超时"))
            break
        try:
            async with asyncio.timeout(remaining):
                results.append(await read(course))
        except TimeoutError:
            errors.append(PlatformUnreachableError("读取 U校园超时"))
        except StudyError as e:
            logger.info("unipus course failed: %s", type(e).__name__)
            errors.append(e)
            if isinstance(e, SessionExpiredError):
                break
        except Exception as e:
            # 页面里有老师写的任意文字，一门课解析出错不能让别的课也读不了
            logger.warning("unipus course crashed: %s", type(e).__name__)
            errors.append(PageChangedError("U校园的课程内容处理不了"))
    if errors and not results:
        raise next((e for e in errors if isinstance(e, SessionExpiredError)), errors[0])
    return merge_results(results, is_complete=not errors)
