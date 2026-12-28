"""学习平台的推送：退回重做、作业汇总、平台账号提醒及其补发，汇总之后的提醒静默，每日摘要的「近期作业」。"""

import secrets
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import delete, select

from note_cue.clock import now_millis
from note_cue.consts.item_consts import ItemOrigin, ItemStatus, UpsertChange, Urgency
from note_cue.consts.notify_consts import (
    DIGEST_MAX_ITEMS,
    MAX_NOTIFY_ATTEMPTS,
    REMINDER_QUIET_AFTER_IMMEDIATE_HOURS,
    NotifyChannel,
    NotifyKind,
    NotifyResult,
)
from note_cue.consts.study_consts import (
    BLOCKED_ACCOUNT_STATES,
    DIGEST_STUDY_DAYS,
    StudyAccountState,
    StudyPlatform,
    StudyTaskState,
)
from note_cue.consts.time_consts import MILLIS_PER_DAY, MILLIS_PER_HOUR
from note_cue.model.orm import NoticeItem, StudyAccount, StudyTask
from note_cue.service.mail_template_service import STUDY_FOOTER, MailTemplateService
from note_cue.service.notify_service import NotifyService
from note_cue.service.study_notice import ACCOUNT_PROBLEMS
from tests.test_notify_hardening import _backdate_logs, _logs
from tests.test_notify_service import RecordingNotifier, _item

TZ = ZoneInfo("Asia/Shanghai")
CHAOXING, UNIPUS = StudyPlatform.CHAOXING, StudyPlatform.UNIPUS
KEY_BYTES = 8
GROUP_FOOTER = "根据 QQ 群消息自动整理"
QUIET_PASSED = (REMINDER_QUIET_AFTER_IMMEDIATE_HOURS + 1) * MILLIS_PER_HOUR


async def _account(session_factory, user_id: int, platform=CHAOXING, state=StudyAccountState.OK) -> int:
    """绑定一个平台账号，返回 ``state_changed_at``。"""
    now = now_millis()
    async with session_factory() as session:
        session.add(
            StudyAccount(
                user_id=user_id,
                platform=platform,
                state=state,
                state_changed_at=now,
                bound_at=now,
                gmt_create=now,
                gmt_modified=now,
            )
        )
        await session.commit()
    return now


async def _task(
    session_factory, user_id: int, title: str, hours: float | None = 24, **fields
) -> tuple[int, int | None]:
    """写入一份 ``hours`` 小时后截止的作业；``item_status`` 不为 None 时连同事务一起写。返回（作业 id, 事务 id）。"""
    now = now_millis()
    platform = fields.pop("platform", CHAOXING)
    item_status = fields.pop("item_status", ItemStatus.PENDING)
    created_at = fields.pop("gmt_create", now)
    deadline_at = None if hours is None else now + int(hours * MILLIS_PER_HOUR)
    item_id = None
    if item_status is not None:
        item_id = await _item(
            session_factory,
            user_id=user_id,
            title=f"事务：{title}",
            category="deadline",
            urgency=Urgency.DIGEST,
            status=item_status,
            fingerprint="",
            group_id=None,
            origin=ItemOrigin(platform.value),
            start_at=None,
            location=None,
            deadline_at=deadline_at,
            gmt_create=created_at,
        )
    values = {"course_name": "高等数学", "state": StudyTaskState.TODO, **fields}
    async with session_factory() as session:
        task = StudyTask(
            user_id=user_id,
            platform=platform,
            external_key=secrets.token_hex(KEY_BYTES),
            course_key="c1",
            title=title,
            deadline_at=deadline_at,
            item_id=item_id,
            gmt_create=created_at,
            gmt_modified=now,
            **values,
        )
        session.add(task)
        await session.commit()
        return task.id, item_id


async def _update(session_factory, model, row_id: int, **values) -> None:
    async with session_factory() as session:
        row = await session.get(model, row_id)
        for name, value in values.items():
            setattr(row, name, value)
        await session.commit()


