"""性能用例的造数：给一个用户批量插入群、QQ、消息与事务，规模可调；以及记录实际执行的语句。"""

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass

from sqlalchemy import event, insert
from sqlalchemy.ext.asyncio import AsyncSession

from note_cue.consts.group_consts import GroupTier
from note_cue.consts.item_consts import ItemStatus, Urgency
from note_cue.consts.message_consts import PrefilterResult
from note_cue.consts.time_consts import MILLIS_PER_SECOND
from note_cue.dao.database import SessionFactory
from note_cue.model.orm import GroupInfo, ItemSource, NoticeItem, RawMessage, RawMessageQq, UserQq

FIRST_GROUP_ID = 900000001
SENDER_ID = 700000001
BASE_MILLIS = 1_766_000_000_000
QQ_COUNT = 2
SHARED_EVERY = 3
"""每隔几条消息有一条两个 QQ 都收到。"""
STATUS_CYCLE = (ItemStatus.PENDING, ItemStatus.CONFIRMED, ItemStatus.IGNORED, ItemStatus.EXPIRED)


@dataclass(frozen=True, slots=True)
class Workload:
    """一份造好的数据。"""

    user_id: int
    item_ids: list[int]
    message_ids: list[int]
    seqs_by_item: dict[int, tuple[int, ...]]
    """事务 id → 应有的来源 QQ 编号。"""

    def pending_by_qq(self) -> dict[int, int]:
        """按造数规则算出的、各 QQ 名下待确认的事务数。"""
        counts: dict[int, int] = {}
        for index, item_id in enumerate(self.item_ids):
            if STATUS_CYCLE[index % len(STATUS_CYCLE)] != ItemStatus.PENDING:
                continue
            for seq in self.seqs_by_item[item_id]:
                counts[seq] = counts.get(seq, 0) + 1
        return counts


def _seqs(message_index: int) -> tuple[int, ...]:
    if message_index % SHARED_EVERY == 0:
        return tuple(range(1, QQ_COUNT + 1))
    return (message_index % QQ_COUNT + 1,)


async def seed_workload(
    session_factory: SessionFactory, user_id: int, *, messages: int, items: int, groups: int
) -> Workload:
    """往空库里造数；事务的来源均匀分布在全部消息里，每条事务一个来源。不执行 ``ANALYZE``。"""
    now = {"gmt_create": BASE_MILLIS, "gmt_modified": BASE_MILLIS}
    step = messages // items
    async with session_factory() as session:
        qq_ids = list(
            await session.scalars(
                insert(UserQq).returning(UserQq.id, sort_by_parameter_order=True),
                [{"user_id": user_id, "seq": seq, **now} for seq in range(1, QQ_COUNT + 1)],
            )
        )
        await _insert_groups(session, user_id, groups, now)
        message_ids = list(
            await session.scalars(
                insert(RawMessage).returning(RawMessage.id, sort_by_parameter_order=True),
                [
                    {
                        "user_id": user_id,
                        "group_id": FIRST_GROUP_ID + index % groups,
                        "message_id": str(index),
                        "sender_id": SENDER_ID,
                        "sent_at": BASE_MILLIS + index * MILLIS_PER_SECOND,
                        "segments": [],
                        "plain_text": f"消息 {index}",
                        "prefilter_result": PrefilterResult.DIRECT,
                        "is_processed": True,
                        **now,
                    }
                    for index in range(messages)
                ],
            )
        )
        item_ids = list(
            await session.scalars(
                insert(NoticeItem).returning(NoticeItem.id, sort_by_parameter_order=True),
                [
                    {
                        "user_id": user_id,
                        "title": f"事务 {index}",
                        "category": "meeting",
                        "urgency": Urgency.DIGEST,
                        "status": STATUS_CYCLE[index % len(STATUS_CYCLE)],
                        "fingerprint": str(index),
                        "group_id": FIRST_GROUP_ID + index * step % groups,
                        **now,
                    }
                    for index in range(items)
                ],
            )
        )
        await session.execute(
            insert(RawMessageQq),
            [
                {"raw_message_id": message_id, "user_qq_id": qq_ids[seq - 1]}
                for index, message_id in enumerate(message_ids)
                for seq in _seqs(index)
            ],
        )
        await session.execute(
            insert(ItemSource),
            [
                {"item_id": item_id, "raw_message_id": message_ids[index * step], "gmt_create": BASE_MILLIS}
                for index, item_id in enumerate(item_ids)
            ],
        )
        await session.commit()
    seqs_by_item = {item_id: _seqs(index * step) for index, item_id in enumerate(item_ids)}
    return Workload(user_id, item_ids, message_ids, seqs_by_item)


async def _insert_groups(session: AsyncSession, user_id: int, groups: int, now: dict[str, int]) -> None:
    rows = [
        {
            "user_id": user_id,
            "group_id": FIRST_GROUP_ID + index,
            "name": f"群 {index}",
            "note": "",
            "tier": GroupTier.FULL,
            **now,
        }
        for index in range(groups)
    ]
    await session.execute(insert(GroupInfo), rows)


@contextmanager
def recorded_statements(session_factory: SessionFactory) -> Iterator[list[tuple[str, object]]]:
    """记录这段时间里实际执行的 (SQL, 参数)。"""
    engine = session_factory.kw["bind"].sync_engine
    statements: list[tuple[str, object]] = []

    def record(_connection, _cursor, statement, parameters, _context, _executemany) -> None:
        statements.append((statement, parameters))

    event.listen(engine, "before_cursor_execute", record)
    try:
        yield statements
    finally:
        event.remove(engine, "before_cursor_execute", record)
