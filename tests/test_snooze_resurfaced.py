"""延后到点的事务要有办法移出「延后到点」分组：已确认的事务没有「确认」按钮，否则会一直置顶。"""

import secrets

import pytest

from note_cue.clock import now_millis
from note_cue.consts.item_consts import ItemStatus, Urgency
from note_cue.consts.time_consts import MILLIS_PER_DAY, MILLIS_PER_HOUR
from note_cue.model.orm import NoticeItem
from tests.conftest import WebEnv

GROUP_ID = 900000072
FINGERPRINT_BYTES = 8
OK, SEE_OTHER = 200, 303
RESURFACED_HEADING = "延后到点"
LEAVE_OPTION = 'value="dismiss" formnovalidate>移出「延后到点」<'
CANCEL_OPTION = ">取消延后<"


async def _add(web: WebEnv, title: str, snoozed_until: int, status: ItemStatus) -> int:
    now = now_millis()
    item = NoticeItem(
        user_id=web.owner.id,
        title=title,
        summary="",
        category="meeting",
        urgency=Urgency.DIGEST,
        status=status,
        fingerprint=secrets.token_hex(FINGERPRINT_BYTES),
        group_id=GROUP_ID,
        start_at=None,
        gmt_create=now,
        gmt_modified=now - MILLIS_PER_HOUR,
        read_at=now - MILLIS_PER_DAY,
        snoozed_until=snoozed_until,
    )
    async with web.context.session_factory() as session:
        session.add(item)
        await session.commit()
        return item.id


@pytest.mark.parametrize("status", [ItemStatus.CONFIRMED, ItemStatus.PENDING])
async def test_resurfaced_item_can_leave_the_group(web: WebEnv, status: ItemStatus) -> None:
    title = f"到点的事务-{status.value}"
    item_id = await _add(web, title, now_millis() - MILLIS_PER_HOUR, status)
    listing = (await web.client.get("/items")).text
    assert RESURFACED_HEADING in listing and title in listing
    assert LEAVE_OPTION in listing and CANCEL_OPTION not in listing
    detail = (await web.client.get(f"/items/{item_id}")).text
    assert LEAVE_OPTION in detail and CANCEL_OPTION not in detail

    data = {"csrf_token": web.csrf, "preset": "dismiss", "return_to": "items"}
    assert (await web.client.post(f"/items/{item_id}/snooze", data=data)).status_code == SEE_OTHER
    async with web.context.session_factory() as session:
        item = await session.get(NoticeItem, item_id)
    assert item is not None and item.snoozed_until is None and item.status == status
    listing = (await web.client.get("/items")).text
    assert title in listing and RESURFACED_HEADING not in listing and LEAVE_OPTION not in listing


async def test_snoozed_item_offers_cancel_not_leave(web: WebEnv) -> None:
    item_id = await _add(web, "还没到点的事务", now_millis() + MILLIS_PER_DAY, ItemStatus.CONFIRMED)
    detail = await web.client.get(f"/items/{item_id}")
    assert detail.status_code == OK
    assert CANCEL_OPTION in detail.text and LEAVE_OPTION not in detail.text
