"""事后修改：事务已经生成之后，群里又来了一条补充或更正（如「时间改到三点」），找出它针对的是哪个事务。"""

import re

from sqlalchemy.ext.asyncio import AsyncSession

from note_cue.consts.item_consts import MERGE_LOOKBACK_DAYS
from note_cue.consts.time_consts import MILLIS_PER_DAY
from note_cue.dao import item_dao
from note_cue.model.orm import NoticeItem

CORRECTION_PATTERN = re.compile(r"改|取消|推迟|提前|延期|延后|顺延|调整|换到|换成|更正|不用来|不开了|不考了")
"""发通知的人事后修改安排时常用的说法。"""


def is_future_or_untimed(item: NoticeItem, now: int) -> bool:
    """事务还没过去（或没有时间）。"""
    times = [value for value in (item.start_at, item.deadline_at) if value is not None]
    return not times or max(times) >= now


async def find_correction_target(
    session: AsyncSession,
    user_id: int,
    *,
    group_id: int,
    sender_id: int,
    reply_to_message_id: str | None,
    text: str,
    is_wording_trusted: bool,
    now: int,
) -> NoticeItem | None:
    """找出一条消息可能在修改的进行中事务；是否真的在修改，最后由模型判断。

    两种线索：回复了某个事务的来源消息；或者发消息的人就是当初发通知的人，且措辞像在改安排。

    Args:
        user_id: 只在该用户的事务里找。
        group_id: 消息所在群。
        sender_id: 发送者。
        reply_to_message_id: 被回复的消息 id。
        text: 消息文本。
        is_wording_trusted: 是否启用第二种线索。本身就是一条新通知（@全体等）的消息不启用，
            否则同一个人发的每条带「改」字的新通知都会被挂到旧事务上。
        now: 当前时间。

    Returns:
        可能被修改的事务；没有线索返回 None。
    """
    if reply_to_message_id:
        replied = await item_dao.find_active_by_source_message(session, user_id, group_id, reply_to_message_id)
        if replied is not None and is_future_or_untimed(replied, now):
            return replied
    if not is_wording_trusted or not CORRECTION_PATTERN.search(text):
        return None
    created_after = now - MERGE_LOOKBACK_DAYS * MILLIS_PER_DAY
    own = await item_dao.find_active_by_notice_sender(session, user_id, group_id, sender_id, created_after)
    return own if own is not None and is_future_or_untimed(own, now) else None
