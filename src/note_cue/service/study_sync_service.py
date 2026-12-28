"""学习平台作业的同步：到点或手动触发，读取平台上的作业，合并进作业表与事务，排队推送。

一次同步分三段：平台请求（不占数据库事务）→ 写库（一个事务，先锁账号行并核对绑定没变）→ 投递推送。
同一个（用户、平台）同一时刻至多一次同步，定时与手动共用这个限制；到投递那一段就放开。
"""

import asyncio
import logging
import secrets
import time
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from enum import Enum, auto

from note_cue.clock import now_millis
from note_cue.consts.notify_consts import NotifyKind
from note_cue.consts.study_consts import (
    BLOCKED_ACCOUNT_STATES,
    MAX_BACKOFF_MINUTES,
    PARTIAL_RELOGIN_HOURS,
    SYNC_INTERVAL_MINUTES,
    SYNC_JITTER_MINUTES,
    SYNC_TIMEOUT_SECONDS,
    StudyAccountState,
    StudyPlatform,
    StudyTaskState,
)
from note_cue.consts.time_consts import MILLIS_PER_HOUR, MILLIS_PER_MINUTE
from note_cue.dao import study_dao
from note_cue.dao.database import SessionFactory, write_session
from note_cue.manager.study.types import (
    CaptchaRequiredError,
    CredentialRejectedError,
    FetchResult,
    KnownTask,
    PageChangedError,
    PlatformUnreachableError,
    SessionExpiredError,
    StudyClient,
    StudyCredential,
    StudyError,
    StudySession,
)
from note_cue.model.orm import StudyAccount, StudyTask
from note_cue.service.notify_service import NotifyService
from note_cue.service.study_gateway import StudyGateway
from note_cue.service.study_task_merger import StudyTaskMerger, keep_user_key

logger = logging.getLogger(__name__)

SyncKey = tuple[int, StudyPlatform]

ERROR_STATES: dict[type[StudyError], StudyAccountState] = {
    CredentialRejectedError: StudyAccountState.CREDENTIAL_REJECTED,
    CaptchaRequiredError: StudyAccountState.CAPTCHA_REQUIRED,
    SessionExpiredError: StudyAccountState.SESSION_EXPIRED,
    PageChangedError: StudyAccountState.PAGE_CHANGED,
    PlatformUnreachableError: StudyAccountState.UNREACHABLE,
}
"""平台错误 → 账号状态；不在表里的错误按连不上处理。"""
BACKOFF_FACTOR = 2
RELOGIN_RESERVE_SECONDS = 5
"""部分登录失效时重登再读，要比总时限早这么久收手，留着已经读到的结果。"""
_JITTER = secrets.SystemRandom()


class _LoginHeldError(StudyError):
    """会话失效了，但刚用保存的密码登录失败过，还没到下次能试的时候。"""


class _Outcome(Enum):
    """一次尝试的结局。"""

    SAVED = auto()
    SKIPPED = auto()
    """没有绑定、在等用户处理、还没到点，或暂时不能用密码登录：什么都没改。"""
    REBOUND = auto()
    """读取途中重新绑定过，结果已丢弃，要用新的绑定再来一次。"""


@dataclass(slots=True)
class _Attempt:
    """一次同步用到的绑定快照。"""

    account_id: int
    bound_at: int
    session: StudySession | None = field(repr=False)
    credential: StudyCredential | None = field(repr=False)
    new_session: StudySession | None = field(default=None, repr=False)
    """途中用密码重新登录得到的会话；之后读取失败也要存下，免得下次又登录一遍。"""
    is_login_held: bool = False
    """这次不能用密码登录，见 ``StudySyncService._login_holds``。"""
    is_login_failed: bool = False
    """这次用密码登录失败了。"""

    async def login(self, client: StudyClient) -> StudySession:
        """用保存的密码登录，记下新会话。

        Raises:
            SessionExpiredError: 没有保存密码。
            _LoginHeldError: 刚登录失败过，暂时不能再试。
            StudyError: 登录失败。
        """
        if self.credential is None:
            raise SessionExpiredError("no usable session or password")
        if self.is_login_held:
            raise _LoginHeldError
        self.is_login_failed = True
        session = keep_user_key(await client.login(self.credential), self.session)
        self.is_login_failed = False
        self.new_session = session
        return session


