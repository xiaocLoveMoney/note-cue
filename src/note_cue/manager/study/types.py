"""学习平台客户端与上层服务之间的约定：凭据、会话、作业、错误与客户端协议。

凭据与会话的 ``repr`` 不带任何内容，误写进日志也不会泄露。
"""

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Protocol

from note_cue.consts.study_consts import QrLoginState, StudyEdition, StudyTaskState


@dataclass(frozen=True, slots=True)
class StudyCredential:
    """平台的账号与密码。"""

    account: str = field(repr=False)
    password: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class StudyCookie:
    """平台下发的一个 Cookie。"""

    name: str
    value: str = field(repr=False)
    domain: str
    """不带开头的点。"""
    path: str = "/"
    expires_at: int | None = None
    """毫秒时间戳；None 表示会话 Cookie。"""
    is_host_only: bool = False
    """只发给 ``domain`` 本身，不发给子域名。"""
    is_secure: bool = False


@dataclass(frozen=True, slots=True)
class StudySession:
    """登录会话；加密后入库，格式见 ``manager/study/session.py``。"""

    cookies: tuple[StudyCookie, ...] = field(default=(), repr=False)
    user_key: str = field(default="", repr=False)
    """平台给这个账号的稳定标识；重新登录时用来核对还是不是同一个账号。取不到时为空串。"""


@dataclass(frozen=True, slots=True)
class RemoteTask:
    """平台上的一份作业（U校园新版是一个单元）。文本都已去掉首尾空白、压成单行并截到上限。"""

    external_key: str
    """在这个平台账号内稳定不变的标识，不含会过期的签名参数。"""
    course_key: str
    course_name: str
    title: str
    state: StudyTaskState
    unit_name: str = ""
    """所在单元；没有时为空串。"""
    start_at: int | None = None
    deadline_at: int | None = None
    """提交截止时间（毫秒）；平台没设、或不能确定是提交截止时为 None。"""
    done_count: int | None = None
    total_count: int | None = None
    """必修小任务的完成数与总数；没有小任务的平台为 None。"""
    has_time_left: bool = False
    """平台明确显示还没截止（学习通列表上有剩余时间）；为假只表示不知道，截止时间没确认到时用它判断要不要提醒。"""
    edition: StudyEdition = StudyEdition.NONE
    url: str = ""
    """去平台查看的稳定地址（课程页或作业列表页），不带会过期的签名；必须是该平台的 https 地址。"""


@dataclass(frozen=True, slots=True)
class KnownTask:
    """上次同步得到的结果，客户端用它决定要不要重新读详情页。"""

    state: StudyTaskState
    deadline_at: int | None
    checked_at: int
    """上次确认截止时间的时刻（毫秒）。"""


@dataclass(frozen=True, slots=True)
class FetchResult:
    """一次读取的结果。"""

    tasks: tuple[RemoteTask, ...]
    is_complete: bool
    """全部课程、全部页都读到并认得出来；为假时上层不得据此判断作业被撤销。"""
    session: StudySession = field(repr=False)
    """读取过程中可能被平台续期，上层要存回去。"""
    unverified_keys: frozenset[str] = frozenset()
    """这次没能确认截止时间的作业（详情页超出预算或读失败）：上层保留原来的截止时间，不当作改期。"""
    has_expired_part: bool = False
    """有一部分（U校园两版之一）因为登录失效没读到，其余正常；重新登录可能就能读全。"""


@dataclass(frozen=True, slots=True)
class QrTicket:
    """一次扫码登录；只放在服务器内存里。"""

    image: bytes = field(repr=False)
    media_type: str
    uuid: str = field(repr=False)
    enc: str = field(repr=False)
    session: StudySession = field(repr=False)


@dataclass(frozen=True, slots=True)
class QrPoll:
    """扫码进展；``CONFIRMED`` 时带上登录会话。"""

    state: QrLoginState
    session: StudySession | None = field(default=None, repr=False)


class StudyError(Exception):
    """平台客户端错误的基类。异常文本只写固定说明，不带账号、Cookie、响应内容与完整地址。"""

    has_expired_part: bool = False
    """这次什么都没读到，其中一部分（U校园两版之一）是因为登录失效；重新登录可能就能读到那部分。"""


class CredentialRejectedError(StudyError):
    """平台明确说账号或密码错误。"""


class CaptchaRequiredError(StudyError):
    """平台要求验证码、短信验证或设备确认。"""


class SessionExpiredError(StudyError):
    """会话失效，需要重新登录。"""


class PlatformUnreachableError(StudyError):
    """网络错误、超时、5xx、限流，或出口代理不通。"""


class PageChangedError(StudyError):
    """响应的结构认不出来。"""


class StudyClient(Protocol):
    """一个平台的只读客户端；一个实例只服务一次登录或同步，不在用户之间共用。"""

    async def login(self, credential: StudyCredential) -> StudySession:
        """用账号密码登录。

        Raises:
            StudyError: ``CredentialRejectedError``、``CaptchaRequiredError``、``PlatformUnreachableError``
                或 ``PageChangedError``。
        """
        ...

    async def fetch(self, session: StudySession, known: Mapping[str, KnownTask]) -> FetchResult:
        """读取全部作业。

        Args:
            session: 登录会话。
            known: ``external_key`` → 上次的结果。

        Raises:
            StudyError: ``SessionExpiredError``、``PlatformUnreachableError`` 或 ``PageChangedError``。
                部分课程失败不抛错，返回 ``is_complete=False``；一门都读不到才抛。
        """
        ...


class QrLoginClient(Protocol):
    """支持扫码登录的客户端（学习通）。"""

    async def start_qr(self) -> QrTicket:
        """取一张登录二维码。

        Raises:
            StudyError: ``PlatformUnreachableError`` 或 ``PageChangedError``。
        """
        ...

    async def poll_qr(self, ticket: QrTicket) -> QrPoll:
        """查询扫码进展。

        Raises:
            StudyError: ``PlatformUnreachableError`` 或 ``PageChangedError``。
        """
        ...
