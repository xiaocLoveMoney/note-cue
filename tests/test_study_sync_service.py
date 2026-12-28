"""作业同步：契约第 4 节表格逐行、首次汇总、失败与退避、登录失效、并发与途中重新绑定。"""

import asyncio
import logging
from dataclasses import replace

import httpx
import pytest

from note_cue.clock import now_millis
from note_cue.consts.item_consts import MAX_TITLE_LENGTH, ItemCategory, ItemOrigin, ItemStatus, Urgency
from note_cue.consts.notify_consts import NotifyChannel, NotifyKind
from note_cue.consts.study_consts import (
    MAX_BACKOFF_MINUTES,
    MAX_SINGLE_PUSHES,
    PARTIAL_NOTICE_HOURS,
    SYNC_INTERVAL_MINUTES,
    SYNC_JITTER_MINUTES,
    UNVERIFIED_GRACE_HOURS,
    StudyAccountState,
    StudyEdition,
    StudyTaskState,
)
from note_cue.consts.time_consts import MILLIS_PER_MINUTE
from note_cue.dao import study_dao, user_dao
from note_cue.dao.database import write_session
from note_cue.manager.study.types import (
    CaptchaRequiredError,
    CredentialRejectedError,
    PageChangedError,
    PlatformUnreachableError,
    SessionExpiredError,
)
from note_cue.service import study_gateway, study_sync_service, study_task_merger
from note_cue.service.item_service import ItemService
from note_cue.service.study_sync_service import retry_delay_minutes
from note_cue.service.study_task_merger import item_title
from tests.study_support import (
    CHAOXING,
    STEP_SECONDS,
    TZ,
    UNIPUS,
    WAIT_SECONDS,
    StudyEnv,
    hours_later,
    kinds,
    make_session,
    make_study_env,
    remote_task,
    unit_task,
)
from tests.test_notify_service import RecordingNotifier


@pytest.fixture
def notifier() -> RecordingNotifier:
    return RecordingNotifier(channel=NotifyChannel.EMAIL)


@pytest.fixture
async def env(session_factory, owner_user, notifier):
    study = make_study_env(session_factory, owner_user.id, [notifier])
    yield study
    await study.close()


async def _bound(env: StudyEnv, notifier: RecordingNotifier, *tasks, platform=CHAOXING) -> None:
    """绑定并完成首次同步，清掉首次的推送记录；之后的同步按平时处理。"""
    env.platform.tasks = list(tasks)
    await env.bind(platform)
    notifier.messages.clear()


async def _wait_fetching(env: StudyEnv, count: int = 1) -> None:
    async with asyncio.timeout(WAIT_SECONDS):
        while len(env.platform.fetches) < count:
            await asyncio.sleep(STEP_SECONDS)


# ---------- 新作业 ----------


async def test_first_sync_sends_one_summary(env: StudyEnv, notifier) -> None:
    env.platform.tasks = [remote_task("a"), remote_task("b", state=StudyTaskState.SUBMITTED)]
    await env.bind()
    assert kinds(notifier) == [NotifyKind.STUDY_SUMMARY]
    tasks = await env.tasks()
    assert tasks["b"].item_id is None and tasks["b"].submitted_at is None
    item = await env.item()
    assert (item.id, item.origin, item.group_id) == (tasks["a"].item_id, ItemOrigin.CHAOXING, None)
    assert (item.title, item.category, item.status) == ("高等数学 · 作业 a", ItemCategory.DEADLINE, ItemStatus.PENDING)
    assert (item.urgency, item.confidence, item.is_relevant, item.read_at) == (Urgency.DIGEST, 1.0, True, None)
    assert (item.fingerprint, item.source_text, item.action_required) == ("", "", "在学习通提交")
    assert item.start_at is None and item.deadline_at == tasks["a"].deadline_at
    account = await env.account()
    assert account.state == StudyAccountState.OK and account.first_synced_at and account.last_success_at
    # 重复同步不重发、不重建
    await env.resync()
    assert len(notifier.messages) == 1 and len(await env.items()) == 1


async def test_first_sync_without_open_tasks_is_silent(env: StudyEnv, notifier) -> None:
    env.platform.tasks = [remote_task(state=StudyTaskState.SUBMITTED)]
    await env.bind()
    assert notifier.messages == [] and (await env.account()).state == StudyAccountState.OK


async def test_new_tasks_after_first_sync_push_individually(env: StudyEnv, notifier) -> None:
    await _bound(env, notifier)
    env.platform.tasks = [remote_task("timed", deadline_at=hours_later(5)), remote_task("untimed", deadline_at=None)]
    await env.resync()
    assert kinds(notifier) == [NotifyKind.IMMEDIATE] * 2
    timed, untimed = await env.items()
    assert timed.urgency == Urgency.IMMEDIATE and untimed.urgency == Urgency.DIGEST and untimed.deadline_at is None


async def test_many_new_tasks_become_one_summary(env: StudyEnv, notifier) -> None:
    await _bound(env, notifier)
    env.platform.tasks = [remote_task(f"a{index}") for index in range(MAX_SINGLE_PUSHES)]
    await env.resync()
    assert kinds(notifier) == [NotifyKind.IMMEDIATE] * MAX_SINGLE_PUSHES
    notifier.messages.clear()
    env.platform.tasks += [remote_task(f"b{index}") for index in range(MAX_SINGLE_PUSHES + 1)]
    await env.resync()
    assert kinds(notifier) == [NotifyKind.STUDY_SUMMARY]
    assert len(await env.items()) == 2 * MAX_SINGLE_PUSHES + 1


