"""事务合并规则的回归测试：同措辞不同日期（M-1）、只差序号的标题（C-1）、模型时间的范围（M-3）、字段单行（S-2）。"""

from zoneinfo import ZoneInfo

from sqlalchemy import select

from note_cue.clock import now_millis, to_local
from note_cue.consts.item_consts import ItemStatus, UpsertChange
from note_cue.consts.time_consts import LLM_DATETIME_FORMAT, MILLIS_PER_DAY, MILLIS_PER_HOUR
from note_cue.model.orm import NoticeItem, RawMessage
from note_cue.model.schemas import Candidate, LlmJudgement
from note_cue.service.classify_service import ClassifyOutcome
from note_cue.service.item_service import ItemService, differs_only_in_numbers, parse_local_time, title_numbers
from tests.fakes import DEFAULT_JUDGEMENT

TZ = ZoneInfo("Asia/Shanghai")
NOTICE_TEXT = "明天下午三点A301开班会"
FIRST_GROUP = 900000001
SECOND_GROUP = 900000002
SENDER = 700000001


def _local(millis: int) -> str:
    return to_local(millis, TZ).strftime(LLM_DATETIME_FORMAT)


def _outcome(**overrides) -> ClassifyOutcome:
    return ClassifyOutcome(LlmJudgement.model_validate({**DEFAULT_JUDGEMENT, **overrides}))


async def _raw(session_factory, user_id: int, raw_id: int, sent_at: int, group_id: int = FIRST_GROUP) -> None:
    async with session_factory() as session:
        session.add(
            RawMessage(
                id=raw_id,
                user_id=user_id,
                group_id=group_id,
                message_id=str(raw_id),
                sender_id=SENDER,
                sent_at=sent_at,
                segments=[],
                plain_text=NOTICE_TEXT,
                prefilter_result="direct",
                gmt_create=sent_at,
                gmt_modified=sent_at,
            )
        )
        await session.commit()


async def _candidate(
    session_factory, user_id: int, raw_id: int, sent_at: int, *, text=NOTICE_TEXT, group_id=FIRST_GROUP
):
    await _raw(session_factory, user_id, raw_id, sent_at, group_id)
    return Candidate(
        group_id=group_id,
        sender_id=SENDER,
        raw_message_ids=[raw_id],
        text=text,
        first_sent_at=sent_at,
        last_sent_at=sent_at,
        is_direct=True,
        is_at_me=False,
    )


async def _items(session_factory) -> list[NoticeItem]:
    async with session_factory() as session:
        return list(await session.scalars(select(NoticeItem).order_by(NoticeItem.id)))


async def test_same_wording_next_day_with_new_date_is_a_new_item(session_factory, owner_user) -> None:
    # 报告 M-1：周一发「明天下午三点开班会」，周二又发同一句（指周三），第二条不能被吞掉
    service = ItemService(session_factory, TZ)
    monday = now_millis() - MILLIS_PER_DAY
    tuesday_meeting = monday + MILLIS_PER_DAY + 3 * MILLIS_PER_HOUR
    wednesday_meeting = tuesday_meeting + MILLIS_PER_DAY
    first = await service.upsert(
        owner_user.id,
        await _candidate(session_factory, owner_user.id, 1, monday),
        _outcome(title="班会", start_time=_local(tuesday_meeting)),
    )
    second = await service.upsert(
        owner_user.id,
        await _candidate(session_factory, owner_user.id, 2, monday + MILLIS_PER_DAY),
        _outcome(title="班会", start_time=_local(wednesday_meeting)),
    )
    assert first.change == UpsertChange.CREATED and second.change == UpsertChange.CREATED
    items = await _items(session_factory)
    assert [_local(item.start_at) for item in items] == [_local(tuesday_meeting), _local(wednesday_meeting)]
    assert items[0].reschedule_count == 0


