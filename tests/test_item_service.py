from zoneinfo import ZoneInfo

from sqlalchemy import select

from note_cue.clock import now_millis, to_local
from note_cue.consts.auth_consts import Role, UserStatus
from note_cue.consts.item_consts import ItemStatus, UpsertChange, Urgency
from note_cue.consts.time_consts import LLM_DATETIME_FORMAT, MILLIS_PER_DAY, MILLIS_PER_HOUR
from note_cue.dao import user_dao
from note_cue.model.orm import ItemSource, NoticeItem
from note_cue.model.schemas import Candidate, LlmJudgement
from note_cue.service.classify_service import ClassifyOutcome
from note_cue.service.item_service import ItemService, decide_urgency, fingerprint
from tests.fakes import DEFAULT_JUDGEMENT, create_user

TZ = ZoneInfo("Asia/Shanghai")


def _when(offset_millis: int) -> str:
    return to_local(now_millis() + offset_millis, TZ).strftime(LLM_DATETIME_FORMAT)


def _candidate(text: str, group_id: int = 1, raw_ids=(1,), direct=True) -> Candidate:
    now = now_millis()
    return Candidate(
        group_id=group_id,
        sender_id=2,
        raw_message_ids=list(raw_ids),
        text=text,
        first_sent_at=now,
        last_sent_at=now,
        is_direct=direct,
        is_at_me=False,
    )


def _outcome(**overrides) -> ClassifyOutcome:
    return ClassifyOutcome(LlmJudgement.model_validate({**DEFAULT_JUDGEMENT, **overrides}))


async def _seed_raw(session_factory, count: int, user_id: int | None = None) -> int:
    """写入 id 为 1..count 的原始消息，返回它们所属的用户 id。

    ``user_id`` 缺省时挂在 owner 名下（库里没有 owner 就建一个），别的测试文件按旧写法调用也能用。
    """
    from note_cue.model.orm import RawMessage

    if user_id is None:
        user_id = await _owner_id(session_factory)
    now = now_millis()
    async with session_factory() as session:
        for raw_id in range(1, count + 1):
            session.add(
                RawMessage(
                    id=raw_id,
                    user_id=user_id,
                    group_id=1,
                    message_id=str(raw_id),
                    sender_id=2,
                    sent_at=now,
                    segments=[],
                    plain_text="x",
                    prefilter_result="direct",
                    gmt_create=now,
                    gmt_modified=now,
                )
            )
        await session.commit()
    return user_id


async def _owner_id(session_factory) -> int:
    """库里 owner 的 id；没有时建一个（口令等随机生成）。"""
    async with session_factory() as session:
        owner = await user_dao.get_owner(session)
    if owner is not None:
        return owner.id
    return (await create_user(session_factory, role=Role.OWNER, status=UserStatus.ACTIVE)).id


async def test_forwarded_notice_merges_by_fingerprint(session_factory, owner_user) -> None:
    await _seed_raw(session_factory, 2, owner_user.id)
    service = ItemService(session_factory, TZ)
    first = await service.upsert(
        owner_user.id, _candidate("下周三 下午2点开班会！", group_id=1, raw_ids=[1]), _outcome()
    )
    second = await service.upsert(
        owner_user.id, _candidate("下周三下午2点开班会", group_id=2, raw_ids=[2]), _outcome(title="另一标题")
    )
    assert first.change == UpsertChange.CREATED
    assert second == type(second)(first.item_id, UpsertChange.MERGED)
    async with session_factory() as session:
        sources = list(await session.scalars(select(ItemSource.raw_message_id).order_by(ItemSource.raw_message_id)))
    assert sources == [1, 2]


async def test_reschedule_and_similar_title_merge(session_factory, owner_user) -> None:
    await _seed_raw(session_factory, 3, owner_user.id)
    service = ItemService(session_factory, TZ)
    created = await service.upsert(
        owner_user.id,
        _candidate("A", raw_ids=[1]),
        _outcome(title="班会：寒假实践分组", start_time=_when(5 * MILLIS_PER_DAY)),
    )
    merged = await service.upsert(
        owner_user.id, _candidate("B", raw_ids=[2]), _outcome(title="班会：寒假实践分组", location="A301")
    )
    moved = await service.upsert(
        owner_user.id,
        _candidate("C", raw_ids=[3]),
        _outcome(title="班会改期", category="schedule_change", start_time=_when(6 * MILLIS_PER_DAY)),
    )
    assert merged.change == UpsertChange.MERGED and merged.item_id == created.item_id
    assert moved.change == UpsertChange.RESCHEDULED and moved.item_id == created.item_id
    async with session_factory() as session:
        item = await session.get(NoticeItem, created.item_id)
    assert item.reschedule_count == 1 and item.location == "A301" and item.title == "班会：寒假实践分组"


async def test_skip_confident_irrelevant_but_keep_direct_and_degraded(session_factory, owner_user) -> None:
    service = ItemService(session_factory, TZ)
    irrelevant = _outcome(is_relevant=False, confidence=0.9)
    assert (
        await service.upsert(owner_user.id, _candidate("闲聊", direct=False, raw_ids=[]), irrelevant)
    ).change == UpsertChange.SKIPPED
    kept = await service.upsert(owner_user.id, _candidate("@全体 无关通知", raw_ids=[]), irrelevant)
    degraded = await service.upsert(
        owner_user.id, _candidate("模型挂了的通知", raw_ids=[]), ClassifyOutcome(None, "模型调用失败")
    )
    async with session_factory() as session:
        kept_item = await session.get(NoticeItem, kept.item_id)
        degraded_item = await session.get(NoticeItem, degraded.item_id)
    assert kept_item.urgency == Urgency.BOARD_ONLY
    assert degraded_item.status == ItemStatus.PENDING and degraded_item.reason == "模型调用失败"


async def test_expire(session_factory, owner_user) -> None:
    service = ItemService(session_factory, TZ)
    past = await service.upsert(
        owner_user.id, _candidate("过去", raw_ids=[]), _outcome(title="旧", start_time=_when(-2 * MILLIS_PER_HOUR))
    )
    assert await service.expire_items(owner_user.id) == 1
    async with session_factory() as session:
        assert (await session.get(NoticeItem, past.item_id)).status == ItemStatus.EXPIRED


def test_urgency_and_fingerprint() -> None:
    now = now_millis()
    soon = now + MILLIS_PER_HOUR
    later = now + 10 * MILLIS_PER_DAY
    assert (
        decide_urgency(is_relevant=True, confidence=0.9, is_at_me=False, start_at=soon, deadline_at=None, now=now)
        == Urgency.IMMEDIATE
    )
    assert (
        decide_urgency(is_relevant=True, confidence=0.9, is_at_me=False, start_at=later, deadline_at=None, now=now)
        == Urgency.DIGEST
    )
    assert (
        decide_urgency(is_relevant=True, confidence=0.3, is_at_me=False, start_at=None, deadline_at=None, now=now)
        == Urgency.BOARD_ONLY
    )
    assert (
        decide_urgency(is_relevant=False, confidence=0.9, is_at_me=True, start_at=soon, deadline_at=None, now=now)
        == Urgency.BOARD_ONLY
    )
    assert fingerprint("a, b！") == fingerprint("AB")