@pytest.mark.parametrize(
    "overrides",
    [
        {"deadline_at": 1},
        {"state": StudyTaskState.SUBMITTED},
        {"state": StudyTaskState.UNKNOWN},
    ],
    ids=["overdue", "submitted", "unknown"],
)
async def test_tasks_without_work_only_store(env: StudyEnv, notifier, overrides) -> None:
    await _bound(env, notifier)
    env.platform.tasks = [remote_task(**overrides)]
    await env.resync()
    assert await env.items() == [] and notifier.messages == [] and len(await env.tasks()) == 1


async def test_untimed_unit_only_shows_on_page(env: StudyEnv, notifier) -> None:
    old = remote_task("old", deadline_at=None, edition=StudyEdition.UNIPUS_OLD)
    await _bound(env, notifier, platform=UNIPUS)
    env.platform.tasks = [unit_task("untimed", deadline_at=None), unit_task("timed"), old]
    await env.resync(UNIPUS)
    timed, untimed_old = await env.items()
    assert timed.origin == ItemOrigin.UNIPUS and timed.action_required == "在U校园完成必修任务"
    assert timed.summary == "课程：高等数学；单元：Unit 1；必修进度：1/4"
    assert untimed_old.deadline_at is None and untimed_old.action_required == "在U校园提交"
    assert kinds(notifier) == [NotifyKind.IMMEDIATE] * 2


async def test_unverified_deadline_waits_then_creates(env: StudyEnv, notifier) -> None:
    await _bound(env, notifier)
    env.platform.tasks = [remote_task("a", deadline_at=None), remote_task("b", deadline_at=None)]
    env.platform.unverified_keys = frozenset({"a", "b"})
    await env.resync()
    tasks = await env.tasks()
    assert await env.items() == [] and [task.checked_at for task in tasks.values()] == [0, 0]
    # a 确认到了：带着截止时间建；b 等过宽限期，平台显示还没截止：按没有截止时间建
    deadline = hours_later(70)
    env.platform.tasks = [
        remote_task("a", deadline_at=deadline),
        remote_task("b", deadline_at=None, has_time_left=True),
    ]
    env.platform.unverified_keys = frozenset({"b"})
    await env.change(tasks["b"], gmt_create=hours_later(-UNVERIFIED_GRACE_HOURS))
    await env.resync()
    assert [item.deadline_at for item in await env.items()] == [deadline, None]
    assert kinds(notifier) == [NotifyKind.IMMEDIATE] * 2
    # b 之后确认到了：只更新，不推送
    env.platform.tasks[1] = remote_task("b", deadline_at=deadline)
    env.platform.unverified_keys = frozenset()
    await env.resync()
    assert [item.deadline_at for item in await env.items()] == [deadline, deadline] and len(notifier.messages) == 2


async def test_never_verified_task_is_not_taken_as_untimed(env: StudyEnv, notifier) -> None:
    await _bound(env, notifier)
    keys = [f"old-{index}" for index in range(MAX_SINGLE_PUSHES + 1)]
    env.platform.tasks = [remote_task(key, deadline_at=None) for key in keys]
    env.platform.unverified_keys = frozenset(keys)
    await env.resync()
    for task in (await env.tasks()).values():
        await env.change(task, gmt_create=hours_later(-UNVERIFIED_GRACE_HOURS - 1))
    await env.resync()
    assert await env.items() == [] and notifier.messages == []
    # 详情页写明不限时：这时才算没有截止时间
    env.platform.unverified_keys = frozenset(keys[1:])
    await env.resync()
    assert (await env.item()).deadline_at is None and kinds(notifier) == [NotifyKind.IMMEDIATE]


async def test_unverified_keeps_known_deadline(env: StudyEnv, notifier) -> None:
    task = remote_task(start_at=hours_later(-1))
    await _bound(env, notifier, task)
    checked_at = (await env.tasks())["hw-1"].checked_at
    env.platform.tasks = [replace(task, deadline_at=None, start_at=None)]
    env.platform.unverified_keys = frozenset({"hw-1"})
    await env.resync()
    row = (await env.tasks())["hw-1"]
    assert (row.start_at, row.deadline_at, row.checked_at) == (task.start_at, task.deadline_at, checked_at)
    assert (await env.item()).deadline_at == task.deadline_at and notifier.messages == []
    known = env.platform.known[-1]["hw-1"]
    assert (known.state, known.deadline_at, known.checked_at) == (StudyTaskState.TODO, task.deadline_at, checked_at)


# ---------- 改期 ----------


async def test_reschedule_updates_and_pushes(env: StudyEnv, notifier) -> None:
    old = remote_task()
    await _bound(env, notifier, old)
    await env.change(await env.item(), read_at=now_millis(), status=ItemStatus.CONFIRMED)
    new_deadline = hours_later(20)
    env.platform.tasks = [replace(old, deadline_at=new_deadline)]
    await env.resync()
    item = await env.item()
    assert (item.deadline_at, item.previous_deadline_at, item.reschedule_count) == (new_deadline, old.deadline_at, 1)
    assert (item.status, item.read_at, item.urgency) == (ItemStatus.CONFIRMED, None, Urgency.IMMEDIATE)
    assert kinds(notifier) == [NotifyKind.RESCHEDULED]
    await env.resync()
    assert len(notifier.messages) == 1