@dataclass(slots=True)
class _Deliveries:
    """提交之后要投递的推送。"""

    item_ids: list[int] = field(default_factory=list)
    has_study_event: bool = False


def retry_delay_minutes(failure_count: int) -> float:
    """连续失败 ``failure_count`` 次（从 1 起）后隔多少分钟再试：逐次加倍，不超过 ``MAX_BACKOFF_MINUTES``。"""
    delay = SYNC_INTERVAL_MINUTES
    for _ in range(1, failure_count):
        if delay >= MAX_BACKOFF_MINUTES:
            break
        delay *= BACKOFF_FACTOR
    return min(delay + _jitter_minutes(), MAX_BACKOFF_MINUTES)


def _jitter_minutes() -> float:
    return _JITTER.uniform(-SYNC_JITTER_MINUTES, SYNC_JITTER_MINUTES)


def _after_minutes(now: int, minutes: float) -> int:
    return now + int(minutes * MILLIS_PER_MINUTE)


def set_account_state(account: StudyAccount, state: StudyAccountState, now: int) -> bool:
    """改账号状态；真的变了才更新 ``state_changed_at``，返回是否变了。"""
    if account.state == state:
        return False
    account.state = state
    account.state_changed_at = now
    return True


class StudySyncService:
    """作业同步服务（单例）。"""

    def __init__(self, session_factory: SessionFactory, gateway: StudyGateway, notify: NotifyService) -> None:
        """
        Args:
            session_factory: 数据库会话工厂。
            gateway: 平台客户端的入口。
            notify: 推送服务。
        """
        self._session_factory = session_factory
        self._gateway = gateway
        self._notify = notify
        self._running: dict[SyncKey, asyncio.Task[bool]] = {}
        """占着（用户、平台）的同步；查与登记之间没有 await，起到锁的作用。"""
        self._tasks: set[asyncio.Task[bool]] = set()
        """全部未结束的任务，含只剩投递的；退出时一并取消。"""
        self._relogin_at: dict[SyncKey, int] = {}
        """最近一次因为部分登录失效而重新登录的时刻。"""
        self._login_holds: dict[SyncKey, tuple[int, int]] = {}
        """用密码登录失败后，到什么时刻才能再用它登录：绑定的 ``bound_at`` 与那个时刻。

        定时同步本来就按退避的间隔来；这里管手动同步，免得一次次点击把平台账号锁住。
        """
        self._is_closed = False

    async def sync_due(self, user_id: int) -> int:
        """定时任务入口：该用户到点的平台各同步一次，已经在同步的跳过。单个平台出错只记日志。

        Returns:
            真正同步了几个平台（含同步失败、但已记下状态的）。

        Raises:
            DAOError: 读取到点的平台失败。
        """
        async with self._session_factory() as session:
            platforms = await study_dao.list_due_platforms(session, user_id, now_millis())
        started = (self._start((user_id, platform), is_scheduled=True) for platform in platforms)
        # 外层超时取消时，gather 会取消各个任务并等它们清理完
        results = await asyncio.gather(*(task for task in started if task is not None), return_exceptions=True)
        return sum(result is True for result in results)

    def request_sync(self, user_id: int, platform: StudyPlatform) -> bool:
        """在后台同步一次，不看有没有到点；没有绑定或在等用户处理的账号什么也不做。

        Returns:
            是否开始了；False 表示已经在同步，或应用正在退出。
        """
        return self._start((user_id, platform), is_scheduled=False) is not None

    def is_running(self, user_id: int, platform: StudyPlatform) -> bool:
        """此刻是否正在同步。"""
        return (user_id, platform) in self._running

    async def aclose(self) -> None:
        """取消全部同步并等它们退出；之后不再接受新的。应用退出时在 HTTP 客户端与数据库之前调用。"""
        self._is_closed = True
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def cancel_user(self, user_id: int) -> None:
        """取消该用户的全部同步并等它们退出。用户即将被删除或已被禁用时调用。"""
        tasks = [task for (owner_id, _), task in self._running.items() if owner_id == user_id]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for platform in StudyPlatform:
            self._relogin_at.pop((user_id, platform), None)
            self._login_holds.pop((user_id, platform), None)

    # ---------------------------------------------------------------- 任务的登记

    def _start(self, key: SyncKey, *, is_scheduled: bool) -> asyncio.Task[bool] | None:
        if self._is_closed or key in self._running:
            return None
        user_id, platform = key
        task = asyncio.create_task(self._run(key, is_scheduled=is_scheduled), name=f"study-sync-{user_id}-{platform}")
        self._running[key] = task
        self._tasks.add(task)

        def on_done(done: asyncio.Task[bool]) -> None:
            # 还没轮到执行就被取消的任务不会走到 _run 里的释放，在这里兜底
            self._release(key, done)
            self._tasks.discard(done)

        task.add_done_callback(on_done)
        return task

    def _release(self, key: SyncKey, task: asyncio.Task[bool] | None) -> None:
        if self._running.get(key) is task:
            del self._running[key]

    async def _run(self, key: SyncKey, *, is_scheduled: bool) -> bool:
        """同步一次并投递推送；异常只记日志，不留给事件循环。"""
        user_id, platform = key
        try:
            deliveries = _Deliveries()
            outcome = _Outcome.REBOUND
            while outcome == _Outcome.REBOUND:
                outcome = await self._sync_once(user_id, platform, deliveries, is_scheduled=is_scheduled)
            self._release(key, asyncio.current_task())
            await self._deliver(user_id, platform, deliveries)
        except Exception as e:
            logger.error(
                "study sync crashed, user_id=%d, platform=%s, error=%s, cause=%s",
                user_id,
                platform,
                type(e).__name__,
                type(e.__cause__).__name__,
            )
            return False
        return outcome == _Outcome.SAVED

    async def _deliver(self, user_id: int, platform: StudyPlatform, deliveries: _Deliveries) -> None:
        """投递刚排好的推送。出错只记日志：同步的结果已经提交，没发成的由 ``NotifyService.retry_failed`` 补发。"""
        try:
            for item_id in deliveries.item_ids:
                await self._notify.deliver_queued(user_id, item_id)
            if deliveries.has_study_event:
                await self._notify.deliver_study_events(user_id, platform)
        except Exception as e:
            logger.warning(
                "study push delivery failed, user_id=%d, platform=%s, error=%s", user_id, platform, type(e).__name__
            )

    # ---------------------------------------------------------------- 一次同步

    async def _sync_once(
        self, user_id: int, platform: StudyPlatform, deliveries: _Deliveries, *, is_scheduled: bool
    ) -> _Outcome:
        key = (user_id, platform)
        started_at, stop_at = now_millis(), time.monotonic() + SYNC_TIMEOUT_SECONDS - RELOGIN_RESERVE_SECONDS
        async with self._session_factory() as session:
            account = await study_dao.get_account(session, user_id, platform)
            if account is None or account.state in BLOCKED_ACCOUNT_STATES:
                return _Outcome.SKIPPED
            is_due = account.next_sync_at is not None and account.next_sync_at <= started_at
            if is_scheduled and not is_due:
                return _Outcome.SKIPPED
            known = _known_tasks(await study_dao.list_tasks(session, user_id, platform))
        attempt = _Attempt(
            account.id,
            account.bound_at,
            self._gateway.read_session(account),
            self._gateway.read_credential(account),
            is_login_held=self._is_login_held(key, account.bound_at, started_at),
        )
        try:
            async with self._gateway.connect(user_id, platform) as client:
                try:
                    result = await _fetch(client, attempt, known)
                except StudyError as e:
                    again = None
                    if e.has_expired_part and self._may_relogin(key, attempt, started_at):
                        again = await _refetch(client, attempt, known, stop_at)
                    if again is None:
                        raise
                    result = again
                else:
                    if result.has_expired_part and self._may_relogin(key, attempt, started_at):
                        again = await _refetch(client, attempt, known, stop_at)
                        if again is not None:
                            result = again
                        elif attempt.new_session is not None:
                            # 登录成功、再读没成功：用已经读到的部分，会话换成新的
                            result = replace(result, session=attempt.new_session)
        except _LoginHeldError:
            logger.info("study login held after failure, user_id=%d, platform=%s", user_id, platform)
            return _Outcome.SKIPPED
        except StudyError as e:
            logger.warning(
                "study sync failed, user_id=%d, platform=%s, error=%s, elapsed_ms=%d",
                user_id,
                platform,
                type(e).__name__,
                now_millis() - started_at,
            )
            return await self._save_failure(user_id, platform, attempt, _error_state(e), deliveries)
        try:
            return await self._save_result(user_id, platform, attempt, result, deliveries, started_at)
        except Exception as e:
            # 事务已回滚；不记下失败的话，账号一直是到点状态，每轮扫描都会再去请求平台
            logger.error(
                "study result not saved, user_id=%d, platform=%s, error=%s, cause=%s",
                user_id,
                platform,
                type(e).__name__,
                type(e.__cause__).__name__,
            )
            return await self._save_failure(user_id, platform, attempt, StudyAccountState.UNREACHABLE, deliveries)

    def _is_login_held(self, key: SyncKey, bound_at: int, now: int) -> bool:
        """是不是刚用这次绑定的密码登录失败过，还没到下次能试的时候。"""
        held_bound_at, until = self._login_holds.get(key, (bound_at, 0))
        return held_bound_at == bound_at and now < until

    def _may_relogin(self, key: SyncKey, attempt: _Attempt, now: int) -> bool:
        """只有一部分登录失效时要不要重新登录：有密码、这次还没登录过，且离上次这样做够久；可以时记下时刻。"""
        if attempt.credential is None or attempt.is_login_held or attempt.new_session is not None:
            return False
        last = self._relogin_at.get(key)
        if last is not None and now - last < PARTIAL_RELOGIN_HOURS * MILLIS_PER_HOUR:
            return False
        self._relogin_at[key] = now
        return True

    async def _save_result(
        self,
        user_id: int,
        platform: StudyPlatform,
        attempt: _Attempt,
        result: FetchResult,
        deliveries: _Deliveries,
        started_at: int,
    ) -> _Outcome:
        async with write_session(self._session_factory) as session:
            account = await study_dao.lock_account(session, user_id, platform)
            if account is None:
                return _Outcome.SKIPPED
            if not _is_same_binding(account, attempt):
                return _Outcome.REBOUND
            now = now_millis()
            merger = StudyTaskMerger(
                session, self._notify, user_id, platform, now, is_first_sync=account.first_synced_at is None
            )
            merged = await merger.apply(result)
            renewed = keep_user_key(result.session, attempt.new_session or attempt.session)
            account.session_cipher = self._gateway.seal_session(user_id, renewed)
            account.gmt_modified = now
            if merged.task_count or merged.is_complete:
                set_account_state(account, StudyAccountState.OK, now)
                account.first_synced_at = account.first_synced_at or now
                account.last_success_at = now
                if merged.is_complete:
                    account.last_complete_at = now
                account.failure_count = 0
                account.next_sync_at = _after_minutes(now, SYNC_INTERVAL_MINUTES + _jitter_minutes())
            else:
                # 有课程没读到，又一份作业都没有：不能当成「没有作业」
                _postpone(account, StudyAccountState.UNREACHABLE, now)
        deliveries.item_ids = merged.pushed_item_ids
        deliveries.has_study_event = merged.has_summary
        logger.info(
            "study synced, user_id=%d, platform=%s, tasks=%d, created=%d, removed=%d, is_complete=%s, elapsed_ms=%d",
            user_id,
            platform,
            merged.task_count,
            merged.created_count,
            merged.removed_count,
            merged.is_complete,
            now_millis() - started_at,
        )
        return _Outcome.SAVED

    async def _save_failure(
        self,
        user_id: int,
        platform: StudyPlatform,
        attempt: _Attempt,
        state: StudyAccountState,
        deliveries: _Deliveries,
    ) -> _Outcome:
        """记下失败：要用户处理的停止自动同步并提醒一次，其余的拉长间隔。已有的作业不动。"""
        async with write_session(self._session_factory) as session:
            account = await study_dao.lock_account(session, user_id, platform)
            if account is None:
                return _Outcome.SKIPPED
            if not _is_same_binding(account, attempt):
                return _Outcome.REBOUND
            now = now_millis()
            account.gmt_modified = now
            if state not in BLOCKED_ACCOUNT_STATES:
                if attempt.new_session is not None:
                    account.session_cipher = self._gateway.seal_session(user_id, attempt.new_session)
                _postpone(account, state, now)
                if attempt.is_login_failed:
                    self._login_holds[user_id, platform] = (account.bound_at, account.next_sync_at)
                return _Outcome.SAVED
            account.failure_count += 1
            account.next_sync_at = None
            if set_account_state(account, state, now):
                await self._notify.enqueue_study_event(
                    user_id, session, NotifyKind.STUDY_ACCOUNT, platform, account.state_changed_at
                )
                deliveries.has_study_event = True
        return _Outcome.SAVED