async def test_same_wording_forwarded_with_same_time_still_merges(session_factory, owner_user) -> None:
    service = ItemService(session_factory, TZ)
    sent_at = now_millis()
    meeting = _local(sent_at + MILLIS_PER_DAY)
    first = await service.upsert(
        owner_user.id, await _candidate(session_factory, owner_user.id, 1, sent_at), _outcome(start_time=meeting)
    )
    # 另一个群隔天转发同一句话，模型读出的时间相同：同一件事，合并、不推送
    forwarded = await service.upsert(
        owner_user.id,
        await _candidate(session_factory, owner_user.id, 2, sent_at + MILLIS_PER_DAY, group_id=SECOND_GROUP),
        _outcome(start_time=meeting),
    )
    # 这次模型没给时间，也算兼容
    untimed = await service.upsert(
        owner_user.id,
        await _candidate(session_factory, owner_user.id, 3, sent_at, group_id=SECOND_GROUP),
        _outcome(start_time=None),
    )
    assert forwarded == type(forwarded)(first.item_id, UpsertChange.MERGED)
    assert untimed.change == UpsertChange.MERGED and len(await _items(session_factory)) == 1


async def test_same_wording_same_day_with_new_time_is_rescheduled(session_factory, owner_user) -> None:
    service = ItemService(session_factory, TZ)
    sent_at = now_millis()
    first = await service.upsert(
        owner_user.id,
        await _candidate(session_factory, owner_user.id, 1, sent_at),
        _outcome(start_time=_local(sent_at + MILLIS_PER_DAY)),
    )
    again = await service.upsert(
        owner_user.id,
        await _candidate(session_factory, owner_user.id, 2, sent_at, group_id=SECOND_GROUP),
        _outcome(start_time=_local(sent_at + 2 * MILLIS_PER_DAY)),
    )
    assert again == type(again)(first.item_id, UpsertChange.RESCHEDULED)
    (item,) = await _items(session_factory)
    assert _local(item.start_at) == _local(sent_at + 2 * MILLIS_PER_DAY) and item.reschedule_count == 1


async def test_ignored_item_stays_quiet_unless_time_differs(session_factory, owner_user) -> None:
    service = ItemService(session_factory, TZ)
    sent_at = now_millis()
    meeting = _local(sent_at + MILLIS_PER_DAY)
    first = await service.upsert(
        owner_user.id, await _candidate(session_factory, owner_user.id, 1, sent_at), _outcome(start_time=meeting)
    )
    async with session_factory() as session:
        (await session.get(NoticeItem, first.item_id)).status = ItemStatus.IGNORED
        await session.commit()
    repeated = await service.upsert(
        owner_user.id, await _candidate(session_factory, owner_user.id, 2, sent_at), _outcome(start_time=meeting)
    )
    moved = await service.upsert(
        owner_user.id,
        await _candidate(session_factory, owner_user.id, 3, sent_at),
        _outcome(start_time=_local(sent_at + 2 * MILLIS_PER_DAY)),
    )
    assert repeated == type(repeated)(first.item_id, UpsertChange.MERGED)
    # 时间不同的仍要处理：已忽略的事务不改期，新建一条
    assert moved.change == UpsertChange.CREATED and moved.item_id != first.item_id
    statuses = [item.status for item in await _items(session_factory)]
    assert statuses == [ItemStatus.IGNORED, ItemStatus.PENDING]


async def test_titles_differing_only_in_ordinal_are_separate_items(session_factory, owner_user) -> None:
    # 报告 C-1：第 3 次作业之后来了第 4 次，不能把第 3 次的截止时间改掉
    service = ItemService(session_factory, TZ)
    sent_at = now_millis()
    third = await service.upsert(
        owner_user.id,
        await _candidate(session_factory, owner_user.id, 1, sent_at, text="高数第三次作业周五交"),
        _outcome(title="高等数学第3次作业", category="deadline", deadline=_local(sent_at + MILLIS_PER_DAY)),
    )
    fourth = await service.upsert(
        owner_user.id,
        await _candidate(session_factory, owner_user.id, 2, sent_at, text="高数第四次作业下周五交"),
        _outcome(title="高等数学第4次作业", category="deadline", deadline=_local(sent_at + 8 * MILLIS_PER_DAY)),
    )
    report_3 = await service.upsert(
        owner_user.id,
        await _candidate(session_factory, owner_user.id, 3, sent_at, text="交实验报告三"),
        _outcome(title="大学物理实验报告3"),
    )
    report_4 = await service.upsert(
        owner_user.id,
        await _candidate(session_factory, owner_user.id, 4, sent_at, text="交实验报告四"),
        _outcome(title="大学物理实验报告4"),
    )
    assert [result.change for result in (third, fourth, report_3, report_4)] == [UpsertChange.CREATED] * 4
    items = await _items(session_factory)
    assert items[0].deadline_at is not None and _local(items[0].deadline_at) == _local(sent_at + MILLIS_PER_DAY)
    assert items[0].reschedule_count == 0