async def test_expired_item_revives_on_extension(env: StudyEnv, notifier, session_factory) -> None:
    task = remote_task()
    await _bound(env, notifier, task)
    past = hours_later(-1)
    await env.change(await env.item(), deadline_at=past, read_at=now_millis())
    await env.change((await env.tasks())["hw-1"], deadline_at=past)
    env.platform.tasks = [replace(task, deadline_at=past)]
    assert await ItemService(session_factory, TZ).expire_items(env.user_id) == 1
    await env.resync()
    assert (await env.item()).status == ItemStatus.EXPIRED
    env.platform.tasks = [task]
    await env.resync()
    item = await env.item()
    assert (item.status, item.read_at, item.previous_deadline_at) == (ItemStatus.PENDING, None, past)
    assert kinds(notifier) == [NotifyKind.RESCHEDULED]


async def test_finishing_a_unit_task_is_not_a_reschedule(env: StudyEnv, notifier) -> None:
    """单元的截止时间取没做完的里最早的，做完一个就往后移。"""
    await _bound(env, notifier, unit_task(deadline_at=hours_later(48), done_count=1), platform=UNIPUS)
    later = hours_later(120)
    env.platform.tasks = [unit_task(deadline_at=later, done_count=2)]
    await env.resync(UNIPUS)
    item = await env.item()
    assert (item.deadline_at, item.reschedule_count, item.previous_deadline_at) == (later, 0, None)
    assert notifier.messages == []
    # 进度没变而时间变了，才是老师改期
    env.platform.tasks = [unit_task(deadline_at=hours_later(200), done_count=2)]
    await env.resync(UNIPUS)
    assert (await env.item()).reschedule_count == 1 and kinds(notifier) == [NotifyKind.RESCHEDULED]


@pytest.mark.parametrize("status", [ItemStatus.EXPIRED, ItemStatus.CONFIRMED])
async def test_unit_moves_on_to_next_deadline_silently(env: StudyEnv, notifier, status) -> None:
    unit = unit_task()
    await _bound(env, notifier, unit, platform=UNIPUS)
    past, upcoming = hours_later(-1), hours_later(100)
    await env.change((await env.tasks(UNIPUS))[unit.external_key], deadline_at=past)
    await env.change(await env.item(), deadline_at=past, status=status)
    env.platform.tasks = [replace(unit, deadline_at=upcoming)]
    await env.resync(UNIPUS)
    item = await env.item()
    assert (item.deadline_at, item.reschedule_count) == (upcoming, 0) and notifier.messages == []
    assert item.status == (ItemStatus.PENDING if status == ItemStatus.EXPIRED else status)


async def test_items_are_locked_in_one_batch(env: StudyEnv, notifier, monkeypatch) -> None:
    """要撤销的与要更新的一次按 id 升序锁完，否则会和用户的批量操作死锁。"""
    await _bound(env, notifier, remote_task("a"), remote_task("b"))
    env.platform.tasks = [remote_task("b")]
    await env.resync()
    locked: list[set[int]] = []
    lock_items = study_dao.lock_items

    async def recording(session, user_id, item_ids):
        locked.append(set(item_ids))
        return await lock_items(session, user_id, item_ids)

    monkeypatch.setattr(study_dao, "lock_items", recording)
    env.platform.tasks = [remote_task("b", title="改了名")]
    await env.resync()
    assert locked[0] == {item.id for item in await env.items()} and set(await env.tasks()) == {"b"}


async def test_deadline_added_or_cancelled_is_silent(env: StudyEnv, notifier) -> None:
    timed = remote_task()
    untimed = replace(timed, deadline_at=None)
    await _bound(env, notifier, untimed)
    for task in (timed, untimed):
        env.platform.tasks = [task]
        await env.resync()
        item = await env.item()
        assert (item.deadline_at, item.reschedule_count, item.previous_deadline_at) == (task.deadline_at, 0, None)
    assert notifier.messages == []


async def test_user_edits_survive_until_platform_changes(env: StudyEnv, notifier) -> None:
    task = remote_task()
    await _bound(env, notifier, task)
    edited = hours_later(10)
    await env.change(await env.item(), title="我改的", deadline_at=edited, start_at=edited, action_required="自己记的")
    env.platform.tasks = [replace(task, done_count=1, total_count=2)]
    await env.resync()
    item = await env.item()
    assert (item.title, item.deadline_at, item.action_required) == ("我改的", edited, "自己记的")
    assert "必修进度：1/2" in item.summary
    env.platform.tasks = [replace(task, title="新标题", deadline_at=hours_later(90))]
    await env.resync()
    item = await env.item()
    assert item.title == "高等数学 · 新标题" and item.previous_deadline_at == task.deadline_at
    assert item.start_at == edited and item.action_required == "自己记的"


async def test_extension_of_task_without_item_creates_it(env: StudyEnv, notifier) -> None:
    await _bound(env, notifier, remote_task(deadline_at=hours_later(-5)))
    assert await env.items() == []
    env.platform.tasks = [remote_task()]
    await env.resync()
    assert (await env.item()).reschedule_count == 0 and kinds(notifier) == [NotifyKind.IMMEDIATE]


# ---------- 交上、退回、忽略 ----------


@pytest.mark.parametrize("status", [ItemStatus.PENDING, ItemStatus.CONFIRMED, ItemStatus.EXPIRED])
async def test_submission_completes_item(env: StudyEnv, notifier, status) -> None:
    task = remote_task()
    await _bound(env, notifier, task)
    await env.change(await env.item(), status=status, snoozed_until=hours_later(1))
    env.platform.tasks = [replace(task, state=StudyTaskState.SUBMITTED)]
    await env.resync()
    item, row = await env.item(), (await env.tasks())["hw-1"]
    assert (item.status, item.snoozed_until) == (ItemStatus.DONE, None)
    assert row.submitted_at is not None and notifier.messages == []
    # 用户手动恢复的不会在下次同步又被改回已完成
    await env.change(item, status=ItemStatus.CONFIRMED)
    await env.resync()
    assert (await env.item()).status == ItemStatus.CONFIRMED
    assert (await env.tasks())["hw-1"].submitted_at == row.submitted_at