def _postpone(account: StudyAccount, state: StudyAccountState, now: int) -> None:
    """记一次能自动恢复的失败，按连续失败次数推迟下次同步。"""
    set_account_state(account, state, now)
    account.failure_count += 1
    account.next_sync_at = _after_minutes(now, retry_delay_minutes(account.failure_count))


def _is_same_binding(account: StudyAccount, attempt: _Attempt) -> bool:
    return (account.id, account.bound_at) == (attempt.account_id, attempt.bound_at)


def _error_state(error: StudyError) -> StudyAccountState:
    matched = (state for error_type, state in ERROR_STATES.items() if isinstance(error, error_type))
    return next(matched, StudyAccountState.UNREACHABLE)


def _known_tasks(tasks: list[StudyTask]) -> dict[str, KnownTask]:
    return {
        task.external_key: KnownTask(StudyTaskState(task.state), task.deadline_at, task.checked_at) for task in tasks
    }


async def _fetch(client: StudyClient, attempt: _Attempt, known: Mapping[str, KnownTask]) -> FetchResult:
    """用保存的会话读取；会话失效且有密码时重新登录一次再读一次，仍失效就抛出。

    Raises:
        _LoginHeldError: 要登录，但刚登录失败过。
        StudyError: 登录或读取失败。
    """
    if attempt.session is not None:
        try:
            return await client.fetch(attempt.session, known)
        except SessionExpiredError:
            if attempt.credential is None:
                raise
    return await client.fetch(await attempt.login(client), known)


async def _refetch(
    client: StudyClient, attempt: _Attempt, known: Mapping[str, KnownTask], stop_at: float
) -> FetchResult | None:
    """部分登录失效时重新登录再读一次。

    Args:
        stop_at: 最晚到什么时候（``time.monotonic``）。

    Returns:
        新的结果；没成功或来不及时为 None，由调用方用原来的结果，不因此把整个账号判为要用户处理。
    """
    try:
        async with asyncio.timeout(stop_at - time.monotonic()):
            return await client.fetch(await attempt.login(client), known)
    except (StudyError, TimeoutError) as e:
        logger.info("study partial relogin failed: %s", type(e).__name__)
        return None