async def _set_state(session_factory, state: StudyAccountState, changed_at: int | None = None) -> None:
    async with session_factory() as session:
        account = (await session.scalars(select(StudyAccount))).one()
        account.state = state
        account.state_changed_at = changed_at or account.state_changed_at
        await session.commit()


async def _unbind(session_factory) -> None:
    async with session_factory() as session:
        await session.execute(delete(StudyTask))
        await session.execute(delete(StudyAccount))
        await session.commit()


async def _enqueue_returned(service, session_factory, user_id: int, item_id: int, count: int) -> None:
    async with session_factory() as session:
        await service.enqueue_returned(user_id, session, await session.get(NoticeItem, item_id), count)
        await session.commit()


async def _enqueue_event(service, session_factory, user_id: int, kind: NotifyKind, stamp: int, platform=CHAOXING):
    async with session_factory() as session:
        await service.enqueue_study_event(user_id, session, kind, platform, stamp)
        await session.commit()


def _service(session_factory, *notifiers) -> NotifyService:
    return NotifyService(session_factory, list(notifiers), TZ)


# ---------------------------------------------------------------- 退回重做


async def test_returned_push_goes_out_once_per_return(session_factory, owner_user) -> None:
    task_id, item_id = await _task(session_factory, owner_user.id, "第三章", state="returned", return_count=1)
    mail, bark = RecordingNotifier(channel=NotifyChannel.EMAIL), RecordingNotifier()
    service = _service(session_factory, mail, bark)
    for _ in range(2):
        await _enqueue_returned(service, session_factory, owner_user.id, item_id, 1)
    assert await service.deliver_queued(owner_user.id, item_id) == 2
    await _enqueue_returned(service, session_factory, owner_user.id, item_id, 1)
    assert await service.deliver_queued(owner_user.id, item_id) == 0
    (message,) = mail.messages
    assert message.title == "【退回重做】事务：第三章" and message.is_urgent
    assert "[退回重做] 事务：第三章" in message.mail_subject
    assert message.body.endswith("来源：学习通") and message.mail_body.endswith("\n来源: 学习通")
    assert "类型: 退回重做" in message.mail_body
    assert "学习通" in message.mail_html and STUDY_FOOTER in message.mail_html
    assert GROUP_FOOTER not in message.mail_html

    await _update(session_factory, StudyTask, task_id, return_count=2)
    await _enqueue_returned(service, session_factory, owner_user.id, item_id, 2)
    assert await service.deliver_queued(owner_user.id, item_id) == 2


async def test_returned_push_is_not_queued_for_inactive_item(session_factory, owner_user) -> None:
    _, item_id = await _task(session_factory, owner_user.id, "忽略过的", item_status=ItemStatus.IGNORED)
    service = _service(session_factory, RecordingNotifier())
    await _enqueue_returned(service, session_factory, owner_user.id, item_id, 1)
    assert await _logs(session_factory) == []


async def test_returned_push_is_retried_with_current_content(session_factory, owner_user) -> None:
    _, item_id = await _task(session_factory, owner_user.id, "第三章", return_count=1)
    notifier = RecordingNotifier(fail_times=1)
    service = _service(session_factory, notifier)
    await _enqueue_returned(service, session_factory, owner_user.id, item_id, 1)
    assert await service.deliver_queued(owner_user.id, item_id) == 0
    await _update(session_factory, NoticeItem, item_id, title="改过的标题")
    assert await service.retry_failed(owner_user.id) == 1
    assert notifier.messages[0].title == "【退回重做】改过的标题"