@pytest.mark.parametrize(
    ("restored", "expected"),
    [(ItemStatus.PENDING, ItemStatus.DONE), (ItemStatus.CONFIRMED, ItemStatus.CONFIRMED)],
    ids=["bulk-undone", "restored-by-user"],
)
async def test_submitted_task_closes_a_pending_item_later(env: StudyEnv, notifier, restored, expected) -> None:
    task = remote_task()
    await _bound(env, notifier, task)
    await env.change(await env.item(), status=ItemStatus.IGNORED)
    env.platform.tasks = [replace(task, state=StudyTaskState.SUBMITTED)]
    await env.resync()
    # 撤销批量忽略会回到待确认；用户自己点「恢复」是已确认，照用户的意思保留
    await env.change(await env.item(), status=restored, snoozed_until=hours_later(1))
    await env.resync()
    item = await env.item()
    assert item.status == expected and notifier.messages == []
    assert (item.snoozed_until is None) == (expected == ItemStatus.DONE)


async def test_returned_task_reopens_every_time(env: StudyEnv, notifier) -> None:
    task = remote_task()
    await _bound(env, notifier, task)
    for count in (1, 2):
        env.platform.tasks = [replace(task, state=StudyTaskState.SUBMITTED)]
        await env.resync()
        await env.change(await env.item(), read_at=now_millis())
        env.platform.tasks = [replace(task, state=StudyTaskState.RETURNED)]
        await env.resync()
        item, row = await env.item(), (await env.tasks())["hw-1"]
        assert (item.status, item.read_at) == (ItemStatus.PENDING, None)
        assert (row.return_count, row.submitted_at) == (count, None)
        await env.resync()
        assert kinds(notifier) == [NotifyKind.RETURNED] * count


async def test_return_seen_through_unknown_state(env: StudyEnv, notifier) -> None:
    task = remote_task()
    await _bound(env, notifier, task)
    for state in (StudyTaskState.SUBMITTED, StudyTaskState.UNKNOWN):
        env.platform.tasks = [replace(task, state=state)]
        await env.resync()
        assert (await env.item()).status == ItemStatus.DONE
    env.platform.tasks = [task]
    await env.resync()
    assert (await env.item()).status == ItemStatus.PENDING and (await env.tasks())["hw-1"].return_count == 1


async def test_overdue_return_waits_for_extension(env: StudyEnv, notifier) -> None:
    task = remote_task()
    await _bound(env, notifier, task)
    env.platform.tasks = [replace(task, state=StudyTaskState.SUBMITTED)]
    await env.resync()
    env.platform.tasks = [replace(task, state=StudyTaskState.RETURNED, deadline_at=hours_later(-1))]
    await env.resync()
    assert (await env.item()).status == ItemStatus.DONE and notifier.messages == []
    env.platform.tasks = [replace(task, state=StudyTaskState.RETURNED)]
    await env.resync()
    # 退回与改期只推一条
    assert (await env.item()).status == ItemStatus.PENDING and kinds(notifier) == [NotifyKind.RETURNED]


async def test_ignored_item_never_revives(env: StudyEnv, notifier) -> None:
    task = remote_task()
    await _bound(env, notifier, task)
    await env.change(await env.item(), status=ItemStatus.IGNORED, is_relevant=False)
    moved = replace(task, deadline_at=hours_later(30))
    for remote in (
        moved,
        replace(moved, state=StudyTaskState.SUBMITTED),
        replace(moved, state=StudyTaskState.RETURNED),
    ):
        env.platform.tasks = [remote]
        await env.resync()
        item = await env.item()
        assert (item.status, item.deadline_at) == (ItemStatus.IGNORED, moved.deadline_at)
    assert notifier.messages == []


# ---------- 撤销 ----------


async def test_removed_after_two_complete_syncs(env: StudyEnv, notifier) -> None:
    kept, gone, finished = remote_task("kept"), remote_task("gone"), remote_task("finished")
    await _bound(env, notifier, kept, gone, finished)
    env.platform.tasks = [kept, gone, replace(finished, state=StudyTaskState.SUBMITTED)]
    await env.resync()
    env.platform.tasks = [kept]
    await env.resync()
    assert (await env.tasks())["gone"].missing_count == 1
    # 没读全的不算，也不清零
    env.platform.is_complete = False
    await env.resync()
    assert (await env.tasks())["gone"].missing_count == 1
    env.platform.is_complete = True
    await env.resync()
    assert (await env.tasks()).keys() == {"kept"}
    statuses = [item.status for item in await env.items()]
    assert statuses == [ItemStatus.PENDING, ItemStatus.IGNORED, ItemStatus.DONE] and notifier.messages == []


async def test_reappearing_task_resets_missing_count(env: StudyEnv, notifier) -> None:
    task = remote_task()
    await _bound(env, notifier, task)
    for tasks in ([], [task], []):
        env.platform.tasks = tasks
        await env.resync()
    assert (await env.tasks())["hw-1"].missing_count == 1 and (await env.item()).status == ItemStatus.PENDING


async def test_task_limit_keeps_open_ones_and_never_deletes(env: StudyEnv, notifier, monkeypatch) -> None:
    monkeypatch.setattr(study_task_merger, "MAX_TASKS_PER_ACCOUNT", 2)
    await _bound(env, notifier, remote_task("saved"))
    env.platform.tasks = [remote_task("done", state=StudyTaskState.SUBMITTED), remote_task("open")]
    for _ in range(3):
        await env.resync()
    assert (await env.tasks()).keys() == {"saved", "open"}


