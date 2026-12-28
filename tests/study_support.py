"""学习平台测试的公共部分：可编排的假平台客户端、作业样例，以及组装好的账号与同步服务。

假客户端不发任何请求；账号、密码、Cookie 运行时随机生成。
"""

import asyncio
import secrets
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import select, update

from note_cue.clock import now_millis
from note_cue.consts.item_consts import ItemOrigin
from note_cue.consts.notify_consts import NotifyKind
from note_cue.consts.study_consts import QrLoginState, StudyEdition, StudyPlatform, StudyTaskState
from note_cue.consts.time_consts import MILLIS_PER_DAY, MILLIS_PER_HOUR
from note_cue.dao import study_dao
from note_cue.dao.database import SessionFactory
from note_cue.manager.egress import EgressPolicy, EgressProfile, UserHttpClients
from note_cue.manager.secret_box import SecretBox
from note_cue.manager.study.types import (
    FetchResult,
    KnownTask,
    QrPoll,
    QrTicket,
    RemoteTask,
    StudyCookie,
    StudyCredential,
    StudySession,
)
from note_cue.model.orm import NoticeItem, StudyAccount, StudyTask
from note_cue.service.notify_service import NotifyService
from note_cue.service.study_account_service import StudyAccountService
from note_cue.service.study_gateway import StudyGateway
from note_cue.service.study_sync_service import StudySyncService
from tests.fakes import SESSION_SECRET, TEST_SECRET_BYTES

TZ = ZoneInfo("Asia/Shanghai")
WAIT_SECONDS = 10
STEP_SECONDS = 0.005
FAKE_PNG = b"\x89PNG\r\n\x1a\nfake"
CHAOXING, UNIPUS = StudyPlatform.CHAOXING, StudyPlatform.UNIPUS


def random_text() -> str:
    """随机文本，当作密码、Cookie 值、用户标识。"""
    return secrets.token_urlsafe(TEST_SECRET_BYTES)


def make_credential(account: str | None = None) -> StudyCredential:
    """随机的账号密码。"""
    return StudyCredential(account or f"user{secrets.randbelow(10**9):09d}", random_text())


def make_session(user_key: str = "") -> StudySession:
    """带一个随机 Cookie 的会话。"""
    return StudySession((StudyCookie("sid", random_text(), "example.com"),), user_key)


def remote_task(key: str = "hw-1", **overrides: Any) -> RemoteTask:
    """平台上的一份作业；缺省为待交、3 天后截止。"""
    values: dict[str, Any] = {
        "external_key": key,
        "course_key": "course-1",
        "course_name": "高等数学",
        "title": f"作业 {key}",
        "state": StudyTaskState.TODO,
        "deadline_at": now_millis() + 3 * MILLIS_PER_DAY,
        "url": "https://example.com/course",
    }
    return RemoteTask(**{**values, **overrides})


def unit_task(key: str = "unit-1", **overrides: Any) -> RemoteTask:
    """U校园新版的一个单元。"""
    values: dict[str, Any] = {
        "edition": StudyEdition.UNIPUS_NEW,
        "unit_name": "Unit 1",
        "title": "Unit 1",
        "done_count": 1,
        "total_count": 4,
    }
    return remote_task(key, **{**values, **overrides})


@dataclass
class FakeStudyPlatform:
    """假平台，同时是 ``StudyClientFactory``：改它的字段来编排下一次登录、读取与扫码。

    ``*_errors`` 按顺序取用，None 表示这一次成功；取完之后都成功。
    """

    tasks: list[RemoteTask] = field(default_factory=list)
    is_complete: bool = True
    expired_parts: list[bool] = field(default_factory=list)
    """依次表示这次读取有没有一部分登录失效（同时算没读全）；取完之后都没有。"""
    unverified_keys: frozenset[str] = frozenset()
    user_key: str = ""
    """登录与扫码得到的会话里的用户标识。"""
    login_errors: list[Exception | None] = field(default_factory=list)
    fetch_errors: list[Exception | None] = field(default_factory=list)
    login_gate: asyncio.Event | None = None
    fetch_gate: asyncio.Event | None = None
    """设了就等它放行，用来停在请求途中。"""
    qr_error: Exception | None = None
    qr_polls: list[QrPoll | Exception] = field(default_factory=list)
    """依次返回的扫码进展；取完之后一直是等待。"""
    logins: list[StudyCredential] = field(default_factory=list)
    fetches: list[StudySession] = field(default_factory=list)
    known: list[dict[str, KnownTask]] = field(default_factory=list)
    qr_starts: int = 0
    http_clients: list[httpx.AsyncClient] = field(default_factory=list)
    renewed_session: StudySession | None = None
    """读取时平台续期的会话；None 表示原样返回。"""

    def __call__(self, platform: StudyPlatform, http: httpx.AsyncClient, tz: ZoneInfo) -> "FakeStudyClient":
        self.http_clients.append(http)
        return FakeStudyClient(self)

    @property
    def is_all_closed(self) -> bool:
        """交给客户端的 HTTP 客户端是否都已关闭。"""
        return all(http.is_closed for http in self.http_clients)