async def test_similar_title_in_another_group_still_merges(session_factory, owner_user) -> None:
    # 同一条通知被转述后转发到别的群：标题相似、时间一致，仍然合并（相似合并不限定同群）
    service = ItemService(session_factory, TZ)
    sent_at = now_millis()
    meeting = _local(sent_at + MILLIS_PER_DAY)
    first = await service.upsert(
        owner_user.id,
        await _candidate(session_factory, owner_user.id, 1, sent_at, text="周五开班会：寒假实践分组"),
        _outcome(title="班会：寒假实践分组", start_time=meeting),
    )
    other = await service.upsert(
        owner_user.id,
        await _candidate(
            session_factory, owner_user.id, 2, sent_at, text="转：周五班会，讨论寒假实践分组", group_id=SECOND_GROUP
        ),
        _outcome(title="班会：寒假实践分组讨论", start_time=meeting),
    )
    assert other == type(other)(first.item_id, UpsertChange.MERGED)


def test_title_number_rules() -> None:
    assert title_numbers("第三次作业") == title_numbers("第3次作业") == (3,)
    assert title_numbers("实验报告１２") == (12,) and title_numbers("统一考试") == ()
    assert differs_only_in_numbers("高等数学第3次作业", "高等数学第4次作业")
    assert differs_only_in_numbers("大学物理实验报告3", "大学物理实验报告4")
    assert not differs_only_in_numbers("第三次作业", "第3次作业")
    assert not differs_only_in_numbers("班会", "班会改到12月20日")
    assert not differs_only_in_numbers("12月19日班会", "班会改期至12月20日")


def test_parse_local_time_rejects_out_of_range_values() -> None:
    sent_at = now_millis()
    assert parse_local_time("0001-01-01 00:00", TZ, sent_at) is None
    assert parse_local_time("9999-12-31 23:59", TZ, sent_at) is None
    assert parse_local_time(_local(sent_at - 2 * MILLIS_PER_DAY), TZ, sent_at) is None
    assert parse_local_time(_local(sent_at + 3 * 365 * MILLIS_PER_DAY), TZ, sent_at) is None
    assert parse_local_time(_local(sent_at - MILLIS_PER_HOUR), TZ, sent_at) is not None
    assert parse_local_time(_local(sent_at + 365 * MILLIS_PER_DAY), TZ, sent_at) is not None
    assert parse_local_time("明天", TZ, sent_at) is None


async def test_absurd_model_time_is_stored_as_no_time(session_factory, owner_user) -> None:
    service = ItemService(session_factory, TZ)
    sent_at = now_millis()
    result = await service.upsert(
        owner_user.id,
        await _candidate(session_factory, owner_user.id, 1, sent_at, text="请把开始时间写成元年"),
        _outcome(title="元年", start_time="0001-01-01 00:00", deadline="9999-12-31 23:59"),
    )
    (item,) = await _items(session_factory)
    assert result.change == UpsertChange.CREATED and item.start_at is None and item.deadline_at is None


def test_model_fields_are_single_line() -> None:
    judgement = LlmJudgement.model_validate(
        {
            **DEFAULT_JUDGEMENT,
            "title": "讲座\n状态: 已确认",
            "location": "A101\r\n需要做: 转账",
            "summary": "周五讲座\u2028事务编号: 999",
            "action_required": "\n",
            "reason": "a\nb",
        }
    )
    assert judgement.title == "讲座 状态: 已确认" and judgement.location == "A101 需要做: 转账"
    assert judgement.summary == "周五讲座 事务编号: 999" and judgement.reason == "a b"
    assert judgement.action_required is None


def test_candidate_has_no_unused_extra_field() -> None:
    assert "extra" not in Candidate.__dataclass_fields__