async def test_partial_empty_result_is_not_no_homework(env: StudyEnv, notifier) -> None:
    env.platform.is_complete = False
    await env.bind()
    account = await env.account()
    assert (account.state, account.first_synced_at) == (StudyAccountState.UNREACHABLE, None)
    # 之后读到了仍按首次处理
    env.platform.tasks = [remote_task()]
    await env.resync()
    assert (await env.account()).state == StudyAccountState.OK and kinds(notifier) == [NotifyKind.STUDY_SUMMARY]


# ---------- 失败与登录 ----------


@pytest.mark.parametrize(
    ("error", "state"),
    [
        (PlatformUnreachableError("x"), StudyAccountState.UNREACHABLE),
        (PageChangedError("x"), StudyAccountState.PAGE_CHANGED),
        (httpx.ConnectError("https://example.com/?token=secret-in-url"), StudyAccountState.UNREACHABLE),
        (KeyError("secret-in-error"), StudyAccountState.PAGE_CHANGED),
    ],
)
async def test_failures_back_off_without_mail(env: StudyEnv, notifier, caplog, error, state) -> None:
    await _bound(env, notifier, remote_task())
    env.platform.fetch_errors = [error, error]
    env.platform.tasks = []
    with caplog.at_level(logging.DEBUG):
        await env.resync()
        first = await env.account()
        await env.resync()
    second = await env.account()
    assert (second.state, second.failure_count) == (state, 2) and second.state_changed_at == first.state_changed_at
    assert (
        second.next_sync_at - now_millis() > (2 * SYNC_INTERVAL_MINUTES - SYNC_JITTER_MINUTES - 1) * MILLIS_PER_MINUTE
    )
    assert len(await env.tasks()) == 1 and (await env.item()).status == ItemStatus.PENDING
    assert notifier.messages == [] and "secret-in" not in caplog.text and env.platform.is_all_closed
    env.platform.tasks = [remote_task()]
    await env.resync()
    recovered = await env.account()
    assert (recovered.state, recovered.failure_count) == (StudyAccountState.OK, 0)


def test_backoff_doubles_up_to_limit() -> None:
    for failures, base in ((1, 30), (2, 60), (3, 120), (4, 240)):
        assert abs(retry_delay_minutes(failures) - base) <= SYNC_JITTER_MINUTES
    assert MAX_BACKOFF_MINUTES - SYNC_JITTER_MINUTES <= retry_delay_minutes(10**6) <= MAX_BACKOFF_MINUTES


async def test_expired_session_logs_in_once_and_saves(env: StudyEnv, notifier) -> None:
    await _bound(env, notifier, remote_task())
    env.platform.fetch_errors = [SessionExpiredError("x"), PlatformUnreachableError("x")]
    await env.resync()
    # 重新登录后读取失败：新会话也存下来，下次不再登录
    assert len(env.platform.logins) == 2 and (await env.account()).state == StudyAccountState.UNREACHABLE
    new_session = env.platform.fetches[-1]
    await env.resync()
    assert len(env.platform.logins) == 2 and env.platform.fetches[-1] == new_session
    assert (await env.account()).state == StudyAccountState.OK


async def test_partly_expired_logs_in_again_at_most_once_per_interval(env: StudyEnv, notifier) -> None:
    await _bound(env, notifier, remote_task())
    env.platform.expired_parts = [True, False]
    await env.resync()
    assert len(env.platform.logins) == 2 and (await env.account()).last_complete_at is not None
    # 新会话已存下，之后直接用它
    new_session = env.platform.fetches[-1]
    env.platform.expired_parts = [True]
    await env.resync()
    # 有的学生只有一版账号：间隔内不再登录，照常用读到的部分
    assert len(env.platform.logins) == 2 and env.platform.fetches[-1] == new_session
    assert (await env.account()).state == StudyAccountState.OK


@pytest.mark.parametrize(
    ("login_errors", "fetch_errors"),
    [
        ([CredentialRejectedError("x")], []),
        ([CaptchaRequiredError("x")], []),
        ([], [None, PlatformUnreachableError("x")]),
    ],
)
async def test_failed_partial_relogin_keeps_what_was_read(env: StudyEnv, notifier, login_errors, fetch_errors) -> None:
    await _bound(env, notifier, remote_task())
    env.platform.expired_parts = [True]
    env.platform.login_errors, env.platform.fetch_errors = login_errors, fetch_errors
    env.platform.tasks.append(remote_task("hw-2"))
    await env.resync()
    account = await env.account()
    assert account.state == StudyAccountState.OK and account.next_sync_at is not None
    assert set(await env.tasks()) == {"hw-1", "hw-2"} and kinds(notifier) == [NotifyKind.IMMEDIATE]


async def test_outage_with_expired_part_backs_off_instead_of_stopping(env: StudyEnv, notifier) -> None:
    await _bound(env, notifier, remote_task())

    def outage() -> PlatformUnreachableError:
        error = PlatformUnreachableError("x")
        error.has_expired_part = True
        return error

    env.platform.fetch_errors = [outage(), outage(), outage()]
    await env.resync()
    await env.resync()
    account = await env.account()
    # 可能真是登录失效，重登一次试试；之后间隔内不再登录
    assert len(env.platform.logins) == 2 and notifier.messages == []
    assert account.state == StudyAccountState.UNREACHABLE and account.next_sync_at is not None
    env.platform.fetch_errors = []
    await env.resync()
    assert (await env.account()).state == StudyAccountState.OK


