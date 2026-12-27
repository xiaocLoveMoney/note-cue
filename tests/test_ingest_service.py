from sqlalchemy import select

from note_cue.consts.message_consts import PrefilterResult
from note_cue.dao import group_dao, user_qq_dao
from note_cue.model.orm import RawMessage
from note_cue.service.ingest_service import IngestService
from tests.conftest import CLASS_GROUP, IGNORED_GROUP, NOTICE_GROUP, SELF_ID
from tests.pipeline_support import make_ingest


async def _service(session_factory, owner_user, profile, groups_config) -> IngestService:
    service = await make_ingest(session_factory, owner_user.id, profile, groups_config)
    service.self_id = SELF_ID
    return service


async def _rows(session_factory) -> list[RawMessage]:
    async with session_factory() as session:
        return list(await session.scalars(select(RawMessage).order_by(RawMessage.id)))


async def test_ingest_dedup_and_prefilter(session_factory, owner_user, profile, groups_config, sample_events) -> None:
    service = await _service(session_factory, owner_user, profile, groups_config)
    for event in sample_events:
        await service.ingest_event(event)
    # 重复投递（例如重连后补漏）不产生新行
    assert await service.ingest_event(sample_events[0]) is None

    rows = await _rows(session_factory)
    assert all(row.group_id != IGNORED_GROUP for row in rows)
    by_id = {row.message_id: row for row in rows}
    assert by_id["1001"].prefilter_result == PrefilterResult.CANDIDATE
    assert by_id["1002"].prefilter_result == PrefilterResult.DROPPED_NOISE
    assert by_id["1003"].prefilter_result == PrefilterResult.DIRECT and by_id["1003"].is_at_all
    assert by_id["1005"].is_at_me
    assert by_id["2002"].prefilter_result == PrefilterResult.DROPPED_TIER


async def test_non_group_events_ignored(session_factory, owner_user, profile, groups_config) -> None:
    service = await _service(session_factory, owner_user, profile, groups_config)
    assert await service.ingest_event({"post_type": "meta_event", "meta_event_type": "heartbeat"}) is None
    assert await service.ingest_event({"post_type": "message", "message_type": "private", "message": []}) is None


async def test_history_backfill_updates_cursor(
    session_factory, owner_user, profile, groups_config, sample_events
) -> None:
    service = await _service(session_factory, owner_user, profile, groups_config)
    class_events = [event for event in sample_events if event["group_id"] == CLASS_GROUP]
    await service.ingest_event(class_events[0])

    inserted = await service.ingest_history(CLASS_GROUP, [dict(event) for event in class_events])
    assert inserted == len(class_events) - 1
    async with session_factory() as session:
        account = await user_qq_dao.get_by_self_id(session, owner_user.id, SELF_ID)
        cursor = await user_qq_dao.get_group_state(session, account.id, CLASS_GROUP)
    assert cursor.last_message_seq == max(event["message_seq"] for event in class_events)


async def test_announcements_and_group_sync(
    session_factory, owner_user, profile, groups_config, sample_notices
) -> None:
    service = await _service(session_factory, owner_user, profile, groups_config)
    notices = sample_notices[str(NOTICE_GROUP)]
    assert await service.ingest_announcements(NOTICE_GROUP, notices) == 1
    assert await service.ingest_announcements(NOTICE_GROUP, notices) == 0
    row = (await _rows(session_factory))[0]
    assert row.is_announcement and row.prefilter_result == PrefilterResult.DIRECT
    assert row.message_id.startswith("notice:")

    await service.sync_groups([{"group_id": NOTICE_GROUP, "group_name": "通知群"}, {"group_name": "no id"}])
    async with session_factory() as session:
        group = await group_dao.get_group(session, owner_user.id, NOTICE_GROUP)
    assert group.name == "通知群" and group.note == "年级通知群"
    assert sorted(await service.list_active_group_ids()) == [CLASS_GROUP, NOTICE_GROUP]