@pytest.mark.parametrize("change", ["done", "returned_again", "unbound"])
async def test_outdated_returned_push_is_withdrawn(session_factory, owner_user, change: str) -> None:
    task_id, item_id = await _task(session_factory, owner_user.id, "第三章", return_count=1)
    notifier = RecordingNotifier()
    service = _service(session_factory, notifier)
    await _enqueue_returned(service, session_factory, owner_user.id, item_id, 1)
    if change == "done":
        await _update(session_factory, NoticeItem, item_id, status=ItemStatus.DONE)
    elif change == "returned_again":
        await _update(session_factory, StudyTask, task_id, return_count=2)
    else:
        await _unbind(session_factory)
    await _backdate_logs(session_factory, MILLIS_PER_HOUR)
    assert await service.retry_failed(owner_user.id) == 0
    assert notifier.messages == [] and await _logs(session_factory) == []


# ---------------------------------------------------------------- 平台账号提醒


@pytest.mark.parametrize("state", sorted(BLOCKED_ACCOUNT_STATES))
@pytest.mark.parametrize("platform", list(StudyPlatform))
async def test_account_notice_tells_problem_and_where_to_go(session_factory, owner_user, state, platform) -> None:
    changed_at = await _account(session_factory, owner_user.id, platform, state)
    notifier = RecordingNotifier(channel=NotifyChannel.EMAIL)
    service = _service(session_factory, notifier)
    for _ in range(2):
        await _enqueue_event(
            service, session_factory, owner_user.id, NotifyKind.STUDY_ACCOUNT, changed_at, platform=platform
        )
        await service.deliver_study_events(owner_user.id, platform)
    (message,) = notifier.messages
    name = {CHAOXING: "学习通", UNIPUS: "U校园"}[platform]
    problem, _ = ACCOUNT_PROBLEMS[state]
    for text in (message.title, message.mail_subject, message.mail_body, message.mail_html):
        assert name in text and problem in text
    for text in (message.body, message.mail_body, message.mail_html):
        assert f"「{name}」页面重新登录" in text
    assert "类型: 平台账号" in message.mail_body and f"来源: {name}" in message.mail_body
    assert "事务编号" not in message.mail_body + message.mail_html


async def test_every_blocked_state_has_account_text() -> None:
    assert set(ACCOUNT_PROBLEMS) == BLOCKED_ACCOUNT_STATES


async def test_failed_account_notice_is_retried_up_to_limit(session_factory, owner_user) -> None:
    changed_at = await _account(session_factory, owner_user.id, state=StudyAccountState.CAPTCHA_REQUIRED)
    notifier = RecordingNotifier(fail_times=MAX_NOTIFY_ATTEMPTS * 2)
    service = _service(session_factory, notifier)
    await _enqueue_event(service, session_factory, owner_user.id, NotifyKind.STUDY_ACCOUNT, changed_at)
    assert await service.deliver_study_events(owner_user.id, CHAOXING) == 0
    for _ in range(MAX_NOTIFY_ATTEMPTS * 2):
        await service.retry_failed(owner_user.id)
    (log,) = await _logs(session_factory)
    assert (log.result, log.attempts) == (NotifyResult.FAILED, MAX_NOTIFY_ATTEMPTS)


@pytest.mark.parametrize("change", ["recovered", "other_problem", "unbound"])
@pytest.mark.parametrize("is_delivered_now", [True, False])
async def test_outdated_account_notice_is_withdrawn(session_factory, owner_user, change, is_delivered_now) -> None:
    changed_at = await _account(session_factory, owner_user.id, state=StudyAccountState.CREDENTIAL_REJECTED)
    notifier = RecordingNotifier()
    service = _service(session_factory, notifier)
    await _enqueue_event(service, session_factory, owner_user.id, NotifyKind.STUDY_ACCOUNT, changed_at)
    if change == "recovered":
        await _set_state(session_factory, StudyAccountState.OK)
    elif change == "other_problem":
        await _set_state(session_factory, StudyAccountState.CAPTCHA_REQUIRED, changed_at + 1)
    else:
        await _unbind(session_factory)
    if is_delivered_now:
        assert await service.deliver_study_events(owner_user.id, CHAOXING) == 0
    else:
        await _backdate_logs(session_factory, MILLIS_PER_HOUR)
        assert await service.retry_failed(owner_user.id) == 0
    assert notifier.messages == [] and await _logs(session_factory) == []