async def test_outage_with_expired_part_recovers_by_login(env: StudyEnv, notifier) -> None:
    await _bound(env, notifier, remote_task())
    error = PageChangedError("x")
    error.has_expired_part = True
    env.platform.fetch_errors = [error]
    await env.resync()
    assert len(env.platform.logins) == 2 and (await env.account()).state == StudyAccountState.OK


async def test_slow_partial_relogin_keeps_what_was_read(env: StudyEnv, notifier, monkeypatch) -> None:
    await _bound(env, notifier, remote_task())
    # 只给重新登录留 0.1 秒
    monkeypatch.setattr(study_sync_service, "RELOGIN_RESERVE_SECONDS", study_gateway.SYNC_TIMEOUT_SECONDS - 0.1)
    env.platform.expired_parts, env.platform.login_gate = [True], asyncio.Event()
    env.platform.tasks.append(remote_task("hw-2"))
    await env.resync()
    assert (await env.account()).state == StudyAccountState.OK and set(await env.tasks()) == {"hw-1", "hw-2"}


async def test_session_from_partial_relogin_is_saved(env: StudyEnv, notifier) -> None:
    await _bound(env, notifier, remote_task())
    env.platform.expired_parts, env.platform.fetch_errors = [True], [None, PlatformUnreachableError("x")]
    await env.resync()
    new_session = env.platform.fetches[-1]
    await env.resync()
    assert len(env.platform.logins) == 2 and env.platform.fetches[-1] == new_session


@pytest.mark.parametrize("error", [PlatformUnreachableError("频繁"), PageChangedError("没见过的原因")])
async def test_manual_sync_does_not_retry_a_refused_login(env: StudyEnv, notifier, error) -> None:
    env.platform.tasks = [remote_task()]
    credential = await env.bind()
    await env.change(await env.account(), session_cipher="")
    env.platform.login_errors = [error]
    for _ in range(5):
        await env.resync()
    account = await env.account()
    assert len(env.platform.logins) == 2 and account.failure_count == 1 and account.next_sync_at is not None
    # 重新绑定后不再受限
    await env.accounts.bind_password(env.user_id, CHAOXING, credential)
    await env.settle()
    assert (await env.account()).state == StudyAccountState.OK


async def test_held_login_is_tried_again_when_due(env: StudyEnv, notifier, monkeypatch) -> None:
    await _bound(env, notifier, remote_task())
    await env.change(await env.account(), session_cipher="")
    env.platform.login_errors = [PlatformUnreachableError("频繁")]
    await env.resync()
    later = (await env.account()).next_sync_at + 1
    monkeypatch.setattr(study_sync_service, "now_millis", lambda: later)
    assert await env.sync.sync_due(env.user_id) == 1
    assert len(env.platform.logins) == 3 and (await env.account()).state == StudyAccountState.OK


async def test_long_partial_account_is_flagged(env: StudyEnv, notifier) -> None:
    await _bound(env, notifier, remote_task())
    env.platform.is_complete = False
    await env.resync()
    # 偶尔一次没读全不提示
    assert not (await env.accounts.get_account_view(env.user_id, CHAOXING)).is_partial
    long_ago = hours_later(-PARTIAL_NOTICE_HOURS - 1)
    await env.change(await env.account(), bound_at=long_ago, last_complete_at=long_ago)
    await env.resync()
    assert (await env.accounts.get_account_view(env.user_id, CHAOXING)).is_partial
    env.platform.is_complete = True
    await env.resync()
    assert not (await env.accounts.get_account_view(env.user_id, CHAOXING)).is_partial


async def test_renewed_session_is_saved_with_user_key(env: StudyEnv, notifier) -> None:
    env.platform.user_key = "user-1"
    await _bound(env, notifier)
    renewed = env.platform.renewed_session = make_session()
    await env.resync()
    await env.resync()
    assert env.platform.fetches[-1] == replace(renewed, user_key="user-1")


@pytest.mark.parametrize(
    ("fetch_errors", "login_errors", "state"),
    [
        ([SessionExpiredError("x")], [CredentialRejectedError("x")], StudyAccountState.CREDENTIAL_REJECTED),
        ([SessionExpiredError("x")], [CaptchaRequiredError("x")], StudyAccountState.CAPTCHA_REQUIRED),
        ([SessionExpiredError("x"), SessionExpiredError("x")], [], StudyAccountState.SESSION_EXPIRED),
    ],
)
async def test_blocked_account_mails_once_and_stops(env: StudyEnv, notifier, fetch_errors, login_errors, state) -> None:
    await _bound(env, notifier, remote_task())
    env.platform.fetch_errors, env.platform.login_errors = fetch_errors, login_errors
    await env.resync()
    account = await env.account()
    assert (account.state, account.next_sync_at) == (state, None)
    assert kinds(notifier) == [NotifyKind.STUDY_ACCOUNT] and len(env.platform.logins) == 2
    fetched = len(env.platform.fetches)
    await env.resync()
    assert await env.sync.sync_due(env.user_id) == 0
    assert (len(env.platform.logins), len(env.platform.fetches), len(notifier.messages)) == (2, fetched, 1)
    assert (await env.item()).status == ItemStatus.PENDING


# ---------- 定时、并发、关闭 ----------