class FakeStudyClient:
    """按 ``FakeStudyPlatform`` 的编排应答。"""

    def __init__(self, platform: FakeStudyPlatform) -> None:
        self._platform = platform

    async def login(self, credential: StudyCredential) -> StudySession:
        fake = self._platform
        fake.logins.append(credential)
        if fake.login_gate is not None:
            await fake.login_gate.wait()
        _raise_next(fake.login_errors)
        return make_session(fake.user_key)

    async def fetch(self, session: StudySession, known: Mapping[str, KnownTask]) -> FetchResult:
        fake = self._platform
        fake.fetches.append(session)
        fake.known.append(dict(known))
        if fake.fetch_gate is not None:
            await fake.fetch_gate.wait()
        _raise_next(fake.fetch_errors)
        has_expired_part = fake.expired_parts.pop(0) if fake.expired_parts else False
        return FetchResult(
            tuple(fake.tasks),
            fake.is_complete and not has_expired_part,
            fake.renewed_session or session,
            frozenset(fake.unverified_keys),
            has_expired_part,
        )

    async def start_qr(self) -> QrTicket:
        self._platform.qr_starts += 1
        if self._platform.qr_error is not None:
            raise self._platform.qr_error
        return QrTicket(FAKE_PNG, "image/png", random_text(), random_text(), make_session())

    async def poll_qr(self, ticket: QrTicket) -> QrPoll:
        if not self._platform.qr_polls:
            return QrPoll(QrLoginState.WAITING)
        poll = self._platform.qr_polls.pop(0)
        if isinstance(poll, Exception):
            raise poll
        return poll


def _raise_next(errors: list[Exception | None]) -> None:
    error = errors.pop(0) if errors else None
    if error is not None:
        raise error


@dataclass
class StudyEnv:
    """组装好的服务与假平台；``user_id`` 是缺省用户。"""

    session_factory: SessionFactory
    user_id: int
    platform: FakeStudyPlatform
    gateway: StudyGateway
    notify: NotifyService
    sync: StudySyncService
    accounts: StudyAccountService
    http_clients: UserHttpClients

    async def close(self) -> None:
        """按应用退出时的顺序关闭。"""
        await self.accounts.aclose()
        await self.sync.aclose()
        await self.http_clients.aclose()

    async def bind(self, platform: StudyPlatform = CHAOXING, *, user_id: int | None = None) -> StudyCredential:
        """用随机账号密码绑定，等触发的那次同步跑完。"""
        credential = make_credential()
        await self.accounts.bind_password(user_id or self.user_id, platform, credential)
        await self.settle()
        return credential

    async def resync(self, platform: StudyPlatform = CHAOXING, *, user_id: int | None = None) -> None:
        """同步一次并等它（含投递）跑完。"""
        assert self.sync.request_sync(user_id or self.user_id, platform)
        await self.settle()

    async def settle(self) -> None:
        """等全部后台同步跑完。"""
        async with asyncio.timeout(WAIT_SECONDS):
            while self.sync._tasks:  # noqa: SLF001
                await asyncio.sleep(STEP_SECONDS)

    async def account(self, platform: StudyPlatform = CHAOXING, *, user_id: int | None = None) -> StudyAccount | None:
        """库里的账号行。"""
        async with self.session_factory() as session:
            return await study_dao.get_account(session, user_id or self.user_id, platform)

    async def tasks(self, platform: StudyPlatform = CHAOXING, *, user_id: int | None = None) -> dict[str, StudyTask]:
        """库里的作业：``external_key`` → 作业。"""
        async with self.session_factory() as session:
            rows = await study_dao.list_tasks(session, user_id or self.user_id, platform)
        return {row.external_key: row for row in rows}

    async def items(self, *, user_id: int | None = None) -> list[NoticeItem]:
        """该用户的全部平台事务，按创建先后。"""
        statement = select(NoticeItem).where(
            NoticeItem.user_id == (user_id or self.user_id), NoticeItem.origin != ItemOrigin.GROUP
        )
        async with self.session_factory() as session:
            return list(await session.scalars(statement.order_by(NoticeItem.id)))

    async def item(self) -> NoticeItem:
        """唯一的那条平台事务。"""
        (item,) = await self.items()
        return item

    async def change(self, row: NoticeItem | StudyTask | StudyAccount, **values: Any) -> None:
        """直接改库里的一行，模拟用户操作或时间过去。"""
        model = type(row)
        async with self.session_factory() as session:
            await session.execute(update(model).where(model.id == row.id).values(**values))
            await session.commit()


def make_study_env(
    session_factory: SessionFactory,
    user_id: int,
    notifiers: Sequence[Any] = (),
    platform: Any = None,
    transport: httpx.MockTransport | None = None,
) -> StudyEnv:
    """组装服务；HTTP 客户端走模拟传输层（缺省一律回 204），用完调 ``close``。"""
    fake = platform or FakeStudyPlatform()

    async def profile(_user_id: int) -> EgressProfile:
        return EgressProfile("", is_trusted=True)

    http_clients = UserHttpClients(
        profile,
        EgressPolicy(),
        transport_factory=lambda _proxy: transport or httpx.MockTransport(lambda _: httpx.Response(204)),
    )
    gateway = StudyGateway(http_clients, SecretBox(SESSION_SECRET), fake, TZ)
    notify = NotifyService(session_factory, list(notifiers), TZ)
    sync = StudySyncService(session_factory, gateway, notify)
    accounts = StudyAccountService(session_factory, gateway, sync)
    return StudyEnv(session_factory, user_id, fake, gateway, notify, sync, accounts, http_clients)


def kinds(notifier: Any) -> list[NotifyKind]:
    """``RecordingNotifier`` 收到的推送类型。"""
    return [message.kind for message in notifier.messages]


def hours_later(hours: float) -> int:
    """现在起若干小时后的毫秒时间戳；负数为之前。"""
    return now_millis() + int(hours * MILLIS_PER_HOUR)