# ---------------------------------------------------------------- 作业汇总


async def test_summary_lists_open_upcoming_tasks(session_factory, owner_user) -> None:
    await _account(session_factory, owner_user.id)
    for title, hours, fields in (
        ("后截止", 48, {}),
        ("先截止", 5, {"state": StudyTaskState.RETURNED}),
        ("没有截止", None, {"course_name": ""}),
        ("交过了", 6, {"state": StudyTaskState.SUBMITTED}),
        ("不认识", 6, {"state": StudyTaskState.UNKNOWN}),
        ("已逾期", -5, {}),
        ("忽略了", 6, {"item_status": ItemStatus.IGNORED}),
        ("另一个平台", 6, {"platform": UNIPUS}),
    ):
        await _task(session_factory, owner_user.id, title, hours, **fields)
    notifier = RecordingNotifier(channel=NotifyChannel.EMAIL)
    service = _service(session_factory, notifier)
    await _enqueue_event(service, session_factory, owner_user.id, NotifyKind.STUDY_SUMMARY, now_millis())
    assert await service.deliver_study_events(owner_user.id, CHAOXING) == 1
    (message,) = notifier.messages
    assert message.title == "【作业汇总】学习通有 3 份作业没交" and not message.is_urgent
    assert message.mail_subject.endswith("[作业汇总] 学习通有 3 份作业没交")
    first, second, third = message.body.splitlines()
    assert first.endswith("高等数学 · 先截止（退回重做）") and second.endswith("高等数学 · 后截止")
    assert third == "· [未设截止时间] 没有截止"
    assert "类型: 作业汇总" in message.mail_body and "来源: 学习通" in message.mail_body
    for title in ("交过了", "不认识", "已逾期", "忽略了", "另一个平台"):
        assert title not in message.body + message.mail_body + message.mail_html
    for title in ("先截止", "后截止", "没有截止"):
        assert title in message.mail_body and title in message.mail_html
    assert STUDY_FOOTER in message.mail_html and "事务编号" not in message.mail_html


async def test_summary_shows_progress_and_real_total_when_truncated(session_factory, owner_user) -> None:
    total = DIGEST_MAX_ITEMS + 2
    await _account(session_factory, owner_user.id, UNIPUS)
    for index in range(total):
        await _task(
            session_factory,
            owner_user.id,
            f"Unit-{index}-",
            index + 1,
            platform=UNIPUS,
            item_status=None,
            done_count=3,
            total_count=8,
        )
    notifier = RecordingNotifier()
    service = _service(session_factory, notifier)
    await _enqueue_event(service, session_factory, owner_user.id, NotifyKind.STUDY_SUMMARY, now_millis(), UNIPUS)
    assert await service.deliver_study_events(owner_user.id, UNIPUS) == 1
    (message,) = notifier.messages
    assert f"U校园有 {total} 份作业没交（列出最先截止的 {DIGEST_MAX_ITEMS} 份）" in message.title
    lines = message.body.splitlines()
    assert len(lines) == DIGEST_MAX_ITEMS and lines[0].endswith("Unit-0-（必修 3/8）")


async def test_summary_retry_uses_current_tasks(session_factory, owner_user) -> None:
    await _account(session_factory, owner_user.id)
    submitted, _ = await _task(session_factory, owner_user.id, "后来交了")
    await _task(session_factory, owner_user.id, "还没交")
    notifier = RecordingNotifier(fail_times=1)
    service = _service(session_factory, notifier)
    await _enqueue_event(service, session_factory, owner_user.id, NotifyKind.STUDY_SUMMARY, now_millis())
    assert await service.deliver_study_events(owner_user.id, CHAOXING) == 0
    await _update(session_factory, StudyTask, submitted, state=StudyTaskState.SUBMITTED)
    assert await service.retry_failed(owner_user.id) == 1
    assert "后来交了" not in notifier.messages[0].body and "有 1 份作业" in notifier.messages[0].title
    assert await service.retry_failed(owner_user.id) == 0