async def test_sync_due_only_when_due(env: StudyEnv, notifier) -> None:
    await _bound(env, notifier, remote_task())
    account = await env.account()
    interval = (account.next_sync_at - account.last_success_at) / MILLIS_PER_MINUTE
    assert abs(interval - SYNC_INTERVAL_MINUTES) <= SYNC_JITTER_MINUTES
    assert await env.sync.sync_due(env.user_id) == 0
    await env.bind(UNIPUS)
    for platform in (CHAOXING, UNIPUS):
        await env.change(await env.account(platform), next_sync_at=now_millis())
    env.platform.fetch_errors = [PlatformUnreachableError("x")]
    before = len(env.platform.fetches)
    assert await env.sync.sync_due(env.user_id) == 2
    assert len(env.platform.fetches) == before + 2


async def test_concurrent_syncs_run_once(env: StudyEnv, notifier) -> None:
    await _bound(env, notifier, remote_task())
    await env.change(await env.account(), next_sync_at=now_millis())
    env.platform.fetch_gate = asyncio.Event()
    before = len(env.platform.fetches)
    assert env.sync.request_sync(env.user_id, CHAOXING) and env.sync.is_running(env.user_id, CHAOXING)
    assert not env.sync.request_sync(env.user_id, CHAOXING)
    assert not env.sync.is_running(env.user_id, UNIPUS)
    await _wait_fetching(env, before + 1)
    assert await env.sync.sync_due(env.user_id) == 0
    env.platform.fetch_gate.set()
    await env.settle()
    assert len(env.platform.fetches) == before + 1 and not env.sync.is_running(env.user_id, CHAOXING)


async def test_unbind_during_sync_drops_result(env: StudyEnv, notifier) -> None:
    await _bound(env, notifier)
    env.platform.tasks = [remote_task()]
    env.platform.fetch_gate = asyncio.Event()
    before = len(env.platform.fetches)
    env.sync.request_sync(env.user_id, CHAOXING)
    await _wait_fetching(env, before + 1)
    assert await env.accounts.unbind(env.user_id, CHAOXING)
    env.platform.fetch_gate.set()
    await env.settle()
    assert (await env.account(), await env.tasks(), await env.items()) == (None, {}, [])
    assert notifier.messages == []


@pytest.mark.parametrize("error", [None, CredentialRejectedError("x")], ids=["success", "failure"])
async def test_rebind_during_sync_uses_new_binding(env: StudyEnv, notifier, error) -> None:
    """途中重新绑定：旧结果（成功或失败）作废，接着用新会话再读一次。"""
    credential = await env.bind()
    env.platform.tasks = [remote_task("old")]
    env.platform.fetch_gate = asyncio.Event()
    env.platform.fetch_errors = [error]
    env.sync.request_sync(env.user_id, CHAOXING)
    await _wait_fetching(env, 2)
    old_session = env.platform.fetches[-1]
    await env.accounts.bind_password(env.user_id, CHAOXING, credential)
    env.platform.fetch_gate.set()
    await env.settle()
    assert len(env.platform.fetches) == 3 and env.platform.fetches[-1] != old_session
    assert (await env.account()).state == StudyAccountState.OK
    assert (await env.tasks()).keys() == {"old"} and len(await env.items()) == 1
    assert kinds(notifier) == [NotifyKind.IMMEDIATE]


async def test_timeout_closes_http_client(env: StudyEnv, notifier, monkeypatch) -> None:
    await _bound(env, notifier)
    connect = env.gateway.connect
    monkeypatch.setattr(env.gateway, "connect", lambda *args: connect(*args, timeout_seconds=STEP_SECONDS))
    env.platform.fetch_gate = asyncio.Event()
    await env.resync()
    assert (await env.account()).state == StudyAccountState.UNREACHABLE and env.platform.is_all_closed


def test_default_time_limit_is_the_contract_value() -> None:
    assert study_gateway.StudyGateway.connect.__wrapped__.__kwdefaults__ == {
        "timeout_seconds": study_gateway.SYNC_TIMEOUT_SECONDS
    }


async def test_close_and_outer_cancel_clean_up(env: StudyEnv, notifier) -> None:
    await _bound(env, notifier)
    await env.change(await env.account(), next_sync_at=0)
    env.platform.fetch_gate = asyncio.Event()
    # 调度器的总时限到了：取消传到同步里，HTTP 客户端关好才返回
    before = len(env.platform.fetches)
    due = asyncio.create_task(env.sync.sync_due(env.user_id))
    await _wait_fetching(env, before + 1)
    due.cancel()
    with pytest.raises(asyncio.CancelledError):
        await due
    assert env.platform.is_all_closed and not env.sync.is_running(env.user_id, CHAOXING)
    # 应用退出
    env.sync.request_sync(env.user_id, CHAOXING)
    await _wait_fetching(env, before + 2)
    await env.sync.aclose()
    assert env.platform.is_all_closed and not env.sync.request_sync(env.user_id, CHAOXING)
    assert (await env.account()).state == StudyAccountState.OK


async def test_cancel_before_start_releases_the_slot(env: StudyEnv) -> None:
    """任务还没轮到执行就被取消，也不能一直占着「正在同步」。"""
    assert env.sync.request_sync(env.user_id, CHAOXING)
    await env.sync.aclose()
    assert not env.sync.is_running(env.user_id, CHAOXING)


async def test_crash_is_logged_not_lost(env: StudyEnv, notifier, monkeypatch, caplog) -> None:
    await _bound(env, notifier)

    async def broken(*_args) -> None:
        raise RuntimeError("secret-in-error")

    monkeypatch.setattr(study_dao, "lock_account", broken)
    await env.resync()
    assert "study sync crashed" in caplog.text and "secret-in-error" not in caplog.text
    assert not env.sync.is_running(env.user_id, CHAOXING)


