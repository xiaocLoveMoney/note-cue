"""把一次读到的平台作业并进作业表与事务，并排队推送；规则见 ``docs/design/study/CONTRACT.md`` 第 4 节的表格。

全部写入在调用方的一个数据库事务里，调用方已经用 ``study_dao.lock_account`` 锁住账号。
事务的字段只在平台的值变了时才写，用户在看板上改过的不被覆盖。
"""

import logging
from collections.abc import Mapping
from dataclasses import dataclass, field, replace

from sqlalchemy.ext.asyncio import AsyncSession

from note_cue.consts.item_consts import (
    ACTIVE_STATUSES,
    MAX_SUMMARY_LENGTH,
    MAX_TITLE_LENGTH,
    ItemCategory,
    ItemOrigin,
    ItemStatus,
    UpsertChange,
    Urgency,
)
from note_cue.consts.notify_consts import NotifyKind
from note_cue.consts.study_consts import (
    MAX_SINGLE_PUSHES,
    MAX_TASKS_PER_ACCOUNT,
    OPEN_TASK_STATES,
    REMOVED_AFTER_COMPLETE_SYNCS,
    UNVERIFIED_GRACE_HOURS,
    StudyEdition,
    StudyPlatform,
    StudyTaskState,
)
from note_cue.consts.time_consts import MILLIS_PER_HOUR
from note_cue.dao import item_dao, study_dao
from note_cue.labels import STUDY_PLATFORM_LABELS
from note_cue.manager.study.types import FetchResult, RemoteTask, StudySession
from note_cue.model.orm import NoticeItem, StudyTask
from note_cue.service.item_service import decide_urgency
from note_cue.service.notify_service import NotifyService

logger = logging.getLogger(__name__)

STUDY_CONFIDENCE = 1.0
"""平台给的作业不是模型猜的，置信度取满。"""
STUDY_FINGERPRINT = ""
"""平台事务没有原文；空串不会等于任何群消息的指纹。"""
TITLE_SEPARATOR = " · "
ELLIPSIS = "…"
MIN_COURSE_TITLE_LENGTH = 12
"""标题放不下时先截课程名，最少留这么多字；还放不下再截作业名。"""
SUMMARY_SEPARATOR = "；"
SUBMIT_ACTION_FORMAT = "在{platform}提交"
UNIT_ACTION_FORMAT = "在{platform}完成必修任务"


def keep_user_key(session: StudySession, previous: StudySession | None) -> StudySession:
    """同一个账号换了新会话而平台这次没给用户标识时，沿用原来的，以后重新登录还能核对是不是同一个账号。"""
    if session.user_key or previous is None:
        return session
    return replace(session, user_key=previous.user_key)


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else f"{text[: limit - len(ELLIPSIS)].rstrip()}{ELLIPSIS}"


def item_title(course_name: str, title: str) -> str:
    """事务标题「课程 · 作业」，总长不超过 ``MAX_TITLE_LENGTH``：先截课程名，再截作业名。"""
    if not course_name:
        return _clip(title, MAX_TITLE_LENGTH)
    room = MAX_TITLE_LENGTH - len(TITLE_SEPARATOR)
    course = _clip(course_name, max(room - len(title), MIN_COURSE_TITLE_LENGTH))
    return f"{course}{TITLE_SEPARATOR}{_clip(title, room - len(course))}"


def item_summary(task: StudyTask) -> str:
    """事务摘要：课程、单元、必修进度，没有的不写。"""
    parts = [f"课程：{task.course_name}"] if task.course_name else []
    if task.unit_name:
        parts.append(f"单元：{task.unit_name}")
    if task.done_count is not None and task.total_count is not None:
        parts.append(f"必修进度：{task.done_count}/{task.total_count}")
    return SUMMARY_SEPARATOR.join(parts)[:MAX_SUMMARY_LENGTH]


def item_action(task: StudyTask) -> str:
    """事务的「需要做」。"""
    template = UNIT_ACTION_FORMAT if task.edition == StudyEdition.UNIPUS_NEW else SUBMIT_ACTION_FORMAT
    return template.format(platform=STUDY_PLATFORM_LABELS[task.platform])


def _urgency(deadline_at: int | None, now: int) -> Urgency:
    """平台事务的紧急度；置信度取满，所以不会低于 ``DIGEST``。"""
    return decide_urgency(
        is_relevant=True,
        confidence=STUDY_CONFIDENCE,
        is_at_me=False,
        start_at=None,
        deadline_at=deadline_at,
        now=now,
    )


def _is_open(state: str) -> bool:
    return state in OPEN_TASK_STATES