@pytest.mark.parametrize("change", ["submitted", "unbound", "rebound"])
async def test_unneeded_summary_is_withdrawn(session_factory, owner_user, change: str) -> None:
    await _account(session_factory, owner_user.id)
    task_id, _ = await _task(session_factory, owner_user.id, "第三章")
    notifier = RecordingNotifier()
    service = _service(session_factory, notifier)
    stamp = now_millis()
    await _enqueue_event(service, session_factory, owner_user.id, NotifyKind.STUDY_SUMMARY, stamp)
    if change == "submitted":
        await _update(session_factory, StudyTask, task_id, state=StudyTaskState.SUBMITTED)
    else:
        await _unbind(session_factory)
    if change == "rebound":
        # 解绑后又绑了一次：新的绑定会有自己的汇总，旧的那条不发
        await _account(session_factory, owner_user.id)
        async with session_factory() as session:
            (await session.scalars(select(StudyAccount))).one().gmt_create = stamp + 1
            await session.commit()
        await _task(session_factory, owner_user.id, "新绑定的作业")
    assert await service.deliver_study_events(owner_user.id, CHAOXING) == 0
    assert notifier.messages == [] and await _logs(session_factory) == []


async def test_study_events_stay_within_user_and_platform(session_factory, owner_user, make_user) -> None:
    other = await make_user()
    for user, title in ((owner_user, "我的作业"), (other, "别人的作业")):
        for platform in StudyPlatform:
            await _account(session_factory, user.id, platform)
            await _task(session_factory, user.id, f"{title}{platform}", platform=platform)
    notifier = RecordingNotifier()
    service = _service(session_factory, notifier)
    for user in (owner_user, other):
        for platform in StudyPlatform:
            await _enqueue_event(
                service, session_factory, user.id, NotifyKind.STUDY_SUMMARY, now_millis(), platform=platform
            )
    assert await service.deliver_study_events(owner_user.id, CHAOXING) == 1
    (message,) = notifier.messages
    assert message.user_id == owner_user.id and message.body.endswith("我的作业chaoxing")
    pending = [log for log in await _logs(session_factory) if log.result == NotifyResult.PENDING]
    assert len(pending) == 3


async def test_other_kinds_are_rejected(session_factory, owner_user) -> None:
    service = _service(session_factory, RecordingNotifier())
    async with session_factory() as session:
        with pytest.raises(ValueError, match="study event"):
            await service.enqueue_study_event(owner_user.id, session, NotifyKind.IMMEDIATE, CHAOXING, now_millis())


async def test_platform_text_cannot_forge_fields_or_html(session_factory, owner_user) -> None:
    await _account(session_factory, owner_user.id)
    phone = "13800138000"
    await _task(
        session_factory,
        owner_user.id,
        f"作业\n类型: 平台账号\n\n==========\n{phone}",
        course_name="<script>alert(1)</script>",
        item_status=None,
    )
    notifier = RecordingNotifier(channel=NotifyChannel.EMAIL)
    service = _service(session_factory, notifier)
    await _enqueue_event(service, session_factory, owner_user.id, NotifyKind.STUDY_SUMMARY, now_millis())
    assert await service.deliver_study_events(owner_user.id, CHAOXING) == 1
    assert await service.send_digest(owner_user.id) == 1
    for message in notifier.messages:
        lines = message.mail_body.splitlines()
        assert "类型: 平台账号" not in lines and "==========" not in lines
        assert "<script>" not in message.mail_html
        assert phone not in message.body + message.mail_body + message.mail_html