async def test_unsaved_result_backs_off_and_keeps_new_session(env: StudyEnv, notifier, monkeypatch, caplog) -> None:
    await _bound(env, notifier)

    async def broken(*_args) -> None:
        raise RuntimeError("secret-in-error")

    monkeypatch.setattr(study_task_merger.StudyTaskMerger, "apply", broken)
    await env.change(await env.account(), next_sync_at=0, session_cipher="")
    for _ in range(3):
        await env.sync.sync_due(env.user_id)
    account = await env.account()
    assert len(env.platform.logins) == 2 and account.failure_count == 1 and account.next_sync_at > now_millis()
    assert env.gateway.read_session(account) is not None
    assert "study result not saved" in caplog.text and "secret-in-error" not in caplog.text


async def test_delivery_failure_keeps_the_sync(env: StudyEnv, notifier, monkeypatch, caplog) -> None:
    await _bound(env, notifier)
    await env.change(await env.account(), next_sync_at=0)

    async def broken(*_args) -> int:
        raise RuntimeError("secret-in-error")

    monkeypatch.setattr(env.notify, "deliver_queued", broken)
    env.platform.tasks = [remote_task()]
    assert await env.sync.sync_due(env.user_id) == 1
    assert (await env.account()).state == StudyAccountState.OK and len(await env.items()) == 1
    assert "study push delivery failed" in caplog.text and "secret-in-error" not in caplog.text


async def test_users_are_isolated(env: StudyEnv, notifier, make_user) -> None:
    other = (await make_user(username="other")).id
    env.platform.tasks = [remote_task()]
    await env.bind()
    env.platform.tasks = [remote_task(title="别人的")]
    await env.bind(user_id=other)
    env.platform.tasks = []
    await env.resync(user_id=other)
    await env.resync(user_id=other)
    assert await env.tasks(user_id=other) == {} and (await env.tasks())["hw-1"].title == "作业 hw-1"
    assert [item.status for item in await env.items()] == [ItemStatus.PENDING]
    assert [item.status for item in await env.items(user_id=other)] == [ItemStatus.IGNORED]


async def test_sync_and_user_action_do_not_overwrite(env: StudyEnv, notifier, monkeypatch) -> None:
    """用户在同步写库途中忽略事务：不丢，也不会死锁。"""
    task = remote_task()
    await _bound(env, notifier, task)
    item = await env.item()
    lock_items = study_dao.lock_items
    rivals: list[asyncio.Task[None]] = []

    async def racing(session, user_id, item_ids):
        locked = await lock_items(session, user_id, item_ids)
        if not rivals and item_ids:
            rivals.append(asyncio.create_task(env.change(item, status=ItemStatus.IGNORED)))
            await asyncio.wait(rivals, timeout=0.2)
        return locked

    monkeypatch.setattr(study_dao, "lock_items", racing)
    env.platform.tasks = [replace(task, deadline_at=hours_later(30))]
    await env.resync()
    await asyncio.gather(*rivals)
    item = await env.item()
    assert (item.status, item.deadline_at) == (ItemStatus.IGNORED, env.platform.tasks[0].deadline_at)


async def test_user_deleted_while_saving(env: StudyEnv, make_user, monkeypatch, caplog) -> None:
    """写库途中注销账号：注销等同步提交后完成，不死锁，也不留下数据。"""
    env.user_id = (await make_user(username="leaving")).id
    await env.bind()
    lock_account = study_dao.lock_account
    rivals: list[asyncio.Task[None]] = []

    async def delete_user() -> None:
        async with env.session_factory() as session:
            await user_dao.delete_user(session, env.user_id)
            await session.commit()

    async def racing(*args):
        account = await lock_account(*args)
        if not rivals:
            rivals.append(asyncio.create_task(delete_user()))
            await asyncio.wait(rivals, timeout=0.2)
        return account

    monkeypatch.setattr(study_dao, "lock_account", racing)
    env.platform.tasks = [remote_task()]
    await env.resync()
    await asyncio.gather(*rivals)
    assert (await env.account(), await env.tasks(), await env.items()) == (None, {}, [])
    assert "crashed" not in caplog.text


async def test_concurrent_locks_serialize_first_binding(session_factory, owner_user) -> None:
    """账号行还不存在时，``lock_account`` 靠用户行排队。"""
    order: list[str] = []

    async def hold(name: str) -> None:
        async with write_session(session_factory) as session:
            await study_dao.lock_account(session, owner_user.id, CHAOXING)
            order.append(f"{name}+")
            await asyncio.sleep(STEP_SECONDS * 4)
            order.append(f"{name}-")

    async with asyncio.timeout(WAIT_SECONDS):
        await asyncio.gather(hold("a"), hold("b"))
    assert order in (["a+", "a-", "b+", "b-"], ["b+", "b-", "a+", "a-"])


# ---------- 标题 ----------


@pytest.mark.parametrize(
    ("course", "title", "expected"),
    [
        ("高数", "作业", "高数 · 作业"),
        ("", "作业", "作业"),
        ("课" * 80, "作业", "课" * (MAX_TITLE_LENGTH - 6) + "… · 作业"),
        ("课" * 80, "题" * 80, "课" * 11 + "… · " + "题" * (MAX_TITLE_LENGTH - 16) + "…"),
        ("高数", "题" * 80, "高数 · " + "题" * (MAX_TITLE_LENGTH - 6) + "…"),
    ],
)
def test_item_title_truncates_course_first(course: str, title: str, expected: str) -> None:
    result = item_title(course, title)
    assert result == expected and len(result) <= MAX_TITLE_LENGTH