@dataclass(slots=True)
class MergeResult:
    """合并的结果。"""

    task_count: int = 0
    """合并后作业表里有多少份。"""
    created_count: int = 0
    """新建了多少条事务。"""
    removed_count: int = 0
    """删了多少份老师撤销的作业。"""
    is_complete: bool = True
    """这次读全了；作业超过保存上限时也算没读全。"""
    pushed_item_ids: list[int] = field(default_factory=list)
    """排了单条推送的事务。"""
    has_summary: bool = False
    """排了作业汇总。"""


@dataclass(frozen=True, slots=True)
class _Before:
    """作业更新之前的样子，用来判断平台的哪些值变了。"""

    state: str
    submitted_at: int | None
    deadline_at: int | None
    progress: tuple[int | None, int | None]
    """必修小任务的完成数与总数。"""
    title: str
    summary: str
    action: str

    @classmethod
    def of(cls, task: StudyTask) -> "_Before":
        """记下作业现在的样子。"""
        return cls(
            task.state,
            task.submitted_at,
            task.deadline_at,
            (task.done_count, task.total_count),
            item_title(task.course_name, task.title),
            item_summary(task),
            item_action(task),
        )


class StudyTaskMerger:
    """合并一次读取结果；一个实例只用一次。"""

    def __init__(
        self,
        session: AsyncSession,
        notify: NotifyService,
        user_id: int,
        platform: StudyPlatform,
        now: int,
        *,
        is_first_sync: bool,
    ) -> None:
        """
        Args:
            session: 调用方的写事务，已经锁住账号。
            notify: 推送服务，只用它排队。
            user_id: 作业归属的用户。
            platform: 平台。
            now: 本次同步的时刻。
            is_first_sync: 绑定后的第一次成功同步，新作业合成一条汇总，不逐条推送。
        """
        self._session = session
        self._notify = notify
        self._user_id = user_id
        self._platform = platform
        self._now = now
        self._is_first_sync = is_first_sync
        self._created: list[NoticeItem] = []
        self._result = MergeResult()

    async def apply(self, fetched: FetchResult) -> MergeResult:
        """合并并排队推送（调用方负责提交，提交后再投递）。

        Raises:
            DAOError: 数据库读写失败。
        """
        rows = {
            task.external_key: task for task in await study_dao.list_tasks(self._session, self._user_id, self._platform)
        }
        remotes = {remote.external_key: remote for remote in fetched.tasks}
        accepted = self._limit(remotes, rows)
        self._result.is_complete = fetched.is_complete and len(accepted) == len(remotes)
        removed = self._count_missing(rows, remotes) if self._result.is_complete else []
        items = await self._lock_items(rows, accepted, fetched.unverified_keys, removed)

        for key, remote in accepted.items():
            is_verified = key not in fetched.unverified_keys
            row = rows.get(key)
            if row is None:
                row = self._insert(remote, is_verified=is_verified)
            else:
                before = _Before.of(row)
                self._write(row, remote, is_verified=is_verified)
                item = items.get(row.item_id) if row.item_id is not None else None
                if item is not None:
                    await self._update_item(item, row, before)
            if row.item_id is None and self._wants_item(row, has_time_left=remote.has_time_left):
                await self._create_item(row)

        await self._remove(removed)
        await self._enqueue_created()
        self._result.task_count = len(rows.keys() | accepted.keys()) - len(removed)
        self._result.created_count = len(self._created)
        return self._result

    # ---------------------------------------------------------------- 作业表

    def _limit(self, remotes: dict[str, RemoteTask], rows: Mapping[str, StudyTask]) -> dict[str, RemoteTask]:
        """作业总数不超过 ``MAX_TASKS_PER_ACCOUNT``：已有的都更新，新的里先收还没交的。"""
        room = max(MAX_TASKS_PER_ACCOUNT - len(rows), 0)
        added = [key for key in remotes if key not in rows]
        if len(added) <= room:
            return remotes
        logger.warning(
            "too many study tasks, user_id=%d, platform=%s, saved=%d, new=%d",
            self._user_id,
            self._platform,
            len(rows),
            len(added),
        )
        added.sort(key=lambda key: not _is_open(remotes[key].state))
        kept = rows.keys() | set(added[:room])
        return {key: remote for key, remote in remotes.items() if key in kept}

    @staticmethod
    def _count_missing(rows: Mapping[str, StudyTask], remotes: Mapping[str, RemoteTask]) -> list[StudyTask]:
        """给没再出现的作业计数，返回该删除的；只在读全了的时候调用。"""
        missing = [row for key, row in rows.items() if key not in remotes]
        for row in missing:
            row.missing_count += 1
        return [row for row in missing if row.missing_count >= REMOVED_AFTER_COMPLETE_SYNCS]

    def _insert(self, remote: RemoteTask, *, is_verified: bool) -> StudyTask:
        row = StudyTask(
            user_id=self._user_id,
            platform=self._platform,
            external_key=remote.external_key,
            checked_at=0,
            return_count=0,
            gmt_create=self._now,
        )
        self._write(row, remote, is_verified=is_verified)
        self._session.add(row)
        return row

    def _write(self, row: StudyTask, remote: RemoteTask, *, is_verified: bool) -> None:
        """把平台的值写进作业行；截止时间没确认到的保留原来的。"""
        row.course_key = remote.course_key
        row.course_name = remote.course_name
        row.unit_name = remote.unit_name
        row.title = remote.title
        row.edition = remote.edition
        # 学习通只在详情页给开始时间，没读详情页的那几次为空，不能当成被取消
        row.start_at = remote.start_at if remote.start_at is not None else row.start_at
        row.done_count = remote.done_count
        row.total_count = remote.total_count
        row.url = remote.url
        row.missing_count = 0
        row.gmt_modified = self._now
        if is_verified:
            row.deadline_at = remote.deadline_at
            row.checked_at = self._now
        was_submitted = row.state == StudyTaskState.SUBMITTED
        if remote.state == StudyTaskState.SUBMITTED and row.state is not None and not was_submitted:
            row.submitted_at = self._now
        elif _is_open(remote.state) and (was_submitted or row.submitted_at is not None):
            # 中间可能隔着一次「状态不认识」，所以也看有没有记过交上的时刻
            row.submitted_at = None
            row.return_count += 1
        row.state = remote.state

    async def _remove(self, removed: list[StudyTask]) -> None:
        """删掉老师撤销的作业，还活跃的事务改为已忽略。"""
        item_ids = [row.item_id for row in removed if row.item_id is not None]
        await study_dao.dismiss_active_items(self._session, self._user_id, item_ids, self._now)
        for row in removed:
            await self._session.delete(row)
        self._result.removed_count = len(removed)

    # ---------------------------------------------------------------- 事务

    async def _lock_items(
        self,
        rows: Mapping[str, StudyTask],
        accepted: Mapping[str, RemoteTask],
        unverified: frozenset[str],
        removed: list[StudyTask],
    ) -> dict[int, NoticeItem]:
        """一次锁住这次可能要改的事务，含要撤销的；平台的值没变的不锁，平时不影响用户操作。

        分两次锁就不再是按 id 升序，会和用户的批量操作互相等待。
        """
        linked = {key: row for key, row in rows.items() if row.item_id is not None and key in accepted}
        changed = {
            row.item_id
            for key, row in linked.items()
            if _is_changed(row, accepted[key], is_verified=key not in unverified)
        }
        open_ids = {row.item_id for key, row in linked.items() if _is_open(accepted[key].state)}
        # 已完成而作业还没交的：退回时已过截止、后来又延长的，或撤销批量操作时被改回已完成的
        reopened = await study_dao.list_item_ids_in_status(self._session, self._user_id, open_ids, ItemStatus.DONE)
        submitted_ids = {row.item_id for key, row in linked.items() if accepted[key].state == StudyTaskState.SUBMITTED}
        # 作业已交而事务待确认的：交上时事务是已忽略的，后来撤销了批量忽略
        unclosed = await study_dao.list_item_ids_in_status(
            self._session, self._user_id, submitted_ids, ItemStatus.PENDING
        )
        removed_ids = {row.item_id for row in removed if row.item_id is not None}
        return await study_dao.lock_items(self._session, self._user_id, changed | reopened | unclosed | removed_ids)

    async def _update_item(self, item: NoticeItem, row: StudyTask, before: _Before) -> None:
        """按平台的变化更新事务，并排队改期或退回的推送。"""
        is_deadline_changed = row.deadline_at != before.deadline_at
        has_both = row.deadline_at is not None and before.deadline_at is not None
        is_rescheduled = is_deadline_changed and has_both and not self._is_unit_moving_on(row, before)
        is_ahead = row.deadline_at is None or row.deadline_at > self._now
        self._write_texts(item, row, before)
        if is_deadline_changed:
            item.deadline_at = row.deadline_at
            item.urgency = _urgency(row.deadline_at, self._now)
            item.gmt_modified = self._now
        if is_rescheduled:
            item.previous_deadline_at = before.deadline_at
            item.reschedule_count += 1

        if row.state == StudyTaskState.SUBMITTED:
            is_just_submitted = before.state != StudyTaskState.SUBMITTED
            is_closable = is_just_submitted and item.status in (*ACTIVE_STATUSES, ItemStatus.EXPIRED)
            # 交上之后又回到待确认的，是撤销了批量操作；用户自己点「恢复」是已确认，照用户的意思保留
            if is_closable or item.status == ItemStatus.PENDING:
                item.status = ItemStatus.DONE
                item.snoozed_until = None
                item.gmt_modified = self._now
            return
        if not _is_open(row.state):
            return
        if item.status == ItemStatus.DONE:
            if is_ahead:
                self._reopen(item)
                await self._notify.enqueue_returned(self._user_id, self._session, item, row.return_count)
                self._result.pushed_item_ids.append(item.id)
            return
        if item.status == ItemStatus.EXPIRED and is_deadline_changed and row.deadline_at is not None and is_ahead:
            self._reopen(item)
        if is_rescheduled and item.status in ACTIVE_STATUSES:
            item.read_at = None
            await self._notify.enqueue_item_change(self._user_id, self._session, item, UpsertChange.RESCHEDULED)
            self._result.pushed_item_ids.append(item.id)

    def _is_unit_moving_on(self, row: StudyTask, before: _Before) -> bool:
        """新版单元的截止时间换成了下一个小任务的，不是老师改期。

        它取没做完的小任务里接下来最早的：做完一个，或原来那个时间已经过去，都会往后移。
        """
        if row.edition != StudyEdition.UNIPUS_NEW:
            return False
        is_passed = before.deadline_at is not None and before.deadline_at <= self._now
        return is_passed or (row.done_count, row.total_count) != before.progress

    def _write_texts(self, item: NoticeItem, row: StudyTask, before: _Before) -> None:
        after = _Before.of(row)
        if after.title != before.title:
            item.title = after.title
            item.gmt_modified = self._now
        if after.summary != before.summary:
            item.summary = after.summary
            item.gmt_modified = self._now
        if after.action != before.action:
            item.action_required = after.action
            item.gmt_modified = self._now

    def _reopen(self, item: NoticeItem) -> None:
        """已完成或已过期的事务又要做了：恢复为待确认、未读。"""
        item.status = ItemStatus.PENDING
        item.read_at = None
        item.snoozed_until = None
        item.urgency = _urgency(item.deadline_at, self._now)
        item.gmt_modified = self._now

    def _wants_item(self, row: StudyTask, *, has_time_left: bool) -> bool:
        """没有事务的作业现在要不要建：还没交、没逾期；没设截止的只有逐份布置的作业才建。

        截止时间从没确认到的，平台显示还没截止才在宽限期后建；否则可能是早就截止的旧作业，一直等到确认。
        """
        if not _is_open(row.state):
            return False
        if row.deadline_at is not None:
            return row.deadline_at > self._now
        if row.edition == StudyEdition.UNIPUS_NEW:
            return False
        is_grace_over = self._now - row.gmt_create >= UNVERIFIED_GRACE_HOURS * MILLIS_PER_HOUR
        return row.checked_at != 0 or (has_time_left and is_grace_over)

    async def _create_item(self, row: StudyTask) -> None:
        item = NoticeItem(
            user_id=self._user_id,
            title=item_title(row.course_name, row.title),
            summary=item_summary(row),
            category=ItemCategory.DEADLINE,
            deadline_at=row.deadline_at,
            action_required=item_action(row),
            is_relevant=True,
            confidence=STUDY_CONFIDENCE,
            urgency=_urgency(row.deadline_at, self._now),
            status=ItemStatus.PENDING,
            fingerprint=STUDY_FINGERPRINT,
            source_text="",
            group_id=None,
            origin=ItemOrigin(self._platform.value),
            reschedule_count=0,
            gmt_create=self._now,
            gmt_modified=self._now,
        )
        row.item_id = (await item_dao.insert_item(self._session, item)).id
        self._created.append(item)

    async def _enqueue_created(self) -> None:
        """新建的事务：首次同步或一次太多时排一条汇总，否则逐条排队。"""
        if not self._created:
            return
        if self._is_first_sync or len(self._created) > MAX_SINGLE_PUSHES:
            await self._notify.enqueue_study_event(
                self._user_id, self._session, NotifyKind.STUDY_SUMMARY, self._platform, self._now
            )
            self._result.has_summary = True
            return
        for item in self._created:
            await self._notify.enqueue_item_change(self._user_id, self._session, item, UpsertChange.CREATED)
            self._result.pushed_item_ids.append(item.id)


def _is_changed(row: StudyTask, remote: RemoteTask, *, is_verified: bool) -> bool:
    """平台的值里会影响事务的有没有变。"""
    saved = (row.state, row.course_name, row.unit_name, row.title, row.edition, row.done_count, row.total_count)
    current = (
        remote.state,
        remote.course_name,
        remote.unit_name,
        remote.title,
        remote.edition,
        remote.done_count,
        remote.total_count,
    )
    return saved != current or (is_verified and row.deadline_at != remote.deadline_at)