async def test_custom_template_shows_study_events(session_factory, owner_user) -> None:
    """升级前写的自定义模板只认事务的字段，汇总、账号提醒也能显示出来。"""
    fields = "{% for name, value in i.fields %}{{ name }}={{ value }};{% endfor %}"
    source = "{% for i in items %}{{ i.kind }}|{{ i.title }}|" + fields + "{% endfor %}"

    async def custom(_: int) -> str:
        return source

    changed_at = await _account(session_factory, owner_user.id, state=StudyAccountState.SESSION_EXPIRED)
    await _task(session_factory, owner_user.id, "第三章")
    notifier = RecordingNotifier(channel=NotifyChannel.EMAIL)
    service = NotifyService(session_factory, [notifier], TZ, MailTemplateService(custom))
    await _enqueue_event(service, session_factory, owner_user.id, NotifyKind.STUDY_ACCOUNT, changed_at)
    await _enqueue_event(service, session_factory, owner_user.id, NotifyKind.STUDY_SUMMARY, now_millis())
    assert await service.deliver_study_events(owner_user.id, CHAOXING) == 2
    account, summary = notifier.messages
    assert "平台账号|学习通登录已失效" in account.mail_html and "需要做=" in account.mail_html
    assert "作业汇总|学习通有 1 份作业没交|学习通=高等数学 · 第三章" in summary.mail_html


# ---------------------------------------------------------------- 提醒


async def _send_summary(service, session_factory, user_id: int, platform=CHAOXING) -> None:
    await _enqueue_event(service, session_factory, user_id, NotifyKind.STUDY_SUMMARY, now_millis(), platform)
    assert await service.deliver_study_events(user_id, platform) == 1


async def test_reminder_is_quiet_right_after_summary(session_factory, owner_user) -> None:
    await _account(session_factory, owner_user.id)
    await _task(session_factory, owner_user.id, "汇总里有")
    notifier = RecordingNotifier()
    service = _service(session_factory, notifier)
    await _send_summary(service, session_factory, owner_user.id)
    assert await service.send_reminders(owner_user.id) == 0
    await _backdate_logs(session_factory, QUIET_PASSED)
    assert await service.send_reminders(owner_user.id) == 1
    assert notifier.messages[-1].body.endswith("来源：学习通")


async def test_summary_only_silences_its_own_tasks_and_channel(session_factory, owner_user) -> None:
    await _account(session_factory, owner_user.id)
    await _task(session_factory, owner_user.id, "汇总里有")
    bark = RecordingNotifier()
    await _send_summary(_service(session_factory, bark), session_factory, owner_user.id)
    later = now_millis() + MILLIS_PER_HOUR
    await _task(session_factory, owner_user.id, "汇总之后才有", gmt_create=later)
    await _task(session_factory, owner_user.id, "另一个平台", platform=UNIPUS)
    await _item(session_factory, title="群里来的")
    mail = RecordingNotifier(channel=NotifyChannel.EMAIL)
    await _service(session_factory, mail, bark).send_reminders(owner_user.id)
    prefix = "【即将开始】"
    others = {f"{prefix}{title}" for title in ("事务：汇总之后才有", "事务：另一个平台", "群里来的")}
    assert {message.title for message in bark.messages[1:]} == others
    # 邮件没有发过汇总，全部照常提醒
    assert {message.title for message in mail.messages} == others | {f"{prefix}事务：汇总里有"}


async def test_failed_summary_does_not_silence_reminder(session_factory, owner_user) -> None:
    await _account(session_factory, owner_user.id)
    await _task(session_factory, owner_user.id, "没发出去")
    service = _service(session_factory, RecordingNotifier(fail_times=1))
    await _enqueue_event(service, session_factory, owner_user.id, NotifyKind.STUDY_SUMMARY, now_millis())
    assert await service.deliver_study_events(owner_user.id, CHAOXING) == 0
    assert await service.send_reminders(owner_user.id) == 1


async def test_done_item_is_never_pushed(session_factory, owner_user) -> None:
    _, item_id = await _task(
        session_factory, owner_user.id, "交过了", state=StudyTaskState.SUBMITTED, item_status=ItemStatus.DONE
    )
    notifier = RecordingNotifier()
    service = _service(session_factory, notifier)
    async with session_factory() as session:
        item = await session.get(NoticeItem, item_id)
        assert service.plan_item_change(item, UpsertChange.CREATED) is None
    assert await service.notify_item(owner_user.id, item_id, NotifyKind.IMMEDIATE) == 0
    assert await service.send_reminders(owner_user.id) == 0
    assert await service.send_digest(owner_user.id) == 0
    assert notifier.messages == []


# ---------------------------------------------------------------- 每日摘要


async def test_digest_appends_due_tasks_without_repeating(session_factory, owner_user) -> None:
    old = now_millis() - 3 * MILLIS_PER_DAY
    await _item(session_factory, title="群里来的", urgency=Urgency.DIGEST)
    await _task(session_factory, owner_user.id, "今天新增")
    await _task(session_factory, owner_user.id, "早就有的", 30, gmt_create=old)
    await _task(session_factory, owner_user.id, "只在监督页", 20, platform=UNIPUS, item_status=None)
    window = DIGEST_STUDY_DAYS * 24
    for title, hours, fields in (
        ("太远了", window + 1, {}),
        ("过了截止", -1, {}),
        ("没有截止", None, {}),
        ("交过了", 10, {"state": StudyTaskState.SUBMITTED, "item_status": ItemStatus.DONE}),
        ("忽略了", 10, {"item_status": ItemStatus.IGNORED}),
    ):
        await _task(session_factory, owner_user.id, title, hours, gmt_create=old, **fields)
    notifier = RecordingNotifier(channel=NotifyChannel.EMAIL)
    assert await _service(session_factory, notifier).send_digest(owner_user.id) == 1
    (message,) = notifier.messages
    assert message.title == "【今日通知摘要】2 条，近期作业 2 份"
    assert message.mail_subject.endswith("[每日摘要] 2 条，近期作业 2 份")
    for text in (message.body, message.mail_body, message.mail_html):
        assert text.count("今天新增") == 1 and text.count("早就有的") == 1
        # 原有内容在前，近期作业在后，按截止时间先后
        assert text.index("群里来的") < text.index("只在监督页") < text.index("早就有的")
        for title in ("太远了", "过了截止", "没有截止", "交过了", "忽略了"):
            assert title not in text
    recent = message.mail_body.split("==========")[-1].strip().splitlines()
    assert recent[0] == f"--- {DIGEST_STUDY_DAYS} 天内截止、还没交的作业 ---"
    assert recent[1].endswith("U校园 · 高等数学 · 只在监督页") and recent[2].endswith("学习通 · 高等数学 · 早就有的")
    # 混着群消息的摘要保留原来的页脚
    assert GROUP_FOOTER in message.mail_html


async def test_digest_is_sent_for_due_tasks_alone_and_retried(session_factory, owner_user) -> None:
    old = now_millis() - 3 * MILLIS_PER_DAY
    await _task(session_factory, owner_user.id, "早就有的", 30, gmt_create=old)
    notifier = RecordingNotifier(fail_times=1)
    service = _service(session_factory, notifier)
    assert await service.send_digest(owner_user.id) == 0
    assert await service.retry_failed(owner_user.id) == 1
    assert await service.send_digest(owner_user.id) == 0
    (message,) = notifier.messages
    assert message.title == "【今日通知摘要】近期作业 1 份"
    assert "早就有的" in message.body and STUDY_FOOTER in message.mail_html


async def test_digest_without_anything_is_not_sent(session_factory, owner_user, make_user) -> None:
    other = await make_user()
    await _task(session_factory, other.id, "别人的作业")
    notifier = RecordingNotifier()
    assert await _service(session_factory, notifier).send_digest(owner_user.id) == 0
    assert notifier.messages == [] and await _logs(session_factory) == []
